"""推薦流程：候選怎麼來、怎麼合併、4 小時的判定、只用勾選的交通方式、排序與名額（假的 Google）。

用手做的快照直接呼叫 recommend.recommend，不經過資料庫；端點本身在 test_api.py。
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from apps.way_for_fun import categories, config, recommend
from apps.way_for_fun.cache import Place, _freeze
from apps.way_for_fun.google_maps import client
from shared import timeutil
from tests.way_for_fun.conftest import place_json

ORIGIN = (25.0478, 121.5170)          # 台北車站
MONDAY = date(2026, 12, 14)
SATURDAY = date(2026, 12, 12)
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=timeutil.TAIPEI)

ZOO_HOURS = {"weekly": [[]] + [[["09:00", "17:00"]]] * 6, "closed_weekdays": [0], "source": "structured"}


def place(pid, name, lat, lng, category, *, source="tourism", facts=None, county="臺北市", address=""):
    return Place(id=pid, source=source, name=name, address=address or f"{county}某區", county=county, district="",
                 lat=lat, lng=lng, category=category, setting=categories.CATEGORIES[category].setting,
                 facts=_freeze(facts or {}))


def snapshot(*places, holidays=None):
    return {"places": tuple(places), "by_id": {p.id: p for p in places}, "holidays": holidays or {},
            "imports": {}, "loaded_at": "", "day": NOW.date()}


BASE = (
    place(1, "車站前廣場公園", 25.0465, 121.5170, "park"),
    place(2, "大安森林公園", 25.0300, 121.5356, "park", facts={"facilities": ["toilet", "nursing_room"]}),
    place(3, "臺北市立動物園", 24.9983, 121.5810, "zoo", facts={"hours": ZOO_HOURS}),
    place(4, "白沙灣", 25.2836, 121.5153, "beach", county="新北市"),
    place(5, "大同親子館", None, None, "parent_child_center", source="parent_child",
          facts={"dataset": "taipei", "hours_text": "週二至週日 9:00-17:00", "reservation": True}),
    place(6, "墾丁大街", 21.946, 120.79, "day_market", county="屏東縣"),
    place(7, "新竹某公園", 24.80, 120.97, "park", county="新竹市"),
)


@pytest.fixture(autouse=True)
def _config():
    config.set_current(config.WayForFunConfig(google_maps_api_key="test-maps-key"))
    yield
    config.set_current(config.WayForFunConfig())


@pytest.fixture
def google(fake_google):
    fake_google.nearby = [
        place_json("ChIJdaan000001", "大安森林公園", 25.0301, 121.5355, address="大安區新生南路二段1號",
                   accessibility={"wheelchairAccessibleEntrance": True}),
        place_json("ChIJarcade0001", "湯姆熊電子遊戲場", 25.045, 121.52, primary_type="amusement_center"),
        place_json("ChIJplay000001", "華山共融遊戲場", 25.0441, 121.5293, primary_type="playground",
                   address="中正區八德路一段1號"),
    ]
    fake_google.text = [
        place_json("ChIJdatong0001", "臺北市大同親子館", 25.0634, 121.5133, primary_type="child_care_agency",
                   address="大同區昌吉街57號", formatted="103台灣臺北市大同區昌吉街57號"),
    ]
    return fake_google


def run(snap, *, months=8, modes=("drive",), day=SATURDAY):
    req = recommend.Request(months=months, lat=ORIGIN[0], lng=ORIGIN[1], modes=modes, day=day)
    return recommend.recommend(snap, req, now=NOW)


def by_key(result):
    return {p["key"]: p for p in result["places"]}


def test_open_data_and_google_are_merged_and_unsafe_names_dropped(google):
    result = run(snapshot(*BASE))
    places = by_key(result)
    merged = places["od:2"]
    assert merged["sources"] == [{"key": "tourism", "label": "交通部觀光署"}, {"key": "google", "label": "Google Maps"}]
    assert merged["google_place_id"] == "ChIJdaan000001" and merged["maps_url"].startswith("https://maps.google.com")
    assert merged["google_content"] is False
    assert {f["key"] for f in merged["facilities"]} >= {"nursing_room", "toilet", "accessible_route"}
    # 開放資料沒有座標的親子館：用名稱和縣市對上 Google，座標用 Google 的。
    parent_child = places["od:5"]
    assert parent_child["location"] == {"lat": 25.0634, "lng": 121.5133}
    assert parent_child["sources"][0] == {"key": "parent_child", "label": "臺北市政府社會局"}
    assert parent_child["info"]["reservation"] is True and parent_child["suitability"]["score"] == 3
    # Google 才有的地點用 g: 開頭；電子遊戲場不推薦。
    assert places["g:ChIJplay000001"]["google_content"] is True
    everything = [p["name"] for k in ("places", "not_recommended", "closed") for p in result[k]]
    assert "湯姆熊電子遊戲場" not in everything
    # 太遠的（墾丁）不在搜尋範圍內。
    assert "od:6" not in places


def test_round_trip_is_twice_the_drive_and_the_limit_is_240_minutes(google):
    result = run(snapshot(*BASE))
    park = by_key(result)["od:2"]
    line = park["travel"]["lines"][0]
    assert line["mode"] == "drive" and line["status"] == "estimated"
    assert line["round_trip_minutes"] == 2 * line["one_way_minutes"]
    assert park["travel"]["best_round_trip_minutes"] == line["round_trip_minutes"]
    # 新竹：直線約 70 公里，假的 Google 算單程超過 2 小時 → 不推薦。
    assert "od:7" not in by_key(result)
    assert result["excluded"]["over_limit_or_unreachable"] >= 1
    assert all(p["travel"]["best_round_trip_minutes"] <= 240 for p in result["places"])


def test_closed_on_the_trip_day_and_unsuitable_for_the_age_are_listed_apart(google):
    result = run(snapshot(*BASE), months=5, day=MONDAY)
    assert "od:3" not in by_key(result)
    assert [p["key"] for p in result["closed"]] == ["od:3"]
    assert result["closed"][0]["note"] == "這天休館（依開放資料的開放時間）"
    unsuitable = {p["key"]: p for p in result["not_recommended"]}
    assert unsuitable["od:4"]["tags"][0]["code"] == "SUN_U6M"
    assert unsuitable["od:4"]["suitability"]["score"] == 0
    # 週六動物園有開、8 個月可以去海邊（1 分），都在推薦裡。
    later = by_key(run(snapshot(*BASE), months=8, day=SATURDAY))
    assert "od:3" in later and "od:4" in later


def test_public_holidays_close_places_that_close_on_holidays(google):
    hours = {"weekly": [[]] + [[["09:00", "17:00"]]] * 6, "closed_weekdays": [0], "closed_on_holidays": True}
    center = place(8, "某親子館", 25.05, 121.52, "parent_child_center", source="parent_child",
                   facts={"dataset": "taipei", "hours": hours})
    weekend = {SATURDAY: (True, "")}
    assert "od:8" in by_key(run(snapshot(center, holidays=weekend)))
    national = {SATURDAY: (True, "國慶日")}
    assert [p["key"] for p in run(snapshot(center, holidays=national))["closed"]] == ["od:8"]


def test_temporarily_closed_places_say_so(google):
    hours = {"weekly": [[]] * 7, "closed_weekdays": list(range(7)), "temporarily_closed": True}
    shut = place(9, "整修中的博物館", 25.05, 121.52, "museum", facts={"hours": hours})
    result = run(snapshot(shut))
    assert [(p["key"], p["note"]) for p in result["closed"]] == [("od:9", "暫停開放（依開放資料的開放時間）")]


def test_a_short_walk_is_allowed_without_the_walk_mode(google):
    result = run(snapshot(*BASE), modes=("drive",))
    square = by_key(result)["od:1"]
    walk = next(line for line in square["travel"]["lines"] if line["mode"] == "walk")
    assert walk["label"] == "步行即可" and walk["status"] == "walkable" and walk["distance_m"] <= 1000
    # 大安森林公園超過 1 公里：沒勾走路就沒有走路這一行。
    assert all(line["mode"] != "walk" for line in by_key(result)["od:2"]["travel"]["lines"])
    walking = by_key(run(snapshot(*BASE), modes=("walk",)))
    assert walking["od:2"]["travel"]["lines"][0]["label"] == "走路"
    assert recommend.NOTE_WALK_BETA in run(snapshot(*BASE), modes=("walk",))["notes"]


def test_transit_is_verified_step_by_step(google):
    result = run(snapshot(*BASE), modes=("bus",))
    lines = [p["travel"]["lines"][0] for p in result["places"] if p["travel"]["lines"][0]["mode"] == "transit"]
    assert lines and lines[0]["status"] == "verified" and lines[0]["label"] == "公車"
    routes_calls = google.urls(":computeRoutes")
    assert 0 < len(routes_calls) <= recommend.VERIFY_TOP
    assert routes_calls[0]["body"]["transitPreferences"]["allowedTravelModes"] == ["BUS"]
    assert recommend.NOTE_TRANSIT in result["notes"] and result["partial"] is False


def test_a_place_reachable_only_with_an_unselected_vehicle_is_not_recommended(google):
    google.transit_vehicle = "BUS"
    result = run(snapshot(*BASE), modes=("metro",))
    # 只勾捷運：假的 Google 只給公車路線，確認不過的地點不推薦；1 公里內可以走路的照樣可以去。
    for p in result["places"]:
        kinds = {line["mode"]: line for line in p["travel"]["lines"]}
        assert kinds["transit"]["status"] != "verified"
        if kinds["transit"]["status"] == "unavailable":
            assert kinds["transit"]["note"] == "找到的路線要搭公車"
            assert "walk" in kinds
    assert "od:1" in by_key(result)
    # 找不到時加上 RAIL 再查一次（機場捷運可能被歸成火車）。
    retried = [c for c in google.urls(":computeRoutes")
               if "RAIL" in c["body"]["transitPreferences"]["allowedTravelModes"]]
    assert retried


def test_route_matrix_failure_is_an_error_but_search_failure_is_a_note(google):
    google.failures = {"computeRouteMatrix": (503, {"error": {"status": "UNAVAILABLE"}})}
    with pytest.raises(client.GoogleError):
        run(snapshot(*BASE))
    google.failures = {"searchNearby": (500, None), "searchText": (500, None)}
    result = run(snapshot(*BASE))
    assert recommend.NOTE_GOOGLE_DOWN in result["notes"] and result["partial"] is True
    assert all(not k.startswith("g:") for k in by_key(result))
    assert "od:5" not in by_key(result)   # 沒有 Google 就對不到沒有座標的親子館


def test_one_category_cannot_fill_the_list(google):
    google.nearby, google.text = [], []
    parks = [place(100 + i, f"公園{i}", 25.05 + i * 0.001, 121.52, "park") for i in range(12)]
    others = [place(200, "某圖書館", 25.06, 121.52, "library"), place(201, "某植物園", 25.032, 121.51,
                                                                       "botanical_garden")]
    result = run(snapshot(*parks, *others))
    cats = [p["category"] for p in result["places"]]
    assert cats.count("park") == len(parks)       # 名額沒滿時照樣補上
    first = cats[:recommend.MAX_RESULTS_PER_CATEGORY + len(others)]
    assert first.count("park") == recommend.MAX_RESULTS_PER_CATEGORY
    assert len(google.urls(":computeRouteMatrix")[0]["body"]["destinations"]) <= recommend.MAX_CANDIDATES


def test_search_only_asks_google_for_types_that_suit_the_age(google):
    run(snapshot(*BASE), months=2)
    types = google.urls(":searchNearby")[0]["body"]["includedTypes"]
    assert set(types) == {"library", "park", "botanical_garden", "garden"}
    assert not google.urls(":searchText")      # 親子館對 0–3 個月只有 1 分，不另外搜
    google.calls.clear()
    run(snapshot(*BASE), months=30)
    assert "playground" in google.urls(":searchNearby")[0]["body"]["includedTypes"]
    assert google.urls(":searchText")[0]["body"]["textQuery"] == "親子館"


def test_departure_time_is_nine_or_soon_after_now():
    assert recommend.departure_time(SATURDAY, NOW).hour == 9
    late = datetime(2026, 12, 12, 13, 7, tzinfo=timeutil.TAIPEI)
    assert recommend.departure_time(SATURDAY, late) == datetime(2026, 12, 12, 13, 17, tzinfo=timeutil.TAIPEI)


def test_the_response_shape(google):
    result = run(snapshot(*BASE), months=8)
    assert result["status"] == "ok" and result["age"] == {"months": 8, "text": "8 個月", "band": "C",
                                                          "band_label": "6–11 個月"}
    assert result["rule_version"] and result["date"] == SATURDAY.isoformat()
    card = result["places"][0]
    assert set(card) >= {"key", "name", "category", "category_label", "setting", "location", "suitability", "tags",
                         "facilities", "travel", "sources", "maps_url", "score"}
    assert len(result["places"]) <= recommend.MAX_RESULTS


def test_a_failed_transit_check_marks_the_result_partial(google):
    google.failures = {"computeRoutes": (503, {"error": {"status": "UNAVAILABLE"}})}
    result = run(snapshot(*BASE), modes=("bus",))
    assert recommend.NOTE_VERIFY_FAILED in result["notes"] and result["partial"] is True


def test_a_day_without_a_holiday_calendar_is_said_out_loud(google):
    from apps.way_for_fun import hours

    assert hours.NOTE_NO_CALENDAR in run(snapshot(*BASE))["notes"]
    assert hours.NOTE_NO_CALENDAR not in run(snapshot(*BASE, holidays={SATURDAY: (True, "")}))["notes"]
