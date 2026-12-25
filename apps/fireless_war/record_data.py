"""場次檔案(record):檔名怎麼組、去哪裡找、請 Apps Script 建立。

查(GET)與建(POST)刻意分開:要不要建立由前端在 GET 回 404 之後決定。
"""

from __future__ import annotations

import hashlib
import hmac
import re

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


def find_record(datetime_str: str, email: str, *, demo: bool = False) -> str | None:
    """demo 對任何 Google 帳號開放,所以只找替這個帳號建的那一份:不同的人選同一個日期時間,各有各的場次檔。"""
    if demo:
        files = config.get().demo
        return google_access.find_file_by_name(
            f"{files.filename_prefix}{datetime_str}", files.folder_id, mark=_visitor_mark(email))
    files = config.get().game
    return google_access.find_file_by_name(f"{files.filename_prefix}{datetime_str}", files.folder_id)


def create_record(datetime_str: str, editor_email: str, *, demo: bool = False):
    """(spreadsheet_id, warning)。Apps Script 是同步的:回來時檔案已經建好。"""
    if demo:
        return google_access.create_via_apps_script(
            config.get().demo, datetime_str, editor_email,
            description=f"Demo copy for {editor_email} ({_visitor_mark(editor_email)})")
    return google_access.create_via_apps_script(config.get().game, datetime_str, editor_email)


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
