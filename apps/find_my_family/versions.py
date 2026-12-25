"""App 版本:最低可用版本(強制更新)與最新版本(有新版的提醒)。

App 不上 Play 商店,沒有商店的自動更新,要讓家人更新只能靠 App 自己問:開 App 與背景服務每天一次
呼叫 GET /api/v1/me?platform=android&app_version=x.y.z,回應裡的 "app" 告訴它:
- force:這個版本比最低可用版本舊,要擋住畫面、寫明原因(後台填寫,不用發版就能改)。
- latest_version:GitHub Release 上最新、而且真的有安裝檔的版本(latest_release.py),比較新就提醒一次。

★ 一開始就分平台(platform),每個平台一列:之後加 iOS 不用改已經發出去的 App 送的格式,
  也不用拿別的欄位去避開別的平台的設定。
★ 強制更新只擋畫面,不擋 API:被擋的人背景回報照常,家人在地圖上不會消失。
"""

from __future__ import annotations

import re

from . import config, latest_release

PLATFORMS = ("android", "ios")
_VERSION = re.compile(r"^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$")
MAX_REASON = 300
_RELEASE_PATH = r"/releases/(?:latest|tag/v[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3})"

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_versions (
    platform      TEXT PRIMARY KEY CHECK (platform IN ('android', 'ios')),
    min_version   TEXT NOT NULL DEFAULT '0.0.0',
    force_reason  TEXT NOT NULL DEFAULT '',
    update_url    TEXT NOT NULL DEFAULT '',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by    TEXT NOT NULL DEFAULT ''
);
INSERT INTO app_versions (platform) VALUES ('android'), ('ios') ON CONFLICT DO NOTHING;
"""


def parse_version(text) -> tuple[int, int, int] | None:
    if not isinstance(text, str):
        return None
    m = _VERSION.match(text.strip())
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def all_rows(cur) -> dict[str, dict]:
    cur.execute("SELECT platform, min_version, force_reason, update_url, updated_at, updated_by FROM app_versions")
    return {r[0]: {"platform": r[0], "min_version": r[1], "force_reason": r[2], "update_url": r[3],
                   "updated_at": r[4], "updated_by": r[5]} for r in cur.fetchall()}


def default_update_url(platform: str) -> str:
    repo = config.get().app_repo
    return f"https://github.com/{repo}/releases/latest" if platform == "android" and repo else ""


def is_release_url(url: str) -> bool:
    """是不是這個 App 自己的 GitHub Release 頁面(最新版,或某一版)。

    ★ 整個網址逐字比對,不是比開頭:網址裡的 ..、百分號編碼、帳號密碼或參數,都可能讓瀏覽器實際打開
      的頁面和看起來的不一樣,所以多一個字都不收。
    """
    repo = config.get().app_repo
    return bool(repo) and re.fullmatch(re.escape(f"https://github.com/{repo}") + _RELEASE_PATH, url) is not None


def update_url(row: dict, platform: str) -> str:
    """給 App 的更新連結。資料庫裡的不是自己的 Release 頁面,就改用預設的。"""
    return row["update_url"] if is_release_url(row["update_url"]) else default_update_url(platform)


def status(rows: dict[str, dict], platform: str, app_version: str) -> dict | None:
    """這個平台、這個版本的 App 要不要更新。格式不對回 None(就當作沒問)。"""
    current = parse_version(app_version)
    if platform not in PLATFORMS or current is None:
        return None
    row = rows.get(platform) or {"min_version": "0.0.0", "force_reason": "", "update_url": ""}
    minimum = parse_version(row["min_version"]) or (0, 0, 0)
    latest = latest_release.current() if platform == "android" else None
    return {
        "platform": platform,
        "min_version": row["min_version"],
        "force": current < minimum,
        "force_reason": row["force_reason"],
        "update_url": update_url(row, platform),
        "latest_version": latest if latest and parse_version(latest) and parse_version(latest) > current else None,
    }
