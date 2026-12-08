"""排行程的搜尋：只用勾選的交通方式、車子的位置、硬限制、評分、效能（手做的交通時間表，不碰 Google）。"""

from __future__ import annotations

import itertools
import random
import time

from apps.way_for_fun.planner import diagnose
from apps.way_for_fun.planner.model import (DRIVE, HOME, TRANSIT, WALK, LegTime, Routine, Stop, TravelTable)
from apps.way_for_fun.planner.search import Limits, leg_options, search, simulate


def stop(i, *, spans=((9 * 60, 17 * 60),), stay=60, required=True, last_entry=None, booked=None,
         setting="indoor", closed="", nursing=False):
    return Stop(index=i, key=f"od:{i}", name=f"地點{i}", lat=25.0, lng=121.5, category="park",
                category_label="公園", setting=setting, stay=stay, min_stay=max(15, stay // 2), required=required,
                spans=spans, last_entry=last_entry, hours_source="open_data", closed_reason=closed, booked=booked,
                nursing_room=nursing)


def table(modes, minutes: dict[str, int] | None = None, n=2, meters=5000, overrides=None):
    """每種方式兩兩之間都是同一個時間（overrides 可以改特定的組合）。"""
    minutes = minutes or {DRIVE: 20, TRANSIT: 35, WALK: 60}
    t = TravelTable(tuple(modes))
    nodes = range(n + 1)
    for mode, m in minutes.items():
        for a, b in itertools.permutations(nodes, 2):
            t.legs[(mode, a, b)] = LegTime(m, meters)
    for key, value in (overrides or {}).items():
        if value is None:
            t.legs.pop(key, None)
        else:
            t.legs[key] = value
    return t


ROUTINE = Routine(months=8, feed_interval=None)
LIMITS = Limits(earliest_depart=9 * 60, latest_home=20 * 60)


def run(stops, t, *, routine=ROUTINE, limits=LIMITS):
    return search({s.index: s for s in stops}, t, routine, limits, weekday=False)


def all_modes(plan):
    return [s.mode for leg in plan.legs for s in leg.segments]


def car_positions_ok(plan, drive_selected):
    """重新走一次每一段，確認車子只在人在車旁邊時才開，而且最後一定在家。"""
    car = HOME if drive_selected else None
    here = HOME
    for leg in plan.legs:
        for seg in leg.segments:
            assert seg.frm == here
            if seg.mode == DRIVE:
                assert car == here, "車不在身邊卻開車"
                car = seg.to
            here = seg.to
    assert here == HOME
    assert car in (None, HOME), "車沒有開回家"
    return True


def test_drive_only_drives_every_leg_and_brings_the_car_home():
    plans = run([stop(1), stop(2)], table(("drive",))).plans
    assert plans
    best = plans[0]
    assert set(all_modes(best)) == {DRIVE}
    assert car_positions_ok(best, True)
    assert len(best.legs) == 3 and best.travel == 60


def test_transit_only_never_drives_and_never_walks_far():
    best = run([stop(1), stop(2)], table(("bus",))).plans[0]
    assert set(all_modes(best)) == {TRANSIT}
    assert car_positions_ok(best, False)


def test_drive_and_walk_fetches_the_car_and_ends_at_home():
    # 兩個地點走路 5 分，開車進出 20 分：開車到 1、走到 2、走回 1 取車、開回家
    t = table(("drive", "walk"), {DRIVE: 20, WALK: 90}, overrides={
        (WALK, 1, 2): LegTime(5, 400), (WALK, 2, 1): LegTime(5, 400), (DRIVE, 1, 2): LegTime(12, 4000),
        (DRIVE, 2, 1): LegTime(12, 4000)})
    best = run([stop(1), stop(2)], t).plans[0]
    assert car_positions_ok(best, True)
    assert best.choices()[-1] == [WALK, DRIVE], best.choices()
    assert best.legs[-1].segments[0].to == best.order[0]


def test_short_walk_is_allowed_without_the_walk_mode_but_long_ones_are_not():
    near = table(("bus",), {TRANSIT: 30}, overrides={(WALK, 1, 2): LegTime(8, 600), (WALK, 2, 1): LegTime(8, 600)})
    best = run([stop(1), stop(2)], near).plans[0]
    walk = [s for leg in best.legs for s in leg.segments if s.mode == WALK]
    assert walk and all(s.walkable and s.meters <= 1000 for s in walk)
    far = table(("bus",), {TRANSIT: 30}, overrides={(WALK, 1, 2): LegTime(8, 1200), (WALK, 2, 1): LegTime(8, 1200)})
    assert WALK not in all_modes(run([stop(1), stop(2)], far).plans[0])


def test_random_cases_never_use_an_unselected_mode():
    rng = random.Random(20261208)
    mode_sets = [("drive",), ("bus",), ("metro",), ("walk",), ("drive", "walk"), ("bus", "walk"),
                 ("drive", "metro"), ("drive", "bus", "metro", "walk")]
    for case in range(60):
        modes = mode_sets[case % len(mode_sets)]
        n = rng.randint(1, 4)
        t = TravelTable(modes)
        for a, b in itertools.permutations(range(n + 1), 2):
            for mode in (DRIVE, TRANSIT, WALK):
                if rng.random() < 0.85:
                    t.legs[(mode, a, b)] = LegTime(rng.randint(5, 70), rng.choice([300, 900, 1500, 8000]))
        stops = [stop(i, stay=rng.choice([30, 60, 90])) for i in range(1, n + 1)]
        for plan in run(stops, t).plans:
            car_positions_ok(plan, "drive" in modes)
            assert plan.travel <= 240
            for seg in (s for leg in plan.legs for s in leg.segments):
                if seg.mode == DRIVE:
                    assert "drive" in modes
                elif seg.mode == TRANSIT:
                    assert "bus" in modes or "metro" in modes
                else:
                    assert "walk" in modes or seg.meters <= 1000


def test_total_travel_over_240_is_not_feasible_and_is_explained():
    t = table(("drive",), {DRIVE: 70}, n=3)
    stops = {i: stop(i, stay=30) for i in (1, 2, 3)}
    assert not search(stops, t, ROUTINE, LIMITS, weekday=False).plans
    reasons = diagnose.overall(stops, t, ROUTINE, LIMITS, False)
    over = next(r for r in reasons if r["code"] == "TOTAL_TRAVEL_OVER_LIMIT")
    assert over["actual"] == 280 and over["over_by"] == 40
    sugg = diagnose.suggestions(stops, t, ROUTINE, LIMITS, False, None)
    assert sugg[0]["action"] == "remove" and len(sugg[0]["places"]) == 1


def test_optional_places_are_suggested_for_removal_first():
    t = table(("drive",), {DRIVE: 70}, n=3)
    stops = {1: stop(1, stay=30), 2: stop(2, stay=30, required=False), 3: stop(3, stay=30)}
    sugg = diagnose.suggestions(stops, t, ROUTINE, LIMITS, False, None)
    assert sugg[0]["places"] == ["od:2"]


def test_single_round_trip_over_the_limit_and_unreachable_places():
    t = table(("bus",), {TRANSIT: 30}, overrides={(TRANSIT, 0, 1): LegTime(130, 1), (TRANSIT, 1, 0): LegTime(130, 1),
                                                  (TRANSIT, 0, 2): None, (TRANSIT, 1, 2): None})
    stops = {1: stop(1), 2: stop(2)}
    codes = {r["places"][0]: r["code"] for r in diagnose.per_stop(stops, t, ROUTINE, LIMITS)}
    assert codes == {"od:1": "SINGLE_ROUNDTRIP_OVER_LIMIT", "od:2": "MODE_UNREACHABLE"}
    assert "只用公車" in diagnose.per_stop(stops, t, ROUTINE, LIMITS)[1]["message"]


def test_closed_and_last_entry():
    t = table(("drive",))
    closed = {1: stop(1, spans=(), closed="這天休館")}
    assert not run(list(closed.values()), t).plans
    assert diagnose.per_stop(closed, t, ROUTINE, LIMITS)[0]["code"] == "CLOSED_ON_DATE"
    late = {1: stop(1, spans=((9 * 60, 17 * 60),), last_entry=9 * 60 + 10)}
    assert not run(list(late.values()), t).plans
    reason = diagnose.per_stop(late, t, ROUTINE, LIMITS)[0]
    assert reason["code"] == "LAST_ENTRY_MISSED" and "09:10" in reason["message"]


def test_waits_for_opening_and_respects_closing():
    t = table(("drive",))
    best = run([stop(1, spans=((10 * 60, 12 * 60),), stay=150)], t).plans[0]
    v = best.visits[0]
    assert v.enter >= 10 * 60 and v.leave <= 12 * 60
    assert v.stay == 12 * 60 - v.enter and best.shortfall == 150 - v.stay


def test_booked_session_is_kept_or_reported():
    t = table(("drive",))
    best = run([stop(1, booked=(10 * 60, 11 * 60), stay=60)], t).plans[0]
    assert best.visits[0].enter == 10 * 60 and best.visits[0].leave == 11 * 60
    early = {1: stop(1, booked=(9 * 60 + 10, 10 * 60), stay=50)}
    assert not run(list(early.values()), t).plans
    assert diagnose.per_stop(early, t, ROUTINE, LIMITS)[0]["code"] == "SESSION_CONFLICT"


def test_home_too_late():
    t = table(("drive",), {DRIVE: 40})
    limits = Limits(earliest_depart=9 * 60, latest_home=12 * 60)
    stops = {1: stop(1, stay=120)}
    assert not search(stops, t, ROUTINE, limits, weekday=False).plans
    reasons = diagnose.overall(stops, t, ROUTINE, limits, False)
    assert reasons[0]["code"] == "HOME_TOO_LATE"
    sugg = diagnose.suggestions(stops, t, ROUTINE, limits, False, None)
    assert any(s["action"] == "shorter_stays" for s in sugg)


def test_pin_replays_the_same_plan_and_rejects_impossible_modes():
    t = table(("drive", "walk"))
    stops = {1: stop(1), 2: stop(2)}
    best = search(stops, t, ROUTINE, LIMITS, weekday=False).plans[0]
    again, code = simulate(stops, t, ROUTINE, LIMITS, best.order, best.choices(), best.depart, weekday=False)
    assert code == "" and again.home == best.home and again.choices() == best.choices()
    # 只勾公車時，存下來的開車行程不能重算成功（絕不偷偷換方式）
    bus = table(("bus",))
    _, code = simulate(stops, bus, ROUTINE, LIMITS, best.order, [[DRIVE]] * 3, best.depart, weekday=False)
    assert code == "MODE_UNREACHABLE"


def test_leg_options_follow_the_car():
    t = table(("drive", "walk"))
    # 車在身邊：可以開、也可以留下車走路
    assert {tuple(s.mode for s in segs) for segs, _, _ in leg_options(t, 1, 2, 1, final=False)} == {(DRIVE,), (WALK,)}
    # 最後一段車在身邊：一定開回家
    assert {tuple(s.mode for s in segs) for segs, _, _ in leg_options(t, 1, HOME, 1, final=True)} == {(DRIVE,)}
    # 車停在 1、人在 2 要回家：先走回 1 取車再開回家
    assert [tuple(s.mode for s in segs) for segs, _, _ in leg_options(t, 2, HOME, 1, final=True)] == [(WALK, DRIVE)]


def test_naps_feeds_and_car_seat_rules():
    routine = Routine(months=6, feed_interval=180, earliest_depart=8 * 60 + 30)
    t = table(("drive",), {DRIVE: 100})
    best = run([stop(1, stay=90, nursing=True)], t, routine=routine).plans[0]
    kinds = {r["kind"] for r in best.routine}
    assert "nap" in kinds
    for item in best.routine:
        if item["kind"] == "feed":
            assert "途中" not in item["where"]       # 餵奶只排在停留點或家裡
    assert any(r["kind"] == "rest" for r in best.routine) or best.penalties.get("car_seat") is None


def test_six_places_worst_case_finishes_within_three_seconds():
    modes = ("drive", "bus", "metro", "walk")
    rng = random.Random(6)
    t = TravelTable(modes)
    for a, b in itertools.permutations(range(7), 2):
        t.legs[(DRIVE, a, b)] = LegTime(rng.randint(5, 25), 5000)
        t.legs[(TRANSIT, a, b)] = LegTime(rng.randint(10, 35), 5000)
        t.legs[(WALK, a, b)] = LegTime(rng.randint(5, 40), rng.choice([500, 2000]))
    stops = [stop(i, stay=30, spans=((8 * 60, 21 * 60),)) for i in range(1, 7)]
    started = time.perf_counter()
    result = run(stops, t, limits=Limits(earliest_depart=8 * 60, latest_home=21 * 60))
    elapsed = time.perf_counter() - started
    assert result.plans
    assert elapsed < 3.0, f"{elapsed:.2f}s"
