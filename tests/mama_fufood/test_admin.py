"""管理後台:登入、公用資料的編輯與發布、快取、管理員名單。"""

from __future__ import annotations

import pytest

from tests.mama_fufood.conftest import admin_headers, load_seed, pass_headers



def _check(client, food_version):
    return client.post("/api/v1/check", headers=pass_headers(), json={
        "app_version": "1.0.0",
        "datasets": {"food_list": {"version": food_version, "formats": [1]}},
    }).get_json()


def test_non_admin_login_is_refused_and_nothing_is_stored(client, db):
    resp = client.post("/api/admin/login", json={"credential": "tok:x:someone@example.com"})
    assert resp.status_code == 403
    import psycopg
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


def test_invalid_credential(client, db):
    assert client.post("/api/admin/login", json={"credential": "garbage"}).status_code == 401


def test_admin_routes_need_a_session(client, db):
    assert client.get("/api/admin/overview").status_code == 401
    assert client.get("/api/admin/overview", headers={"Authorization": "Bearer " + "0" * 64}).status_code == 401


def test_overview_after_seed(client, admin_token):
    data = client.get("/api/admin/overview", headers=admin_headers(admin_token)).get_json()
    assert len(data["draft"]["groups"]) == 11
    assert len(data["draft"]["foods"]) == 105
    assert data["releases"]["food_list"]["has_changes"] is False
    assert data["releases"]["units"]["version"] == load_seed("units")["version"]


def test_publish_flow_updates_the_app(client, admin_token):
    h = admin_headers(admin_token)
    seed_version = load_seed("food_list")["version"]
    resp = client.post("/api/admin/foods", headers=h, json={"group_id": 7, "name": "百香果", "emoji": "🍈"})
    assert resp.status_code == 201, resp.get_json()
    new_id = resp.get_json()["id"]
    assert new_id == 106, "新的 ID 要接在種子資料後面"

    # 還沒發布:App 拿到的還是舊的。
    assert _check(client, seed_version)["datasets"]["food_list"]["status"] == "up_to_date"

    resp = client.post("/api/admin/publish/food_list", headers=h)
    assert resp.status_code == 200, resp.get_json()
    version = resp.get_json()["version"]
    assert version > seed_version and resp.get_json()["cache_reloaded"] is True

    result = _check(client, seed_version)["datasets"]["food_list"]
    assert result["status"] == "updated" and result["version"] == version
    assert any(f["id"] == new_id and f["name"] == "百香果" for f in result["content"]["foods"])

    # 沒有修改就不能再發布。
    assert client.post("/api/admin/publish/food_list", headers=h).status_code == 400


def test_food_names_are_at_most_three_characters(client, admin_token):
    resp = client.post("/api/admin/foods", headers=admin_headers(admin_token),
                       json={"group_id": 1, "name": "四個字的", "emoji": "🍚"})
    assert resp.status_code == 400
    assert "3 個字" in resp.get_json()["error"]


def test_emoji_must_be_exactly_one(client, admin_token):
    resp = client.post("/api/admin/foods", headers=admin_headers(admin_token),
                       json={"group_id": 1, "name": "米", "emoji": "🍚🍚"})
    assert resp.status_code == 400


def test_published_items_cannot_be_deleted_only_disabled(client, admin_token):
    h = admin_headers(admin_token)
    assert client.delete("/api/admin/foods/1", headers=h).status_code == 400
    assert client.patch("/api/admin/foods/1", headers=h, json={"disabled": True}).status_code == 200
    draft = client.get("/api/admin/overview", headers=h).get_json()["draft"]
    assert next(f for f in draft["foods"] if f["id"] == 1)["disabled"] is True


def test_unpublished_draft_can_be_deleted_and_its_id_is_never_reused(client, admin_token):
    h = admin_headers(admin_token)
    first = client.post("/api/admin/foods", headers=h, json={"group_id": 1, "name": "米", "emoji": "🍚"}).get_json()
    assert client.delete(f"/api/admin/foods/{first['id']}", headers=h).status_code == 200
    second = client.post("/api/admin/foods", headers=h, json={"group_id": 1, "name": "米", "emoji": "🍚"}).get_json()
    assert second["id"] == first["id"] + 1


