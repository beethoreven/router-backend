"""掛在 router 底下的 mama-fufood:/ready、CORS、登入通行證、連不上 Google 的情況。"""

from __future__ import annotations

import re
import time

import pytest

from apps.mama_fufood import cache
from apps.mama_fufood import db as app_db
from apps.mama_fufood.auth import admin, app_pass
from shared import google_auth
from tests.mama_fufood.conftest import MAMA_FUFOOD_ENV, bearer, pass_headers

DAY = 24 * 60 * 60
TEST_SECRET = MAMA_FUFOOD_ENV["MAMA_FUFOOD__SESSION_SECRET"]


def _boom(*_a, **_k):
    raise AssertionError("這條路徑不應該碰資料庫")


# ── /ready 與 router ──────────────────────────────────────────

def test_router_health_never_loads_or_touches_the_database(service, monkeypatch):
    monkeypatch.setattr(app_db.database, "connection", _boom)
    resp = service.test_client().get("/health")
    assert resp.status_code == 200 and resp.get_json()["ok"] is True


def test_router_ready_reports_the_app_loaded(service):
    resp = service.test_client().get("/ready")
    assert resp.get_json()["apps"]["mama-fufood"]["loaded"] is True


def test_ready_never_touches_the_database(client, monkeypatch):
    """/mama-fufood/ready 不需要登入,所以不能碰資料庫(否則任何人都能讓 Neon 一直醒著)。"""
    monkeypatch.setattr(app_db.database, "connection", _boom)
    resp = client.get("/ready")
    assert resp.status_code == 503
    assert "database_configured" in resp.get_json()


def test_ready_after_cache_loads(client, db):
    assert client.get("/ready").status_code == 503
    cache.public.reload()
    resp = client.get("/ready")
    assert resp.status_code == 200 and resp.get_json()["cache"]["loaded"] is True
    assert resp.get_json()["old_exports"] == "ok"
    assert not re.search(r'"\w*(_at|last_ok)"\s*:', resp.get_data(as_text=True))  # no times in a public answer


def test_no_health_of_its_own(client):
    """保活打的是 router 的 /health,mama-fufood 自己不定義。"""
    assert client.get("/health").status_code == 404


def test_unknown_url_is_json(client):
    resp = client.get("/nope")
    assert resp.status_code == 404 and resp.get_json()["code"] == "http_404"


