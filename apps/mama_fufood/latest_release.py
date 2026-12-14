"""GitHub Releases 上最新的 App 版本,讓每日檢查可以告訴使用者「有新版本」。

- 版本放在記憶體裡。超過 LATEST_RELEASE_TTL_SECONDS 才在背景重新查一次,查的時候其他請求照樣馬上拿到舊的;
  查失敗就留著上次的。
- 只有第一次(剛啟動,什麼都還不知道)會等一下,最多 FIRST_WAIT_SECONDS 秒:不等的話,重新啟動後
  第一個檢查的人會拿不到答案。
- 用網頁的轉址查,不用 API:API 沒帶金鑰時,同一個 IP 每小時只能查 60 次,而主機的 IP 是和別人共用的。
- 那一版要真的有安裝檔(mama-fufood-<版本>.apk)才回報。任何意外都回 None(不知道)。
"""

from __future__ import annotations

import logging
import threading
import time

import requests

from . import config
from .textutil import parse_version

log = logging.getLogger(__name__)

SITE = "https://github.com"
FIRST_WAIT_SECONDS = 4

_lock = threading.Lock()
_version: str | None = None
_fetched_at: float | None = None  # 上次查完的時間(monotonic),不管有沒有成功


def current() -> str | None:
    """目前知道的最新版本;太舊就在背景重新查。"""
    cfg = config.get()
    if not cfg.app_repo:
        return None
    if cfg.start_cache_loader and _stale():
        first = _fetched_at is None
        worker = threading.Thread(target=refresh_now, name="mama-fufood-latest-release", daemon=True)
        worker.start()
        if first:
            worker.join(FIRST_WAIT_SECONDS)
    return _version


def _stale() -> bool:
    return _fetched_at is None or time.monotonic() - _fetched_at >= config.get().latest_release_ttl_seconds


def refresh_now() -> None:
    """查一次;已經有人在查就直接結束。"""
    global _version, _fetched_at
    if not _lock.acquire(blocking=False):
        return
    try:
        if not config.get().app_repo or not _stale():
            return
        found = _fetch(config.get().app_repo)
        if found is not None:
            _version = found
        _fetched_at = time.monotonic()
    finally:
        _lock.release()


def _fetch(repo: str) -> str | None:
    page = f"{SITE}/{repo}/releases"
    try:
        latest = requests.head(f"{page}/latest", allow_redirects=False, timeout=10)
        target = latest.headers.get("Location", "")
        tag = target.rpartition("/releases/tag/v")[2] if latest.status_code == 302 else ""
        if parse_version(tag) is None:
            log.warning("latest app release: no version (status %s)", latest.status_code)
            return None
        apk = requests.head(f"{page}/download/v{tag}/mama-fufood-{tag}.apk", allow_redirects=False, timeout=10)
    except requests.RequestException as exc:
        log.warning("latest app release unavailable: %s", type(exc).__name__)
        return None
    if apk.status_code not in (200, 302):
        log.warning("latest app release %s has no APK (status %s)", tag, apk.status_code)
        return None
    return tag


def reset() -> None:
    """測試用:忘掉查過的。"""
    global _version, _fetched_at
    _version, _fetched_at = None, None
