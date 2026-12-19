"""POST /mama-fufood/api/v1/session/revoke-all:登出這個帳號的所有裝置。"""

from __future__ import annotations

import time

import pytest

from shared import pass_revocations
from tests.mama_fufood.conftest import pass_headers

CHECK_BODY = {"app_version": "1.0.0", "platform": "android",
              "datasets": {"food_list": {"version": None, "formats": [1]}}}


def _sign_in(client, sub="user-1", email="mom@example.com") -> dict:
    resp = client.post("/api/v1/session", headers={"Authorization": f"Bearer tok:{sub}:{email}"})
    assert resp.status_code == 200, resp.get_json()
    return {"Authorization": f"Bearer {resp.get_json()['token']}"}


def _check(client, headers):
    return client.post("/api/v1/check", json=CHECK_BODY, headers=headers)


def test_every_earlier_pass_of_the_account_is_refused_and_a_new_sign_in_works(client, db):
    asking = _sign_in(client)
    older = pass_headers("user-1", now=time.time() - 3600)  # signed in an hour ago
    other = pass_headers("user-2", "other@example.com")
    assert _check(client, asking).status_code == 200 and _check(client, older).status_code == 200

    resp = client.post("/api/v1/session/revoke-all", headers=asking)
    assert resp.status_code == 200 and resp.get_json() == {"status": "ok"}

    for headers in (asking, older):
        assert _check(client, headers).status_code == 401
        assert client.post("/api/v1/feedback", json={}, headers=headers).status_code == 401
        assert client.post("/api/v1/convert", data=b"{}", headers=headers).status_code == 401
    assert client.post("/api/v1/session/revoke-all", headers=asking).status_code == 401
    assert _check(client, other).status_code == 200, "別的帳號不受影響"
    fresh = _sign_in(client)
    assert _check(client, fresh).status_code == 200


def test_a_sign_in_in_the_same_second_as_the_revoke_works(client, db, monkeypatch):
    second = int(time.time()) + 0.5   # sign-in, revoke and sign-in again all in this one second
    monkeypatch.setattr(pass_revocations, "_now", lambda: second)
    asking = _sign_in(client)
    assert client.post("/api/v1/session/revoke-all", headers=asking).status_code == 200
    fresh = _sign_in(client)
    assert _check(client, asking).status_code == 401
    assert _check(client, fresh).status_code == 200


def test_the_revoke_outlives_a_restart(client, db):
    from apps.mama_fufood import auth

    asking = _sign_in(client)
    assert client.post("/api/v1/session/revoke-all", headers=asking).status_code == 200
    auth.passes.reset_for_tests()   # 記憶體清空,就像部署之後
    assert _check(client, asking).status_code == 401


def test_an_old_pass_renewed_before_the_revoke_is_refused_after_it(client, db):
    old = pass_headers(now=time.time() - 40 * 86400)
    renewed = _check(client, old).get_json()["session_token"]
    assert client.post("/api/v1/session/revoke-all", headers=old).status_code == 200
    assert _check(client, {"Authorization": f"Bearer {renewed}"}).status_code == 401


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer tok:user-1:mom@example.com"},
                                     {"Authorization": "Bearer mff1.eyJ2IjoxfQ.forged"}])
def test_it_needs_our_pass(client, db, headers):
    resp = client.post("/api/v1/session/revoke-all", headers=headers)
    assert resp.status_code == 401 and resp.get_json()["code"] == "invalid_token"


def test_a_database_that_cannot_be_read_is_503_not_401(client, db, monkeypatch):
    """撤銷紀錄還沒讀進記憶體時資料庫連不上:保持登入(503),不是 401。"""
    import psycopg

    from apps.mama_fufood import auth
    from apps.mama_fufood import db as app_db

    headers = pass_headers()
    auth.passes.reset_for_tests()

    def down(*_a, **_k):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(app_db.database, "connection", down)
    resp = _check(client, headers)
    assert resp.status_code == 503 and resp.get_json()["code"] in ("auth_unavailable", "db_unavailable")


def test_revoking_is_capped_per_account_per_day(client, db):
    from apps.mama_fufood import routes

    for _ in range(routes.REVOKE_ATTEMPTS_PER_DAY):
        assert client.post("/api/v1/session/revoke-all", headers=_sign_in(client)).status_code == 200
    resp = client.post("/api/v1/session/revoke-all", headers=_sign_in(client))
    assert resp.status_code == 429 and resp.get_json()["code"] == "daily_limit"
    assert client.post("/api/v1/session/revoke-all", headers=_sign_in(client, "user-2")).status_code == 200
