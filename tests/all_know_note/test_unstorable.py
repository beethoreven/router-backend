"""What must be refused before any work is done: text Postgres can't store, and a body without a pass."""

from __future__ import annotations

import json

import pytest

from tests.all_know_note.conftest import admin_headers, pass_for
from tests.all_know_note.test_api import ADMIN, CHECK, FEEDBACK, _feedback

NOT_A_PASS = {"Authorization": "Bearer not-a-pass"}


def _raw(body: dict) -> bytes:
    """Plain json.dumps writes non-ASCII as \\uXXXX: the only way a lone surrogate can be sent."""
    return json.dumps(body).encode("ascii")


def _post(client, path, body, headers, method="post"):
    return getattr(client, method)(path, data=_raw(body), content_type="application/json", headers=headers)


@pytest.mark.parametrize("change", [
    {"description": "搜尋\u0000很好用"},
    {"description": "搜尋\ud800很好用"},
    {"device_model": "Pixel\u0000"},
    {"snapshot": {"notes": 1, "text": "\udfff"}},
    {"snapshot": {"a\u0000b": 1}},
    {"snapshot": {"list": [{"deep": ["x", "y\u0000"]}]}},
])
def test_feedback_the_database_cannot_store_is_400(client, monkeypatch, change):
    from apps.all_know_note import db

    monkeypatch.setattr(db, "connection", lambda: pytest.fail("touched the database"))
    resp = _post(client, FEEDBACK, _feedback(**change), pass_for())
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"


def test_emoji_line_breaks_and_symbols_are_accepted(client):
    body = _feedback(description="很好用 😊👨‍👩‍👧 —「搜尋」\t第二行\n第三行", snapshot={"quote": "\"'<>&", "emoji": "📝"})
    assert _post(client, FEEDBACK, body, pass_for()).status_code == 201


@pytest.mark.parametrize("key", ["id", "install_id", "app_version"])
def test_a_trailing_line_break_is_not_part_of_an_id_or_version(client, key):
    body = _feedback()
    body[key] += "\n"
    assert _post(client, FEEDBACK, body, pass_for()).status_code == 400


def test_console_writes_the_database_cannot_store_are_400(client):
    admin = admin_headers(client)
    font_id = client.post(f"{ADMIN}/fonts", json={"name": "字體"}, headers=admin).get_json()["id"]
    for method, path, body in (
        ("put", "/app-config", {"announcement": "維護\u0000"}),
        ("post", "/fonts", {"name": "字\ud800"}),
        ("patch", f"/fonts/{font_id}", {"attribution": "來源\u0000"}),
        ("post", "/admins", {"email": "second@example.com", "note": "\udfff"}),
    ):
        resp = _post(client, ADMIN + path, body, admin, method)
        assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request", path
    assert client.get(f"{ADMIN}/feedback?device_model=a%00b", headers=admin).status_code == 400
    assert client.delete(f"{ADMIN}/admins/a%00b@example.com", headers=admin).status_code == 400


# ── The pass comes first ──────────────────────────────────────

def test_feedback_without_a_pass_reads_no_body(client, monkeypatch):
    from apps.all_know_note import routes

    monkeypatch.setattr(routes.payload, "read_json", lambda *a, **k: pytest.fail("read the body"))
    resp = client.post(FEEDBACK, json=_feedback(), headers=NOT_A_PASS)
    assert resp.status_code == 401 and resp.get_json()["code"] == "invalid_token"


def test_an_oversized_feedback_is_401_without_a_pass_and_413_with_one(client):
    big = {"data": b"x" * 2_000_000, "content_type": "application/json"}
    assert client.post(FEEDBACK, headers=NOT_A_PASS, **big).status_code == 401
    assert client.post(FEEDBACK, headers=pass_for(), **big).status_code == 413


def test_a_request_without_a_pass_never_reaches_google(client, monkeypatch):
    from shared import google_auth

    monkeypatch.setattr(google_auth, "verify", lambda *a: pytest.fail("asked Google"))
    google_token = {"Authorization": "Bearer tok:u1:me@example.com"}
    assert client.post(FEEDBACK, json=_feedback(), headers=google_token).status_code == 401
    body = {"app_version": "1.0.0", "platform": "android", "fonts_version": None}
    assert client.post(CHECK, json=body, headers=google_token).status_code == 401


@pytest.mark.parametrize("version", ["0.1.0\n", "０.1.0", "0.1.٠"])
def test_a_version_is_ascii_digits_only(client, version):
    body = {"app_version": version, "platform": "android", "fonts_version": None}
    assert client.post(CHECK, json=body, headers=pass_for()).status_code == 400
