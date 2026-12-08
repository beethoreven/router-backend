"""地點快取：從資料庫載入什麼、每天的背景重新載入、半徑查詢與假日判斷。"""

from __future__ import annotations

import time
from datetime import date, timedelta
from types import MappingProxyType

from psycopg.types.json import Jsonb


def _insert_place(cur, source_id, name, *, lat=25.03, lng=121.56, active=True, family=None,
                  category="park", facts=None, source="tourism"):
    cur.execute(
        """INSERT INTO places (source, source_id, name, lat, lng, active, family_place, category, facts,
                               description)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'long text that stays out of the cache')""",
        (source, source_id, name, lat, lng, active, family, category, Jsonb(facts or {})))


def test_schema_can_be_created_twice(db_config):
    from apps.way_for_fun import db

    with db.connection() as conn:
        with conn.cursor() as cur:
            db._create_tables(cur)
            db._create_tables(cur)
            cur.execute("SELECT count(*) FROM places")
            assert cur.fetchone()[0] == 0


def test_cache_holds_active_family_places_without_long_text(db_config):
    from apps.way_for_fun import cache, db
    from shared import timeutil

    with db.connection() as conn:
        with conn.cursor() as cur:
            _insert_place(cur, "a", "公園甲", facts={"hours": {"text": "全天開放"}})
            _insert_place(cur, "b", "停業的館", active=False)
            _insert_place(cur, "c", "不適合親子", family=False)
            _insert_place(cur, "d", "判定適合", family=True, category="museum")
            today = timeutil.taipei_today()
            cur.execute("INSERT INTO holidays (date, is_holiday, note) VALUES (%s, true, '開國紀念日')", (today,))
            cur.execute("INSERT INTO import_runs (source, finished_at, status) VALUES ('tourism', now(), 'ok')")
            cur.execute("INSERT INTO import_runs (source, finished_at, status) VALUES ('museum', now(), 'failed')")
    snap = cache.public.reload()
    names = sorted(p.name for p in snap["places"])
    assert names == ["公園甲", "判定適合"]
    place = next(p for p in snap["places"] if p.name == "公園甲")
    assert place.key == f"od:{place.id}" and snap["by_id"][place.id] is place
    assert place.facts["hours"]["text"] == "全天開放"
    assert isinstance(place.facts, MappingProxyType)
    assert not hasattr(place, "description")
    assert snap["holidays"][today] == (True, "開國紀念日")
    assert list(snap["imports"]) == ["tourism"]
    assert cache.status()["places"] == 2


def test_ready_turns_ok_once_the_cache_is_loaded(db_client):
    assert db_client.get("/ready").status_code == 503
    meta = db_client.get("/api/meta").get_json()  # 第一次請求在請求裡試著載入一次
    assert meta["data_loaded"] is True
    resp = db_client.get("/ready")
    assert resp.status_code == 200 and resp.get_json()["ok"] is True


def test_daily_reload_happens_in_the_background(db_config):
    from apps.way_for_fun import cache, db

    with db.connection() as conn:
        with conn.cursor() as cur:
            _insert_place(cur, "a", "第一個")
    snap = cache.public.reload()
    assert len(snap["places"]) == 1

    cache.refresh_if_stale()  # 今天才載入的：不重新載入
    assert cache.public.snapshot() is snap

    with db.connection() as conn:
        with conn.cursor() as cur:
            _insert_place(cur, "b", "第二個")
    cache.public._snapshot = dict(snap, day=snap["day"] - timedelta(days=1))
    cache.refresh_if_stale()
    deadline = time.monotonic() + 10
    while len(cache.public.snapshot()["places"]) != 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sorted(p.name for p in cache.public.snapshot()["places"]) == ["第一個", "第二個"]


def test_failed_daily_reload_keeps_serving_the_old_snapshot(db_config, monkeypatch):
    from apps.way_for_fun import cache, db

    with db.connection() as conn:
        with conn.cursor() as cur:
            _insert_place(cur, "a", "第一個")
    snap = cache.public.reload()
    stale = dict(snap, day=snap["day"] - timedelta(days=1))
    cache.public._snapshot = stale

    def broken():
        raise RuntimeError("database down")

    monkeypatch.setattr(cache.public, "_load", broken)
    cache.refresh_if_stale()
    deadline = time.monotonic() + 5
    while cache._refresh_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert cache.public.snapshot() is stale
    # 失敗後不會每個請求都再開一條執行緒：要等 cache_retry_seconds。
    cache.refresh_if_stale()
    assert not cache._refresh_lock.locked()


def _fake_snapshot(places=(), holidays=None):
    return {"places": tuple(places), "holidays": holidays or {}}


