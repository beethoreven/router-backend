"""Old-format conversion (stateless; the client fixture brings up the database). What it counts and limits is
the same for every app: tests/shared/test_old_export.py."""

from __future__ import annotations

import copy
import gzip
import json

from apps.all_mo_diary import export_formats
from apps.all_mo_diary import routes as public
from shared import old_export, old_export_worker
from tests.all_mo_diary.conftest import gz, load_sample, pass_for

CUR = export_formats.CURRENT
NEXT = CUR + 1
URL = "/all-mo-diary/api/v1/convert"


def _post(client, data, headers=None):
    return client.post(URL, data=gz(data), headers={
        **(headers if headers is not None else pass_for()),
        "Content-Type": "application/json", "Content-Encoding": "gzip", "Accept-Encoding": "gzip"})


def _body(resp) -> dict:
    return json.loads(gzip.decompress(resp.data))


def _convert_here(monkeypatch):
    """A format changed by a test exists only in this process, so convert here instead of in one of its own."""
    monkeypatch.setattr(old_export, "run_in_child",
                        lambda _formats, raw, gzipped: old_export_worker.work(export_formats, raw, gzipped))


def _fake_next(monkeypatch, missing=None):
    """Pretend there is a next version: each diary gets a required field, the current version gives it a value."""
    nxt = copy.deepcopy(export_formats.DEFINITIONS[CUR])
    nxt["format_version"] = NEXT
    nxt["root"]["fields"]["format_version"]["const"] = NEXT
    nxt["root"]["fields"]["diaries"]["items"]["fields"]["weather"] = {"type": "enum", "values": ["sunny", "rainy"]}

    def step(data):
        data = copy.deepcopy(data)
        for d in data["diaries"]:
            d["weather"] = "sunny"
        return data, list(missing or [])

    monkeypatch.setitem(export_formats.DEFINITIONS, NEXT, nxt)
    monkeypatch.setitem(export_formats.CONVERTERS, CUR, step)
    monkeypatch.setattr(export_formats, "CURRENT", NEXT)
    _convert_here(monkeypatch)


def test_needs_a_pass(diary):
    assert _post(diary, load_sample(1), headers={}).status_code == 401
    assert _post(diary, load_sample(1), headers={"Authorization": "Bearer tok:u1:me@example.com"}).status_code == 401
    assert public.converter.files.size() == 0


def test_real_old_files_convert_to_the_latest_format(diary):
    for version in range(1, CUR):
        resp = _post(diary, load_sample(version))
        assert resp.status_code == 200, resp.data
        assert resp.headers["Content-Encoding"] == "gzip"
        body = _body(resp)
        assert body["format_version"] == CUR and body["missing"] == []
        assert export_formats.validate(body["data"]) == []
        assert all(d["mood"] is None for d in body["data"]["diaries"])
    assert public.converter.files.used("u1") == CUR - 1


def test_the_answer_keeps_the_text_as_written(diary):
    old = load_sample(2)
    body = _body(_post(diary, old))
    assert [d["title"] for d in body["data"]["diaries"]] == [d["title"] for d in old["diaries"]]
    assert [d["body"] for d in body["data"]["diaries"]] == [d["body"] for d in old["diaries"]]
    assert body["data"]["user_name"] == old["user_name"]


def test_current_format_needs_no_conversion(diary):
    resp = _post(diary, load_sample(CUR))
    assert resp.status_code == 409
    assert public.converter.files.used("u1") == 1, "every file counts"


def test_unknown_or_newer_versions_are_refused(diary):
    for version in (0, CUR + 1, "2", True):
        data = load_sample(1)
        data["format_version"] = version
        resp = _post(diary, data)
        assert resp.status_code == 400, version
    assert _post(diary, [1, 2]).status_code == 400
    assert public.converter.files.used("u1") == 5


def test_converts_stepwise_through_a_new_version(diary, monkeypatch):
    _fake_next(monkeypatch)
    body = _body(_post(diary, load_sample(1)))
    assert body["format_version"] == NEXT and body["missing"] == []
    assert all(d["weather"] == "sunny" and d["mood"] is None for d in body["data"]["diaries"])


def test_missing_required_fields_are_reported(diary, monkeypatch):
    _fake_next(monkeypatch, missing=[{"path": "diaries[0].consent", "field": "consent"}])
    body = _body(_post(diary, load_sample(CUR)))
    assert body["missing"] == [{"path": "diaries[0].consent", "field": "consent"}]


def test_an_invalid_old_file_is_refused_and_counts(diary):
    sample = load_sample(2)
    sample["diaries"][0]["title"] = "字" * 21
    resp = _post(diary, sample)
    assert resp.status_code == 422
    assert resp.get_json()["code"] == "invalid_file"
    assert any("最多 20 個字" in e for e in resp.get_json()["errors"])
    assert public.converter.files.used("u1") == 1


def test_lone_surrogates_are_refused(diary):
    """A lone surrogate ("\\ud800" in JSON) can't be written back as UTF-8: refused, not a 500."""
    old = load_sample(2)
    old["diaries"][0]["title"] = "下\ud800雨"
    body = gzip.compress(json.dumps(old).encode("ascii"))  # plain json.dumps can carry a lone surrogate
    resp = diary.post(URL, data=body, headers={
        **pass_for(), "Content-Type": "application/json", "Content-Encoding": "gzip", "Accept-Encoding": "gzip"})
    assert resp.status_code == 422, resp.get_json()
    assert resp.get_json()["code"] == "invalid_file"


def test_five_a_day_per_account(diary):
    for _ in range(5):
        assert _post(diary, load_sample(2)).status_code == 200
    assert _post(diary, load_sample(2)).status_code == 429
    assert _post(diary, load_sample(2), headers=pass_for(sub="u2", email="other@example.com")).status_code == 200


def test_a_converter_bug_leaves_a_trace_without_the_diarys_words(diary, monkeypatch, caplog):
    def broken(_data):
        raise RuntimeError("小明今天很開心")

    monkeypatch.setitem(export_formats.CONVERTERS, CUR - 1, broken)
    _convert_here(monkeypatch)
    resp = _post(diary, load_sample(CUR - 1))
    assert resp.status_code == 500
    assert resp.get_json()["code"] == "convert_failed"
    assert "RuntimeError" in caplog.text, "a failure leaves a trace"
    assert "小明" not in caplog.text, "but never the diary's words"


def test_uncompressed_answers_and_oversized_bodies(diary):
    plain = diary.post(URL, data=json.dumps(load_sample(2)), headers={**pass_for(), "Content-Type": "application/json"})
    assert plain.status_code == 200
    assert _body(plain)["format_version"] == CUR, "compressed all the same"
    bomb = gzip.compress(b"[" + b"0," * (17 * 1024 * 1024) + b"0]")
    resp = diary.post(URL, data=bomb, headers={**pass_for(), "Content-Type": "application/json", "Content-Encoding": "gzip"})
    assert resp.status_code == 413
