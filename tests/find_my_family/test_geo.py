"""距離、停留點的純計算。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from apps.find_my_family import geo

T0 = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
# 緯度 0.001 度約 111 公尺。
STEP = 0.001


def pt(lat, lng, minutes):
    return {"lat": lat, "lng": lng, "accuracy_m": 10, "recorded_at": T0 + timedelta(minutes=minutes), "source": "android"}


def test_distance_one_degree_latitude():
    assert abs(geo.distance_m(25.0, 121.5, 26.0, 121.5) - 111_195) < 50
    assert geo.distance_m(25.0, 121.5, 25.0, 121.5) == 0


def test_stay_since_walks_back_while_within_radius():
    points = [pt(25.0, 121.5, 0), pt(25.0 + 5 * STEP, 121.5, 10), pt(25.0 + 5 * STEP + 0.0002, 121.5, 20),
              pt(25.0 + 5 * STEP, 121.5, 30)]
    assert geo.stay_since(points, 100) == T0 + timedelta(minutes=10)
    assert geo.stay_since([], 100) is None


def test_stays_end_when_the_next_point_leaves():
    # 在家(0~60 分),離開後一路移動,最後到公司還在。
    points = [pt(25.0, 121.5, 0), pt(25.0, 121.5003, 5),
              pt(25.0 + 3 * STEP, 121.5, 60), pt(25.0 + 6 * STEP, 121.5, 65),
              pt(25.0 + 9 * STEP, 121.5, 70)]
    now = T0 + timedelta(minutes=100)
    stays = geo.stays(points, radius_m=100, min_minutes=15, now=now, ongoing=True)
    assert [(s["start"], s["end"], s["ongoing"]) for s in stays] == [
        (T0, T0 + timedelta(minutes=60), False),
        (T0 + timedelta(minutes=70), now, True),
    ]
    assert stays[0]["minutes"] == 60


def test_short_stops_are_not_stays():
    points = [pt(25.0, 121.5, 0), pt(25.0 + 3 * STEP, 121.5, 5), pt(25.0 + 6 * STEP, 121.5, 10)]
    assert geo.stays(points, radius_m=100, min_minutes=15, now=T0 + timedelta(minutes=12), ongoing=True) == []


def test_lost_member_last_stay_ends_at_last_point():
    points = [pt(25.0, 121.5, 0), pt(25.0, 121.5, 20)]
    stays = geo.stays(points, radius_m=100, min_minutes=15, now=T0 + timedelta(hours=5), ongoing=False)
    assert stays[0]["end"] == T0 + timedelta(minutes=20)


def test_total_distance():
    points = [pt(25.0, 121.5, 0), pt(25.0 + STEP, 121.5, 1), pt(25.0 + 2 * STEP, 121.5, 2)]
    assert abs(geo.total_distance_m(points) - 222) < 2
