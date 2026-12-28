"""The log bundle a phone attaches to a "problem" feedback report, for the apps that share the feedback
service (all-know-note, all-mo-diary, mama-fufood: feedback_service.dart _logBundle).

    # submit, after the day's attempt has been counted:
    feedback_logs.check_attachment(attachment, max_decompressed=4 * 1024 * 1024)   # PayloadError on failure
    # admin console, opening one report:
    item["logs"] = feedback_logs.for_console(attachment, 4 * 1024 * 1024)

What the apps send: gzip of a JSON object whose "logs" is a list of objects (the log lines), plus
"logcat", "exit_reasons" and "native_crash", which the console shows as they are and which aren't
checked. Every released version of the three apps sends that shape.

★ The apps delete a queued report that gets a 400, so check_bundle must never refuse what they send.
  A report that can't be checked right now gets a 503 (the app keeps it queued and sends it again).

Decompressing and parsing a bundle (up to 4 MiB of JSON, which can be over a million objects) is the
costliest thing an ordinary signed-in account can make the server do. Only one is parsed at a time in
the whole process, whichever app it came to, so many accounts at once can't take every thread and the
memory of the one 512 MB instance all apps run in.
"""

from __future__ import annotations

import json
import math
import re
import threading

from shared import payload
from shared.textutil import too_deep

# How long a submit waits for the parse slot before answering 503.
WAIT_SECONDS = 30

# Process-wide on purpose (PROCESS_WIDE in tests/test_isolation.py): the cap is on the whole process.
_parsing = threading.BoundedSemaphore(1)


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _finite(text: str) -> float:
    """1e400 is JSON, but Python reads it as Infinity, which can't be written back as JSON."""
    value = float(text)
    if math.isinf(value):
        raise ValueError("a number too large")
    return value


def check_bundle(raw: bytes) -> None:
    """Raises PayloadError (400) unless the decompressed attachment is what the apps build.

    Anything else would be stored and then fail to open in the admin console: a 500 for nesting too
    deep to parse, a broken page for a wrong shape."""
    try:
        bundle = json.loads(raw.decode("utf-8"), parse_constant=_no_constant, parse_float=_finite)
    # RecursionError: nesting hundreds of thousands deep (a few hundred bytes once gzipped).
    # ValueError covers bad JSON, NaN/Infinity (Dart's jsonEncode never writes them) and integers past
    # Python's 4300-digit limit.
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise payload.PayloadError("記錄檔的格式不對") from exc
    logs = bundle.get("logs") if isinstance(bundle, dict) else None
    if not isinstance(logs, list) or not all(isinstance(line, dict) for line in logs) or too_deep(bundle):
        raise payload.PayloadError("記錄檔的格式不對")


def check_attachment(attachment: bytes | None, max_decompressed: int) -> None:
    """Decompresses (up to max_decompressed bytes) and checks a log bundle, one at a time in the process.

    PayloadError: 413 too_large past the limit, 400 for a bundle that isn't what the apps build, 503 busy
    when the slot didn't free up within WAIT_SECONDS."""
    if attachment is None:
        return
    if not _parsing.acquire(timeout=WAIT_SECONDS):
        # 503, not 400: the app keeps the report queued and sends it again later.
        raise payload.PayloadError("暫時無法處理，請稍後再試", 503, "busy")
    try:
        check_bundle(payload.gunzip_limited(attachment, max_decompressed))
    finally:
        _parsing.release()


def for_console(attachment, max_decompressed: int) -> dict | None:
    """A stored attachment as the admin console shows it: the parsed bundle, or {"text": ...} when it
    can't be shown as JSON. Never raises: every report must open, so it can be deleted.

    Reports stored before submit checked the bundle can hold anything: nesting too deep to parse
    (RecursionError) or to send back (json.dumps gives up sooner than json.loads), integers past the
    4300-digit limit (ValueError), NaN, or JSON that isn't an object."""
    if attachment is None:
        return None
    try:
        raw = payload.gunzip_limited(bytes(attachment), max_decompressed)
    except payload.PayloadError:
        return {"text": "（記錄檔解不開）"}
    try:
        # NaN/Infinity too: jsonify would write them as they are, and the console's browser can't parse that.
        logs = json.loads(raw.decode("utf-8"), parse_constant=_no_constant, parse_float=_finite)
    except (UnicodeDecodeError, ValueError, RecursionError):
        logs = None
    # A lone surrogate ("\ude00", which Dart writes for half an emoji cut off in a log line) parses, but the
    # answer can't be encoded as UTF-8: jsonify would fail with a 500. Shown as text instead (where the
    # "\ude00" stays the six characters it was sent as); NUL too, the other character apps refuse to
    # store. Submitting such a bundle is still accepted: a 400 makes the app delete the report.
    if isinstance(logs, dict) and not too_deep(logs) and not _has_unstorable(logs):
        return logs
    return {"text": raw.decode("utf-8", errors="replace")}


# The same characters as the apps' textutil.UNSTORABLE: NUL and lone surrogates.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def _has_unstorable(value) -> bool:
    """Whether any key or string in `value` holds NUL or a lone surrogate. Its own stack, no recursion."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _UNSTORABLE.search(item):
                return True
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False
