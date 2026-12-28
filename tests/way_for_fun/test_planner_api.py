"""排行程的整個流程與 /api/plan（假的 Google、手做的快照，不碰資料庫）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from apps.way_for_fun import categories, config
from apps.way_for_fun.cache import Place, _freeze
from apps.way_for_fun.google_maps import details as gdetails
from apps.way_for_fun.planner import plan as planner, routine as routine_mod, stops as stops_mod
from shared import timeutil
from tests.way_for_fun.conftest import FakeGoogle, place_json

ORIGIN = (25.0478, 121.5170)          # 台北車站
SATURDAY = date(2026, 12, 12)
MONDAY = date(2026, 12, 14)
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=timeutil.TAIPEI)
OPEN_EXCEPT_MONDAY = {"weekly": [[]] + [[["09:00", "17:00"]]] * 6, "closed_weekdays": [0], "source": "structured"}


def place(pid, name, lat, lng, category, facts=None):
    return Place(id=pid, source="tourism", name=name, address="臺北市", county="臺北市", district="", lat=lat, lng=lng,
                 category=category, setting=categories.CATEGORIES[category].setting, facts=_freeze(facts or {}))


PLACES = (
    place(1, "大安森林公園", 25.0300, 121.5356, "park", {"facilities": ["toilet", "nursing_room"]}),
    place(2, "臺北市立動物園", 24.9983, 121.5810, "zoo", {"hours": OPEN_EXCEPT_MONDAY}),
    place(3, "華山公園", 25.0441, 121.5293, "park"),
    place(4, "白沙灣", 25.2836, 121.5153, "beach"),
)


def snapshot(*places, holidays=None):
    places = places or PLACES
    return {"places": tuple(places), "by_id": {p.id: p for p in places}, "holidays": holidays or {},
            "imports": {}, "loaded_at": "", "day": NOW.date()}


class Google(FakeGoogle):
    """開車、走路的 computeRoutes 回一般路線（conftest 的假 Google 一律回大眾運輸）。"""

    def _routes(self, body):
        if body["travelMode"] == "TRANSIT":
            return super()._routes(body)
        a = self._point({"location": body["origin"]["location"]})
        b = self._point({"location": body["destination"]["location"]})
        seconds, meters = self._seconds(body["travelMode"], a, b)
        return {"routes": [{"duration": f"{seconds}s", "distanceMeters": meters}]}


@pytest.fixture(autouse=True)
def _config():
    config.set_current(config.WayForFunConfig(google_maps_api_key="test-maps-key"))
    yield
    config.set_current(config.WayForFunConfig())


@pytest.fixture
def google(monkeypatch):
    from apps.way_for_fun.google_maps import client
    fake = Google()
    monkeypatch.setattr(client, "send", fake.send)
    return fake


def request(keys, *, modes=("drive",), day=SATURDAY, months=8, routine=None, pin=None, stays=None):
    stop_reqs = stops_mod.parse([{"key": k, **({"stay_minutes": stays[k]} if stays and k in stays else {})}
                                 for k in keys])
    return planner.PlanRequest(months=months, lat=ORIGIN[0], lng=ORIGIN[1], modes=tuple(modes), day=day,
                               stops=stop_reqs, routine=routine_mod.parse(routine, months),
                               pin=planner.parse_pin(pin, keys) if pin else None)


def segments(result):
    return [s for item in result["timeline"] if item["type"] == "leg" for s in item["segments"]]


def test_drive_plan_end_to_end(google):
    result = planner.plan(snapshot(), request(["od:1", "od:2"]), now=NOW)
    assert result["status"] == "ok", result.get("message")
    types = [i["type"] for i in result["timeline"]]
    assert types[0] == "depart" and types[-1] == "home" and types.count("stop") == 2
    assert all(s["mode"] == "drive" and s["verified"] for s in segments(result))
    assert result["summary"]["travel_minutes"] <= 240
    assert result["summary"]["remaining_minutes"] == 240 - result["summary"]["travel_minutes"]
    assert sorted(result["pin"]["order"]) == ["od:1", "od:2"] and len(result["pin"]["legs"]) == 3
    assert all(s["navigation_url"].startswith("https://www.google.com/maps/dir/?api=1") for s in segments(result))
    # 開車那幾段用 TRAFFIC_AWARE 驗證過；Route Matrix 用 TRAFFIC_UNAWARE
    drive_routes = [c for c in google.urls(":computeRoutes") if c["body"]["travelMode"] == "DRIVE"]
    assert drive_routes and all(c["body"]["routingPreference"] == "TRAFFIC_AWARE" for c in drive_routes)
    stop = next(i for i in result["timeline"] if i["type"] == "stop" and i["key"] == "od:2")
    assert stop["hours"] == [["09:00", "17:00"]] and stop["last_entry"] == "16:00"
    assert not stop["hours_assumed"]


def test_pin_replays_the_saved_plan(google):
    first = planner.plan(snapshot(), request(["od:1", "od:3"], modes=("drive", "walk")), now=NOW)
    pin = first["pin"]
    again = planner.plan(snapshot(), request(["od:1", "od:3"], modes=("drive", "walk"), pin=pin), now=NOW)
    assert again["status"] == "ok"
    assert again["pin"]["order"] == pin["order"] and again["pin"]["legs"] == pin["legs"]
    assert again["pin"]["depart"] == pin["depart"]


def test_only_selected_vehicles_are_accepted(google):
    google.transit_vehicle = "SUBWAY"
    google.transit_agency = "臺北大眾捷運股份有限公司"
    result = planner.plan(snapshot(), request(["od:1"], modes=("bus",)), now=NOW)
    assert result["status"] == "infeasible"
    assert {r["code"] for r in result["reasons"]} == {"MODE_UNREACHABLE"}
    assert "只用公車" in result["message"]
    assert all(s["action"] != "change_modes" for s in result["suggestions"])
    ok = planner.plan(snapshot(), request(["od:1"], modes=("metro",)), now=NOW)
    assert ok["status"] == "ok" and segments(ok)[0]["transit"]["rides"][0]["kind"] == "metro"


def test_closed_on_the_day_suggests_another_date_or_removal(google):
    result = planner.plan(snapshot(), request(["od:1", "od:2"], day=MONDAY), now=NOW)
    assert result["status"] == "infeasible"
    assert result["reasons"][0]["code"] == "CLOSED_ON_DATE" and result["reasons"][0]["places"] == ["od:2"]
    actions = {s["action"]: s for s in result["suggestions"]}
    assert actions["remove"]["places"] == ["od:2"]
    assert actions["change_date"]["result"]["date"] == "2026-12-15"


def test_unknown_place_is_reported(google):
    result = planner.plan(snapshot(), request(["od:99"]), now=NOW)
    assert result["status"] == "infeasible" and result["reasons"][0]["code"] == "PLACE_NOT_FOUND"


def test_google_place_uses_place_details_opening_hours(google):
    pid = "ChIJzoo0000001"
    google.details[pid] = dict(place_json(pid, "兒童新樂園", 25.0970, 121.5146, primary_type="amusement_park"),
                               regularOpeningHours={"periods": [
                                   {"open": {"day": d, "hour": 9}, "close": {"day": d, "hour": 17}}
                                   for d in range(1, 7)]})
    result = planner.plan(snapshot(), request([f"g:{pid}"]), now=NOW)
    assert result["status"] == "ok", result.get("message")
    stop = next(i for i in result["timeline"] if i["type"] == "stop")
    assert stop["google_content"] and stop["hours"] == [["09:00", "17:00"]] and stop["hours_source"] == "regular"
    assert result["attribution"] == [{"key": "google", "label": "Google Maps"}]
    sunday = date(2026, 12, 13)
    closed = planner.plan(snapshot(), request([f"g:{pid}"], day=sunday), now=NOW)
    assert closed["status"] == "infeasible" and closed["reasons"][0]["code"] == "CLOSED_ON_DATE"


def test_spans_on_reads_current_and_regular_hours():
    today = date(2026, 12, 8)
    d = gdetails.PlaceDetails(
        place_id="x" * 12, name="", lat=25.0, lng=121.5, has_current=True, has_regular=True,
        current_periods=({"open": {"day": 2, "hour": 10, "date": {"year": 2026, "month": 12, "day": 8}},
                          "close": {"day": 2, "hour": 18, "date": {"year": 2026, "month": 12, "day": 8}}},),
        regular_periods=({"open": {"day": 2, "hour": 9}, "close": {"day": 2, "hour": 17}},
                         {"open": {"day": 5, "hour": 17}, "close": {"day": 6, "hour": 1}}))
    assert gdetails.spans_on(d, today, today) == ([(600, 1080)], "current")
    # 7 天內、那天 current 沒有任何時段 = 休息（例如特殊休館）
    assert gdetails.spans_on(d, today + timedelta(days=1), today) == ([], "current")
    # 超過 7 天用每週時段；跨夜的時段算到午夜
    friday = date(2026, 12, 25)
    assert gdetails.spans_on(d, friday, today) == ([(1020, 1440)], "regular")
    always = gdetails.PlaceDetails(place_id="y" * 12, name="", lat=25.0, lng=121.5, has_regular=True,
                                   regular_periods=({"open": {}},))
    assert gdetails.spans_on(always, friday, today) == ([(0, 1440)], "regular")


# ---------------------------------------------------------------- 端點

def body(**overrides):
    data = {"age_months": 8, "origin": {"lat": ORIGIN[0], "lng": ORIGIN[1]}, "modes": ["drive"],
            "date": (timeutil.taipei_today() + timedelta(days=4)).isoformat(),
            "stops": [{"key": "od:1"}, {"key": "od:3", "stay_minutes": 45}]}
    data.update(overrides)
    return data


@pytest.fixture
def loaded(monkeypatch):
    from apps.way_for_fun import cache
    snap = snapshot()
    monkeypatch.setattr(cache.public, "ensure_loaded", lambda *a, **k: snap)
    return snap


@pytest.mark.parametrize("override", [
    {"stops": []},
    {"stops": [{"key": "od:1"}] * 2},
    {"stops": [{"key": "x:1"}]},
    {"stops": [{"key": f"od:{i}"} for i in range(1, 8)]},
    {"stops": [{"key": "od:1", "stay_minutes": 5}]},
    {"routine": {"wake": "7:00"}},
    {"routine": {"earliest_depart": "21:00", "latest_home": "20:00"}},
    {"routine": {"feeding": "milk"}},
    {"pin": {"order": ["od:1"], "legs": [["drive"], ["drive"]], "depart": "09:00"}},
    {"pin": {"order": ["od:1", "od:3"], "legs": [["drive", "walk"], ["drive"], ["drive"]], "depart": "09:00"}},
])
def test_plan_rejects_bad_input(client, google, loaded, override):
    from apps.way_for_fun import routes
    resp = client.post("/api/plan", json=body(**override))
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"
    assert routes.plan_quota.used(routes.SITE) == 0


def test_plan_endpoint_keeps_the_quota_once_google_has_billed(client, google, loaded):
    from apps.way_for_fun import routes
    resp = client.post("/api/plan", json=body())
    assert resp.status_code == 200 and resp.get_json()["status"] == "ok"
    assert routes.plan_quota.used(routes.SITE) == 1
    google.failures = {"computeRouteMatrix": (500, None)}
    failed = client.post("/api/plan", json=body())
    assert failed.status_code == 503 and failed.get_json()["code"] == "google_unavailable"
    # 營業時間已經查過（Google 計費了）才失敗，這次照樣算
    assert routes.plan_quota.used(routes.SITE) == 2


def test_plan_answers_data_unavailable_before_spending_quota(client, google):
    from apps.way_for_fun import routes
    resp = client.post("/api/plan", json=body())
    assert resp.status_code == 503 and resp.get_json()["code"] == "data_unavailable"
    assert routes.plan_quota.used(routes.SITE) == 0 and google.calls == []


def test_too_many_plans_at_once_answer_busy_without_spending_quota(client, google, loaded):
    from apps.way_for_fun import routes

    for _ in range(routes.PLAN_AT_ONCE):
        assert routes.plan_slots.acquire(blocking=False)
    try:
        resp = client.post("/api/plan", json=body())
        assert resp.status_code == 503 and resp.get_json()["code"] == "busy"
        assert routes.plan_quota.used(routes.SITE) == 0
    finally:
        for _ in range(routes.PLAN_AT_ONCE):
            routes.plan_slots.release()
    assert client.post("/api/plan", json=body()).status_code == 200


def test_total_walk_includes_walking_to_the_stations(google):
    out = planner.plan(snapshot(), request(["od:1"], modes=("bus",)), now=NOW)
    rides = [s for item in out["timeline"] if item["type"] == "leg" for s in item["segments"]]
    assert out["status"] == "ok" and {s["mode"] for s in rides} == {"transit"}
    assert out["summary"]["walk_m"] == sum(s["transit"]["walk_m"] for s in rides) > 0


def test_a_day_without_a_holiday_calendar_is_said_out_loud(google):
    from apps.way_for_fun import hours

    def notes(holidays):
        return planner.plan(snapshot(holidays=holidays), request(["od:1"]), now=NOW)["notes"]

    assert hours.NOTE_NO_CALENDAR in notes({})
    assert hours.NOTE_NO_CALENDAR not in notes({SATURDAY: (True, "")})