def test_patch_ignores_fields_outside_the_whitelist(client, admin_token):
    """寫入只取白名單欄位。"""
    h = admin_headers(admin_token)
    resp = client.patch("/api/admin/foods/2", headers=h, json={"id": 999, "published": False, "name": "粥"})
    assert resp.status_code == 200
    draft = client.get("/api/admin/overview", headers=h).get_json()["draft"]
    food = next(f for f in draft["foods"] if f["id"] == 2)
    assert food["name"] == "粥" and food["published"] is True
    assert not any(f["id"] == 999 for f in draft["foods"])


def test_units_always_have_exactly_one_enabled_default(client, admin_token):
    h = admin_headers(admin_token)
    assert client.patch("/api/admin/units/1", headers=h, json={"default": False}).status_code == 400
    assert client.patch("/api/admin/units/1", headers=h, json={"disabled": True}).status_code == 400
    assert client.patch("/api/admin/units/2", headers=h, json={"default": True}).status_code == 200
    units = client.get("/api/admin/overview", headers=h).get_json()["draft"]["units"]
    assert [u["id"] for u in units if u["default"]] == [2]
    assert client.delete("/api/admin/units/2", headers=h).status_code == 400
    assert client.post("/api/admin/publish/units", headers=h).status_code == 200


def test_cache_status_and_reload(client, admin_token):
    h = admin_headers(admin_token)
    assert client.post("/api/admin/cache/reload", headers=h).get_json()["loaded"] is True
    data = client.get("/api/admin/overview", headers=h).get_json()
    assert data["cache_consistent"] is True


def test_admin_whitelist(client, admin_token):
    h = admin_headers(admin_token)
    assert client.post("/api/admin/admins", headers=h, json={"email": "Second@Example.com", "note": "第二位管理員"}).status_code == 201
    second = client.post("/api/admin/login", json={"credential": "tok:s:second@example.com"})
    assert second.status_code == 200
    second_token = second.get_json()["token"]
    assert client.get("/api/admin/me", headers=admin_headers(second_token)).get_json()["email"] == "second@example.com"
    assert client.delete("/api/admin/admins/second@example.com", headers=h).status_code == 200
    assert client.get("/api/admin/me", headers=admin_headers(second_token)).status_code == 401
    assert client.delete("/api/admin/admins/admin@example.com", headers=h).status_code == 400


def test_the_first_admin_is_not_added_again_and_never_offered_for_removal(client, admin_token):
    from apps.mama_fufood import db as app_db

    h = admin_headers(admin_token)
    resp = client.post("/api/admin/admins", headers=h, json={"email": "Admin@example.com"})
    assert resp.status_code == 400 and "已經是" in resp.get_json()["error"]
    # 設成第一位管理員之前就已經在名單裡。
    with app_db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO admins (email) VALUES ('admin@example.com')")
    listed = client.get("/api/admin/admins", headers=h).get_json()["admins"]
    assert [(a["email"], a["fixed"]) for a in listed] == [("admin@example.com", True)]


def test_formats_are_written_from_code(client, admin_token):
    rows = client.get("/api/admin/formats", headers=admin_headers(admin_token)).get_json()["formats"]
    by_version = {r["format_version"]: r for r in rows}
    assert set(by_version) == {0, 1}, "只有程式裡定義的格式;程式裡沒有的要清掉"
    assert by_version[1]["status"] == "current" and by_version[1]["min_app_version"] == "1.0.0"
    assert by_version[0]["status"] == "supported" and by_version[0]["min_app_version"] == "0.1.0"


@pytest.mark.parametrize("method, path, body", [
    ("post", "/api/admin/groups", {"name": "分\u0000組", "emoji": "🍚"}),
    ("post", "/api/admin/foods", {"group_id": 1, "name": "米\u0000", "emoji": "🍚"}),
    ("patch", "/api/admin/foods/2", {"name": "粥\u0000"}),
    ("post", "/api/admin/units", {"name": "\u0000"}),
    ("put", "/api/admin/app-config", {"force_reason": "原因\u0000"}),
    ("post", "/api/admin/admins", {"email": "a\u0000b@example.com"}),
    ("post", "/api/admin/admins", {"email": "c@example.com", "note": "家\u0000人"}),
    ("post", "/api/admin/feedback/delete-by-email", {"email": "a\u0000b@example.com"}),
])
def test_admin_text_the_database_cannot_store_is_a_bad_request(client, admin_token, method, path, body):
    """後台的文字欄位帶 NUL:回 400,不是 500。"""
    resp = getattr(client, method)(path, headers=admin_headers(admin_token), json=body)
    assert resp.status_code == 400, resp.get_json()


