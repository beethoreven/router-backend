"""The app as mounted: /ready, what it doesn't serve, and "sign out everywhere"."""

from __future__ import annotations

import re

import pytest

from tests.all_know_note.conftest import admin_headers

APP = "/all-know-note"
ADMIN = f"{APP}/api/admin"


def _no_database(monkeypatch):
    from apps.all_know_note import db

    monkeypatch.setattr(db, "connection", lambda: pytest.fail("touched the database"))
    monkeypatch.setattr(db.database, "connection", lambda: pytest.fail("touched the database"))


# ── /ready ────────────────────────────────────────────────────

def test_ready_before_and_after_the_cache_loads(client):
    from apps.all_know_note import cache

    before = client.get(f"{APP}/ready")
    assert before.status_code == 503
    assert before.get_json()["ok"] is False and before.get_json()["database_configured"] is True
    cache.public.reload()
    after = client.get(f"{APP}/ready")
    assert after.status_code == 200
    assert after.get_json()["ok"] is True
    assert not re.search(r'"\w*(_at|last_ok)"\s*:', after.get_data(as_text=True))  # no times in a public answer


def test_ready_never_touches_the_database(client, monkeypatch):
    """It needs no sign-in, so calling it repeatedly must not keep the database awake."""
    _no_database(monkeypatch)
    assert client.get(f"{APP}/ready").status_code == 503


def test_ready_without_a_database_says_so():
    from apps.all_know_note import cache
    from router.root import build

    cache.public.reset_for_tests()
    resp = build(environ={}).test_client().get(f"{APP}/ready")
    assert resp.status_code == 503 and resp.get_json()["database_configured"] is False


def test_the_service_reports_this_app_loaded_without_any_setting():
    """The code is deployed before its variables exist: that must not stop the service."""
    from router.root import build

    resp = build(environ={}).test_client().get("/ready")
    assert resp.status_code == 200
    assert resp.get_json()["apps"]["all-know-note"] == {"loaded": True, "error": None}


@pytest.mark.parametrize("method, path", [("get", "/health"), ("post", "/api/v1/convert")])
def test_paths_this_app_does_not_have(client, method, path):
    resp = getattr(client, method)(APP + path)
    assert resp.status_code == 404 and resp.get_json()["code"] == "http_404"


# ── Sign out everywhere ───────────────────────────────────────

def test_logout_all_ends_every_session_of_this_admin_only(client):
    here = admin_headers(client)
    elsewhere = admin_headers(client)
    assert client.post(f"{ADMIN}/admins", json={"email": "second@example.com"}, headers=here).status_code == 201
    second = admin_headers(client, "second@example.com")
    assert client.get(f"{ADMIN}/me", headers=elsewhere).status_code == 200  # now in the short-lived cache

    resp = client.post(f"{ADMIN}/logout-all", headers=here)
    assert resp.status_code == 200 and resp.get_json() == {"ok": True, "sessions": 2}
    assert client.get(f"{ADMIN}/me", headers=here).status_code == 401
    assert client.get(f"{ADMIN}/me", headers=elsewhere).status_code == 401
    assert client.get(f"{ADMIN}/me", headers=second).status_code == 200

    rows = client.get(f"{ADMIN}/audit", headers=second).get_json()["items"]
    assert ("admin@example.com", "note_admin.logout_all", "ok") in [(r["actor"], r["action"], r["result"]) for r in rows]


def test_logout_all_needs_a_session(client):
    assert client.post(f"{ADMIN}/logout-all").status_code == 401


def test_every_admin_route_but_sign_in_and_out_needs_a_session(client, monkeypatch):
    """Whatever is added to the console later is covered too."""
    from router.root import mounted

    app = mounted(client.application)[APP].load()
    _no_database(monkeypatch)
    open_routes = {"note_admin.login", "note_admin.logout"}
    checked = 0
    for rule in app.url_map.iter_rules():
        if not rule.endpoint.startswith("note_admin.") or rule.endpoint in open_routes:
            continue
        path = (rule.rule.replace("<int:font_id>", "1").replace("<path:email>", "a@example.com")
                .replace("<uuid:feedback_id>", "00000000-0000-4000-8000-000000000000"))
        assert "<" not in path, path
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            assert client.open(APP + path, method=method).status_code == 401, (method, path)
            checked += 1
    assert checked >= 20
