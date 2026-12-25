"""你在哪兒的測試設定。

- 要資料庫的測試用 `db` fixture(底下是 tests/conftest.py 的 empty_database:TEST_DATABASE_URL
  沒設就跳過)。**不要拿正式的資料庫來跑**:每次都會把整個 public schema 清空。
- Google 的 ID token 驗證換成假的:`tok:<sub>:<email>` 這種字串會被當成驗證通過。
- 測試不連 GitHub:查最新版本的請求一律得到「還沒有任何 Release」,結果才不會隨著發布新版改變。
  要測「有新版本」的測試自己換掉 latest_release.current。
- `client` 是整個服務(router)的測試用戶端,路徑自動加上 /find-my-family。
"""

from __future__ import annotations

import time

import pytest

from tests.conftest import TEST_DATABASE_URL

PREFIX = "/find-my-family"
FIRST_ADMIN = "admin@example.com"

ENV = {
    "FIND_MY_FAMILY__GOOGLE_CLIENT_ID": "test-client-id.apps.googleusercontent.com",
    "FIND_MY_FAMILY__SESSION_SECRET": "test-session-secret",
    "FIND_MY_FAMILY__FIRST_ADMIN_EMAIL": FIRST_ADMIN,
    "FIND_MY_FAMILY__ALLOWED_ORIGINS": "http://localhost:8010",
    "FIND_MY_FAMILY__START_CACHE_LOADER": "0",
}


def fake_verify(token, client_id):
    assert client_id == ENV["FIND_MY_FAMILY__GOOGLE_CLIENT_ID"]
    if not isinstance(token, str) or not token.startswith("tok:"):
        return None
    _, sub, email = token.split(":", 2)
    return {"sub": sub, "email": email.lower()}


class NoReleaseYet:
    """GitHub 對還沒有任何 Release 的 repo 的回應:轉址到 Release 列表,不是某一版。"""

    status_code = 302
    headers = {"Location": "https://github.com/beethoreven/find-my-family-app/releases"}


class PrefixedClient:
    def __init__(self, client):
        self.raw = client

    def __getattr__(self, name):
        method = getattr(self.raw, name)
        if name not in ("get", "post", "put", "patch", "delete", "options", "open"):
            return method

        def call(path, *args, **kwargs):
            return method(PREFIX + path, *args, **kwargs)

        return call


def _reset_memory():
    from apps.find_my_family import auth, db, latest_release, routes
    from apps.find_my_family.state import family

    db.database.reset_for_tests()
    family.reset_for_tests()
    auth.limiter.clear()
    auth.passes.reset_for_tests()
    for counter in (routes.login_attempts, routes.unknown_logins, routes.revoke_attempts):
        counter.clear()
    latest_release.reset()


@pytest.fixture
def env():
    e = dict(ENV)
    if TEST_DATABASE_URL:
        e["FIND_MY_FAMILY__DATABASE_URL"] = TEST_DATABASE_URL
    return e


@pytest.fixture
def service(monkeypatch, env):
    from apps.find_my_family import latest_release
    from router.dispatcher import Mount
    from router.root import build
    from shared import google_auth

    monkeypatch.setattr(google_auth, "verify", fake_verify)
    monkeypatch.setattr(latest_release.requests, "head", lambda *args, **kwargs: NoReleaseYet())
    _reset_memory()
    yield build(mounts=(Mount("find-my-family", "apps.find_my_family.app:create_app"),), environ=env)
    _reset_memory()


@pytest.fixture
def client(service):
    return PrefixedClient(service.test_client())


@pytest.fixture
def db(empty_database):
    _reset_memory()
    yield empty_database
    _reset_memory()


def login(client, sub: str, email: str):
    return client.post("/api/v1/session", headers={"Authorization": f"Bearer tok:{sub}:{email}"})


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def admin(client, db):
    resp = login(client, "admin-sub", FIRST_ADMIN)
    assert resp.status_code == 200, resp.get_json()
    return auth(resp.get_json()["token"])


def add_member(client, admin, email: str, name: str = "家人", **extra) -> int:
    resp = client.post("/api/v1/admin/members", headers=admin,
                       json={"email": email, "display_name": name, **extra})
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["id"]


@pytest.fixture
def mom(client, admin):
    """一位已加入、已登入的家人:(id, headers)。"""
    member_id = add_member(client, admin, "mom@example.com", "媽媽", color="#3366cc")
    resp = login(client, "mom-sub", "mom@example.com")
    assert resp.status_code == 200, resp.get_json()
    return member_id, auth(resp.get_json()["token"])


def now_ms() -> int:
    return int(time.time() * 1000)


def point(lat: float, lng: float, minutes_ago: float = 0, accuracy: float | None = 10) -> dict:
    p = {"lat": lat, "lng": lng, "recorded_at_ms": now_ms() - int(minutes_ago * 60_000)}
    if accuracy is not None:
        p["accuracy_m"] = accuracy
    return p
