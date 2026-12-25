"""Feedback and admin sign-in, for the three apps that have them.

One file for all of them on purpose: each app has its own copy of the endpoints, and these rules have to stay
the same in every one. What differs between the apps is tested in their own folders.
"""

from __future__ import annotations

import base64
import dataclasses
import gzip
import importlib
import json
import time
import uuid

import pytest

from tests.conftest import TEST_DATABASE_URL

SECRET = "test-session-secret"
FAMILY = "\U0001F468\u200d\U0001F469\u200d\U0001F467"


def _fake_verify(token, _client_id):
    """"tok:<sub>:<email>" counts as a valid Google ID token."""
    if not isinstance(token, str) or not token.startswith("tok:"):
        return None
    _, sub, email = token.split(":", 2)
    return {"sub": sub, "email": email}


class App:
    def __init__(self, name: str, client):
        self.root = "/" + name.replace("_", "-")
        self.http = client
        for part in ("admin_routes", "auth", "cache", "config", "db", "feedback", "routes"):
            setattr(self, part, importlib.import_module(f"apps.{name}.{part}"))

    def reset(self) -> None:
        self.db.database.reset_for_tests()
        self.cache.public.reset_for_tests()
        self.auth.admin.forget_all()
        self.auth.passes.reset_for_tests()
        for counter in (self.routes.feedback_attempts, self.routes.feedback_lookups, self.routes.feedback_accepted,
                        self.routes.revoke_attempts, self.admin_routes.login_attempts):
            counter.clear()

    def report(self, **changes) -> dict:
        return {"id": str(uuid.uuid4()), "kind": "suggestion", "description": "很好用",
                "device_time": "2026-11-11T12:00:00+08:00", "install_id": str(uuid.uuid4()), "app_version": "1.0.0",
                "build_number": "10", "device_model": "Pixel", "os_version": "Android 15", "snapshot": {"n": 3},
                **changes}

    def send(self, report: dict | None = None, sub: str = "u1", **changes):
        token, _ = self.auth.app_pass.issue(SECRET, sub, f"{sub}@example.com")
        body = json.dumps(self.report(**changes) if report is None else report, ensure_ascii=False).encode()
        return self.http.post(f"{self.root}/api/v1/feedback", data=body, content_type="application/json",
                              headers={"Authorization": f"Bearer {token}"})

    def login(self, email: str, **more):
        return self.http.post(f"{self.root}/api/admin/login", json={"credential": f"tok:{email}:{email}", **more})

    def admin(self, method: str, path: str, **kwargs):
        if not hasattr(self, "_session"):
            self._session = {"Authorization": f"Bearer {self.login('admin@example.com').get_json()['token']}"}
        return self.http.open(f"{self.root}/api/admin{path}", method=method, headers=self._session, **kwargs)

    def without_database(self, monkeypatch) -> None:
        monkeypatch.setattr(self.db.database, "connection", lambda: pytest.fail("touched the database"))


@pytest.fixture(params=["all_know_note", "all_mo_diary", "mama_fufood"])
def app(request, monkeypatch, empty_database):
    from router.root import build
    from shared import google_auth

    name = request.param
    site = name.replace("_", "-")
    env = {f"{name.upper()}__{key}": value for key, value in {
        "DATABASE_URL": TEST_DATABASE_URL, "SESSION_SECRET": SECRET, "FIRST_ADMIN_EMAIL": "admin@example.com",
        "GOOGLE_CLIENT_ID": "test-client.apps.googleusercontent.com", "START_CACHE_LOADER": "0",
        "ALLOWED_ORIGINS": f"https://{site}.github.io,http://localhost:8000", "APP_REPO": f"owner/{site}-app"}.items()}
    monkeypatch.setattr(google_auth, "verify", _fake_verify)
    app = App(name, build(environ=env).test_client())
    app.reset()
    app.http.get(f"{app.root}/ready")  # loads the app, and with it its settings
    yield app
    app.reset()


# ── What one report may cost ──────────────────────────────────

def test_a_report_that_fails_a_check_uses_an_attempt(app):
    cap = app.routes.FEEDBACK_ATTEMPTS_PER_DAY
    assert {app.send(description=" ").status_code for _ in range(cap)} == {400}
    assert app.send().status_code == 429
    assert app.send(sub="u2").status_code == 201, "each account has its own"


@pytest.mark.parametrize("text", [
    "\U0001F1E6" * 390_000,             # flags: used to take time by the square of the length
    ("a" + "\u0301" * 700) * 1000,      # 1000 characters, 1.4 MB
])
def test_a_long_text_is_refused_quickly(app, text):
    start = time.monotonic()
    assert app.send(description=text).status_code == 400
    assert time.monotonic() - start < 3