def test_nearby_filters_by_radius_and_sorts_by_distance():
    from apps.way_for_fun.cache import Place, nearby

    taipei_station = (25.0478, 121.5170)
    places = [
        Place(1, "tourism", "動物園", "", "", "", 24.9983, 121.5810, "zoo", "outdoor"),
        Place(2, "tourism", "近的公園", "", "", "", 25.0440, 121.5150, "park", "outdoor"),
        Place(3, "tourism", "高雄", "", "", "", 22.6273, 120.3014, "park", "outdoor"),
        Place(4, "parent_child", "沒有座標", "", "", "", None, None, "parent_child_center", "indoor"),
    ]
    found = nearby(_fake_snapshot(places), *taipei_station, 10_000)
    assert [p.name for p, _ in found] == ["近的公園", "動物園"]
    assert 400 < found[0][1] < 600 and 7_000 < found[1][1] < 9_000


def test_the_same_place_from_two_sources_is_kept_once():
    from apps.way_for_fun.cache import Place, dedupe

    hours = MappingProxyType({"weekly": None, "closed_weekdays": (0,)})
    places = (
        # 觀光署與文化部各一筆、150 公尺內、名稱只差「台／臺」：留資料多的那筆（有營業時間）
        Place(1, "tourism", "台北植物園", "", "", "", 25.0320, 121.5090, "botanical_garden", "outdoor"),
        Place(2, "museum", "臺北植物園", "", "", "", 25.0333, 121.5090, "botanical_garden", "outdoor",
              facts=MappingProxyType({"hours": hours})),
        # 縣市標籤、括號裡的說明不算名稱的一部分
        Place(3, "tourism", "雲林布袋戲館(開放日期請見粉絲專頁)", "", "", "", 23.7100, 120.5400, "museum",
              "indoor"),
        Place(4, "tourism", "雲林:雲林布袋戲館", "", "", "", 23.7100, 120.5401, "museum", "indoor"),
        # 名稱只是相近：地址或電話相同才合併
        Place(5, "tourism", "卡滋爆米花", "新北市五股區五權七路 1 號", "", "", 25.0800, 121.4400,
              "tourist_factory", "indoor"),
        Place(6, "tourism", "卡滋爆米花觀光工廠樂園", "248新北市五股區五權七路1號", "", "", 25.0801, 121.4400,
              "tourist_factory", "indoor"),
        Place(7, "museum", "國立臺灣博物館", "臺北市中正區襄陽路2號", "", "", 25.0429, 121.5150, "museum",
              "indoor", phone="02-2382-2566"),
        Place(8, "museum", "國立臺灣博物館-古生物館", "臺北市中正區襄陽路25號", "", "", 25.0420, 121.5160,
              "museum", "indoor", phone="02-2314-2699"),
        # 名稱相同，但超過 300 公尺：不同的地方
        Place(9, "tourism", "中山公園", "", "", "", 25.0000, 121.5000, "park", "outdoor"),
        Place(10, "tourism", "中山公園", "", "", "", 25.0100, 121.5000, "park", "outdoor"),
    )
    kept, by_id = dedupe(places)
    assert [p.id for p in kept] == [2, 3, 5, 7, 8, 9, 10]        # 資料一樣多就留 id 小的
    assert by_id[1].id == 2 and by_id[4].id == 3 and by_id[6].id == 5 and by_id[2].id == 2
    assert by_id[1].also == (("tourism", ""),)
    assert by_id[7].also == () and by_id[8].also == ()


def test_is_holiday_uses_the_office_calendar_and_knows_what_it_does_not_know():
    from apps.way_for_fun.cache import is_holiday

    makeup_saturday = date(2026, 2, 7)
    lunar_new_year = date(2026, 2, 17)
    snap = _fake_snapshot(holidays={makeup_saturday: (False, "補行上班"), lunar_new_year: (True, "春節")})
    assert is_holiday(snap, makeup_saturday) is False
    assert is_holiday(snap, lunar_new_year) is True
    assert is_holiday(snap, date(2027, 3, 1)) is None       # 那一年的日曆還沒匯入


def test_meta_shows_import_times(db_client, db_env):
    import psycopg

    from apps.way_for_fun import cache

    db_client.get("/api/meta")  # 第一次請求建表並載入快取
    with psycopg.connect(db_env["WAY_FOR_FUN__DATABASE_URL"], autocommit=True) as conn:
        conn.execute("INSERT INTO import_runs (source, finished_at, status) VALUES ('holidays', now(), 'ok')")
    cache.public.reload()
    body = db_client.get("/api/meta").get_json()
    imported = {s["key"]: s["imported_at"] for s in body["sources"]}
    assert imported["holidays"] is not None and imported["tourism"] is None
