"""回報位置與心跳、全家地圖、軌跡。"""

from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from tests.find_my_family.conftest import add_member, auth, login, now_ms, point

STEP = 0.001  # 約 111 公尺


def _upload(client, headers, points, source="android"):
    return client.post("/api/v1/locations", headers=headers, json={"source": source, "points": points})


def _count(db, member_id=None):
    with psycopg.connect(db) as conn:
        if member_id is None:
            return conn.execute("SELECT count(*) FROM locations").fetchone()[0]
        return conn.execute("SELECT count(*) FROM locations WHERE user_id = %s", (member_id,)).fetchone()[0]


@pytest.fixture
def no_database(monkeypatch):
    from apps.find_my_family import db as app_db

    def boom():
        raise AssertionError("must not touch the database")

    monkeypatch.setattr(app_db, "connection", boom)


def test_upload_and_resend_is_idempotent(client, mom, db):
    member_id, h = mom
    pts = [point(25.0, 121.5, 10), point(25.0 + STEP, 121.5, 5)]
    body = _upload(client, h, pts).get_json()
    assert body == {"stored": 2, "duplicate": 0, "ignored": 0, "rejected": 0}
    body = _upload(client, h, pts).get_json()
    assert body["stored"] == 0 and body["duplicate"] == 2
    assert _count(db, member_id) == 2


def test_bad_points_are_rejected(client, mom, db):
    _, h = mom
    pts = [
        {"lat": 91, "lng": 121.5, "recorded_at_ms": now_ms()},
        {"lat": 25, "lng": "x", "recorded_at_ms": now_ms()},
        {"lat": 25, "lng": 121.5, "recorded_at_ms": now_ms() + 3_600_000},  # 未來
        point(25.0, 121.5, minutes_ago=25 * 60),  # 超過 24 小時
        {"lat": True, "lng": 121.5, "recorded_at_ms": now_ms()},
        point(25.0, 121.5, accuracy=99999),
    ]
    body = _upload(client, h, pts).get_json()
    assert body["stored"] == 0 and body["rejected"] == 6


def test_impossible_speed_is_rejected(client, mom, db):
    _, h = mom
    # 一分鐘移動 1 度(約 111 公里):定位錯誤。
    body = _upload(client, h, [point(25.0, 121.5, 2), point(26.0, 121.5, 1)]).get_json()
    assert body["stored"] == 1 and body["rejected"] == 1


def test_request_shape(client, mom, db):
    _, h = mom
    assert client.post("/api/v1/locations", headers=h, json={"points": [point(25, 121)]}).status_code == 400
    assert client.post("/api/v1/locations", headers=h, json={"source": "android", "points": []}).status_code == 400
    too_many = [point(25.0, 121.5, i / 100) for i in range(501)]
    assert _upload(client, h, too_many).status_code == 413


def test_web_points_are_ignored_while_the_phone_reports(client, mom, db):
    member_id, h = mom
    _upload(client, h, [point(25.0, 121.5, 1)])
    body = _upload(client, h, [point(25.05, 121.5, 0)], source="web").get_json()
    assert body["ignored"] == 1 and body["stored"] == 0
    assert _count(db, member_id) == 1


def test_web_points_are_kept_without_a_phone(client, mom, db):
    member_id, h = mom
    body = _upload(client, h, [point(25.0, 121.5, 0)], source="web").get_json()
    assert body["stored"] == 1


def test_heartbeat_and_map_do_not_touch_the_database(client, mom, db, no_database):
    _, h = mom
    assert client.post("/api/v1/heartbeat", headers=h, json={"source": "android"}).get_json() == {"ok": True}
    body = client.get("/api/v1/family", headers=h).get_json()
    me = [m for m in body["members"] if m["is_me"]][0]
    assert me["status"] == "online" and me["display_name"] == "媽媽" and me["color"] == "#3366cc"


