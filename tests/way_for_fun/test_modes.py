"""交通方式：請求格式，以及大眾運輸路線逐步檢查只用了勾選的方式。"""

from __future__ import annotations

import pytest

from apps.way_for_fun import modes
from apps.way_for_fun.google_maps.routing import TransitRoute, TransitStep


@pytest.mark.parametrize("value, expected", [
    (["walk", "drive"], ("drive", "walk")),
    (["metro"], ("metro",)),
    (["drive", "bus", "metro", "walk"], ("drive", "bus", "metro", "walk")),
    ([], None), (["drive", "drive"], None), (["train"], None), ("drive", None), (None, None),
    ([1], None), (["drive", "bus", "metro", "walk", "walk"], None),
])
def test_parse(value, expected):
    assert modes.parse(value) == expected


def test_request_preferences():
    assert modes.request_transit_modes(("bus",)) == ("BUS",)
    assert modes.request_transit_modes(("metro",)) == ("SUBWAY", "LIGHT_RAIL")
    assert modes.request_transit_modes(("drive", "bus", "metro")) == ("BUS", "SUBWAY", "LIGHT_RAIL")
    assert modes.request_transit_modes(("drive", "walk")) == ()
    assert modes.uses_transit(("walk", "metro")) and not modes.uses_transit(("drive", "walk"))


@pytest.mark.parametrize("vehicle, agencies, line, expected", [
    ("BUS", ["臺北市公車"], "307", "bus"),
    ("TROLLEYBUS", [], "", "bus"),
    ("INTERCITY_BUS", ["國光客運"], "1819", None),
    ("SUBWAY", ["臺北大眾捷運股份有限公司"], "板南線", "metro"),
    ("METRO_RAIL", [], "", "metro"),
    ("MONORAIL", [], "", "metro"),
    ("TRAM", ["新北大眾捷運股份有限公司"], "淡海輕軌", "metro"),
    ("GONDOLA_LIFT", ["臺北大眾捷運股份有限公司"], "貓空纜車", "metro"),
    ("GONDOLA_LIFT", ["Taipei Rapid Transit Corporation"], "Maokong Gondola", "metro"),
    ("CABLE_CAR", ["日月潭纜車"], "日月潭纜車", None),
    ("HEAVY_RAIL", ["桃園大眾捷運股份有限公司"], "機場線", "metro"),
    ("COMMUTER_TRAIN", ["Taoyuan Metro"], "Airport MRT", "metro"),
    ("HEAVY_RAIL", ["臺灣鐵路股份有限公司"], "區間車", None),
    ("RAIL", ["臺灣鐵路股份有限公司"], "自強", None),
    ("HIGH_SPEED_TRAIN", ["台灣高鐵"], "高鐵", None),
    ("FERRY", [], "", None),
    ("OTHER", [], "", None),
])
def test_step_mode(vehicle, agencies, line, expected):
    assert modes.step_mode(vehicle, agencies, line) == expected


def _route(*steps, meters=5000):
    return TransitRoute(seconds=sum(s.seconds for s in steps), meters=meters, steps=tuple(steps))


def _ride(vehicle, agency="臺北市公車"):
    return TransitStep("TRANSIT", 600, 3000, vehicle_type=vehicle, agencies=(agency,))


WALK = TransitStep("WALK", 300, 300)


def test_a_route_that_mixes_in_an_unselected_mode_is_rejected():
    route = _route(WALK, _ride("BUS"), WALK, _ride("SUBWAY", "臺北大眾捷運股份有限公司"), WALK)
    assert modes.check_route(route, ("bus", "metro")).ok
    bus_only = modes.check_route(route, ("bus",))
    assert not bus_only.ok and bus_only.reason == "找到的路線要搭捷運"
    train = modes.check_route(_route(WALK, _ride("HEAVY_RAIL", "臺灣鐵路股份有限公司")), ("bus", "metro"))
    assert not train.ok and train.reason == "找到的路線要搭火車"


def test_a_walking_only_route_follows_the_one_kilometre_rule():
    short = _route(WALK, meters=900)
    assert modes.check_route(short, ("bus",)).ok and modes.check_route(short, ("bus",)).walk_only
    long = _route(WALK, meters=1500)
    assert not modes.check_route(long, ("bus",)).ok
    assert modes.check_route(long, ("bus", "walk")).ok
