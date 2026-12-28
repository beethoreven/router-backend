"""推薦與地址端點：輸入檢查、每日與每分鐘上限、CORS 預檢不扣次數、Google 出錯時的回應。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from psycopg.types.json import Jsonb

from shared import timeutil
from tests.way_for_fun.conftest import ENV, ORIGIN, PrefixedClient, place_json

TOKEN = "3f1c2a9e-7b4d-4c1e-9a55-0d6b2f1e8c11"


def _recommend_body(**overrides):
    body = {"age_months": 8, "origin": {"lat": 25.0478, "lng": 121.517}, "modes": ["drive"],
            "date": (timeutil.taipei_today() + timedelta(days=3)).isoformat()}
    body.update(overrides)
    return body


@pytest.mark.parametrize("override, field", [
    ({"age_months": 84}, "年齡"), ({"age_months": 6.5}, "年齡"), ({"age_months": True}, "年齡"),
    ({"origin": {"lat": 35.68, "lng": 139.76}}, "出發地"), ({"origin": {"lat": "25", "lng": 121.5}}, "出發地"),
    ({"origin": None}, "出發地"), ({"modes": []}, "交通方式"), ({"modes": ["train"]}, "交通方式"),
    ({"date": "2020-01-01"}, "出遊日期"), ({"date": "next saturday"}, "出遊日期"),
])
def test_recommend_rejects_bad_input_without_echoing_it(client, fake_google, override, field):
    resp = client.post("/api/recommend", json=_recommend_body(**override))
    body = resp.get_json()
    assert resp.status_code == 400 and body["code"] == "bad_request" and field in body["error"]
    assert "139.76" not in body["error"] and fake_google.calls == []


def test_recommend_dates_up_to_100_days_ahead(client, fake_google):
    today = timeutil.taipei_today()
    too_far = client.post("/api/recommend", json=_recommend_body(date=(today + timedelta(days=101)).isoformat()))
    assert too_far.status_code == 400
    # 99 天內的日期通過檢查；這個測試沒有資料庫，所以停在「資料還在載入」。
    ok = client.post("/api/recommend", json=_recommend_body(date=(today + timedelta(days=99)).isoformat()))
    assert ok.status_code == 503 and ok.get_json()["code"] == "data_unavailable"


def test_recommend_answers_data_unavailable_before_spending_quota(client, fake_google):
    from apps.way_for_fun import routes

    resp = client.post("/api/recommend", json=_recommend_body())
    assert resp.status_code == 503 and resp.get_json()["code"] == "data_unavailable"
    assert routes.recommend_quota.used(routes.SITE) == 0 and fake_google.calls == []


def test_recommend_body_must_be_a_small_json_object(client):
    assert client.post("/api/recommend", json=[1, 2]).status_code == 400
    assert client.post("/api/recommend", data="x" * 5000, content_type="application/json").status_code == 413
    assert client.post("/api/recommend", data="{", content_type="application/json").status_code == 400


def test_autocomplete_and_resolve(client, fake_google):
    fake_google.suggestions = [{"placePrediction": {"placeId": "ChIJaddr000001", "text": {"text": "台北車站"},
                                                    "structuredFormat": {"mainText": {"text": "台北車站"}}}}]
    fake_google.details["ChIJaddr000001"] = {"location": {"latitude": 25.0478, "longitude": 121.517},
                                             "shortFormattedAddress": "中正區北平西路3號"}
    resp = client.post("/api/geo/autocomplete", json={"input": "  台北  車站 ", "session_token": TOKEN})
    assert resp.status_code == 200
    assert resp.get_json()["suggestions"][0]["place_id"] == "ChIJaddr000001"
    assert resp.get_json()["attribution"] == {"key": "google", "label": "Google Maps"}
    assert fake_google.calls[0]["body"]["input"] == "台北 車站"
    resolved = client.post("/api/geo/resolve", json={"place_id": "ChIJaddr000001", "session_token": TOKEN})
    assert resolved.get_json() == {"place_id": "ChIJaddr000001", "lat": 25.0478, "lng": 121.517,
                                   "label": "中正區北平西路3號"}


@pytest.mark.parametrize("path, body", [
    ("/api/geo/autocomplete", {"input": "", "session_token": TOKEN}),
    ("/api/geo/autocomplete", {"input": "x" * 101, "session_token": TOKEN}),
    ("/api/geo/autocomplete", {"input": "台北"}),
    ("/api/geo/autocomplete", {"input": "台北", "session_token": "../../etc"}),
    ("/api/geo/resolve", {"place_id": "not a place id"}),
    ("/api/geo/resolve", {"place_id": "ChIJaddr000001", "session_token": 5}),
])
def test_geo_rejects_bad_input(client, fake_google, path, body):
    resp = client.post(path, json=body)
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"
    assert fake_google.calls == []


def test_resolve_outside_taiwan_or_unknown_place_is_a_bad_request(client, fake_google):
    fake_google.details["ChIJtokyo00001"] = {"location": {"latitude": 35.68, "longitude": 139.76}}
    outside = client.post("/api/geo/resolve", json={"place_id": "ChIJtokyo00001"})
    assert outside.status_code == 400 and "不在台灣" in outside.get_json()["error"]
    unknown = client.post("/api/geo/resolve", json={"place_id": "ChIJmissing0001"})
    assert unknown.status_code == 400 and "找不到" in unknown.get_json()["error"]


def test_google_failure_answers_google_unavailable_and_gives_the_quota_back(client, fake_google):
    from apps.way_for_fun import routes

    fake_google.failures = {"autocomplete": (500, None)}
    resp = client.post("/api/geo/autocomplete", json={"input": "台北", "session_token": TOKEN})
    assert resp.status_code == 503 and resp.get_json()["code"] == "google_unavailable"
    assert routes.autocomplete_quota.used(routes.SITE) == 0


def _from(ip):
    """模擬經過 Cloudflare 和 Render 的請求：最右邊是 Render 內部的位址，前面是真正的來源。"""
    return {"X-Forwarded-For": f"{ip}, 172.71.81.179, 10.29.8.12"}


def test_daily_quota_is_shared_by_the_whole_site_and_one_ip_gets_half(make_service, fake_google):
    from apps.way_for_fun import routes

    client = PrefixedClient(make_service(dict(ENV, WAY_FOR_FUN__AUTOCOMPLETE_DAILY_LIMIT="4")).test_client())
    body = {"input": "台北", "session_token": TOKEN}
    first = [client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.5.1")) for _ in range(3)]
    assert [r.status_code for r in first] == [200, 200, 429]
    assert first[2].get_json()["code"] == "quota_exceeded" and "你今天" in first[2].get_json()["error"]
    second = [client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.5.2")) for _ in range(2)]
    assert [r.status_code for r in second] == [200, 200]
    third = client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.5.3"))
    assert third.status_code == 429 and third.get_json()["code"] == "quota_exceeded"
    assert len(fake_google.urls(":autocomplete")) == 4
    assert routes.autocomplete_quota.used(routes.SITE) == 4


def test_site_per_minute_limit_counts_every_ip(client, fake_google):
    body = {"input": "台北", "session_token": TOKEN}
    codes = [client.post("/api/geo/autocomplete", json=body, headers=_from(f"5.5.{i // 200}.{i % 200 + 1}")).status_code
             for i in range(61)]
    assert codes[:60] == [200] * 60 and codes[60] == 429
    resp = client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.9.9"))
    assert resp.get_json()["code"] == "rate_limited" and resp.headers["Retry-After"]


def test_one_ip_is_limited_per_minute_then_blocked_without_affecting_others(client, fake_google):
    from shared import ip_limit

    body = {"input": "台北", "session_token": TOKEN}
    codes = [client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.5.5")).status_code for _ in range(40)]
    assert codes == [200] * 40
    over = [client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.5.5")) for _ in range(3)]
    assert [r.status_code for r in over] == [429] * 3
    assert int(over[2].headers["Retry-After"]) == int(ip_limit.BLOCK_SECONDS)
    # 封鎖中，別的端點也一起擋
    blocked = client.post("/api/recommend", json=_recommend_body(), headers=_from("5.5.5.5"))
    assert blocked.status_code == 429 and blocked.get_json()["code"] == "rate_limited"
    # 其他人不受影響
    assert client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.5.6")).status_code == 200


def test_rate_limited_answers_say_how_long_to_wait(client, fake_google):
    body = {"input": "台北", "session_token": TOKEN}
    for _ in range(40):
        client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.5.5"))
    over = [client.post("/api/geo/autocomplete", json=body, headers=_from("5.5.5.5")).get_json()["error"]
            for _ in range(3)]
    assert over == ["請求太頻繁了，請等 1 分鐘再試"] * 2 + ["請求太頻繁了，請等 10 分鐘再試"]


def test_a_forged_forwarded_for_does_not_escape_the_ip_limit(client, fake_google):
    body = {"input": "台北", "session_token": TOKEN}
    codes = [client.post("/api/geo/autocomplete", json=body,
                         headers={"X-Forwarded-For": f"9.9.{i}.{i}, 5.5.5.7, 172.71.81.179, 10.29.8.12"}).status_code
             for i in range(41)]
    assert codes[:40] == [200] * 40 and codes[40] == 429


def test_ipv6_is_counted_per_64(client, fake_google):
    body = {"input": "台北", "session_token": TOKEN}
    codes = [client.post("/api/geo/autocomplete", json=body, headers=_from(f"2001:db8:1:2::{i + 1:x}")).status_code
             for i in range(41)]
    assert codes[:40] == [200] * 40 and codes[40] == 429


def test_bad_requests_do_not_spend_the_site_minute_limit(client, fake_google):
    for i in range(10):
        resp = client.post("/api/plan", json={"bad": 1}, headers=_from(f"5.5.6.{i + 1}"))
        assert resp.status_code == 400
    ok = client.post("/api/recommend", json=_recommend_body(), headers=_from("5.5.6.99"))
    # 沒有資料庫，停在「資料還在載入」，重點是沒有被全站的每分鐘上限擋下
    assert ok.status_code == 503 and ok.get_json()["code"] == "data_unavailable"
    for i in range(6):
        assert client.post("/api/plan", json={"bad": 1}, headers=_from(f"5.5.7.{i + 1}")).status_code == 400


def test_cors_preflights_spend_neither_the_minute_nor_the_daily_limit(client, fake_google):
    from apps.way_for_fun import routes

    headers = {"Origin": ORIGIN, "Access-Control-Request-Method": "POST",
               "Access-Control-Request-Headers": "Content-Type"}
    for _ in range(70):
        pre = client.options("/api/geo/autocomplete", headers=headers)
        assert pre.status_code == 200 and pre.headers["Access-Control-Allow-Origin"] == ORIGIN
    resp = client.post("/api/geo/autocomplete", json={"input": "台北", "session_token": TOKEN},
                       headers={"Origin": ORIGIN})
    assert resp.status_code == 200
    assert routes.autocomplete_quota.used(routes.SITE) == 1


def test_meta_lists_categories_age_bands_rules_and_modes(client):
    body = client.get("/api/meta").get_json()
    assert {c["key"] for c in body["categories"]} >= {"parent_child_center", "park", "other"}
    assert [b["key"] for b in body["age_bands"]] == list("ABCDEFG") and body["max_months"] == 83
    assert body["rules"]["version"] and "不是醫療建議" in body["rules"]["disclaimer"]
    assert [m["key"] for m in body["modes"]] == ["drive", "bus", "metro", "walk"]
    assert body["limits"]["round_trip_minutes"] == 240


# ---------------------------------------------------------------- 有資料庫

def _seed(cur):
    rows = [
        ("tourism", "t1", "大安森林公園", 25.0300, 121.5356, "park", {}),
        ("tourism", "t2", "白沙灣", 25.2836, 121.5153, "beach", {}),
        ("parent_child", "taipei:大同親子館", "大同親子館", None, None, "parent_child_center",
         {"dataset": "taipei"}),
    ]
    for source, sid, name, lat, lng, category, facts in rows:
        cur.execute(
            """INSERT INTO places (source, source_id, name, county, lat, lng, category, setting, facts)
               VALUES (%s, %s, %s, '臺北市', %s, %s, %s, 'outdoor', %s)""",
            (source, sid, name, lat, lng, category, Jsonb(facts)))


def test_recommend_end_to_end_with_the_database(db_client, fake_google):
    from apps.way_for_fun import db, routes

    db_client.get("/ready")   # 第一個請求才會建立 app（和它的設定）
    with db.connection() as conn:
        with conn.cursor() as cur:
            _seed(cur)
    fake_google.text = [place_json("ChIJdatong0001", "臺北市大同親子館", 25.0634, 121.5133,
                                   primary_type="child_care_agency", formatted="103台灣臺北市大同區昌吉街57號")]
    resp = db_client.post("/api/recommend", json=_recommend_body(age_months=4, modes=["drive", "walk"]))
    assert resp.status_code == 200
    body = resp.get_json()
    keys = [p["key"] for p in body["places"]]
    assert any(p["name"] == "大安森林公園" for p in body["places"]) and len(keys) == len(set(keys))
    assert [p["name"] for p in body["not_recommended"]] == ["白沙灣"]
    assert any(p["name"] == "大同親子館" and p["location"]["lat"] == 25.0634 for p in body["places"])
    assert routes.recommend_quota.used(routes.SITE) == 1

    # 搜尋已經讓 Google 計費之後才失敗：次數不還（不然出錯的請求可以無限次花錢）
    fake_google.failures = {"computeRouteMatrix": (500, None)}
    failed = db_client.post("/api/recommend", json=_recommend_body())
    assert failed.status_code == 503 and failed.get_json()["code"] == "google_unavailable"
    assert routes.recommend_quota.used(routes.SITE) == 2


def test_recommend_daily_and_minute_limits(make_service, db_env, fake_google):
    from apps.way_for_fun import db

    client = PrefixedClient(make_service(dict(db_env, WAY_FOR_FUN__RECOMMEND_DAILY_LIMIT="3")).test_client())
    client.get("/ready")
    with db.connection() as conn:
        with conn.cursor() as cur:
            _seed(cur)
    codes = [client.post("/api/recommend", json=_recommend_body(), headers=_from(f"5.5.8.{i + 1}")).status_code
             for i in range(4)]
    assert codes == [200, 200, 200, 429]
    from apps.way_for_fun import routes

    client2 = PrefixedClient(make_service(db_env).test_client())
    routes.reset_for_tests()
    codes = [client2.post("/api/recommend", json=_recommend_body(), headers=_from(f"5.5.9.{i + 1}")).status_code
             for i in range(7)]
    assert codes == [200] * 6 + [429]
    routes.reset_for_tests()
    codes = [client2.post("/api/recommend", json=_recommend_body(), headers=_from("5.5.9.200")).status_code
             for _ in range(5)]
    assert codes == [200] * 4 + [429]
