"""Converting old exports (shared.old_export): what it counts, what it limits, and that no file can take the
server down. What the formats of each app contain is tested in that app's folder."""

from __future__ import annotations

import gzip
import json
import os

import pytest
from flask import request

from shared import flask_app, old_export, old_export_worker

FORMATS = "tests.shared.old_export_formats"
OLD = {"format_version": 1, "text": "今天，下雨 🌧️"}


@pytest.fixture
def converter():
    converter = old_export.Converter(FORMATS, lambda: 3)
    converter.clear()
    yield converter
    converter.clear()


@pytest.fixture
def send(converter):
    app = flask_app.new_app(__name__, max_content_length=9 * 1024 * 1024)

    @app.post("/<account>")
    def convert(account):
        return converter.answer(request, account)

    def send(data, account="a", compressed=True):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        return app.test_client().post(f"/{account}", data=gzip.compress(raw) if compressed else raw,
                                      headers={"Content-Encoding": "gzip"} if compressed else {})
    return send


@pytest.mark.parametrize("compressed", [True, False])
def test_converts_in_a_process_of_its_own_and_always_answers_compressed(send, compressed):
    resp = send(OLD, compressed=compressed)
    assert resp.status_code == 200 and resp.headers["Content-Encoding"] == "gzip"
    body = json.loads(gzip.decompress(resp.data))
    assert body["format_version"] == 2 and body["missing"] == []
    assert body["data"]["text"] == OLD["text"] and body["data"]["mood"] is None
    assert body["data"]["process"] != os.getpid()


def test_every_file_counts_before_it_is_read_whatever_comes_of_it(send, monkeypatch):
    assert send(b"not JSON").status_code == 400
    assert send({**OLD, "format_version": 2}).get_json()["code"] == "already_current"
    assert send(OLD).status_code == 200
    monkeypatch.setattr(old_export.payload, "read_raw", lambda *_: pytest.fail("read the file first"))
    resp = send(OLD)
    assert resp.status_code == 429 and resp.get_json()["code"] == "daily_limit"
    monkeypatch.undo()
    assert send(OLD, account="b").status_code == 200, "each account has its own"


@pytest.mark.parametrize("act", ["a lot of memory", "stopped", "endless"])
def test_a_file_that_takes_too_much_is_refused_and_the_next_one_works(send, monkeypatch, act):
    if act == "endless":
        monkeypatch.setattr(old_export, "SECONDS", 1)
    resp = send({**OLD, "act": act})
    assert resp.status_code == 413 and resp.get_json()["code"] == "too_large"
    monkeypatch.undo()
    assert send(OLD).status_code == 200


def test_a_limit_that_is_not_in_force_stops_the_process_before_the_file(monkeypatch):
    monkeypatch.setattr(old_export_worker.os, "nice", lambda _by: None)
    monkeypatch.setattr(old_export_worker.resource, "setrlimit", lambda *_: None)
    with pytest.raises(RuntimeError, match="not in force"):
        old_export_worker.limit_this_process()


def test_what_goes_wrong_is_logged_without_a_word_of_the_file(send, converter, caplog):
    resp = send({**OLD, "act": "mistake"})
    assert resp.status_code == 500 and resp.get_json()["code"] == "convert_failed"
    assert "KeyError at old_export_formats.py" in caplog.text and "小明" not in caplog.text
    assert converter.files.used("a") == 1, "sending the same file again would fail the same way"


def test_a_process_that_does_not_start_is_an_error_with_its_reason(caplog):
    outcome, _ = old_export.run_in_child("tests.shared.no_such_formats", b"{}", False)
    assert outcome["status"] == 500 and "ModuleNotFoundError" in outcome["failed"]


def test_the_list_of_errors_stays_small(send):
    names = {f"{i}" + "欄" * 50_000 + "\ud800": 1 for i in range(30)} | {"\x00" * 50_000: 1}
    resp = send({**OLD, **names})
    assert resp.status_code == 422 and resp.get_json()["code"] == "invalid_file" and resp.get_json()["errors"]
    assert len(resp.data) <= 4096


def test_what_utf8_cannot_write_is_an_invalid_file(send):
    resp = send({**OLD, "text": "下\ud800雨"})
    assert resp.status_code == 422 and resp.get_json()["errors"] == ["檔案裡有無法處理的字元"]


def test_a_third_file_at_once_is_refused_before_it_is_read(send, converter, monkeypatch):
    monkeypatch.setattr(old_export.payload, "read_raw", lambda *_: pytest.fail("read the file first"))
    with old_export._receiving, old_export._receiving:
        resp = send(OLD)
    assert resp.status_code == 503 and resp.get_json()["code"] == "busy"
    assert converter.files.used("a") == 0


def test_a_file_waits_for_its_turn_and_one_that_never_gets_it_is_not_counted(send, converter, monkeypatch):
    monkeypatch.setattr(old_export, "WAIT_SECONDS", 0.05)
    with old_export._converting:
        assert send(OLD).status_code == 503
    assert converter.files.used("a") == 0
    assert [send(OLD).status_code for _ in range(3)] == [200] * 3


def test_the_answers_of_a_day_have_a_size_limit_together(send, monkeypatch):
    monkeypatch.setattr(old_export, "ANSWERS_PER_DAY", 1)
    assert send(OLD).status_code == 200
    assert send(OLD, account="b").status_code == 429


def test_a_file_that_unpacks_past_the_limit_is_refused(send, monkeypatch):
    assert send(b"[" + b"0," * (old_export_worker.MAX_DECOMPRESSED // 2) + b"0]").status_code == 413


def test_the_check_converts_a_sample_once_per_start(monkeypatch):
    converter = old_export.Converter("apps.all_mo_diary.export_formats", lambda: 5)
    with old_export._converting:
        assert converter.check() == "busy", "a real file comes first"
    assert converter.check() == "ok"
    monkeypatch.setattr(old_export, "run_in_child", lambda *_: pytest.fail("converted it again"))
    assert converter.check() == "ok"


def test_the_check_says_what_went_wrong(monkeypatch):
    monkeypatch.setattr(old_export, "run_in_child", lambda *_: ({"status": 500, "failed": "code 1 (RuntimeError)"}, b""))
    assert old_export.Converter("apps.mama_fufood.export_formats", lambda: 5).check() == "code 1 (RuntimeError)"
