"""The app as mounted: /ready, what it doesn't serve, the console's own gate, and the console's
"sign out everywhere"."""

from __future__ import annotations

import json
import re

import pytest

from tests.all_mo_diary.conftest import admin_headers, pass_for

APP = "/all-mo-diary"
ADMIN = f"{APP}/api/admin"


def _no_database(monkeypatch):
    from apps.all_mo_diary import db

    monkeypatch.setattr(db, "connection", lambda: pytest.fail("touched the database"))
    monkeypatch.setattr(db.database, "connection", lambda: pytest.fail("touched the database"))


# ── /ready ────────────────────────────────────────────────────

def test_ready_before_and_after_the_cache_loads(diary):
    from apps.all_mo_diary import cache

    before = diary.get(f"{APP}/ready")
    assert before.status_code == 503
    assert before.get_json()["ok"] is False and before.get_json()["database_configured"] is True
    cache.public.reload()
    after = diary.get(f"{APP}/ready")
    assert after.status_code == 200
    assert after.get_json()["ok"] is True and after.get_json()["old_exports"] == "ok"
    assert not re.search(r'"\w*(_at|last_ok)"\s*:', after.get_data(as_text=True))  # no times in a public answer


def test_ready_never_touches_the_database(diary, monkeypatch):
    """It needs no sign-in, so calling it repeatedly must not keep the database awake."""
    _no_database(monkeypatch)
    assert diary.get(f"{APP}/ready").status_code == 503


def test_ready_without_a_database_says_so():
    from apps.all_mo_diary import cache
    from router.root import build

    cache.public.reset_for_tests()
    resp = build(environ={}).test_client().get(f"{APP}/ready")
    assert resp.status_code == 503 and resp.get_json()["database_configured"] is False


def test_the_app_does_not_serve_its_own_health(diary):
    resp = diary.get(f"{APP}/health")
    assert resp.status_code == 404 and resp.get_json()["code"] == "http_404"


# ── The console: sign out everywhere, and nothing open but sign-in and sign-out ──

def test_logout_all_ends_every_session_of_this_admin_only(diary):
    here = admin_headers(diary)
    elsewhere = admin_headers(diary)
    assert diary.post(f"{ADMIN}/admins", json={"email": "second@example.com"}, headers=here).status_code == 201
    second = admin_headers(diary, "second@example.com")
    assert diary.get(f"{ADMIN}/me", headers=elsewhere).status_code == 200  # now in the short-lived cache

    resp = diary.post(f"{ADMIN}/logout-all", headers=here)
    assert resp.status_code == 200 and resp.get_json() == {"ok": True, "sessions": 2}
    assert diary.get(f"{ADMIN}/me", headers=here).status_code == 401
    assert diary.get(f"{ADMIN}/me", headers=elsewhere).status_code == 401
    assert diary.get(f"{ADMIN}/me", headers=second).status_code == 200

    rows = diary.get(f"{ADMIN}/audit", headers=second).get_json()["items"]
    assert ("admin@example.com", "diary_admin.logout_all", "ok") in [(r["actor"], r["action"], r["result"]) for r in rows]


def test_logout_all_needs_a_session(diary):
    assert diary.post(f"{ADMIN}/logout-all").status_code == 401


def test_every_admin_route_but_sign_in_and_out_needs_a_session(diary, monkeypatch):
    """Whatever is added to the console later is covered too."""
    from router.root import mounted

    app = mounted(diary.application)[APP].load()
    _no_database(monkeypatch)
    open_routes = {"diary_admin.login", "diary_admin.logout"}
    checked = 0
    for rule in app.url_map.iter_rules():
        if not rule.endpoint.startswith("diary_admin.") or rule.endpoint in open_routes:
            continue
        path = (rule.rule.replace("<int:font_id>", "1").replace("<path:email>", "a@example.com")
                .replace("<uuid:feedback_id>", "00000000-0000-4000-8000-000000000000"))
        assert "<" not in path, path
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            assert diary.open(APP + path, method=method).status_code == 401, (method, path)
            checked += 1
    assert checked >= 20


# ── Text the database can't store, and what isn't quite an id or a version ──

def _raw_post(client, path, body, headers, method="post"):
    """Plain json.dumps writes non-ASCII as \\uXXXX: the only way a lone surrogate can be sent."""
    return getattr(client, method)(path, data=json.dumps(body).encode("ascii"), content_type="application/json",
                                   headers=headers)