def test_a_thousand_characters_of_any_kind_are_fine(app):
    assert app.send(description=FAMILY * 1000).status_code == 201
    assert app.send(description=FAMILY * 1001).status_code == 400
    assert app.send(description="\U0001F1F9\U0001F1FC" * 1000).status_code == 201


def test_a_body_with_too_many_values_is_refused(app):
    # 1.5 MB of these take about 40 MB once parsed.
    assert app.send(snapshot={"x": [{}] * 100_000}).status_code == 413
    # The most the other limits let through still fits.
    assert app.send(snapshot={"x": "," * 65_000}, description="," * 1000).status_code == 201


# ── How often the database is asked ───────────────────────────

def test_what_was_taken_today_is_answered_without_the_database(app, monkeypatch):
    sent = [app.report() for _ in range(app.config.get().feedback_daily_limit)]
    assert {app.send(r).status_code for r in sent} == {201}
    app.without_database(monkeypatch)
    again = app.send(sent[0])
    assert again.status_code == 200 and again.get_json()["status"] == "duplicate"
    assert app.send().status_code == 429


def test_all_accounts_together_have_a_daily_limit(app, monkeypatch):
    monkeypatch.setattr(app.routes, "FEEDBACK_LOOKUPS_PER_DAY", 2)
    assert [app.send(sub=f"u{i}").status_code for i in range(2)] == [201, 201]
    app.without_database(monkeypatch)
    refused = app.send(sub="u3")
    assert refused.status_code == 503, "not 429: the phone keeps the report and sends it later"


def test_a_non_admin_is_turned_away_from_memory(app, monkeypatch):
    assert app.login("someone@example.com").status_code == 403
    with monkeypatch.context() as m:
        app.without_database(m)
        assert app.login("another@example.com").status_code == 403
    assert app.admin("POST", "/admins", json={"email": "second@example.com"}).status_code == 201
    assert app.login("second@example.com").status_code == 200, "one added in the console can sign in at once"
    assert app.admin("DELETE", "/admins/second@example.com").status_code == 200
    assert app.login("second@example.com").status_code == 403


def test_an_admin_added_by_hand_can_sign_in_after_a_reload(app):
    assert app.login("byhand@example.com").status_code == 403
    with app.db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO admins (email) VALUES ('byhand@example.com')")
    assert app.admin("POST", "/cache/reload").status_code == 200
    assert app.login("byhand@example.com").status_code == 200


def test_sign_in_takes_no_more_than_a_credential_needs(app):
    assert app.login("admin@example.com", more="x" * 20_000).status_code == 413


# ── Room in the database ──────────────────────────────────────

def test_a_full_table_takes_no_more_reports(app, monkeypatch):
    log = base64.b64encode(gzip.compress(b'{"logs": []}')).decode()
    monkeypatch.setattr(app.config, "_current", dataclasses.replace(app.config.get(), feedback_table_limit_mb=0))
    dropped = app.send(kind="problem", attachment=log)
    assert dropped.status_code == 201 and dropped.get_json()["attachment_dropped"] is True
    monkeypatch.setattr(app.feedback, "TEXT_ROOM_MB", 0)
    refused = app.report()
    assert app.send(refused, sub="u2").status_code == 503
    assert app.admin("GET", f"/feedback/{refused['id']}").status_code == 404


# ── The admin console ─────────────────────────────────────────

def test_the_list_shows_no_address_and_is_recorded(app):
    assert app.send().status_code == 201
    items = app.admin("GET", "/feedback?page=1").get_json()["items"]
    assert len(items) == 1 and "u1@example.com" not in json.dumps(items)
    newest = app.admin("GET", "/audit").get_json()["items"][0]
    assert newest["action"].endswith(".list_feedback") and newest["target"] == "page=1"


def test_an_update_link_has_to_be_our_own(app):
    def save(url):
        return app.admin("PUT", "/app-config", json={"update_url": url}).status_code

    site = app.root.strip("/")
    releases = f"https://github.com/owner/{site}-app/releases"
    for url in ("", f"https://{site}.github.io/{site}-web/", releases, f"{releases}/latest",
                f"{releases}/download/v1.2.0/{site}-1.2.0.apk"):
        assert save(url) == 200, url
    for url in ("https://example.com/", "http://localhost:8000/x", f"https://{site}.github.io.example.com/",
                f"https://{site}.github.io@example.com/", f"{releases}/../../../other/repo", f"{releases}/%2e%2e/x",
                f"{releases}-other", f"{releases}/latest?x=1", f"https://github.com/owner/{site}-app/issues/1"):
        assert save(url) == 400, url
