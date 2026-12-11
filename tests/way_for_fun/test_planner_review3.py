"""第三輪審查的回歸測試：剪枝、驗證迴圈的退路、時段性的大眾運輸失敗、作息區塊、診斷、API 邊界。"""

from __future__ import annotations

import pytest

from apps.way_for_fun.google_maps.client import Deadline
from apps.way_for_fun.planner import diagnose, plan as plan_mod, routine as routine_mod, search as search_mod, verify
from apps.way_for_fun.planner.model import DRIVE, HOME, TRANSIT, WALK, LegTime, Stop, TravelTable
from apps.way_for_fun.planner.search import Limits, search
from apps.way_for_fun.planner.verify import Checked
from tests.way_for_fun.test_planner_api import NOW, SATURDAY, body, request, snapshot
from tests.way_for_fun.test_planner_api import _config, google, loaded  # noqa: F401  (fixtures)
from tests.way_for_fun.test_planner_search import LIMITS, ROUTINE, stop, table
from tests.way_for_fun.test_planner_settle import FakeVerifier


def _chain_stop(i, last_entry=None):
    return Stop(index=i, key=f"od:{i}", name=f"p{i}", lat=25.0, lng=121.5, category="park", category_label="",
                setting="indoor", stay=30, min_stay=15, spans=((0, 1440),), last_entry=last_entry,
                hours_source="open_data")


def test_pruning_keeps_the_earliest_state_when_it_is_the_only_feasible_one():
    # 每段走路 20 分（抵達緩衝 5）或捷運 12 分（緩衝 10 + 電梯 6）：走路交通多、時間早。第 5 站 13:46 停止入場，
    # 只有一路走路才趕得上；依成本只留 4 個狀態時，這個會被剪掉
    t = TravelTable(("metro", "walk"))
    for a, b in [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 0)]:
        t.legs[(WALK, a, b)] = LegTime(20, 1500)
        t.legs[(TRANSIT, a, b)] = LegTime(12, 3000)
    stops = {i: _chain_stop(i) for i in range(1, 5)} | {5: _chain_stop(5, last_entry=826)}
    plans = search(stops, t, ROUTINE, Limits(earliest_depart=540, latest_home=20 * 60), weekday=False).plans
    assert plans and plans[0].order == (1, 2, 3, 4, 5)


def test_departure_grid_matches_the_spec():
    assert search_mod.COARSE_STEP == 30 and search_mod.REFINE_STEPS == (15,)


def test_settle_falls_back_to_earlier_plans_when_a_re_search_finds_nothing():
    t = table(("drive", "walk"), {DRIVE: 20, WALK: 40})
    stops = {1: stop(1), 2: stop(2)}
    calls = {"n": 0}

    def candidates():
        calls["n"] += 1
        # 第一次有結果；之後（例如 CPU 預算用完）什麼都找不到
        return search(stops, t, ROUTINE, LIMITS, weekday=False).plans if calls["n"] == 1 else []

    v = FakeVerifier(t, lambda seg, depart: 20 if seg.mode == DRIVE else 40,
                     ok=lambda seg: not (seg.mode == DRIVE and seg.frm == HOME))
    best, verified, _found, unverified, _fail = plan_mod.settle(candidates, v, stops, t, ROUTINE, LIMITS, False,
                                                                pin=False)
    assert best is not None and unverified and t.banned
    assert all((s.mode, s.frm, s.to) not in t.banned for leg in best.legs for s in leg.segments)


def test_long_transit_plans_get_enough_rechecks_and_keep_what_was_verified():
    t = table(("bus",), {TRANSIT: 25}, n=3)
    stops = {i: stop(i, stay=30) for i in (1, 2, 3)}
    # 固定班表：每 20 分一班、車程 25 分，等車時間依出發分鐘而定
    v = FakeVerifier(t, lambda seg, depart: 25 + (-depart) % 20)
    best, verified, _found, unverified, _fail = plan_mod.settle(
        lambda: search(stops, t, ROUTINE, LIMITS, weekday=False).plans, v, stops, t, ROUTINE, LIMITS, False,
        pin=False)
    assert best is not None and not unverified
    assert len(verified) == sum(len(leg.segments) for leg in best.legs)


def test_transit_failure_bans_only_that_minute_first_then_the_pair():
    t = table(("bus",), {TRANSIT: 30}, n=1)
    v = verify.Verifier({}, t, SATURDAY, NOW, Deadline(5))
    found = search({1: stop(1)}, t, ROUTINE, LIMITS, weekday=False).plans
    plan = found[0]
    first = {(0, 0): Checked(False, reason="這時間沒有車")}
    assert v.apply(plan, first)
    assert ("transit", 0, 1) not in t.banned and (("transit", 0, 1, plan.legs[0].depart)) in t.banned_at
    # 那個出發分鐘不能用，別的時間還可以
    again = search({1: stop(1)}, t, ROUTINE, LIMITS, weekday=False).plans
    assert again and again[0].legs[0].depart != plan.legs[0].depart
    assert v.apply(again[0], first)
    assert ("transit", 0, 1) in t.banned


