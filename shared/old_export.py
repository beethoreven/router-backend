"""Converting an old export to its app's latest format, for the apps that offer it (all-mo-diary, mama-fufood).

    converter = old_export.Converter("apps.all_mo_diary.export_formats", lambda: config.get().convert_daily_limit)
    return converter.answer(request, account)   # once the pass has been checked, before anything is read

The file is read, checked, converted and compressed in a process of its own with limits on memory and time
(shared.old_export_worker). This one only passes bytes along, so no file can take the other apps down with it.

★ Stateless: nothing is kept or logged, before or after. A failure leaves the type of the error and where it
  happened, never a word of the file.
★ What it may cost is settled before it is spent: a file counts toward its account's daily limit before it is
  read, at most two are in memory, one is converted at a time, and the answers of a day have a size limit
  together.
"""

from __future__ import annotations

import importlib
import json
import logging
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable

from flask import Response

from shared import payload
from shared.old_export_worker import SECONDS, TOO_LARGE
from shared.quota import DailyCounter, DailySum

log = logging.getLogger(__name__)

# Only data.json is sent, gzipped by the app. Most are well under 1 MB.
MAX_COMPRESSED = 8 * 1024 * 1024
# How long a file that has arrived waits for the one before it.
WAIT_SECONDS = 30
# Bytes answered in a day, all accounts and both apps together. An answer is about as large as the file it is
# for, and the free plan's 5 GB of outbound traffic a month is shared by every app.
ANSWERS_PER_DAY = 100 * 1024 * 1024

_ROOT = Path(__file__).resolve().parent.parent

# Process-wide on purpose (PROCESS_WIDE in tests/test_isolation.py): every app shares the memory, the threads
# and the traffic these are about.
_receiving = threading.BoundedSemaphore(2)
_converting = threading.BoundedSemaphore(1)
_answered = DailySum()


def run_in_child(formats: str, raw: bytes, gzipped: bool) -> tuple[dict, bytes]:
    """old_export_worker.work in its own process."""
    try:
        child = subprocess.run(
            [sys.executable, "-m", "shared.old_export_worker", formats, "gzip" if gzipped else "plain"],
            input=raw, capture_output=True, cwd=_ROOT, timeout=SECONDS)
    except subprocess.TimeoutExpired:
        return TOO_LARGE, b""
    if child.returncode < 0:  # stopped by the system: past its processor time, or no memory left
        return TOO_LARGE, b""
    if child.returncode:
        # It didn't get as far as the file: what goes wrong after that is in the outcome. The last line of a
        # Python error is "Type: message", and only the type is logged.
        kind = (child.stderr.decode("utf-8", "replace").strip().splitlines() or [""])[-1].partition(":")[0]
        reason = f" ({kind})" if kind.isidentifier() else ""
        return {"status": 500, "failed": f"the process ended with code {child.returncode}{reason}"}, b""
    outcome, _, body = child.stdout.partition(b"\n")
    return json.loads(outcome), body


def _json(status: int, body: dict) -> Response:
    return Response(json.dumps(body, ensure_ascii=False), status, content_type="application/json; charset=utf-8")


class Converter:
    """One per app: which formats it has, and how many files each account sent today."""

    def __init__(self, formats: str, daily_limit: Callable[[], int]):
        self._formats = formats
        # All that is remembered about an account: in memory, until midnight in Taipei.
        self.files = DailyCounter(daily_limit)
        self._checked: str | None = None

    def answer(self, request, account: str) -> Response:
        """The whole request. Refusals are PayloadError, which shared.flask_app answers."""
        if _answered.total() >= ANSWERS_PER_DAY:
            raise payload.PayloadError("今天的轉換量已經滿了，明天會自動恢復", 429, "daily_limit")
        busy = payload.PayloadError("轉換服務忙碌中，請稍後再試", 503, "busy")
        if not _receiving.acquire(blocking=False):
            raise busy
        try:
            # Before the file is read, and whatever comes of it: one that fails costs as much as one that works.
            if not self.files.try_take(account):
                raise payload.PayloadError("今天的轉換次數已經用完，明天會自動恢復", 429, "daily_limit")
            # Read before waiting for the turn: the phone uploads at its own pace, and nobody waits for that.
            raw = payload.read_raw(request, MAX_COMPRESSED)
            if not _converting.acquire(timeout=WAIT_SECONDS):
                self.files.give_back(account)  # nothing was done with it
                raise busy
            try:
                outcome, body = run_in_child(self._formats, raw, payload.is_gzipped(request))
            finally:
                _converting.release()
        finally:
            _receiving.release()
        if outcome["status"] == 200:
            _answered.add(len(body))
            # Always compressed: every released app asks for it, and a long diary is several times larger without.
            return Response(body, 200, {"Content-Encoding": "gzip"}, content_type="application/json; charset=utf-8")
        if "failed" in outcome:
            log.error("format conversion failed: %s", outcome["failed"])
            raise payload.PayloadError("轉換失敗，請把這個問題回報給我們", 500, "convert_failed")
        return _json(outcome["status"], {key: value for key, value in outcome.items() if key != "status"})

    def check(self) -> str:
        """Whether converting works where this runs, for an app's /ready: its oldest sample goes through the same
        process a real file does. "ok", or what went wrong ("busy" while a file is being converted).

        ★ Run once per start, so calling it over and over costs nothing."""
        if self._checked is None and _converting.acquire(blocking=False):
            try:
                package = importlib.import_module(self._formats)
                sample = Path(package.__file__).parent / "samples" / f"v{min(package.CONVERTERS)}.json"
                outcome, _ = run_in_child(self._formats, sample.read_bytes(), False)
                self._checked = "ok" if outcome["status"] == 200 else outcome.get("failed") or outcome["code"]
            finally:
                _converting.release()
        return self._checked or "busy"

    def clear(self) -> None:
        """For tests: a new day."""
        self.files.clear()
        _answered.clear()