def test_family_map(client, admin, mom, db):
    member_id, h = mom
    _upload(client, h, [point(25.0, 121.5, 60), point(25.0 + STEP, 121.5, 30), point(25.0 + STEP, 121.5001, 20)])
    body = client.get("/api/v1/family", headers=h).get_json()
    mom_row = [m for m in body["members"] if m["id"] == member_id][0]
    assert mom_row["location"]["lat"] == pytest.approx(25.0 + STEP)
    assert 100 < mom_row["distance_24h_m"] < 130
    # 從 30 分鐘前那一點開始待在同一個地方。
    assert abs(mom_row["stay_since_ms"] - (now_ms() - 30 * 60_000)) < 5000
    # 管理員還沒回報過任何東西:失去聯絡。
    admin_row = [m for m in body["members"] if m["id"] != member_id][0]
    assert admin_row["status"] == "lost" and admin_row["location"] is None


def test_trail_and_stays(client, mom, db):
    member_id, h = mom
    _upload(client, h, [point(25.0, 121.5, 120), point(25.0 + 3 * STEP, 121.5, 60), point(25.0 + 6 * STEP, 121.5, 55)])
    body = client.get(f"/api/v1/trail/{member_id}", headers=h).get_json()
    assert len(body["points"]) == 3
    assert [s["minutes"] for s in body["stays"]] == [60, 55]
    assert body["stays"][1]["ongoing"] is True
    assert client.get("/api/v1/trail/99999", headers=h).status_code == 404


def test_every_member_can_see_every_trail(client, admin, mom, db):
    member_id, _ = mom
    assert client.get(f"/api/v1/trail/{member_id}", headers=admin).status_code == 200


def test_old_points_are_pruned_only_for_active_members(client, admin, mom, db):
    member_id, h = mom
    kid_id = add_member(client, admin, "kid@example.com", "小孩")
    old = datetime.now(timezone.utc) - timedelta(hours=30)
    with psycopg.connect(db) as conn:
        for uid in (member_id, kid_id):
            conn.execute("INSERT INTO locations (user_id, lat, lng, recorded_at, source) VALUES (%s, 25, 121, %s, 'android')",
                         (uid, old))
    client.patch(f"/api/v1/admin/members/{kid_id}", headers=admin, json={"status": "removed"})
    _upload(client, h, [point(25.0, 121.5, 0)])
    assert _count(db, member_id) == 1, "使用中成員超過 24 小時的點要刪掉"
    assert _count(db, kid_id) == 1, "移出成員的點要保留"


def test_state_is_rebuilt_from_the_database_after_restart(client, mom, db):
    from apps.find_my_family.state import family

    member_id, h = mom
    _upload(client, h, [point(25.0, 121.5, 3)])
    family.reset_for_tests()
    body = client.get("/api/v1/family", headers=h).get_json()
    row = [m for m in body["members"] if m["id"] == member_id][0]
    assert row["location"] is not None and row["status"] == "online"


def _limit_points(monkeypatch, limit):
    from apps.find_my_family import config

    monkeypatch.setattr(config, "_current", config.FindMyFamilyConfig(
        **{**config.get().__dict__, "max_stored_points": limit}))


def test_each_member_has_a_limit_of_stored_points(client, admin, mom, db, monkeypatch):
    from apps.find_my_family.state import family

    member_id, h = mom
    _limit_points(monkeypatch, 5)
    assert _upload(client, h, [point(25.0, 121.5, 10 - i) for i in range(4)]).get_json()["stored"] == 4
    resp = _upload(client, h, [point(25.0, 121.5, 2), point(25.0, 121.5, 1)])
    # 429:App 會把點留著晚點再送;其他 4xx 會讓它丟掉整批。
    assert resp.status_code == 429 and resp.get_json()["code"] == "stored_points_limit"
    assert _count(db, member_id) == 4, "整批都不收,不能收一半"
    assert _upload(client, h, [point(25.0, 121.5, 1)]).get_json()["stored"] == 1
    assert _upload(client, h, [point(25.0, 121.5, 0)]).status_code == 429
    # 重啟不會重新計算;其他人不受影響。
    family.reset_for_tests()
    assert _upload(client, h, [point(25.0, 121.5, 0)]).status_code == 429
    assert _upload(client, admin, [point(25.0, 121.5, 0)]).get_json()["stored"] == 1


