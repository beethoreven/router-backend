"""場次檔案(record):檔名怎麼組、去哪裡找、請 Apps Script 建立。

查(GET)與建(POST)刻意分開:要不要建立由前端在 GET 回 404 之後決定。

同一個場次只會有一份檔案。同名的檔案有兩份時,主持人改的可能是這一份、網站讀的卻是另一份,所以:
- 建立之前先查一次,已經有了就回傳原本那一份;同時要建立同一個場次的請求,一個做完才輪到下一個。
- Drive 的檔名搜尋要過幾秒才找得到新檔案,這段時間靠記憶體裡的 ID 直接問那個檔案。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Iterator

from . import config, google_access

# 檔名是 FirelessWar_YYYY_MM_DD_HH_MM;只驗格式,不驗日期是否真實存在(只當唯一識別字串用)。
# 用 fullmatch 與 [0-9]:正規表示式的 $ 在結尾換行前也算符合,\d 則接受任何 Unicode 數字(全形、阿拉伯文…)。
_DATETIME_PATTERN = re.compile(r"[0-9]{4}_[0-9]{2}_[0-9]{2}_[0-9]{2}_[0-9]{2}")


def validate_datetime_param(datetime_str: str) -> str:
    if not _DATETIME_PATTERN.fullmatch(datetime_str):
        raise ValueError(
            f"datetime 參數格式不正確:{datetime_str},應為 YYYY_MM_DD_HH_MM(例如 2026_07_01_18_30)"
        )
    return datetime_str


# 記得最近建立的幾份。場次一天沒有幾個,這個上限只是不讓記憶一直變大。
MAX_REMEMBERED = 200
# 檔案剛建立時,服務帳號可能還沒拿到權限,直接問也說沒有。這段時間相信它在,過了才當成被刪掉。
SETTLING_SECONDS = 60
# 等同一個場次建立完最多等多久:查一次加上建立一次的時間上限。
MAX_WAIT_SECONDS = google_access.GOOGLE_TIMEOUT_SECONDS + google_access.APPS_SCRIPT_TIMEOUT_SECONDS

_Key = tuple[str, str]  # (檔名, 訪客的 email;正式場次大家共用,是空字串)


class Records:
    """查與建場次檔。記得的東西只放在記憶體(服務只有一個 worker),重啟就忘掉。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._created: OrderedDict[_Key, tuple[str, float]] = OrderedDict()  # -> (ID, 什麼時候建的)
        self._creating: dict[_Key, tuple[threading.Lock, int]] = {}          # -> (鎖, 有幾個請求在用)

    def find(self, datetime_str: str, email: str, *, demo: bool = False) -> str | None:
        """demo 對任何 Google 帳號開放,所以只找替這個帳號建的那一份:不同的人選同一個日期時間,各有各的場次檔。"""
        files = config.get().demo if demo else config.get().game
        name = f"{files.filename_prefix}{datetime_str}"
        marked = {"mark": _visitor_mark(email)} if demo else {}
        return (google_access.find_file_by_name(name, files.folder_id, **marked)
                or self._just_created((name, email if demo else ""), files.folder_id))

    def create(self, datetime_str: str, email: str, *, demo: bool = False) -> tuple[str, str | None, bool]:
        """(spreadsheet_id, warning, 是不是原本就有的)。Apps Script 是同步的:回來時檔案已經建好。"""
        files = config.get().demo if demo else config.get().game
        key = (f"{files.filename_prefix}{datetime_str}", email if demo else "")
        with self._one_at_a_time(key):
            existing = self.find(datetime_str, email, demo=demo)
            if existing is not None:
                return existing, None, True
            described = {"description": f"Demo copy for {email} ({_visitor_mark(email)})"} if demo else {}
            spreadsheet_id, warning = google_access.create_via_apps_script(files, datetime_str, email, **described)
            with self._lock:
                self._created[key] = (spreadsheet_id, time.monotonic())
                while len(self._created) > MAX_REMEMBERED:
                    self._created.popitem(last=False)
            return spreadsheet_id, warning, False

    def _just_created(self, key: _Key, folder_id: str) -> str | None:
        """檔名搜尋說沒有時再看這裡:剛建立的那一份還在(沒有刪掉、改名、移走)就是它。"""
        with self._lock:
            spreadsheet_id, created_at = self._created.get(key, (None, 0.0))
        if spreadsheet_id is None:
            return None
        file = google_access.file_details(spreadsheet_id)
        if file is None:
            still_there = time.monotonic() - created_at < SETTLING_SECONDS
        else:
            still_there = not file.get("trashed") and file.get("name") == key[0] and folder_id in file.get("parents", [])
        if still_there:
            return spreadsheet_id
        with self._lock:
            self._created.pop(key, None)
        return None

    @contextmanager
    def _one_at_a_time(self, key: _Key) -> Iterator[None]:
        with self._lock:
            lock, users = self._creating.get(key, (threading.Lock(), 0))
            self._creating[key] = (lock, users + 1)
        try:
            if not lock.acquire(timeout=MAX_WAIT_SECONDS):
                raise google_access.AppsScriptError("同一個場次正在建立,請稍後再按一次讀取")
            try:
                yield
            finally:
                lock.release()
        finally:
            with self._lock:
                lock, users = self._creating[key]
                if users > 1:
                    self._creating[key] = (lock, users - 1)
                else:
                    del self._creating[key]


def _visitor_mark(email: str) -> str:
    """寫在 demo 場次檔的說明欄,用來認出是替誰建的。

    不靠編輯者名單:有些公司帳號不能接受外部分享,加編輯者會失敗,但那個人還是要看得到自己的 demo。
    訪客改得了自己那份的說明欄,所以記號用密語算出來,寫不出別人的。
    """
    key = config.get().demo.script_secret.encode()
    return hmac.new(key, f"fireless-war demo visitor:{email}".encode(), hashlib.sha256).hexdigest()


def is_demo_record(spreadsheet_id: str) -> bool:
    """這份試算表是不是 demo 場次檔(檔名 FirelessWar_Demo_YYYY_MM_DD_HH_MM)。

    demo 對任何 Google 帳號開放,只能讀它自己建的場次檔,不能拿來讀服務帳號讀得到的其他試算表。
    """
    title = google_access.spreadsheet_title(spreadsheet_id)
    prefix = config.DEMO_RECORD_FILENAME_PREFIX
    return title.startswith(prefix) and _DATETIME_PATTERN.fullmatch(title[len(prefix):]) is not None
