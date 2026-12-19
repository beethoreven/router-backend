"""GitHub Releases 上最新的 App 版本,讓每日檢查可以告訴使用者「有新版本」。

做法跟同一個服務上的 all-know-note、all-mo-diary 一樣:
- 每日檢查只讀記憶體裡的值,**永遠不等 GitHub**。值太舊(超過 LATEST_RELEASE_TTL_SECONDS)就開一條
  背景執行緒查一次;查的時候其他請求照樣馬上拿到舊的(非阻塞的鎖),查失敗就留著上次的。
  所以剛啟動的第一個檢查會拿到 None(不知道),下一次檢查才有。
- import 與 create_app 時不查;第一次查是在請求進來時才開始。
- 用 GitHub 的 API(releases/latest)。沒帶金鑰時同一個 IP 每小時只能查 60 次,而主機的 IP 是和
  別人共用的:設了 MAMA_FUFOOD__GITHUB_TOKEN 就帶上(選填,只需要讀公開 repo 的權限)。一個行程
  每小時最多查一次,沒帶金鑰也很少碰到上限;碰到了就是這一小時回 None。
- 那一版的 Release 要真的附有安裝檔(mama-fufood-<版本>.apk)才回報,App 不會被帶到沒有檔案的
  Release。任何意外都回 None(不知道)。
"""

from __future__ import annotations

import logging
import threading
import time

import requests

from . import config
from .textutil import parse_version

log = logging.getLogger(__name__)

API = "https://api.github.com"

_lock = threading.Lock()
_version: str | None = None
_fetched_at: float | None = None  # 上次開始查的時間(monotonic),不管有沒有成功


def current() -> str | None:
    """目前知道的最新版本;太舊就在背景重新查(不等它)。"""
    cfg = config.get()
    if not cfg.app_repo:
        return None
    if cfg.start_cache_loader and _stale():
        threading.Thread(target=refresh_now, name="mama-fufood-latest-release", daemon=True).start()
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
        _fetched_at = time.monotonic()
        found = _fetch(config.get())
        if found is not None:
            _version = found
    finally:
        _lock.release()


def _fetch(cfg) -> str | None:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if cfg.github_token:
        headers["Authorization"] = f"Bearer {cfg.github_token}"
    try:
        resp = requests.get(f"{API}/repos/{cfg.app_repo}/releases/latest", headers=headers, timeout=10)
        if resp.status_code != 200:
            log.warning("latest app release: GitHub answered %s", resp.status_code)
            return None
        release = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("latest app release unavailable: %s", type(exc).__name__)
        return None
    tag = release.get("tag_name") if isinstance(release, dict) else None
    version = tag[1:] if isinstance(tag, str) and tag.startswith("v") else tag
    if not isinstance(version, str) or parse_version(version) is None:
        log.warning("latest app release: the tag is not a version")
        return None
    names = {a.get("name") for a in release.get("assets") or [] if isinstance(a, dict)}
    if f"mama-fufood-{version}.apk" not in names:
        log.warning("latest app release %s has no APK", version)
        return None
    return version


def reset() -> None:
    """測試用:忘掉查過的。"""
    global _version, _fetched_at
    _version, _fetched_at = None, None
