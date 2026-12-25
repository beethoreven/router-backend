"""登入:只有名單上的家人拿得到通行證;登入紀錄不記 IP;權限每次請求都重查。"""

from __future__ import annotations

import psycopg

from tests.find_my_family.conftest import FIRST_ADMIN, add_member, auth, login


def _logins(db):
    with psycopg.connect(db) as conn:
        return conn.execute("SELECT email, result FROM login_attempts ORDER BY id").fetchall()


def test_first_admin_is_created_on_first_login(client, db):
    resp = login(client, "admin-sub", FIRST_ADMIN)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["token"].startswith("fmf1.")
    assert body["member"]["is_admin"] is True
    assert _logins(db) == [(FIRST_ADMIN, "ok")]


def test_stranger_is_refused_and_logged_without_ip(client, db):
    resp = login(client, "x", "stranger@example.com")
    assert resp.status_code == 403 and resp.get_json()["code"] == "not_member"
    assert _logins(db) == [("stranger@example.com", "not_member")]
    with psycopg.connect(db) as conn:
        columns = [r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'login_attempts'")]
    assert not any("ip" in c for c in columns)


def test_invalid_google_token_writes_nothing(client, db):
    resp = client.post("/api/v1/session", headers={"Authorization": "Bearer garbage"})
    assert resp.status_code == 401
    login(client, "admin-sub", FIRST_ADMIN)  # 建表
    assert _logins(db) == [(FIRST_ADMIN, "ok")]


def test_member_binds_google_account_on_first_login(client, admin, db):
    add_member(client, admin, "kid@example.com", "小孩")
    assert login(client, "kid-sub", "kid@example.com").status_code == 200
    # 同一個 email,換了一個 Google 帳號(email 換了主人):登不進來。
    resp = login(client, "someone-else", "kid@example.com")
    assert resp.status_code == 403 and resp.get_json()["code"] == "account_mismatch"


def test_removed_member_loses_access_immediately(client, admin, mom, db):
    member_id, mom_headers = mom
    assert client.get("/api/v1/me", headers=mom_headers).status_code == 200
    assert client.patch(f"/api/v1/admin/members/{member_id}", headers=admin,
                        json={"status": "removed"}).status_code == 200
    # 通行證還沒過期,但移出時一起撤銷了,下一個請求就進不來。
    assert client.get("/api/v1/me", headers=mom_headers).status_code == 401
    assert client.post("/api/v1/heartbeat", headers=mom_headers, json={"source": "android"}).status_code == 401
    resp = login(client, "mom-sub", "mom@example.com")
    assert resp.status_code == 403 and resp.get_json()["code"] == "removed"
    # 恢復之後,以前的通行證不會復活;重新登入就能用。
    assert client.patch(f"/api/v1/admin/members/{member_id}", headers=admin,
                        json={"status": "active"}).status_code == 200
    assert client.get("/api/v1/me", headers=mom_headers).status_code == 401
    fresh = auth(login(client, "mom-sub", "mom@example.com").get_json()["token"])
    assert client.get("/api/v1/me", headers=fresh).status_code == 200


def test_restoring_a_member_removed_without_a_revoke_still_needs_a_new_sign_in(client, admin, mom, db):
    """名單裡已經是「移出」、但當時沒有撤銷通行證的人:恢復的時候撤銷。"""
    from apps.find_my_family.state import family

    member_id, mom_headers = mom
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE users SET status = 'removed', removed_at = now() WHERE id = %s", (member_id,))
    family.reload()
    assert client.get("/api/v1/me", headers=mom_headers).status_code == 403
    client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"status": "active"})
    assert client.get("/api/v1/me", headers=mom_headers).status_code == 401


def test_a_failed_revoke_leaves_the_member_on_the_list(client, admin, mom, db, monkeypatch):
    from apps.find_my_family import auth as app_auth
    from shared.pass_revocations import RevocationsUnavailable

    def down(_sub):
        raise RevocationsUnavailable()

    member_id, mom_headers = mom
    monkeypatch.setattr(app_auth.passes, "revoke", down)
    resp = client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"status": "removed"})
    assert resp.status_code == 503
    assert client.get("/api/v1/me", headers=mom_headers).status_code == 200


def test_unknown_accounts_stop_reaching_the_database_after_the_daily_total(client, admin, mom, db, monkeypatch):
    from apps.find_my_family import db as app_db

    for i in range(20):
        assert login(client, f"s{i}", f"s{i}@example.com").status_code == 403
    recorded = _logins(db)
    assert [r for _, r in recorded].count("not_member") == 20
    real = app_db.connection

    def boom():
        raise AssertionError("must not touch the database")

    monkeypatch.setattr(app_db, "connection", boom)
    monkeypatch.setattr(app_db.database, "connection", boom)
    resp = login(client, "s99", "s99@example.com")
    assert resp.status_code == 403 and resp.get_json()["code"] == "not_member"
    monkeypatch.undo()
    assert app_db.connection is real
    assert _logins(db) == recorded


def test_family_members_sign_in_after_the_unknown_total_is_used_up(client, admin, mom, db, monkeypatch):
    from apps.find_my_family import routes

    monkeypatch.setattr(routes.unknown_logins, "try_take", lambda _key: False)
    assert login(client, "s", "s@example.com").status_code == 403
    assert login(client, "mom-sub", "mom@example.com").status_code == 200
    assert login(client, "admin-sub", FIRST_ADMIN).status_code == 200


def test_bad_pass_is_refused_without_database(client, db, monkeypatch):
    from apps.find_my_family import db as app_db

    def boom():
        raise AssertionError("must not touch the database")

    monkeypatch.setattr(app_db, "connection", boom)
    for headers in ({}, auth("garbage"), auth("fmf1.abc.def")):
        assert client.get("/api/v1/family", headers=headers).status_code == 401


def test_me_returns_config_and_admin_flag(client, admin, mom):
    _, mom_headers = mom
    body = client.get("/api/v1/me", headers=mom_headers).get_json()
    assert body["member"]["is_admin"] is False
    assert body["config"]["report_distance_m"] == 50
    assert body["config"]["heartbeat_minutes"] == 30
    assert "renewed" not in body


def test_old_pass_is_renewed(client, admin, mom):
    import time

    from apps.find_my_family.auth import app_pass

    token, _ = app_pass.issue("test-session-secret", "mom-sub", "mom@example.com", now=time.time() - 40 * 86400)
    body = client.get("/api/v1/me", headers=auth(token)).get_json()
    assert body["renewed"]["token"].startswith("fmf1.")


def test_public_config_needs_no_login(client):
    body = client.get("/api/v1/config").get_json()
    assert body["report_distance_m"] == 50 and body["web_ignore_minutes"] == 30