def test_loading_keeps_only_the_newest_points_of_each_member(client, admin, mom, db, monkeypatch):
    from apps.find_my_family.state import family

    member_id, h = mom
    now = datetime.now(timezone.utc)
    with psycopg.connect(db) as conn:
        for i in range(8):
            conn.execute("INSERT INTO locations (user_id, lat, lng, recorded_at, source) VALUES (%s, %s, 121, %s, 'android')",
                         (member_id, 20 + i, now - timedelta(minutes=80 - i * 10)))
    _limit_points(monkeypatch, 3)
    family.reset_for_tests()
    points = client.get(f"/api/v1/trail/{member_id}", headers=h).get_json()["points"]
    assert [p["lat"] for p in points] == [25, 26, 27]


def test_a_batch_is_written_in_one_statement(client, mom, db):
    from apps.find_my_family import db as app_db

    member_id, _ = mom
    at = datetime.now(timezone.utc)
    pts = [{"lat": 25.0 + i, "lng": 121.5, "accuracy_m": None if i % 2 else 7.5, "source": "android",
            "recorded_at": at - timedelta(minutes=i)} for i in range(3)]
    with app_db.connection() as conn:
        with conn.cursor() as cur:
            assert app_db.insert_points(cur, member_id, pts[:1]) == pts[:1]
            # 已經有的、同一批裡重複的,都不算新寫入。
            assert app_db.insert_points(cur, member_id, [*pts, pts[2]]) == pts[1:]
    with psycopg.connect(db) as conn:
        rows = conn.execute("SELECT lat, accuracy_m FROM locations ORDER BY lat").fetchall()
    assert rows == [(25.0, 7.5), (26.0, None), (27.0, 7.5)]


