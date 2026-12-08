"""逐段驗證的收斂、出門時間窗、其他方案去重、預約場次、停留太短的說明、pin 排不進去、Google 標示。"""

from __future__ import annotations

import pytest

from apps.way_for_fun.google_maps.client import Deadline
from apps.way_for_fun.planner import diagnose, plan as plan_mod, stops as stops_mod
from apps.way_for_fun.planner.model import DRIVE, WALK
from apps.way_for_fun.planner.search import Limits, search
from apps.way_for_fun.planner.verify import Checked, Verifier

from shared.payload import PayloadError
from tests.way_for_fun.test_planner_api import NOW, SATURDAY, request, snapshot
from tests.way_for_fun.test_planner_api import _config, google  # noqa: F401  (fixtures)
from tests.way_for_fun.test_planner_search import LIMITS, ROUTINE, stop, table


class FakeVerifier(Verifier):
    """不碰 Google：每一段的時間由 minutes(seg, 出發時間) 決定，ok(seg) 決定能不能用。"""

    def __init__(self, t, minutes, ok=lambda seg: True):
        super().__init__({}, t, SATURDAY, NOW, Deadline(10))
        self.minutes_of, self.ok_of = minutes, ok

    def _job(self, seg, depart):
        def run():
            if not self.ok_of(seg):
                return Checked(False, reason="不能用")
            return Checked(True, self.minutes_of(seg, depart), 1000)
        return run


def settle(stops, t, verifier, limits=LIMITS):
    by_index = {s.index: s for s in stops}
    return plan_mod.settle(lambda: search(by_index, t, ROUTINE, limits, weekday=False).plans, verifier, by_index,
                           t, ROUTINE, limits, False, pin=False)


def test_shifted_segments_are_verified_at_their_new_departure_time():
    t = table(("drive",))
    # 早上的開車比估計慢很多，後面每一段都會往後移；下午的時間又不一樣
    v = FakeVerifier(t, lambda seg, depart: 45 if depart < 11 * 60 else 25)
    best, verified, _found, unverified, _fail = settle([stop(1), stop(2)], t, v)
    assert best is not None and not unverified
    for li, leg in enumerate(best.legs):
        for si, (seg, depart) in enumerate(leg.timed()):
            assert verified[(li, si)].minutes == seg.minutes == (45 if depart < 11 * 60 else 25)


def test_running_out_of_rounds_still_answers_instead_of_saying_infeasible():
    t = table(("drive", "walk"), {DRIVE: 20, WALK: 40})
    # 開車的每一段都不能用（例如 Google 找不到路線），只剩走路：要找到全走路的行程
    v = FakeVerifier(t, lambda seg, depart: 40, ok=lambda seg: seg.mode != DRIVE)
    best, _verified, _found, unverified, _fail = settle([stop(1), stop(2)], t, v)
    assert best is not None
    assert {s.mode for leg in best.legs for s in leg.segments} == {WALK}
    assert not unverified


def test_departure_window_reaches_late_openings_without_a_long_wait():
    late = stop(1, spans=((15 * 60, 19 * 60),))
    best = search({1: late}, table(("drive",)), ROUTINE, Limits(earliest_depart=8 * 60, latest_home=20 * 60),
                  weekday=False).plans[0]
    assert best.depart >= 14 * 60, "應該晚點出門，不是 8 點出門再等到 15 點"


def test_alternatives_skip_plans_that_only_differ_in_departure_time():
    found = search({1: stop(1), 2: stop(2)}, table(("drive",)), ROUTINE, LIMITS, weekday=False).plans
    best = found[0]
    alts = plan_mod.distinct_alternatives(best, found)
    keys = [(p.order, tuple(map(tuple, p.choices()))) for p in alts]
    assert len(keys) == len(set(keys))
    assert (best.order, tuple(map(tuple, best.choices()))) not in keys


def test_booked_session_must_be_long_enough_and_min_stay_never_exceeds_stay():
    with pytest.raises(PayloadError):
        stops_mod.parse([{"key": "od:1", "booked": {"start": "10:00", "end": "10:10"}}])
    ok = stops_mod.parse([{"key": "od:1", "booked": {"start": "10:00", "end": "10:20"}}])
    assert ok[0].booked == (600, 620)


