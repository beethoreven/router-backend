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


# 2026-12-11 用公開地標實測 Compute Routes 得到的車種、業者、路線（modes.py 檔頭）。
@pytest.mark.parametrize("vehicle, agencies, line, short, expected", [
    ("SUBWAY", ["臺北大眾捷運股份有限公司"], "文湖線", "Wenhu Line", "metro"),
    ("SUBWAY", ["新北大眾捷運股份有限公司"], "環狀線", "Circular Line", "metro"),
    ("SUBWAY", ["桃園捷運"], "台北車站-機場第二航廈", "機場線直達車", "metro"),
    ("SUBWAY", ["台中捷運"], "五日、文新北屯線", "綠線", "metro"),
    ("SUBWAY", ["高雄捷運"], "大寮-哈瑪星", "橘線", "metro"),
    ("TRAM", ["新北大眾捷運股份有限公司"], "淡海輕軌", "Danhai LRT", "metro"),
    ("TRAM", ["高雄捷運"], "籬仔內-籬仔內", "高雄輕軌1號線(順行)", "metro"),
    ("LONG_DISTANCE_TRAIN", ["台灣鐵路管理局"], "區間車", "Local Train", None),
    ("HIGH_SPEED_TRAIN", ["台灣高鐵"], "高鐵", "High-Speed Rail", None),
    ("BUS", ["欣欣客運"], "富德-松山車站", "611", "bus"),
    ("BUS", ["指南客運"], "錦繡-雙和醫院", "橘9", "bus"),
    ("BUS", ["新北市新巴士"], "灰磘-秀山站", "F513", "bus"),
    ("BUS", ["淡水客運"], "捷運淡水站-情人橋", "115平日觀光公車", "bus"),
    ("BUS", ["高雄客運"], "高鐵左營站-佛光山", "E02哈佛快線", "bus"),
    ("BUS", ["高雄客運"], "旗山北站-鳳山", "8010區間車", "bus"),
    ("BUS", ["國光客運"], "臺北-桃園機場", "1819", None),
    ("BUS", ["豪泰客運"], "台北-新竹", "2011", None),
    ("BUS", ["和欣客運"], "台北-台南", "7500F經新竹、麻豆", None),
    ("BUS", ["南投客運"], "臺中-埔里", "6670H台灣好行埔里線", None),
    ("BUS", ["高雄客運"], "高雄-枋寮", "9117A", None),
    ("BUS", ["大有巴士"], "台北-大園", "1961", None),
])
def test_step_mode_matches_what_google_returns_in_taiwan(vehicle, agencies, line, short, expected):
    assert modes.step_mode(vehicle, agencies, line, short) == expected


def test_an_intercity_coach_is_named_as_such_when_rejected():
    coach = TransitStep("TRANSIT", 3600, 70000, vehicle_type="BUS", agencies=("豪泰客運",),
                        line_name="台北-新竹", line_short_name="2011")
    check = modes.check_route(_route(WALK, coach, WALK), ("bus",))
    assert not check.ok and check.reason == "找到的路線要搭客運"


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