def test_rate_limit(client, mom, db, monkeypatch):
    from apps.find_my_family import auth, config

    _, h = mom
    auth.limiter.clear()
    monkeypatch.setattr(config, "_current", config.FindMyFamilyConfig(
        **{**config.get().__dict__, "requests_per_minute": 3}))
    codes = [client.post("/api/v1/heartbeat", headers=h, json={"source": "android"}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_background_load_backs_off_up_to_the_cap(monkeypatch):
    """資料庫一直連不上時,背景重試越來越久才一次,最長 30 分鐘。"""
    from apps.find_my_family import state as state_module

    fs = state_module.FamilyState()
    calls = {"n": 0}

    def down_then_up():
        calls["n"] += 1
        if calls["n"] <= 9:
            raise RuntimeError("db unreachable")
        fs.loaded = True

    waits = []
    monkeypatch.setattr(fs, "_load", down_then_up)
    monkeypatch.setattr(state_module.time, "sleep", waits.append)
    fs._retry_until_loaded()
    assert waits == [30, 60, 120, 240, 480, 960, 1800, 1800, 1800]
    assert fs.loaded


def test_background_load_stops_once_a_request_loaded_it(monkeypatch):
    from apps.find_my_family import state as state_module

    fs = state_module.FamilyState()

    def down():
        raise RuntimeError("db unreachable")

    waits = []

    def sleep(seconds):
        waits.append(seconds)
        fs.loaded = True  # 等待期間,一個請求的 ensure_loaded 已經載入成功

    monkeypatch.setattr(fs, "_load", down)
    monkeypatch.setattr(state_module.time, "sleep", sleep)
    fs._retry_until_loaded()
    assert waits == [30]


def test_ready_never_says_when_someone_last_moved(client, mom):
    """/ready needs no sign-in; a time in it (the last database connection) would tell anyone polling it
    when a family member last moved, because a new location point is what makes the app connect."""
    _, headers = mom
    assert _upload(client, headers, [point(25.0, 121.5)]).status_code < 300
    resp = client.get("/ready")
    assert resp.status_code == 200
    assert not re.search(r'"\w*(_at|last_ok)"\s*:', resp.get_data(as_text=True))


@pytest.mark.parametrize("field", ["lat", "lng", "accuracy_m", "recorded_at_ms"])
def test_numbers_too_large_to_convert_reject_only_that_point(client, mom, db, field):
    _, h = mom
    for value in (10 ** 400, -10 ** 400, float("inf"), float("nan")):
        body = _upload(client, h, [{**point(25.0, 121.5, 1), field: value}]).get_json()
        assert body == {"stored": 0, "duplicate": 0, "ignored": 0, "rejected": 1}, value


def test_a_point_that_arrives_while_the_list_is_reloading_is_kept_exactly_once(client, mom, db, monkeypatch):
    from apps.find_my_family import db as app_db
    from apps.find_my_family.state import family

    member_id, h = mom
    _upload(client, h, [point(25.0, 121.5, 10)])
    real = app_db.recent_points

    def upload_after_reading(*args):
        rows = real(*args)
        monkeypatch.setattr(app_db, "recent_points", real)
        assert _upload(client, h, [point(25.0 + STEP, 121.5)]).get_json()["stored"] == 1
        return rows

    monkeypatch.setattr(app_db, "recent_points", upload_after_reading)
    family.reload()
    points = family.points(member_id)
    assert [p["lat"] for p in points] == [25.0, 25.0 + STEP]
    # 反過來:點已經寫進資料庫,重新載入先讀到了,上傳的那一邊才要加進記憶體。
    family.add_points(member_id, [dict(points[-1])])
    assert len(family.points(member_id)) == 2


def _later(monkeypatch, hours):
    from shared import timeutil

    ahead = datetime.now(timezone.utc) + timedelta(hours=hours)
    monkeypatch.setattr(timeutil, "now", lambda: ahead)
    return int(ahead.timestamp() * 1000)


def test_someone_who_has_not_moved_for_over_a_day_is_still_on_the_map(client, admin, mom, db, monkeypatch):
    from apps.find_my_family.state import family

    member_id, h = mom
    at = point(25.0, 121.5)
    _upload(client, h, [point(25.0 - STEP, 121.5, 60), at])
    now = _later(monkeypatch, 30)

    def look():
        client.post("/api/v1/heartbeat", headers=h, json={"source": "android"})
        row = [m for m in client.get("/api/v1/family", headers=h).get_json()["members"] if m["id"] == member_id][0]
        assert row["status"] == "online" and row["location"]["recorded_at_ms"] == row["stay_since_ms"] == at["recorded_at_ms"]
        trail = client.get(f"/api/v1/trail/{member_id}", headers=h).get_json()
        assert trail["points"] == [] and trail["still_at"]["lat"] == 25.0

    look()
    # 別人送了新的點:只剩最後在的地方,重新啟動之後也還在。
    _upload(client, admin, [{"lat": 23.0, "lng": 120.0, "recorded_at_ms": now}])
    assert _count(db, member_id) == 1
    family.reset_for_tests()
    look()
    # 手機也連不上之後,就不知道他是不是還在那裡;地圖上留著最後的位置。
    _later(monkeypatch, 32)
    assert client.get(f"/api/v1/trail/{member_id}", headers=h).get_json()["still_at"] is None
    row = [m for m in client.get("/api/v1/family", headers=h).get_json()["members"] if m["id"] == member_id][0]
    assert row["status"] == "lost" and row["location"]["lat"] == 25.0


def test_points_on_their_way_when_the_member_is_removed_are_not_stored(client, mom, db, monkeypatch):
    from apps.find_my_family import db as app_db

    member_id, h = mom
    real = app_db.connection

    @contextmanager
    def removed_just_before():
        with psycopg.connect(db) as conn:
            conn.execute("UPDATE users SET status = 'removed', removed_at = now() WHERE id = %s", (member_id,))
        with real() as conn:
            yield conn

    monkeypatch.setattr(app_db, "connection", removed_just_before)
    resp = _upload(client, h, [point(25.0, 121.5)])
    assert resp.status_code == 403 and resp.get_json()["code"] == "removed"
    assert _count(db, member_id) == 0


def test_the_website_is_asked_for_its_location_once_the_phone_goes_quiet(client, mom, db, monkeypatch):
    _, h = mom

    def asked(source="web"):
        return client.post("/api/v1/heartbeat", headers=h, json={"source": source}).get_json().get("send_location")

    assert asked() is True, "還沒有任何位置"
    _upload(client, h, [point(25.0, 121.5)])
    assert asked() is False, "手機正在回報"
    assert asked("android") is None
    now = _later(monkeypatch, 1)
    assert asked() is True
    _upload(client, h, [{"lat": 25.0, "lng": 121.5, "recorded_at_ms": now}], source="web")
    assert asked() is False, "最後的位置已經是網頁送的"
