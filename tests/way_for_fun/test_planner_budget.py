"""每個請求的上限：Google 呼叫次數、CPU 時間、同時佔用的執行緒；以及 24 小時營業、place_id 格式。"""

from __future__ import annotations

import threading
import time
from datetime import date, timedelta

import pytest

from apps.way_for_fun.google_maps import client, details as gdetails, places as gplaces
from apps.way_for_fun.google_maps.client import Deadline, GoogleError
from apps.way_for_fun.planner import diagnose, plan as plan_mod, search as search_mod, verify
from apps.way_for_fun.planner.model import TRANSIT, Segment
from apps.way_for_fun.planner.search import Limits, search
from tests.way_for_fun.test_planner_api import NOW, SATURDAY, request, snapshot
from tests.way_for_fun.test_planner_api import _config, google  # noqa: F401  (fixtures)
from tests.way_for_fun.test_planner_search import LIMITS, ROUTINE, stop, table


def test_24h_place_with_dated_current_hours_stays_open_all_week():
    today = date(2026, 12, 7)
    d = gdetails.PlaceDetails(place_id="z" * 12, name="", lat=25.0, lng=121.5, has_current=True,
                              current_periods=({"open": {"day": 1, "date": {"year": 2026, "month": 12, "day": 7}}},))
    for offset in range(7):
        assert gdetails.spans_on(d, today + timedelta(days=offset), today) == ([(0, 1440)], "current")
    # 只有 7 天內的營業時間、出遊日在 7 天外：不知道（用假設值），不是休息
    assert gdetails.spans_on(d, today + timedelta(days=10), today) == (None, "")


def test_24h_place_as_one_week_long_current_period_is_open_every_day():
    # 實際的 Google 回應（二二八和平公園）：一個從今天 00:00 到第 7 天 23:59（truncated）的時段
    today = date(2026, 12, 9)
    period = {"open": {"day": 3, "hour": 0, "minute": 0, "truncated": True,
                       "date": {"year": 2026, "month": 12, "day": 9}},
              "close": {"day": 2, "hour": 23, "minute": 59, "truncated": True,
                        "date": {"year": 2026, "month": 12, "day": 15}}}
    d = gdetails.PlaceDetails(place_id="z" * 12, name="", lat=25.0, lng=121.5, has_current=True,
                              current_periods=(period,))
    for offset in range(7):
        assert gdetails.spans_on(d, today + timedelta(days=offset), today) == ([(0, 1440)], "current")


def test_day_without_any_current_period_is_closed():
    today = date(2026, 12, 9)
    tuesday_only = {"open": {"day": 2, "hour": 9, "date": {"year": 2026, "month": 12, "day": 15}},
                    "close": {"day": 2, "hour": 17, "date": {"year": 2026, "month": 12, "day": 15}}}
    d = gdetails.PlaceDetails(place_id="z" * 12, name="", lat=25.0, lng=121.5, has_current=True,
                              current_periods=(tuesday_only,))
    assert gdetails.spans_on(d, date(2026, 12, 12), today) == ([], "current")
    assert gdetails.spans_on(d, date(2026, 12, 15), today) == ([(540, 1020)], "current")


def test_place_id_rejects_a_trailing_newline():
    assert not gplaces.PLACE_ID.fullmatch("ChIJabcdefghij\n")
    assert gplaces.PLACE_ID.fullmatch("ChIJabcdefghij")


def test_verifier_stops_at_the_per_request_call_budget(monkeypatch):
    monkeypatch.setattr(verify, "MAX_CALLS", 2)
    t = table(("drive",))
    found = search({1: stop(1), 2: stop(2)}, t, ROUTINE, LIMITS, weekday=False).plans
    v = verify.Verifier({}, t, SATURDAY, NOW, Deadline(5))
    v._job = lambda seg, depart: (lambda: verify.Checked(True, seg.minutes, 1000))
    with pytest.raises(GoogleError) as exc:
        v.check(found[0])                # 3 段 > 2
    assert exc.value.kind == "budget" and v.calls == 0


def test_plan_over_the_call_budget_answers_unverified(google, monkeypatch):  # noqa: F811
    monkeypatch.setattr(verify, "MAX_CALLS", 1)
    result = plan_mod.plan(snapshot(), request(["od:1", "od:2"]), now=NOW)
    assert result["status"] == "ok"
    assert plan_mod.NOTE_UNVERIFIED in result["notes"]
    assert not google.urls(":computeRoutes")


def test_transit_checks_are_keyed_by_the_exact_departure_minute():
    v = verify.Verifier({}, table(("bus",)), SATURDAY, NOW, Deadline(5))
    seg = Segment(TRANSIT, 0, 1, 30, 3000)
    assert v._key(seg, 600) != v._key(seg, 614)
    drive = Segment("drive", 0, 1, 30, 3000)
    assert v._key(drive, 600) == v._key(drive, 614)


def test_search_and_diagnosis_stop_when_the_cpu_budget_is_spent():
    spent = Limits(earliest_depart=LIMITS.earliest_depart, latest_home=LIMITS.latest_home,
                   stop_at=search_mod.cpu_budget(-1))
    stops = {1: stop(1), 2: stop(2)}
    t = table(("drive",))
    result = search(stops, t, ROUTINE, spent, weekday=False)
    assert result.truncated and not result.plans
    assert diagnose.overall(stops, t, ROUTINE, spent, False) == []
    assert diagnose.suggestions(stops, t, ROUTINE, spent, False, None) == []
    # 預算夠的時候照常
    assert search(stops, t, ROUTINE, LIMITS, weekday=False).plans


def test_plan_says_when_it_ran_out_of_cpu_time(google, monkeypatch):  # noqa: F811
    monkeypatch.setattr(plan_mod, "CPU_SECONDS", -1)
    result = plan_mod.plan(snapshot(), request(["od:1", "od:2"]), now=NOW)
    assert plan_mod.NOTE_PARTIAL in result["notes"]


def test_parallel_at_most_limits_concurrency():
    lock, now, peak = threading.Lock(), [0], [0]

    def job():
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        time.sleep(0.02)
        with lock:
            now[0] -= 1
        return 1

    assert client.parallel([job] * 6, Deadline(5), at_most=2) == [1] * 6
    assert peak[0] <= 2