def test_admin_lone_surrogates_note_path_and_filters_are_bad_requests(client, admin_token):
    import json
    import uuid
    h = admin_headers(admin_token)
    # 落單的代理字元要用標準的 json.dumps 才送得出去。
    raw = json.dumps({"group_id": 1, "name": "米\ud800", "emoji": "🍚"}).encode("ascii")
    assert client.post("/api/admin/foods", headers=h, data=raw, content_type="application/json").status_code == 400
    # 意見回饋的處理備註。
    fid = str(uuid.uuid4())
    assert client.post("/api/v1/feedback", headers=pass_headers(), json={
        "id": fid, "kind": "suggestion", "description": "好用", "device_time": "2026-11-21T10:00:00+08:00",
        "install_id": str(uuid.uuid4()), "app_version": "2.0.1", "build_number": "2001",
        "device_model": "SM-G991B", "os_version": "Android 14 (API 34)", "snapshot": {}}).status_code == 201
    assert client.patch(f"/api/admin/feedback/{fid}", headers=h, json={"admin_note": "已\u0000回覆"}).status_code == 400
    # 網址裡的 Email 與意見回饋的篩選條件。
    assert client.delete("/api/admin/admins/a%00b@example.com", headers=h).status_code == 400
    assert client.get("/api/admin/feedback?device_model=SM%00", headers=h).status_code == 400
    # 正常的值照常可以用。
    assert client.get("/api/admin/feedback?device_model=SM-G991B", headers=h).get_json()["total"] == 1


def test_logout(client, admin_token):
    h = admin_headers(admin_token)
    assert client.post("/api/admin/logout", headers=h).status_code == 200
    assert client.get("/api/admin/me", headers=h).status_code == 401


def test_admin_session_ends_180_days_after_sign_in_even_when_in_use(client, admin_token):
    from apps.mama_fufood import auth, config
    from apps.mama_fufood import db as app_db

    assert config.get().session_max_days == 180
    h = admin_headers(admin_token)
    with app_db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE sessions SET created_at = now() - interval '179 days', last_seen_at = now()")
    auth.admin.forget_all()
    assert client.get("/api/admin/me", headers=h).status_code == 200
    with app_db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE sessions SET created_at = now() - interval '181 days', last_seen_at = now()")
    auth.admin.forget_all()
    assert client.get("/api/admin/me", headers=h).status_code == 401


def test_system_page_sees_a_stale_app_config_in_the_cache(client, admin_token, monkeypatch):
    from apps.mama_fufood import cache

    h = admin_headers(admin_token)
    assert client.put("/api/admin/app-config", json={"force_reason": "一"}, headers=h).status_code == 200
    assert client.get("/api/admin/overview", headers=h).get_json()["cache_consistent"] is True
    reload = cache.public.reload

    def down():
        raise RuntimeError("down")

    monkeypatch.setattr(cache.public, "reload", down)
    assert client.put("/api/admin/app-config", json={"force_reason": "二"}, headers=h).status_code == 200
    overview = client.get("/api/admin/overview", headers=h).get_json()
    assert overview["cache_consistent"] is False, "資料集版本一致,但 App 版本設定不一致"
    assert overview["cache"]["app_config_updated_at"] != overview["app_config_updated_at"]
    monkeypatch.setattr(cache.public, "reload", reload)
    assert client.post("/api/admin/cache/reload", headers=h).status_code == 200
    assert client.get("/api/admin/overview", headers=h).get_json()["cache_consistent"] is True


def test_a_failed_cache_reload_is_reported_not_taken_for_a_failed_save(client, admin_token, monkeypatch):
    """App 版本設定已經寫進資料庫,只是快取沒更新:不能當成儲存失敗,要回報出去讓後台提醒。"""
    from apps.mama_fufood import cache

    h = admin_headers(admin_token)
    assert client.put("/api/admin/app-config", json={"force_reason": "一"}, headers=h).get_json()["cache_reloaded"] is True
    reload = cache.public.reload

    def down():
        raise RuntimeError("down")

    monkeypatch.setattr(cache.public, "reload", down)
    saved = client.put("/api/admin/app-config", json={"min_app_version": "9.0.0", "force_reason": "二"}, headers=h)
    assert saved.status_code == 200
    assert saved.get_json()["force_reason"] == "二" and saved.get_json()["cache_reloaded"] is False
    body = {"app_version": "1.0.0", "platform": "android", "datasets": {"food_list": {"version": None, "formats": [1]}}}
    assert client.post("/api/v1/check", json=body, headers=pass_headers()).get_json()["force_update"] is False, \
        "快取還是舊的"
    monkeypatch.setattr(cache.public, "reload", reload)
    assert client.post("/api/admin/cache/reload", headers=h).status_code == 200
    assert client.post("/api/v1/check", json=body, headers=pass_headers()).get_json()["force_update"] is True


