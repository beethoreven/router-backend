"""The feedback log bundle the three apps attach (shared.feedback_logs) and how deep free-form JSON may nest
(shared.textutil.too_deep)."""

from __future__ import annotations

import gzip

import pytest

from shared import feedback_logs, payload
from shared.textutil import too_deep

# What the apps send (feedback_service.dart _logBundle).
APP_LOG_BUNDLE = (b'{"logs": [{"t": "2026-11-11T12:00:00", "lv": "info", "c": "auth.signed_in", "d": {"n": [1]}}],'
                  b' "logcat": "", "exit_reasons": [{"reason": 10, "trace": "x"}], "native_crash": null}')
LIMIT = 4 * 1024 * 1024


def test_too_deep_stops_at_the_first_level_too_deep_and_walks_wide_values():
    wide = {"logs": [{"a": [1, {"b": 2}]} for _ in range(200_000)]}
    assert not too_deep(wide, 5)  # dict, list, dict, list, dict
    assert too_deep(wide, 4)
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    assert too_deep([wide, deep], 32)
    assert not too_deep("text", 1) and not too_deep([], 1) and too_deep([[]], 1)


@pytest.mark.parametrize("raw", [
    APP_LOG_BUNDLE,
    b'{"logs": []}',
    b'{"logs": [], "logcat": "x", "exit_reasons": [], "native_crash": "trace"}',
])
def test_what_the_apps_send_passes(raw):
    feedback_logs.check_attachment(gzip.compress(raw), LIMIT)


@pytest.mark.parametrize("raw", [
    b'{"logs": [null]}', b'{"logs": "x"}', b'{"logs": [1, {"c": "a"}]}', b'{"lines": []}', b'[]', b'"logs"',
    b'not json', b'\xff\xfe',
    b"[" * 200_000 + b"]" * 200_000,
    b'{"logs": [{"a": ' + b"[" * 60_000 + b"]" * 60_000 + b"}]}",
    b'{"logs": [], "exit_reasons": ' + b"[" * 40 + b"]" * 40 + b"}",
    b'{"logs": [{"a": NaN}]}', b'{"logs": [{"a": -Infinity}]}', b'{"logs": [{"a": 1e400}]}', b'{"logs": [{"a": -1e400}]}',
    b'{"logs": [{"a": ' + b"1" * 5000 + b"}]}",
])
def test_anything_else_is_400(raw):
    with pytest.raises(payload.PayloadError) as exc:
        feedback_logs.check_attachment(gzip.compress(raw), LIMIT)
    assert exc.value.status == 400


def test_a_bomb_is_413():
    with pytest.raises(payload.PayloadError) as exc:
        feedback_logs.check_attachment(gzip.compress(b"0" * (LIMIT + 1)), LIMIT)
    assert exc.value.status == 413


def test_one_bundle_at_a_time_and_503_when_the_slot_stays_taken(monkeypatch):
    monkeypatch.setattr(feedback_logs, "WAIT_SECONDS", 0.05)
    assert feedback_logs._parsing.acquire(timeout=1)
    try:
        with pytest.raises(payload.PayloadError) as exc:
            feedback_logs.check_attachment(gzip.compress(APP_LOG_BUNDLE), LIMIT)
    finally:
        feedback_logs._parsing.release()
    assert exc.value.status == 503 and exc.value.code == "busy"
    feedback_logs.check_attachment(gzip.compress(APP_LOG_BUNDLE), LIMIT)
    feedback_logs.check_attachment(None, LIMIT)  # no attachment: nothing to wait for


@pytest.mark.parametrize("raw, shown", [
    (b"[" * 200_000 + b"]" * 200_000, "text"),
    (b'{"logs": [{"a": ' + b"[" * 60_000 + b"]" * 60_000 + b"}]}", "text"),
    (b'[1, 2]', "text"),
    (b'{"logs": [{"a": ' + b"1" * 5000 + b"}]}", "text"),
    (b'{"logs": [{"a": NaN}]}', "text"),
    (b'{"logs": [{"a": 1e400}]}', "text"),
    (b'\xff\xfe', "text"),
    (b'{"logs": "x"}', "dict"),
])
def test_the_console_gets_text_for_what_it_could_not_show(raw, shown):
    logs = feedback_logs.for_console(gzip.compress(raw), LIMIT)
    if shown == "text":
        assert set(logs) == {"text"}
    else:
        assert logs == {"logs": "x"}


def test_the_console_gets_the_bundle_or_a_note():
    assert feedback_logs.for_console(None, LIMIT) is None
    assert feedback_logs.for_console(gzip.compress(APP_LOG_BUNDLE), LIMIT)["logs"][0]["c"] == "auth.signed_in"
    assert feedback_logs.for_console(memoryview(b"not gzip"), LIMIT) == {"text": "（記錄檔解不開）"}


# Dart's jsonEncode writes a lone surrogate (half an emoji cut off in a log line) as "\ude00".
BUNDLE_WITH_LONE_SURROGATE = (b'{"logs": [{"t": "2026-11-11T12:00:00", "lv": "info", "c": "note.saved",'
                              b' "d": {"title": "\\ude00"}}], "logcat": "", "exit_reasons": [], "native_crash": null}')


def test_a_lone_surrogate_is_accepted_and_shown_as_text():
    """Refusing it would be a 400, and the app deletes a report that gets one."""
    feedback_logs.check_attachment(gzip.compress(BUNDLE_WITH_LONE_SURROGATE), LIMIT)
    shown = feedback_logs.for_console(gzip.compress(BUNDLE_WITH_LONE_SURROGATE), LIMIT)
    assert set(shown) == {"text"} and "\\ude00" in shown["text"]
    shown["text"].encode("utf-8")  # what jsonify has to do
    with_nul = b'{"logs": [{"c": "x", "d": "a\\u0000b"}]}'
    assert set(feedback_logs.for_console(gzip.compress(with_nul), LIMIT)) == {"text"}
