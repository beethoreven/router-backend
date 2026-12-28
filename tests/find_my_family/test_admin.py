"""管理員:名單、管理員規則、移出成員的資料、操作紀錄。"""

from __future__ import annotations

import json
from contextlib import contextmanager

import psycopg

from tests.find_my_family.conftest import FIRST_ADMIN, add_member, auth, login, point


def _member(client, admin, member_id):
    rows = client.get("/api/v1/admin/members", headers=admin).get_json()["members"]
    return [m for m in rows if m["id"] == member_id][0]


ADMIN_PATHS = [
    ("get", "/api/v1/admin/members"), ("post", "/api/v1/admin/members"),
    ("patch", "/api/v1/admin/members/1"), ("get", "/api/v1/admin/members/1/locations"),
    ("delete", "/api/v1/admin/members/1/locations"), ("get", "/api/v1/admin/audit"),
    ("post", "/api/v1/admin/members/1/revoke-passes"),
    ("get", "/api/v1/admin/logins"),
    ("get", "/api/v1/admin/app-versions"), ("put", "/api/v1/admin/app-versions/android"),
]


def test_every_admin_route_needs_an_admin(service, client, admin, mom):
    _, mom_headers = mom
    flask_app = service.extensions["router.mounts"]["/find-my-family"].load()
    admin_rules = [r for r in flask_app.url_map.iter_rules() if r.endpoint.startswith("find_my_family_admin.")]
    # 新增管理員 API 時要加進 ADMIN_PATHS。
    assert len(admin_rules) == len(ADMIN_PATHS)
    for method, path in ADMIN_PATHS:
        resp = getattr(client, method)(path, headers=mom_headers, json={})
        assert resp.status_code == 403, (method, path)
        assert resp.get_json()["code"] == "not_admin"
        assert getattr(client, method)(path).status_code == 401, (method, path)


def test_add_member_validation(client, admin):
    ok = {"email": "Kid@Example.com", "display_name": "小孩", "color": "#00AA88"}
    resp = client.post("/api/v1/admin/members", headers=admin, json=ok)
    assert resp.status_code == 201
    member = _member(client, admin, resp.get_json()["id"])
    assert member["email"] == "kid@example.com" and member["color"] == "#00aa88"
    assert member["signed_in_before"] is False
    assert client.post("/api/v1/admin/members", headers=admin, json=ok).status_code == 409
    for bad in ({**ok, "email": "nope"}, {**ok, "email": "a@b.c", "display_name": ""},
                {**ok, "email": "a@b.c", "display_name": "一" * 21}, {**ok, "email": "a@b.c", "color": "red"},
                {**ok, "email": "a@b.c", "display_name": "a\x00b"}, {**ok, "email": "a@b.c", "is_admin": "yes"}):
        assert client.post("/api/v1/admin/members", headers=admin, json=bad).status_code == 400, bad


def test_first_admin_cannot_be_removed_or_demoted(client, admin):
    me = client.get("/api/v1/me", headers=admin).get_json()["member"]
    for change in ({"status": "removed"}, {"is_admin": False}):
        resp = client.patch(f"/api/v1/admin/members/{me['id']}", headers=admin, json=change)
        assert resp.status_code == 409 and resp.get_json()["code"] == "first_admin"


def test_several_admins(client, admin, mom, db):
    member_id, mom_headers = mom
    assert client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"is_admin": True}).status_code == 200
    # 權限立刻生效。
    assert client.get("/api/v1/admin/members", headers=mom_headers).status_code == 200
    assert client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"is_admin": False}).status_code == 200
    assert client.get("/api/v1/admin/members", headers=mom_headers).status_code == 403


def test_last_admin_rule_without_first_admin(client, admin, mom, db, monkeypatch):
    from apps.find_my_family import config

    member_id, mom_headers = mom
    client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"is_admin": True})
    me = client.get("/api/v1/me", headers=admin).get_json()["member"]
    monkeypatch.setattr(config, "_current", config.FindMyFamilyConfig(
        **{**config.get().__dict__, "first_admin_email": ""}))
    # 原本的第一位管理員(現在只是一般管理員)可以被拿掉,因為還有媽媽。
    assert client.patch(f"/api/v1/admin/members/{me['id']}", headers=mom_headers, json={"is_admin": False}).status_code == 200
    # 媽媽是最後一位管理員了。
    resp = client.patch(f"/api/v1/admin/members/{member_id}", headers=mom_headers, json={"status": "removed"})
    assert resp.status_code == 409 and resp.get_json()["code"] == "last_admin"


def test_removed_member_data_is_kept_until_an_admin_deletes_it(client, admin, mom, db):
    member_id, mom_headers = mom
    client.post("/api/v1/locations", headers=mom_headers, json={"source": "android", "points": [point(25, 121.5, 1)]})
    resp = client.delete(f"/api/v1/admin/members/{member_id}/locations", headers=admin)
    assert resp.status_code == 409 and resp.get_json()["code"] == "still_active"

    client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"status": "removed"})
    member = _member(client, admin, member_id)
    assert member["status"] == "removed" and member["removed_at_ms"] and member["stored_points"] == 1
    # 移出的人不出現在全家地圖。
    family = client.get("/api/v1/family", headers=admin).get_json()["members"]
    assert member_id not in [m["id"] for m in family]
    exported = client.get(f"/api/v1/admin/members/{member_id}/locations", headers=admin).get_json()
    assert len(exported["points"]) == 1 and exported["member"]["status"] == "removed"

    assert client.delete(f"/api/v1/admin/members/{member_id}/locations", headers=admin).get_json() == {"deleted": 1}
    assert _member(client, admin, member_id)["stored_points"] == 0