def test_stay_too_short_says_shorter_stays_would_work():
    # 兩個地點都只開 10:00–12:00，各想停 90 分：照想停的排不下，各停一半就可以
    a = stop(1, spans=((10 * 60, 12 * 60),), stay=90)
    b = stop(2, spans=((10 * 60, 12 * 60),), stay=90)
    t = table(("walk",), {WALK: 5})
    reasons = diagnose.overall({1: a, 2: b}, t, ROUTINE, LIMITS, False)
    stay = next(r for r in reasons if r["code"] == "STAY_TOO_SHORT")
    assert "縮短停留" in stay["message"] and "就算" not in stay["message"]
    actions = [s["action"] for s in diagnose.suggestions({1: a, 2: b}, t, ROUTINE, LIMITS, False, None)]
    assert "shorter_stays" in actions


def test_infeasible_pin_reports_only_the_pin_and_offers_replan(google):  # noqa: F811
    first = planner_plan(["od:1", "od:3"])
    pin = dict(first["pin"], depart="19:00")      # 這麼晚出門一定趕不上營業時間
    again = planner_plan(["od:1", "od:3"], pin=pin)
    assert again["status"] == "infeasible"
    assert [r["code"] for r in again["reasons"]] == ["PIN_NOT_FEASIBLE"]
    assert [s["action"] for s in again["suggestions"]] == ["replan"]
    assert again["attribution"], "交通時間來自 Google，排不出來時也要標示"


def planner_plan(keys, pin=None):
    return plan_mod.plan(snapshot(), request(keys, modes=("drive", "walk"), pin=pin), now=NOW)


def _hours_place(google, pid, lat, lng, name="華山公園"):
    from tests.way_for_fun.conftest import place_json
    google.text = [{"id": pid}]
    google.details[pid] = dict(place_json(pid, name, lat, lng), regularOpeningHours={"periods": [
        {"open": {"day": d, "hour": 10}, "close": {"day": d, "hour": 16}} for d in range(7)]})


def test_open_data_place_without_hours_uses_google_hours_when_it_matches(google):  # noqa: F811
    _hours_place(google, "ChIJhuashan", 25.0442, 121.5294)
    result = plan_mod.plan(snapshot(), request(["od:3"]), now=NOW)
    assert result["status"] == "ok", result.get("message")
    stop = next(i for i in result["timeline"] if i["type"] == "stop")
    assert stop["key"] == "od:3" and stop["hours"] == [["10:00", "16:00"]] and stop["google_content"]
    assert not stop["hours_assumed"]
    search_calls = google.urls(":searchText")
    assert search_calls and all(
        v == "places.id" for c in search_calls for k, v in c["headers"].items() if k.lower() == "x-goog-fieldmask")
    # 營業時間已知的開放資料地點（動物園）不查 Google
    google.calls.clear()
    plan_mod.plan(snapshot(), request(["od:2"]), now=NOW)
    assert not google.urls(":searchText") and not google.urls("/v1/places/")


def test_open_data_place_keeps_assumed_hours_when_google_finds_something_else(google):  # noqa: F811
    _hours_place(google, "ChIJfar", 25.1000, 121.6000)          # 太遠
    far = plan_mod.plan(snapshot(), request(["od:3"]), now=NOW)
    stop = next(i for i in far["timeline"] if i["type"] == "stop")
    assert stop["hours_assumed"] and not stop["google_content"]
    _hours_place(google, "ChIJother", 25.0442, 121.5294, name="某某停車場")   # 名稱不像
    other = plan_mod.plan(snapshot(), request(["od:3"]), now=NOW)
    assert next(i for i in other["timeline"] if i["type"] == "stop")["hours_assumed"]
    google.failures[":searchText"] = (500, {"error": {"code": 500, "status": "INTERNAL"}})
    failed = plan_mod.plan(snapshot(), request(["od:3"]), now=NOW)
    assert failed["status"] == "ok"
