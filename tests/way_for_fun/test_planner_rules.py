"""排行程的細部規則：緩衝、步行即可、可達性、作息、營業時段、pin（各自一個小案例）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from apps.way_for_fun.google_maps import details as gdetails
from apps.way_for_fun.google_maps.routing import TransitRoute, TransitStep
from apps.way_for_fun import categories
from apps.way_for_fun.planner import diagnose, plan as planner, routine as routine_mod, verify
from apps.way_for_fun.planner.model import DRIVE, HOME, TRANSIT, WALK, Leg, LegTime, Plan, Routine, Segment, Visit
from apps.way_for_fun.planner.search import Limits, search
from shared import timeutil
from shared.payload import PayloadError
from tests.way_for_fun.test_planner_api import NOW, request, snapshot
from tests.way_for_fun.test_planner_api import _config, google  # noqa: F401  (fixtures)
from tests.way_for_fun.test_planner_search import ROUTINE, run, stop, table

LIMITS = Limits(earliest_depart=9 * 60, latest_home=20 * 60)


def test_fetch_car_buffer_sits_between_the_walk_and_the_drive():
    leg = Leg(2, HOME, (Segment(WALK, 2, 1, 8, 500), Segment(DRIVE, 1, HOME, 20, 9000)), 743, 776)
    assert [(s.mode, t) for s, t in leg.timed()] == [(WALK, 743), (DRIVE, 756)]


def test_the_ten_percent_home_buffer_is_not_travel_time():
    # 開車單程 118 分：來回 236 ≤ 240；回家的 10%（12 分）是緩衝，不算進 240
    t = table(("drive",), {DRIVE: 118}, n=1)
    best = run([stop(1, stay=30)], t).plans[0]
    assert best.travel == 236
    assert best.legs[-1].home_slack == 12 and best.home == best.legs[-1].depart + 118 + 12


def test_metro_elevator_minutes_are_an_arrival_buffer():
    t = table(("metro",), {TRANSIT: 30}, n=1)
    best = run([stop(1, stay=30)], t).plans[0]
    v = best.visits[0]
    assert v.ready - v.arrive == 10 + 6          # 捷運抵達 10 分 + 一進一出 3+3
    t.metro_extra[(0, 1)] = 9                    # 驗證後：搭了兩段捷運（進、轉、出）
    v = run([stop(1, stay=30)], t).plans[0].visits[0]
    assert v.ready - v.arrive == 10 + 9


def test_a_walk_only_transit_route_is_not_a_bus_ride():
    walk_only = TransitRoute(480, 600, (TransitStep("WALK", 480, 600),))
    best, _, reason = verify._best_transit([walk_only], ("bus",), NOW)
    assert best is None and "走路" in reason


def test_a_place_reachable_only_through_another_stop_is_not_called_unreachable():
    t = table(("drive",), {DRIVE: 20}, overrides={(DRIVE, 0, 2): None, (DRIVE, 2, 0): None, (DRIVE, 1, 2): None,
                                                   (DRIVE, 2, 1): None, (WALK, 1, 2): LegTime(8, 600),
                                                   (WALK, 2, 1): LegTime(8, 600)})
    stops = {1: stop(1), 2: stop(2, last_entry=9 * 60 + 10)}
    assert not search(stops, t, ROUTINE, LIMITS, weekday=False).plans
    codes = [r["code"] for r in diagnose.per_stop(stops, t, ROUTINE, LIMITS)]
    assert "MODE_UNREACHABLE" not in codes and codes == ["LAST_ENTRY_MISSED"]


def test_stops_that_cannot_be_chained_get_a_reason():
    # 兩個地點各自跟家之間有公車，但之間沒有任何路線
    t = table(("bus",), {TRANSIT: 30}, overrides={(TRANSIT, 1, 2): None, (TRANSIT, 2, 1): None})
    stops = {1: stop(1), 2: stop(2)}
    assert not search(stops, t, ROUTINE, LIMITS, weekday=False).plans
    reasons = diagnose.overall(stops, t, ROUTINE, LIMITS, False)
    assert reasons and reasons[0]["code"] == "MODE_UNREACHABLE"


def test_earlier_departure_suggestion_never_goes_before_soonest():
    t = table(("drive",), {DRIVE: 40})
    stops = {1: stop(1, stay=120)}
    limits = Limits(earliest_depart=10 * 60, latest_home=13 * 60 + 30)
    sugg = diagnose.suggestions(stops, t, ROUTINE, limits, False, None, soonest=9 * 60 + 30)
    early = next(s for s in sugg if s["action"] == "earlier_depart")
    assert early["result"]["depart"] >= "09:30"
    assert not any(s["action"] == "earlier_depart"
                   for s in diagnose.suggestions(stops, t, ROUTINE, limits, False, None, soonest=10 * 60))


def test_google_periods_over_several_days_open_the_days_in_between():
    d = gdetails.PlaceDetails(place_id="z" * 12, name="", lat=25.0, lng=121.5, has_regular=True,
                              regular_periods=({"open": {"day": 5, "hour": 9}, "close": {"day": 0, "hour": 18}},))
    today = date(2026, 12, 8)
    friday, saturday, sunday, monday = (date(2026, 12, 25) + timedelta(days=i) for i in range(4))
    assert gdetails.spans_on(d, friday, today)[0] == [(540, 1440)]
    assert gdetails.spans_on(d, saturday, today)[0] == [(0, 1440)]
    assert gdetails.spans_on(d, sunday, today)[0] == [(0, 1080)]
    assert gdetails.spans_on(d, monday, today)[0] == []


# ---------------------------------------------------------------- 作息

def _plan(legs, visits, depart, home):
    return Plan(order=tuple(v.stop for v in visits), depart=depart, legs=legs, visits=visits, home=home,
                travel=sum(l.minutes for l in legs), wait=0, shortfall=0)


def test_nap_in_the_car_that_runs_into_arrival_warns_even_after_a_car_pickup():
    s1 = stop(1, setting="outdoor")
    # 開車到 1 → 走到 2 → 走回 1 取車（5 分緩衝）→ 開車回家；小睡落在最後開車到家之後
    legs = [Leg(HOME, 1, (Segment(DRIVE, HOME, 1, 30, 1),), 540, 570),
            Leg(1, HOME, (Segment(WALK, 1, 2, 10, 500), Segment(DRIVE, 2, HOME, 60, 1)), 640, 715)]
    visits = [Visit(1, 570, 585, 585, 630, 640, 45, 0)]
    plan = _plan(legs, visits, 540, 715)
    routine = Routine(months=8, naps=((650, 740),), feed_interval=None)
    routine_mod.evaluate(plan, {1: s1}, routine, weekday=False)
    nap = next(r for r in plan.routine if r["kind"] == "nap")
    assert "不要讓寶寶留在汽座上" in nap["note"]


def test_nap_from_home_into_the_car_is_shown_and_counted():
    legs = [Leg(HOME, 1, (Segment(DRIVE, HOME, 1, 60, 1),), 540, 600),
            Leg(1, HOME, (Segment(DRIVE, 1, HOME, 60, 1),), 700, 766)]
    visits = [Visit(1, 600, 615, 615, 690, 700, 75, 0)]
    plan = _plan(legs, visits, 540, 766)
    routine_mod.evaluate(plan, {1: stop(1)}, Routine(months=8, naps=((500, 620),), feed_interval=None),
                         weekday=False)
    assert any(r["kind"] == "nap" for r in plan.routine)
    assert plan.penalties.get("nap_interrupted", 0) >= 15


def test_feeds_keep_the_interval_inside_one_long_stop():
    legs = [Leg(HOME, 1, (Segment(DRIVE, HOME, 1, 10, 1),), 480, 490),
            Leg(1, HOME, (Segment(DRIVE, 1, HOME, 10, 1),), 1100, 1111)]
    visits = [Visit(1, 490, 505, 505, 1090, 1100, 585, 0)]
    plan = _plan(legs, visits, 480, 1111)
    routine_mod.evaluate(plan, {1: stop(1, spans=((480, 1200),))}, Routine(months=5, naps=(), feed_interval=180),
                         weekday=False)
    starts = [int(r["start"][:2]) * 60 + int(r["start"][3:]) for r in plan.routine if r["kind"] == "feed"]
    assert len(starts) >= 3 and all(b - a == 180 for a, b in zip(starts[1:], starts[2:]))


def _minutes(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:])


def test_nap_lists_every_place_and_feed_moves_out_of_the_nap():
    # 15:00 出門、捷運 16:48–17:05 到公園、待到 18:21：小睡 17:00–18:15 從車上睡到公園
    legs = [Leg(HOME, 1, (Segment(TRANSIT, HOME, 1, 17, 1),), 1008, 1025),
            Leg(1, HOME, (Segment(TRANSIT, 1, HOME, 8, 1),), 1101, 1109)]
    visits = [Visit(1, 1025, 1041, 1041, 1091, 1101, 50, 0)]
    plan = _plan(legs, visits, 1008, 1109)
    routine_mod.evaluate(plan, {1: stop(1, spans=((0, 1440),))},
                         Routine(months=8, naps=((1020, 1095),), feed_interval=210), weekday=False)
    nap = next(r for r in plan.routine if r["kind"] == "nap")
    assert nap["where"].startswith("搭車途中 → 在")
    for feed in (r for r in plan.routine if r["kind"] == "feed"):
        start = _minutes(feed["start"])
        overlaps = start < 1095 and start + routine_mod.FEED_MINUTES > 1020
        assert not overlaps or "等醒來再餵" in feed["note"]


def test_feed_goes_after_the_nap_when_the_stop_is_long_enough():
    legs = [Leg(HOME, 1, (Segment(DRIVE, HOME, 1, 10, 1),), 600, 610),
            Leg(1, HOME, (Segment(DRIVE, 1, HOME, 10, 1),), 900, 911)]
    visits = [Visit(1, 610, 625, 625, 890, 900, 265, 0)]
    plan = _plan(legs, visits, 600, 911)
    routine_mod.evaluate(plan, {1: stop(1, spans=((0, 1440),))},
                         Routine(months=8, naps=((660, 750),), feed_interval=240), weekday=False)
    feeds = [_minutes(r["start"]) for r in plan.routine if r["kind"] == "feed"]
    assert feeds and all(not (f < 750 and f + routine_mod.FEED_MINUTES > 660) for f in feeds)


def test_lunch_at_home_is_not_a_missed_lunch():
    legs = [Leg(HOME, 1, (Segment(DRIVE, HOME, 1, 20, 1),), 540, 560),
            Leg(1, HOME, (Segment(DRIVE, 1, HOME, 20, 1),), 640, 662)]
    visits = [Visit(1, 560, 575, 575, 630, 640, 55, 0)]
    plan = _plan(legs, visits, 540, 700)        # 11:40 到家，家裡有 11:40 之後的午餐時間
    plan.home = 700
    routine_mod.evaluate(plan, {1: stop(1)}, Routine(months=10, feed_interval=None), weekday=False)
    assert "lunch_missing" not in plan.penalties


@pytest.mark.parametrize("naps", [[{"start": "05:00", "end": "06:00"}],
                                  [{"start": "09:00", "end": "10:30"}, {"start": "10:00", "end": "11:00"}]])
def test_manual_naps_must_be_inside_the_day_and_not_overlap(naps):
    with pytest.raises(PayloadError):
        routine_mod.parse({"naps": naps}, 8)


# ---------------------------------------------------------------- 流程

def test_pin_departure_in_the_past_moves_to_the_earliest_departure(google):  # noqa: F811
    today = NOW.date()
    first = planner.plan(snapshot(), request(["od:1"], day=today + timedelta(days=1)), now=NOW)
    pin = dict(first["pin"], depart="06:00")
    again = planner.plan(snapshot(), request(["od:1"], day=today, pin=pin), now=NOW)
    assert again["status"] == "ok"
    assert again["summary"]["depart"] >= "10:10"    # 現在 10:00，最快 10:10 出門


def test_too_late_today_is_rejected_before_any_google_call(google):  # noqa: F811
    late = datetime(2026, 12, 8, 20, 30, tzinfo=timeutil.TAIPEI)
    with pytest.raises(PayloadError):
        planner.plan(snapshot(), request(["g:ChIJzoo0000001"], day=late.date()), now=late)
    assert google.calls == []


def test_pin_with_non_string_keys_is_a_bad_request():
    with pytest.raises(PayloadError):
        planner.parse_pin({"order": [1, "od:1"], "legs": [["drive"]] * 3, "depart": "09:00"}, ["od:1", "od:2"])


def test_change_date_uses_google_weekly_hours(google):  # noqa: F811
    pid = "ChIJzoo0000001"
    from tests.way_for_fun.conftest import place_json
    google.details[pid] = dict(place_json(pid, "兒童新樂園", 25.0970, 121.5146, primary_type="amusement_park"),
                               regularOpeningHours={"periods": [
                                   {"open": {"day": d, "hour": 9}, "close": {"day": d, "hour": 17}}
                                   for d in range(1, 7)]})
    sunday = date(2026, 12, 13)
    result = planner.plan(snapshot(), request([f"g:{pid}", "od:1"], day=sunday), now=NOW)
    change = next(s for s in result["suggestions"] if s["action"] == "change_date")
    assert change["result"]["date"] == "2026-12-14"


@pytest.mark.parametrize("name, short, expected", [
    ("淡水信義線", "Tamsui-Xinyi Line", "淡水信義線"),   # 捷運：nameShort 是英文
    ("307 撫遠街-板橋", "307", "307"),                   # 公車：路線號碼比較好認
    ("", "Tamsui-Xinyi Line", "Tamsui-Xinyi Line"),
    ("Some Line", "SL", "SL"),
    ("環狀線", "", "環狀線"),
])
def test_transit_line_label_prefers_chinese_metro_names(name, short, expected):
    assert verify.line_label(name, short) == expected


@pytest.mark.parametrize("name, primary, types, ok", [
    ("中山捷運站 （南京西路）", "park", ("park",), False),    # Google 標成 park 的車站出口
    ("中山", "subway_station", ("subway_station", "transit_station"), False),
    ("板橋轉運站", "", ("point_of_interest",), False),
    ("勝興車站", "tourist_attraction", ("tourist_attraction",), True),   # 古蹟車站照樣推薦
    ("二二八和平公園", "park", ("park",), True),
    ("某某網咖", "", (), False),
])
def test_google_stations_are_not_recommended(name, primary, types, ok):
    assert categories.google_family_place(name, primary, types) is ok