def test_audit_log_records_writes_and_denials(client, admin, mom, db):
    member_id, mom_headers = mom
    client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"color": "#112233"})
    client.get("/api/v1/admin/members", headers=mom_headers)  # 非管理員:403
    rows = client.get("/api/v1/admin/audit", headers=admin).get_json()["rows"]
    actions = [(r["actor"], r["action"].split(".")[-1], r["result"]) for r in rows]
    assert ("mom@example.com", "list_members", "denied") in actions
    assert (FIRST_ADMIN, "update_member", "ok") in actions
    assert (FIRST_ADMIN, "add_member", "ok") in actions


def test_downloading_locations_is_recorded(client, admin, mom, db):
    member_id, _ = mom
    assert client.get(f"/api/v1/admin/members/{member_id}/locations", headers=admin).status_code == 200
    rows = client.get("/api/v1/admin/audit", headers=admin).get_json()["rows"]
    assert (rows[0]["actor"], rows[0]["action"].split(".")[-1], rows[0]["target"], rows[0]["result"]) == (
        FIRST_ADMIN, "export_locations", "mom@example.com", "ok")
    # 沒有這個人就沒有讀到東西,不記。
    assert client.get("/api/v1/admin/members/99999/locations", headers=admin).status_code == 404
    assert len(client.get("/api/v1/admin/audit", headers=admin).get_json()["rows"]) == len(rows)


def test_login_log_is_visible_to_admins(client, admin, db):
    login(client, "x", "stranger@example.com")
    rows = client.get("/api/v1/admin/logins", headers=admin).get_json()["rows"]
    assert {"email": "stranger@example.com", "result": "not_member"}.items() <= rows[0].items()


def test_rename_shows_on_the_map(client, admin, mom, db):
    member_id, mom_headers = mom
    client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"display_name": "老媽"})
    names = [m["display_name"] for m in client.get("/api/v1/family", headers=mom_headers).get_json()["members"]]
    assert "老媽" in names


def _just_before_the_database(monkeypatch, db, sql):
    """下一次連資料庫之前,別人剛好做完了這件事。"""
    from apps.find_my_family import db as app_db

    real = app_db.connection

    @contextmanager
    def connection():
        monkeypatch.setattr(app_db, "connection", real)
        with psycopg.connect(db) as conn:
            conn.execute(sql)
        with real() as conn:
            yield conn

    monkeypatch.setattr(app_db, "connection", connection)


def test_a_save_does_not_undo_what_another_admin_changed(client, admin, mom, db):
    member_id, _ = mom
    path = f"/api/v1/admin/members/{member_id}"
    was = {"display_name": "媽媽", "color": "#3366cc", "is_admin": False}
    assert client.patch(path, headers=admin, json={"display_name": "老媽", "was": was}).status_code == 200
    # 改的是別的欄位:兩個人的修改都在。改的是同一個:不蓋掉,說明是哪一個。
    assert client.patch(path, headers=admin, json={"color": "#112233", "was": was}).status_code == 200
    resp = client.patch(path, headers=admin, json={"display_name": "娘親", "is_admin": True, "was": was})
    assert resp.status_code == 409 and resp.get_json()["code"] == "conflict" and "「名字」" in resp.get_json()["error"]
    member = _member(client, admin, member_id)
    assert (member["display_name"], member["color"], member["is_admin"]) == ("老媽", "#112233", False)
    # 重送同一個修改、沒有附上原本的內容,都照常儲存。
    assert client.patch(path, headers=admin, json={"display_name": "老媽", "was": was}).status_code == 200
    assert client.patch(path, headers=admin, json={"display_name": "娘親"}).status_code == 200
    assert client.patch(path, headers=admin, json={"display_name": "x", "was": 3}).status_code == 400


def test_locations_of_someone_restored_meanwhile_are_not_deleted(client, admin, mom, db, monkeypatch):
    member_id, mom_headers = mom
    client.post("/api/v1/locations", headers=mom_headers, json={"source": "android", "points": [point(25, 121.5, 1)]})
    client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"status": "removed"})
    _just_before_the_database(monkeypatch, db, "UPDATE users SET status = 'active', removed_at = NULL")
    resp = client.delete(f"/api/v1/admin/members/{member_id}/locations", headers=admin)
    assert resp.status_code == 409 and resp.get_json()["code"] == "still_active"
    assert _member(client, admin, member_id)["stored_points"] == 1


def test_two_admins_can_not_take_each_other_off(client, admin, mom, db, monkeypatch):
    from apps.find_my_family import config

    member_id, _ = mom
    client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"is_admin": True})
    monkeypatch.setattr(config, "_current", config.FindMyFamilyConfig(
        **{**config.get().__dict__, "first_admin_email": ""}))
    _just_before_the_database(monkeypatch, db, f"UPDATE users SET is_admin = (id = {member_id})")
    resp = client.patch(f"/api/v1/admin/members/{member_id}", headers=admin, json={"is_admin": False})
    assert resp.status_code == 409 and resp.get_json()["code"] == "last_admin"


def test_characters_the_database_can_not_store_are_a_400(client, admin):
    def send(method, path, body):
        # json.dumps 會把這些字元寫成 \\u 開頭的代號,和瀏覽器送出來的一樣。
        return getattr(client, method)(path, headers=admin, data=json.dumps(body), content_type="application/json")

    for bad in ("\x00", "\ud83d"):
        for email, name in ((f"a{bad}b@example.com", "新的人"), ("new@example.com", f"新{bad}人")):
            assert send("post", "/api/v1/admin/members", {"email": email, "display_name": name}).status_code == 400
        assert send("put", "/api/v1/admin/app-versions/android", {"force_reason": f"原因{bad}"}).status_code == 400