def test_console_writes_the_database_cannot_store_are_400(diary):
    admin = admin_headers(diary)
    font_id = diary.post(f"{ADMIN}/fonts", json={"name": "字體"}, headers=admin).get_json()["id"]
    for method, path, body in (
        ("put", "/app-config", {"announcement": "維護\u0000"}),
        ("post", "/fonts", {"name": "字\ud800"}),
        ("patch", f"/fonts/{font_id}", {"attribution": "來源\u0000"}),
        ("post", "/admins", {"email": "second@example.com", "note": "\udfff"}),
        ("patch", "/feedback/00000000-0000-4000-8000-000000000000", {"admin_note": "x\u0000"}),
    ):
        resp = _raw_post(diary, ADMIN + path, body, admin, method)
        assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request", path
    assert diary.get(f"{ADMIN}/feedback?device_model=a%00b", headers=admin).status_code == 400
    assert diary.delete(f"{ADMIN}/admins/a%00b@example.com", headers=admin).status_code == 400


def _feedback(**extra):
    import uuid

    return {"id": str(uuid.uuid4()), "kind": "suggestion", "description": "很好用",
            "device_time": "2026-11-11T12:00:00+08:00", "install_id": str(uuid.uuid4()), "app_version": "0.1.0",
            "build_number": "10", "device_model": "Pixel", "os_version": "Android 15", "snapshot": {"diaries": 3},
            **extra}


@pytest.mark.parametrize("key", ["id", "install_id", "app_version"])
def test_a_trailing_line_break_is_not_part_of_an_id_or_version(diary, key):
    body = _feedback()
    body[key] += "\n"
    assert _raw_post(diary, f"{APP}/api/v1/feedback", body, pass_for()).status_code == 400


@pytest.mark.parametrize("version", ["0.1.0\n", "０.1.0", "0.1.٠"])
def test_a_version_is_ascii_digits_only(diary, version):
    resp = diary.post(f"{APP}/api/v1/check", json={"app_version": version, "platform": "android", "fonts_version": None},
                      headers=pass_for())
    assert resp.status_code == 400


# ── The same guards as the other apps on this service (shared code; these keep them wired in) ──

def test_a_body_with_a_huge_integer_is_400_not_500(diary):
    resp = diary.post(f"{APP}/api/v1/check", data=b'{"app_version": ' + b"1" * 5000 + b"}",
                      content_type="application/json", headers=pass_for())
    assert resp.status_code == 400


@pytest.mark.parametrize("path", ["/api/v1/check", "/api/v1/feedback", "/api/v1/convert", "/api/v1/session/revoke-all"])
def test_pass_with_a_non_ascii_signature_is_401_not_500(diary, path):
    token = pass_for()["Authorization"]
    resp = diary.post(APP + path, json={}, headers={"Authorization": token + "é"})
    assert resp.status_code == 401 and resp.get_json()["code"] == "invalid_token"


def test_a_request_without_a_pass_never_reaches_google(diary, monkeypatch):
    from shared import google_auth

    monkeypatch.setattr(google_auth, "verify", lambda *a: pytest.fail("asked Google"))
    google_token = {"Authorization": "Bearer tok:u1:me@example.com"}
    for path in ("/api/v1/check", "/api/v1/feedback", "/api/v1/convert", "/api/v1/session/revoke-all"):
        assert diary.post(APP + path, json={}, headers=google_token).status_code == 401, path


def test_an_oversized_feedback_is_401_without_a_pass_and_413_with_one(diary):
    big = {"data": b"x" * 2_000_000, "content_type": "application/json"}
    assert diary.post(f"{APP}/api/v1/feedback", headers={"Authorization": "Bearer not-a-pass"}, **big).status_code == 401
    assert diary.post(f"{APP}/api/v1/feedback", headers=pass_for(), **big).status_code == 413


def test_the_service_reports_this_app_loaded_without_any_setting():
    """The code is deployed before its variables exist: that must not stop the service."""
    from router.root import build

    resp = build(environ={}).test_client().get("/ready")
    assert resp.status_code == 200
    assert resp.get_json()["apps"]["all-mo-diary"] == {"loaded": True, "error": None}