def test_metro_retry_counts_two_calls_toward_the_budget(monkeypatch):
    monkeypatch.setattr(verify, "MAX_CALLS", 3)
    t = table(("metro",), {TRANSIT: 30}, n=1)
    v = verify.Verifier({}, t, SATURDAY, NOW, Deadline(5))
    plan = search({1: stop(1)}, t, ROUTINE, LIMITS, weekday=False).plans[0]
    with pytest.raises(verify.GoogleError):
        v.check(plan)                       # 2 段 × 最多 2 次 = 4 > 3


def test_home_drive_slack_is_part_of_the_drive_not_a_car_fetch():
    t = table(("drive",), {DRIVE: 60}, n=1)
    plan = search({1: stop(1)}, t, ROUTINE, LIMITS, weekday=False).plans[0]
    kinds = [b.kind for b in routine_mod.blocks(plan, {1: stop(1)}, ROUTINE)]
    assert "fetch" not in kinds


def test_booked_stop_is_not_blamed_for_the_regular_last_entry():
    s = stop(1, spans=((9 * 60, 17 * 60),), last_entry=16 * 60 + 30, booked=(17 * 60 + 30, 18 * 60 + 30))
    t = table(("drive",), {DRIVE: 20}, n=1)
    lim = Limits(earliest_depart=16 * 60 + 10, latest_home=20 * 60)
    assert search({1: s}, t, ROUTINE, lim, weekday=False).plans
    assert diagnose.per_stop({1: s}, t, ROUTINE, lim) == []


def test_walkable_segments_carry_the_walk_beta_note():
    # 只勾公車；兩個地點之間 1 公里內可以步行即可（walkable）：那也是 Google 的步行路線，要附 Beta 警語
    t = table(("bus",), {TRANSIT: 40, WALK: 10}, meters=600)
    stops = {1: stop(1), 2: stop(2)}
    best = search(stops, t, ROUTINE, LIMITS, weekday=False).plans[0]
    walks = [s for leg in best.legs for s in leg.segments if s.mode == WALK]
    assert walks and all(s.walkable for s in walks)
    points = {0: (25.0, 121.5), 1: (25.0, 121.5), 2: (25.0, 121.5)}
    items = plan_mod.timeline(best, stops, points, t, {})
    segs = [s for item in items if item["type"] == "leg" for s in item["segments"] if s["mode"] == "walk"]
    assert segs and all(s["note"] == plan_mod.NOTE_WALK_BETA for s in segs)


def test_pin_failing_verification_keeps_the_specific_reason(google):  # noqa: F811
    first = plan_mod.plan(snapshot(), request(["od:1"], modes=("bus",)), now=NOW)
    assert first["status"] == "ok"
    google.transit_vehicle = "HEAVY_RAIL"           # 這次 Google 只給台鐵：只用公車到不了
    google.transit_agency = "臺灣鐵路公司"
    again = plan_mod.plan(snapshot(), request(["od:1"], modes=("bus",), pin=first["pin"]), now=NOW)
    assert again["status"] == "infeasible"
    assert again["reasons"][0]["code"] == "PIN_NOT_FEASIBLE"
    assert again["reasons"][0]["message"] == plan_mod.PIN_REASONS["MODE_UNREACHABLE"]


def test_non_ascii_digit_keys_are_rejected_without_spending_quota(client, google, loaded):  # noqa: F811
    from apps.way_for_fun import routes
    resp = client.post("/api/plan", json=body(stops=[{"key": "od:²"}]))
    assert resp.status_code == 400
    assert routes.plan_quota.used(routes.SITE) == 0


def test_unexpected_errors_before_any_google_call_give_the_quota_back(client, google, loaded, monkeypatch):  # noqa: F811
    from apps.way_for_fun import routes

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(routes.planner, "plan", boom)
    try:
        resp = client.post("/api/plan", json=body())
        assert resp.status_code == 500
    except RuntimeError:
        pass
    assert routes.plan_quota.used(routes.SITE) == 0


def test_unexpected_errors_after_google_billed_keep_the_quota(client, google, loaded, monkeypatch):  # noqa: F811
    from apps.way_for_fun import routes

    def boom(snap, req, *, deadline, **k):
        deadline.count_billed()
        raise RuntimeError("bug")

    monkeypatch.setattr(routes.planner, "plan", boom)
    try:
        resp = client.post("/api/plan", json=body())
        assert resp.status_code == 500
    except RuntimeError:
        pass
    assert routes.plan_quota.used(routes.SITE) == 1


def test_dates_stop_one_day_before_googles_transit_limit():
    from apps.way_for_fun import inputs
    assert inputs.MAX_DAYS_AHEAD == 99
