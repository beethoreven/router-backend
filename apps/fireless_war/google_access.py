"""Talking to Google: Sheets contents, Drive file lookups, and the Apps Script that creates files.

Two paths on purpose:
- Reading (Sheets values, Drive file search) uses the service account, read-only scopes.
- Creating a session file goes through an Apps Script web app, which runs as a real Google account:
  a service account has no Drive storage quota and can't own new files (storageQuotaExceeded). The
  demo has its own web app in its own account, since that account owns every file it creates.
  Calling Drive directly with OAuth doesn't work either: files granted through the Picker were not
  readable afterwards (files.get failed).

★ Every outside call has a timeout: the whole router shares 16 threads. That includes the service
  account's token refresh (google-auth's default is 120 s).
★ Nothing connects at import or in create_app: credentials and sessions are built on first use.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict

import gspread
import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

from . import config

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
GOOGLE_TIMEOUT_SECONDS = 15
TOKEN_REFRESH_TIMEOUT_SECONDS = 10
# Copying the template is the slowest call; Apps Script answers only once the copy exists.
APPS_SCRIPT_TIMEOUT_SECONDS = 30
# Drive's own maximum for one page. Demo visitors who pick the same date-time have files of the same name.
MAX_SAME_NAME_FILES = 1000

# A Google file id is letters, digits, "-" and "_". gspread puts the id into the request URL without
# escaping it, so anything else is refused before it gets that far.
_SPREADSHEET_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
# A range inside a tab that doesn't exist (renamed or deleted): Google answers 400 with this text.
_NO_SUCH_TAB = re.compile(r"Unable to parse range: '?(.+?)'?!")
# Few spreadsheets are open at once (one per game); the cap stops arbitrary ids from growing the cache.
MAX_CACHED_SPREADSHEETS = 32


def is_valid_spreadsheet_id(value: object) -> bool:
    return isinstance(value, str) and _SPREADSHEET_ID.fullmatch(value) is not None


class ServiceAccount:
    """Lazily built service-account credentials, gspread client and Drive session (one set per process)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self._credentials = None
        self._sheets = None
        self._drive = None
        # Least recently used first; trimmed to MAX_CACHED_SPREADSHEETS.
        self._spreadsheets: OrderedDict[str, gspread.Spreadsheet] = OrderedDict()

    # ★ The lock only guards in-memory work: building these objects (credentials refresh on their first
    #   request, outside it) and the spreadsheet cache's bookkeeping. open_by_key fetches from Google, so
    #   it runs unlocked; two threads may both open the same sheet once, and setdefault keeps the first.

    def _creds(self) -> Credentials:
        if self._credentials is None:
            self._credentials = Credentials.from_service_account_info(
                dict(config.get().service_account_info), scopes=list(config.SCOPES))
        return self._credentials

    def _session(self) -> AuthorizedSession:
        return AuthorizedSession(self._creds(), refresh_timeout=TOKEN_REFRESH_TIMEOUT_SECONDS)

    def drive(self) -> AuthorizedSession:
        with self._lock:
            if self._drive is None:
                self._drive = self._session()
            return self._drive

    def _sheets_client(self) -> gspread.Client:
        with self._lock:
            if self._sheets is None:
                client = gspread.authorize(self._creds(), session=self._session())
                client.http_client.set_timeout(GOOGLE_TIMEOUT_SECONDS)
                self._sheets = client
            return self._sheets

    def spreadsheet(self, spreadsheet_id: str) -> gspread.Spreadsheet:
        if not is_valid_spreadsheet_id(spreadsheet_id):
            raise ValueError("not a spreadsheet id")
        with self._lock:
            cached = self._spreadsheets.get(spreadsheet_id)
            if cached is not None:
                self._spreadsheets.move_to_end(spreadsheet_id)
                return cached
        opened = self._sheets_client().open_by_key(spreadsheet_id)
        with self._lock:
            cached = self._spreadsheets.setdefault(spreadsheet_id, opened)
            self._spreadsheets.move_to_end(spreadsheet_id)
            while len(self._spreadsheets) > MAX_CACHED_SPREADSHEETS:
                self._spreadsheets.popitem(last=False)
            return cached


service_account = ServiceAccount()


class SheetError(RuntimeError):
    """The session file can't be read as it is now; the message tells a GM what to look at."""


