"""登出所有裝置:自己按,或管理員替他按。"""

from __future__ import annotations

import time

from tests.find_my_family.conftest import add_member, auth, login


def _me(client, headers) -> int:
    return client.get("/api/v1/me", headers=headers).status_code


def test_signing_out_everywhere_refuses_every_earlier_pass_of_that_account_only(client, admin, mom):
    from apps.find_my_family.auth import app_pass, passes

    _, asking = mom
    other_device, _ = app_pass.issue("test-session-secret", "mom-sub", "mom@example.com", now=time.time() - 40 * 86400)
    assert _me(client, asking) == 200 and _me(client, auth(other_device)) == 200

    assert client.post("/api/v1/session/revoke-all", headers=asking).get_json() == {"ok": True}
    # 舊的不能用,也不能拿來換新的;重啟之後也一樣。
    assert _me(client, asking) == 401 and _me(client, auth(other_device)) == 401
    passes.reset_for_tests()
    assert _me(client, asking) == 401
    assert _me(client, admin) == 200, "其他人不受影響"
    fresh = login(client, "mom-sub", "mom@example.com")
    assert fresh.status_code == 200 and _me(client, auth(fresh.get_json()["token"])) == 200


def test_an_admin_signs_out_all_devices_of_a_member(client, admin, mom):
    member_id, mom_headers = mom
    path = f"/api/v1/admin/members/{member_id}/revoke-passes"
    assert client.post(path, headers=mom_headers).status_code == 403
    assert client.post(path, headers=admin).status_code == 200
    assert _me(client, mom_headers) == 401 and _me(client, admin) == 200
    # 還在名單上,重新登入就能用。
    assert login(client, "mom-sub", "mom@example.com").status_code == 200
    rows = client.get("/api/v1/admin/audit", headers=admin).get_json()["rows"]
    assert [(r["target"], r["result"]) for r in rows if r["action"].endswith("revoke_member_passes")] == [
        ("mom@example.com", "ok"), ("member_id=" + str(member_id), "denied")]
    # 還沒登入過的人沒有通行證可以撤銷。
    kid_id = add_member(client, admin, "kid@example.com", "小孩")
    assert client.post(f"/api/v1/admin/members/{kid_id}/revoke-passes", headers=admin).status_code == 200
    assert client.post("/api/v1/admin/members/99999/revoke-passes", headers=admin).status_code == 404


def test_a_google_token_from_before_the_revoke_can_not_sign_back_in(client, admin, mom, monkeypatch):
    from shared import google_auth

    issued_at = {"value": int(time.time()) - 600}
    monkeypatch.setattr(google_auth, "verify", lambda _token, _client_id: {
        "sub": "mom-sub", "email": "mom@example.com", "iat": issued_at["value"]})
    _, mom_headers = mom
    assert login(client, "-", "-").status_code == 200
    client.post("/api/v1/session/revoke-all", headers=mom_headers)
    resp = login(client, "-", "-")
    assert resp.status_code == 401 and resp.get_json()["code"] == "signed_out_everywhere"
    issued_at["value"] = int(time.time()) + 2
    assert login(client, "-", "-").status_code == 200


def test_a_renewal_that_loses_to_a_revoke_is_refused(client, mom, monkeypatch):
    from apps.find_my_family.auth import app_pass, passes

    old, _ = app_pass.issue("test-session-secret", "mom-sub", "mom@example.com", now=time.time() - 40 * 86400)
    monkeypatch.setattr(passes, "renew", lambda _claims: None)
    assert _me(client, auth(old)) == 401


def test_unreadable_revocations_answer_503_and_keep_the_user_signed_in(client, mom, monkeypatch):
    from apps.find_my_family import db as app_db
    from apps.find_my_family.auth import passes
    from shared.database import DatabaseBusy

    def down():
        raise DatabaseBusy()

    _, mom_headers = mom
    passes.reset_for_tests()
    with monkeypatch.context() as patch:
        patch.setattr(app_db.database, "connection", down)
        assert _me(client, mom_headers) == 503
    passes.reset_for_tests()
    assert _me(client, mom_headers) == 200


def test_signing_out_everywhere_is_capped_per_day(client, mom):
    from apps.find_my_family import routes

    def once() -> int:
        headers = auth(login(client, "mom-sub", "mom@example.com").get_json()["token"])
        return client.post("/api/v1/session/revoke-all", headers=headers).status_code

    assert [once() for _ in range(routes.REVOKE_ATTEMPTS_PER_DAY + 1)] == [200] * routes.REVOKE_ATTEMPTS_PER_DAY + [429]


def test_a_failed_sign_out_does_not_use_up_one_of_the_day(client, mom, monkeypatch):
    from apps.find_my_family import routes
    from apps.find_my_family.auth import passes
    from shared.pass_revocations import RevocationsUnavailable

    def down(_sub):
        raise RevocationsUnavailable()

    _, mom_headers = mom
    with monkeypatch.context() as patch:
        patch.setattr(passes, "revoke", down)
        for _ in range(routes.REVOKE_ATTEMPTS_PER_DAY):
            assert client.post("/api/v1/session/revoke-all", headers=mom_headers).status_code == 503
    assert client.post("/api/v1/session/revoke-all", headers=mom_headers).status_code == 200
