"""The newest app version on GitHub Releases, so the daily check can say "a new version is out".

- The check only reads the value in memory; it never waits on GitHub. A stale value (older than
  LATEST_RELEASE_TTL_SECONDS) starts one refresh in a background thread; other requests meanwhile get
  the old value at once (non-blocking lock), and a failed refresh keeps it.
- Nothing is fetched at import or in create_app; the first refresh starts on a request.
- A version is reported only when its release carries the APK (all-know-note-<version>.apk), so the
  app never sends people to a release without a file. Anything unexpected → None ("not known").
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
_fetched_at: float | None = None  # monotonic time of the last attempt, success or not


def current() -> str | None:
    """The last known newest version; starts a background refresh when it is stale."""
    cfg = config.get()
    if not cfg.app_repo:
        return None
    if cfg.start_cache_loader and _stale():
        threading.Thread(target=refresh_now, name="all-know-note-latest-release", daemon=True).start()
    return _version


def _stale() -> bool:
    return _fetched_at is None or time.monotonic() - _fetched_at >= config.get().latest_release_ttl_seconds


def refresh_now() -> None:
    """One refresh, unless another is running (then returns at once)."""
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
    if f"all-know-note-{version}.apk" not in names:
        log.warning("latest app release %s has no APK", version)
        return None
    return version


def reset() -> None:
    """Tests: forget what is known."""
    global _version, _fetched_at
    _version, _fetched_at = None, None