# ── 發布與刪除草稿不能交錯 ──

def _in_thread(fn):
    """在另一條執行緒跑 fn;回傳一個函式,等它結束並拿回結果或例外。"""
    import threading
    import time

    out = {}

    def run():
        try:
            out["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc

    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.5)  # 夠它走到另一個交易握著的鎖
    assert t.is_alive(), "應該在等另一個交易的鎖"

    def wait():
        t.join(10)
        return out

    return wait


def _draft_food(client, admin_token, name="新菜") -> int:
    h = admin_headers(admin_token)
    group = client.get("/api/admin/overview", headers=h).get_json()["draft"]["groups"][0]["id"]
    resp = client.post("/api/admin/foods", json={"group_id": group, "name": name, "emoji": "🥕"}, headers=h)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["id"]


def test_deleting_a_draft_while_it_is_being_published_deletes_nothing(client, admin_token):
    """兩位管理員:一位發布,一位同時刪掉同一個(到那時還沒發布的)食材。"""
    import psycopg

    from apps.mama_fufood import datasets
    from tests.conftest import TEST_DATABASE_URL

    food_id = _draft_food(client, admin_token)
    with psycopg.connect(TEST_DATABASE_URL) as publisher, publisher.cursor() as cur:
        datasets.publish(cur, "food_list", "admin@example.com")      # 還沒 commit

        def delete():
            with psycopg.connect(TEST_DATABASE_URL) as deleter, deleter.cursor() as dcur:
                datasets.delete_food(dcur, food_id)

        wait = _in_thread(delete)
        publisher.commit()
    out = wait()
    assert isinstance(out.get("error"), datasets.EditError), "先發布了:不能再刪"
    foods = client.get("/api/admin/overview", headers=admin_headers(admin_token)).get_json()["draft"]["foods"]
    assert food_id in [f["id"] for f in foods]


def test_publishing_while_a_draft_is_being_deleted_leaves_it_out(client, admin_token):
    import psycopg

    from apps.mama_fufood import datasets
    from tests.conftest import TEST_DATABASE_URL

    gone = _draft_food(client, admin_token, "刪掉")
    kept = _draft_food(client, admin_token, "留下")
    with psycopg.connect(TEST_DATABASE_URL) as deleter, deleter.cursor() as cur:
        datasets.delete_food(cur, gone)                                # 還沒 commit

        def publish():
            with psycopg.connect(TEST_DATABASE_URL) as publisher, publisher.cursor() as pcur:
                return datasets.publish(pcur, "food_list", "admin@example.com")

        wait = _in_thread(publish)
        deleter.commit()
    out = wait()
    assert "error" not in out, out
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        content = datasets.latest(conn.cursor(), "food_list")["content"]
    ids = [f["id"] for f in content["foods"]]
    assert kept in ids and gone not in ids, "新版本不會列出已經刪掉的食材"


def test_a_food_added_while_the_list_is_being_published_is_not_marked_published(client, admin_token):
    """發布讀完草稿之後,另一位管理員才新增的食材不在那個版本裡:不算發布過,還能刪除。"""
    import psycopg

    from apps.mama_fufood import datasets
    from tests.conftest import TEST_DATABASE_URL

    _draft_food(client, admin_token, "先加")

    def publish():
        with psycopg.connect(TEST_DATABASE_URL) as publisher, publisher.cursor() as cur:
            return datasets.publish(cur, "food_list", "admin@example.com")

    with psycopg.connect(TEST_DATABASE_URL) as other:
        other.execute("LOCK TABLE dataset_releases IN SHARE MODE")     # 發布停在寫入新版本之前
        wait = _in_thread(publish)
        late = _draft_food(client, admin_token, "後加")
        other.commit()
    assert "error" not in wait()
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        content = datasets.latest(conn.cursor(), "food_list")["content"]
    assert late not in [f["id"] for f in content["foods"]]
    assert client.delete(f"/api/admin/foods/{late}", headers=admin_headers(admin_token)).status_code == 200