def test_cors_only_for_the_admin_site(client):
    resp = client.options("/api/admin/overview", headers={
        "Origin": "http://localhost:8003", "Access-Control-Request-Method": "GET"})
    assert resp.headers.get("Access-Control-Allow-Origin") == "http://localhost:8003"
    resp = client.options("/api/admin/overview", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
    assert "Access-Control-Allow-Origin" not in resp.headers
    resp = client.options("/api/v1/check", headers={
        "Origin": "http://localhost:8003", "Access-Control-Request-Method": "POST"})
    assert "Access-Control-Allow-Origin" not in resp.headers


def test_loader_starts_on_first_request_not_at_load(mama_fufood_env, monkeypatch):
    """背景載入要等第一個請求才開始,載入 app 時不能開執行緒。"""
    from router.dispatcher import Mount
    from router.root import build

    calls = []
    monkeypatch.setattr(cache.public, "start_background_loader", lambda: calls.append(1))
    env = {**mama_fufood_env, "MAMA_FUFOOD__START_CACHE_LOADER": "1"}
    service = build(mounts=(Mount("mama-fufood", "apps.mama_fufood.app:create_app"),), environ=env)
    client = service.test_client()
    client.get("/ready")  # 只載入 app,不經過 mama-fufood 的 before_request
    assert calls == []
    client.get("/mama-fufood/ready")
    assert calls == [1]


# ── 登入通行證 ────────────────────────────────────────────────

def test_pass_format_is_unchanged():
    """前綴與用途字串不能改,改了已經發出去的通行證會失效(已知值由 tests/shared/test_auth.py 釘住)。"""
    assert app_pass.prefix == "mff1."
    token, exp = app_pass.issue(TEST_SECRET, "user-1", "mom@example.com")
    assert exp - time.time() == pytest.approx(180 * DAY, abs=5)
    assert app_pass.verify(TEST_SECRET, token) == {"sub": "user-1", "email": "mom@example.com", "renew": False}
    # 後台的 session 和通行證不能互用。
    assert not admin.sessions.looks_valid(token)


def test_admin_session_keeps_its_old_table_and_purpose():
    assert admin.sessions.table == "sessions"
    assert admin.admins.table == "admins"


def test_session_endpoint_exchanges_a_google_token(client):
    resp = client.post("/api/v1/session", headers=bearer("user-9", "dad@example.com"))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert app_pass.verify(TEST_SECRET, data["token"])["sub"] == "user-9"
    assert client.post("/api/v1/session", headers={"Authorization": "Bearer nope"}).status_code == 401
    # 通行證本身不能拿來換新的通行證(只有 Google 登入才能換)。
    assert client.post("/api/v1/session", headers={"Authorization": f"Bearer {data['token']}"}).status_code == 401


def test_daily_check_accepts_the_pass_and_renews_old_ones(client, db):
    body = {"app_version": "1.0.0", "datasets": {"food_list": {"version": None, "formats": [1]}}}
    resp = client.post("/api/v1/check", json=body, headers=pass_headers())
    assert resp.status_code == 200, resp.get_json()
    assert "session_token" not in resp.get_json()

    data = client.post("/api/v1/check", json=body,
                       headers=pass_headers(now=time.time() - 40 * DAY)).get_json()
    assert app_pass.verify(TEST_SECRET, data["session_token"]) == {
        "sub": "user-1", "email": "mom@example.com", "renew": False}
    assert data["session_expires_at"] > time.time()


def test_a_google_token_is_not_a_pass(client, monkeypatch):
    """每日檢查、意見回饋、格式轉換只收通行證:Google 的 ID Token 直接 401,而且不拿去給 Google 驗。"""
    asked = []

    def counting_verify(token, client_id):
        asked.append(token)
        return {"sub": "user-1", "email": "mom@example.com"}  # 就算是真的 Google 帳號也不收

    monkeypatch.setattr(google_auth, "verify", counting_verify)
    for path in ("/api/v1/check", "/api/v1/feedback", "/api/v1/convert"):
        resp = client.post(path, json={}, headers=bearer())
        assert resp.status_code == 401 and resp.get_json()["code"] == "invalid_token", path
    assert asked == []


def test_google_unreachable_is_503_not_401(client, monkeypatch):
    """連不上 Google 不是使用者的錯:回 503,App 保持登入、晚點再試。"""
    def unavailable(_token, _client_id):
        raise google_auth.VerificationUnavailable()

    monkeypatch.setattr(google_auth, "verify", unavailable)
    resp = client.post("/api/v1/session", headers=bearer())
    assert resp.status_code == 503 and resp.get_json()["code"] == "auth_unavailable"
    resp = client.post("/api/admin/login", json={"credential": "tok:a:admin@example.com"})
    assert resp.status_code == 503


def test_sign_in_without_a_client_id_says_not_configured(mama_fufood_env, monkeypatch):
    """沒設 GOOGLE_CLIENT_ID 時是「還沒設定」(503),不是每個人都收到「登入憑證無效」(401)。"""
    from router.dispatcher import Mount
    from router.root import build
    from shared import google_auth
    from tests.mama_fufood.conftest import fake_verify

    monkeypatch.setattr(google_auth, "verify", fake_verify)
    env = {k: v for k, v in mama_fufood_env.items() if k != "MAMA_FUFOOD__GOOGLE_CLIENT_ID"}
    client = build(mounts=(Mount("mama-fufood", "apps.mama_fufood.app:create_app"),), environ=env).test_client()
    resp = client.post("/mama-fufood/api/v1/session", headers={"Authorization": "Bearer tok:u:a@example.com"})
    assert resp.status_code == 503 and resp.get_json()["code"] == "not_configured"
    resp = client.post("/mama-fufood/api/admin/login", json={"credential": "tok:a:admin@example.com"})
    assert resp.status_code == 503 and resp.get_json()["code"] == "not_configured"


# ── 跟同一個服務上其他 App 一樣的防護(在 shared 裡;這些測試確認有接上) ──

_CHECK = {"app_version": "1.0.0", "platform": "android", "datasets": {"food_list": {"version": None, "formats": [1]}}}
_PATHS = ("/api/v1/check", "/api/v1/feedback", "/api/v1/convert", "/api/v1/session/revoke-all")


def test_a_body_with_a_huge_integer_is_400_not_500(client, db):
    from tests.mama_fufood.conftest import pass_headers

    resp = client.post("/api/v1/check", data=b'{"app_version": ' + b"1" * 5000 + b"}",
                       content_type="application/json", headers=pass_headers())
    assert resp.status_code == 400


@pytest.mark.parametrize("path", _PATHS)
def test_pass_with_a_non_ascii_signature_is_401_not_500(client, db, path):
    from tests.mama_fufood.conftest import pass_headers

    resp = client.post(path, json={}, headers={"Authorization": pass_headers()["Authorization"] + "é"})
    assert resp.status_code == 401 and resp.get_json()["code"] == "invalid_token"


def test_a_request_without_a_pass_never_reaches_google(client, db, monkeypatch):
    from shared import google_auth

    monkeypatch.setattr(google_auth, "verify", lambda *a: pytest.fail("問了 Google"))
    google_token = {"Authorization": "Bearer tok:user-1:mom@example.com"}
    for path in _PATHS:
        assert client.post(path, json=_CHECK, headers=google_token).status_code == 401, path


@pytest.mark.parametrize("path", ["/api/v1/check", "/api/v1/feedback"])
def test_forged_pass_never_touches_the_database(client, db, monkeypatch, path):
    monkeypatch.setattr(app_db, "connection", _boom)
    monkeypatch.setattr(app_db.database, "connection", _boom)
    resp = client.post(path, json=_CHECK, headers={"Authorization": "Bearer mff1.eyJ2IjoxfQ.forged"})
    assert resp.status_code == 401