def sheet_batch_read(ranges: list[str], spreadsheet_id: str) -> list[list]:
    """Read several A1 ranges (any tabs) in one Sheets API call; one 2-D list per range, in order.

    The quota is 60 reads a minute per service account, shared by every game, so callers combine
    everything they need into one call.
    """
    try:
        result = service_account.spreadsheet(spreadsheet_id).values_batch_get(ranges)
    except (gspread.exceptions.GSpreadException, PermissionError) as exc:
        status = _status(exc)
        if status in (403, 404):
            raise SheetError("場次檔案打不開,可能被刪除或移走了,請到雲端硬碟確認") from exc
        if status == 400:
            # Only the name of a tab we asked for is repeated, never the rest of Google's text.
            tab = _NO_SUCH_TAB.search(str(exc))
            if tab and any(r.replace("'", "").startswith(f"{tab[1]}!") for r in ranges):
                raise SheetError(f"試算表裡找不到「{tab[1]}」分頁,可能被改名或刪除了") from exc
        raise
    return [vr.get("values", []) for vr in result.get("valueRanges", [])]


def spreadsheet_title(spreadsheet_id: str) -> str:
    """The spreadsheet's name (its Drive file name), from the metadata fetched when it was opened."""
    return service_account.spreadsheet(spreadsheet_id).title


def _escape_query_value(value: str) -> str:
    """Escape a value placed inside a Drive query's single quotes (same idea as SQL injection)."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def find_file_by_name(name: str, folder_id: str, *, mark: str | None = None) -> str | None:
    """The id of the oldest non-trashed file with this exact name in the folder, or None.

    With `mark`, only a file whose description contains it counts. Drive promises no order of its own, so
    without one two files of the same name (someone copied a file by hand) would take turns being found.
    """
    query = (
        f"name = '{_escape_query_value(name)}' "
        f"and '{_escape_query_value(folder_id)}' in parents "
        f"and trashed = false"
    )
    resp = service_account.drive().get(
        f"{DRIVE_API_BASE}/files",
        params={"q": query, "fields": "files(id, name, description)", "orderBy": "createdTime",
                "pageSize": MAX_SAME_NAME_FILES},
        timeout=GOOGLE_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    for file in resp.json().get("files", []):
        if mark is None or mark in (file.get("description") or ""):
            return file["id"]
    return None


def file_details(file_id: str) -> dict | None:
    """One file's name, parents and trashed flag, or None when the service account can't see it.

    Asking for a file by its id works the moment it exists; the search above needs a few seconds first.
    """
    resp = service_account.drive().get(
        f"{DRIVE_API_BASE}/files/{file_id}", params={"fields": "name, parents, trashed"}, timeout=GOOGLE_TIMEOUT_SECONDS)
    if resp.status_code in (403, 404):
        return None
    resp.raise_for_status()
    return resp.json()


def _status(exc: BaseException | None) -> int | None:
    """The HTTP status Google answered with, or None when it didn't answer."""
    while exc is not None:
        response = getattr(exc, "response", None)
        if response is not None:
            return response.status_code
        exc = exc.__cause__   # gspread raises its own errors "from" the one that has the response
    return None


def explain(exc: Exception) -> str:
    """What went wrong while calling Google, in words for a GM. Never the library's own text: it can hold
    URLs and ids."""
    if _status(exc) == 429:
        return "Google 的讀取次數暫時用完了,請等一分鐘再試"
    if isinstance(exc, (requests.RequestException, GoogleAuthError, gspread.exceptions.GSpreadException, OSError)):
        return "Google 暫時連不上或沒有正常回應,請稍後再試"
    return "發生沒料到的錯誤,請稍後再試"


class AppsScriptError(RuntimeError):
    """Apps Script answered but said the copy failed (its message is meant for people)."""


def create_via_apps_script(files: config.SessionFiles, datetime_str: str, editor_email: str,
                           *, description: str | None = None):
    """Ask that version's Apps Script to copy its template and add editor_email as an editor.

    Returns (spreadsheet_id, warning); warning is set when the copy worked but adding the editor didn't.
    Apps Script always answers HTTP 200 (ContentService can't set a status), so success is the
    statusCode field in the body. It redirects (302) to the result; requests follows it as a GET.
    """
    body = {"secret": files.script_secret, "datetime": datetime_str, "editor_email": editor_email}
    if description:
        body["description"] = description
    resp = requests.post(files.script_url, json=body, timeout=APPS_SCRIPT_TIMEOUT_SECONDS)
    resp.raise_for_status()
    result = resp.json()
    if result.get("statusCode") != 200:
        raise AppsScriptError(result.get("error") or "Apps Script 回傳未知錯誤")
    return result["spreadsheet_id"], result.get("warning")