@pytest.mark.parametrize("unit, change, refused, default", [
    (3, {"default": True}, None, 3),                             # 兩位各設一個:後面那個
    (2, {"disabled": True}, "預設單位不能停用", 2),
])
def test_two_admins_changing_units_leave_one_default_that_is_in_use(client, admin_token, unit, change, refused, default):
    import psycopg

    from apps.mama_fufood import datasets
    from tests.conftest import TEST_DATABASE_URL

    def other_admin():
        with psycopg.connect(TEST_DATABASE_URL) as second, second.cursor() as scur:
            datasets.update_unit(scur, unit, change)

    with psycopg.connect(TEST_DATABASE_URL) as first, first.cursor() as cur:
        datasets.update_unit(cur, 2, {"default": True})                # 還沒 commit
        wait = _in_thread(other_admin)
        first.commit()
    error = wait().get("error")
    assert refused in str(error) if refused else error is None
    units = client.get("/api/admin/overview", headers=admin_headers(admin_token)).get_json()["draft"]["units"]
    assert [(u["id"], u["disabled"]) for u in units if u["default"]] == [(default, False)]


# ── 新增食材與刪除分組交錯:409,不是 500 ──

def _empty_group(client, admin_token) -> int:
    resp = client.post("/api/admin/groups", json={"name": "新組", "emoji": "🥦"}, headers=admin_headers(admin_token))
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["id"]


def test_adding_a_food_while_its_group_is_being_deleted_is_409(client, admin_token):
    import psycopg

    from apps.mama_fufood import datasets
    from tests.conftest import TEST_DATABASE_URL

    group = _empty_group(client, admin_token)
    with psycopg.connect(TEST_DATABASE_URL) as deleter, deleter.cursor() as cur:
        datasets.delete_group(cur, group)                              # 還沒 commit

        def add_food():
            return client.post("/api/admin/foods", json={"group_id": group, "name": "新菜", "emoji": "🥕"},
                               headers=admin_headers(admin_token))

        wait = _in_thread(add_food)
        deleter.commit()
    resp = wait()["value"]
    assert resp.status_code == 409 and resp.get_json()["code"] == "conflict", resp.get_json()
    assert "重新整理" in resp.get_json()["error"]


def test_deleting_a_group_while_a_food_is_being_added_to_it_is_409(client, admin_token):
    import psycopg

    from apps.mama_fufood import datasets
    from tests.conftest import TEST_DATABASE_URL

    group = _empty_group(client, admin_token)
    with psycopg.connect(TEST_DATABASE_URL) as adder, adder.cursor() as cur:
        datasets.create_food(cur, {"group_id": group, "name": "新菜", "emoji": "🥕"})   # 還沒 commit

        def delete_group():
            return client.delete(f"/api/admin/groups/{group}", headers=admin_headers(admin_token))

        wait = _in_thread(delete_group)
        adder.commit()
    resp = wait()["value"]
    assert resp.status_code == 409 and resp.get_json()["code"] == "conflict", resp.get_json()
    foods = client.get("/api/admin/overview", headers=admin_headers(admin_token)).get_json()["draft"]["foods"]
    assert any(f["group_id"] == group for f in foods), "食材留著,分組也還在"


# ── Two people changing the same thing ──

def test_a_save_leaves_what_someone_else_changed_since_the_page_was_drawn(client, admin_token):
    admin = admin_headers(admin_token)

    def save(**body):
        return client.put("/api/admin/app-config", json=body, headers=admin)

    before = client.get("/api/admin/app-config", headers=admin).get_json()
    assert save(min_app_version="2.0.0", was={"min_app_version": before["min_app_version"]}).status_code == 200
    # Another page, drawn before that: it changes the notification text only.
    other = save(dataset_notice="週末維護", was={"dataset_notice": before["dataset_notice"]})
    assert other.status_code == 200 and other.get_json()["min_app_version"] == "2.0.0"
    # A third one has changed the same field.
    refused = save(dataset_notice="不維護了", force_reason="原因", was={"dataset_notice": "", "force_reason": ""})
    assert refused.status_code == 409 and refused.get_json()["code"] == "conflict"
    assert "「通知文字」" in refused.get_json()["error"]
    now = client.get("/api/admin/app-config", headers=admin).get_json()
    assert (now["dataset_notice"], now["force_reason"]) == ("週末維護", before["force_reason"]), "nothing of a refused save is kept"
    assert save(dataset_notice="沒有附上原本的內容").status_code == 200
    too_long = save(dataset_notice="字" * 201)
    assert too_long.status_code == 400 and "「通知文字」" in too_long.get_json()["error"], "the name on the page, not the key"
    assert save(dataset_notice="x", was="y").status_code == 400
