"""Google Places／Routes 的請求格式與回應解析（用假的 HTTP，不碰真的 Google）。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest
import requests

from apps.way_for_fun import config
from apps.way_for_fun.google_maps import client, places, routing
from tests.way_for_fun.conftest import place_json, transit_step, walk_step

KEY = "test-maps-key"
TAIPEI_STATION = (25.0478, 121.5170)


@pytest.fixture(autouse=True)
def _config():
    config.set_current(config.WayForFunConfig(google_maps_api_key=KEY, google_timeout_seconds=7))
    yield
    config.set_current(config.WayForFunConfig())


def deadline(seconds=20):
    return client.Deadline(seconds)


def test_nearby_sends_the_key_in_a_header_with_a_field_mask(fake_google):
    fake_google.nearby = [
        place_json("ChIJpark000001", "大安森林公園", 25.0300, 121.5356, address="大安區新生南路二段1號",
                   accessibility={"wheelchairAccessibleEntrance": True, "wheelchairAccessibleRestroom": False}),
        place_json("ChIJclosed0001", "收掉的店", 25.03, 121.53, status="CLOSED_PERMANENTLY"),
        place_json("ChIJabroad0001", "國外", 35.6, 139.7),
        {"id": "bad id!", "location": {"latitude": 25.0, "longitude": 121.5}},
    ]
    found = places.nearby(*TAIPEI_STATION, 80_000, ["zoo", "park"], deadline=deadline())
    call = fake_google.calls[0]
    assert call["url"] == places.NEARBY_URL and KEY not in call["url"]
    assert call["headers"]["X-Goog-Api-Key"] == KEY
    assert call["headers"]["X-Goog-FieldMask"] == places.SEARCH_FIELDS
    assert "currentOpeningHours" not in call["headers"]["X-Goog-FieldMask"]   # 不要 Enterprise 欄位
    body = call["body"]
    assert body["includedTypes"] == ["park", "zoo"] and body["maxResultCount"] == 20
    assert body["locationRestriction"]["circle"]["radius"] == 50_000   # 上限 50 公里
    assert body["languageCode"] == "zh-TW" and body["regionCode"] == "tw"
    assert call["timeout"] == 7
    assert [p.place_id for p in found] == ["ChIJpark000001"]
    assert found[0].name == "大安森林公園" and found[0].facilities == ("accessible_route",)


def test_nearby_retries_with_the_safe_types_when_google_rejects_the_type_list(monkeypatch):
    calls = []

    def send(method, url, **kwargs):
        calls.append(kwargs["body"]["includedTypes"])
        if len(calls) == 1:
            return 400, {"error": {"status": "INVALID_ARGUMENT"}}
        return 200, {"places": []}

    monkeypatch.setattr(client, "send", send)
    places.nearby(*TAIPEI_STATION, 5000, ["park", "farm", "beach"], deadline=deadline())
    assert calls == [["beach", "farm", "park"], ["park"]]


def test_text_search_and_autocomplete_requests(fake_google):
    fake_google.text = [place_json("ChIJpc00000001", "臺北市大同親子館", 25.06, 121.51,
                                   primary_type="child_care_agency", formatted="103台灣臺北市大同區…")]
    found = places.text_search("親子館", *TAIPEI_STATION, 30_000, deadline=deadline())
    body = fake_google.calls[0]["body"]
    assert body["textQuery"] == "親子館" and body["pageSize"] == 20
    assert body["locationBias"]["circle"]["radius"] == 30_000
    assert found[0].formatted_address.startswith("103台灣臺北市")

    fake_google.suggestions = [
        {"placePrediction": {"placeId": "ChIJaddr000001", "text": {"text": "台北車站, 中正區, 台北市"},
                             "structuredFormat": {"mainText": {"text": "台北車站"},
                                                  "secondaryText": {"text": "中正區, 台北市"}}}},
        {"queryPrediction": {"text": {"text": "台北"}}},
    ]
    suggestions = places.autocomplete("台北車站", "token-1234567", deadline=deadline())
    body = fake_google.calls[-1]["body"]
    assert body["sessionToken"] == "token-1234567" and body["includedRegionCodes"] == ["tw"]
    assert suggestions == [{"place_id": "ChIJaddr000001", "text": "台北車站, 中正區, 台北市",
                            "main": "台北車站", "secondary": "中正區, 台北市"}]


def test_resolve_uses_only_essentials_fields_and_rejects_places_outside_taiwan(fake_google):
    fake_google.details["ChIJaddr000001"] = {"id": "ChIJaddr000001",
                                             "location": {"latitude": 25.0478, "longitude": 121.517},
                                             "shortFormattedAddress": "中正區北平西路3號"}
    fake_google.details["ChIJtokyo00001"] = {"id": "ChIJtokyo00001",
                                             "location": {"latitude": 35.68, "longitude": 139.76}}
    found = places.resolve("ChIJaddr000001", "token-1234567", deadline=deadline())
    call = fake_google.calls[0]
    assert call["method"] == "GET" and call["url"].endswith("/places/ChIJaddr000001")
    assert call["params"] == {"languageCode": "zh-TW", "regionCode": "tw", "sessionToken": "token-1234567"}
    assert call["headers"]["X-Goog-FieldMask"] == "id,location,shortFormattedAddress,formattedAddress"
    assert found == {"place_id": "ChIJaddr000001", "lat": 25.0478, "lng": 121.517, "label": "中正區北平西路3號"}
    assert places.resolve("ChIJtokyo00001", None, deadline=deadline()) is None
    assert "sessionToken" not in fake_google.calls[-1]["params"]


def test_matrix_body_per_travel_mode(fake_google):
    origin = [TAIPEI_STATION]
    dests = [(25.0330, 121.5654), (25.0478, 121.5170)]
    depart = datetime(2026, 12, 12, 9, 0, tzinfo=timezone(timedelta(hours=8)))
    drive = routing.matrix(origin, dests, "DRIVE", deadline=deadline())
    transit = routing.matrix(origin, dests, "TRANSIT", deadline=deadline(), departure=depart,
                             transit_modes=("BUS",))
    routing.matrix(origin, dests, "WALK", deadline=deadline())
    bodies = [c["body"] for c in fake_google.calls]
    assert bodies[0]["routingPreference"] == "TRAFFIC_UNAWARE" and "departureTime" not in bodies[0]
    assert bodies[1]["departureTime"] == "2026-12-12T01:00:00Z"
    assert bodies[1]["transitPreferences"] == {"allowedTravelModes": ["BUS"], "routingPreference": "LESS_WALKING"}
    assert "routingPreference" not in bodies[1] and "routingPreference" not in bodies[2]
    assert bodies[0]["origins"][0] == {"waypoint": {"location": {"latLng": {"latitude": 25.0478,
                                                                            "longitude": 121.517}}}}
    assert fake_google.calls[0]["headers"]["X-Goog-FieldMask"] == routing.MATRIX_FIELDS
    # 序號 0 被省略、同一點的距離 0 被省略，照樣讀得到。
    assert set(drive) == {(0, 0), (0, 1)} and drive[(0, 1)].meters == 0
    assert transit[(0, 0)].seconds > drive[(0, 0)].seconds


def test_matrix_skips_missing_routes_and_splits_big_transit_requests(fake_google):
    dests = [(25.0 + i * 0.001, 121.5) for i in range(150)]
    fake_google.no_route = {dests[120]}
    depart = datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc)
    result = routing.matrix([TAIPEI_STATION], dests, "TRANSIT", deadline=deadline(), departure=depart,
                            transit_modes=("BUS",))
    assert [len(c["body"]["destinations"]) for c in fake_google.calls] == [100, 50]
    assert len(result) == 149 and (0, 120) not in result and (0, 149) in result
    with pytest.raises(ValueError):
        routing.matrix([TAIPEI_STATION], dests, "TRANSIT", deadline=deadline())


def test_transit_routes_parse_every_step_and_count_the_wait(monkeypatch):
    depart = datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc)
    board = depart + timedelta(minutes=20)

    def send(method, url, **kwargs):
        return 200, {"routes": [{"duration": "2400s", "distanceMeters": 9000, "legs": [{"steps": [
            walk_step(300), transit_step("SUBWAY", board, board + timedelta(minutes=15),
                                         agency="臺北大眾捷運股份有限公司", line="板南線"),
            walk_step(240)]}]}]}

    monkeypatch.setattr(client, "send", send)
    routes = routing.transit_routes(TAIPEI_STATION, (25.03, 121.56), depart, ("SUBWAY", "LIGHT_RAIL"),
                                    deadline=deadline())
    assert len(routes) == 1
    route = routes[0]
    ride = route.steps[1]
    assert (ride.vehicle_type, ride.agencies, ride.line_name, ride.headway_seconds, ride.stop_count) == (
        "SUBWAY", ("臺北大眾捷運股份有限公司",), "板南線", 600, 5)
    assert ride.departure_stop == "上車站" and ride.arrival_time == board + timedelta(minutes=15)
    # 走 5 分到站、等到第 20 分的車、坐 15 分、再走 4 分 = 39 分。
    assert route.door_to_door_seconds(depart) == 39 * 60


@pytest.mark.parametrize("failure, kind", [
    (requests.Timeout(), "timeout"),
    (requests.ConnectionError(), "network"),
    ((500, {"error": {"status": "INTERNAL"}}), "http"),
    ((200, None), "bad_response"),
])
def test_failures_become_google_errors_without_logging_the_key_or_the_request(fake_google, caplog, failure, kind):
    fake_google.failures = {"searchNearby": failure}
    with caplog.at_level(logging.WARNING):
        with pytest.raises(client.GoogleError) as exc:
            places.nearby(*TAIPEI_STATION, 5000, ["park"], deadline=deadline())
    assert exc.value.kind == kind
    assert KEY not in caplog.text and "25.0478" not in caplog.text


def test_no_call_is_sent_once_the_deadline_has_passed(fake_google):
    with pytest.raises(client.GoogleError) as exc:
        places.nearby(*TAIPEI_STATION, 5000, ["park"], deadline=deadline(0))
    assert exc.value.kind == "deadline" and fake_google.calls == []


def test_parallel_keeps_errors_in_place():
    def ok():
        return 1

    def bad():
        raise client.GoogleError("http", 500)

    results = client.parallel([ok, bad, ok], deadline())
    assert results[0] == 1 and results[2] == 1 and isinstance(results[1], client.GoogleError)
    assert client.parallel([], deadline()) == []
