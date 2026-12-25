"""all-know-note's test fixtures.

Google ID token verification is faked: "tok:<sub>:<email>" counts as a valid token.
"""

from __future__ import annotations

import pytest

from tests.conftest import TEST_DATABASE_URL

NOTE_ENV = {
    "ALL_KNOW_NOTE__GOOGLE_CLIENT_ID": "test-client.apps.googleusercontent.com",
    "ALL_KNOW_NOTE__SESSION_SECRET": "test-session-secret",
    "ALL_KNOW_NOTE__FIRST_ADMIN_EMAIL": "admin@example.com",
    "ALL_KNOW_NOTE__ALLOWED_ORIGINS": "http://localhost:8011",
    "ALL_KNOW_NOTE__START_CACHE_LOADER": "0",
    "ALL_KNOW_NOTE__FONTS_REPO": "owner/fonts",
    "ALL_KNOW_NOTE__GITHUB_TOKEN": "gh-test-token",
    "ALL_KNOW_NOTE__APP_REPO": "owner/app",
}


def fake_verify(token, client_id):
    if not isinstance(token, str) or not token.startswith("tok:"):
        return None
    _, sub, email = token.split(":", 2)
    return {"sub": sub, "email": email.lower()}


@pytest.fixture
def note_env():
    env = dict(NOTE_ENV)
    if TEST_DATABASE_URL:
        env["ALL_KNOW_NOTE__DATABASE_URL"] = TEST_DATABASE_URL
    return env


@pytest.fixture
def db_clean(empty_database):
    """An empty test database (schema recreated on first connection) and fresh in-memory state."""
    from apps.all_know_note import admin_routes, auth, cache, db, latest_release, routes

    db.database.reset_for_tests()
    cache.public.reset_for_tests()
    auth.admin.forget_all()
    routes.check_quota.clear()
    routes.feedback_attempts.clear()
    routes.feedback_lookups.clear()
    routes.feedback_accepted.clear()
    routes.revoke_attempts.clear()
    auth.passes.reset_for_tests()
    latest_release.reset()
    admin_routes.login_attempts.clear()
    yield


@pytest.fixture
def client(monkeypatch, note_env, db_clean):
    """A test client for the whole service; the app is under /all-know-note."""
    from router.root import build
    from shared import google_auth

    monkeypatch.setattr(google_auth, "verify", fake_verify)
    return build(environ=note_env).test_client()


def pass_for(sub: str = "u1", email: str = "me@example.com", now: float | None = None) -> dict:
    from apps.all_know_note.auth import app_pass

    token, _ = app_pass.issue(NOTE_ENV["ALL_KNOW_NOTE__SESSION_SECRET"], sub, email, now=now)
    return {"Authorization": f"Bearer {token}"}


def admin_headers(client, email: str = "admin@example.com") -> dict:
    resp = client.post("/all-know-note/api/admin/login", json={"credential": f"tok:{email}:{email}"})
    assert resp.status_code == 200, resp.get_json()
    return {"Authorization": f"Bearer {resp.get_json()['token']}"}
