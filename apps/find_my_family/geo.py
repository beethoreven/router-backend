"""距離、停留點、移動距離。純計算,不碰資料庫,也不對外連線。

★ 不把座標換成地名(反向地理編碼):那要把座標送給外部服務,違反「位置只在自己手上」的出發點。
  停留點只給座標與時間,在地圖上看就知道是哪裡。

點的格式:{"lat", "lng", "accuracy_m", "recorded_at"(aware datetime), "source"},依時間排序。
"""

from __future__ import annotations

import math
from datetime import datetime

EARTH_RADIUS_M = 6_371_008.8


def distance_m(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> float:
    """兩點的大圓距離(haversine)。家人定位的尺度下誤差遠小於 GPS 本身的誤差。"""
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lng - a_lng)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def _d(a: dict, b: dict) -> float:
    return distance_m(a["lat"], a["lng"], b["lat"], b["lng"])


def total_distance_m(points: list[dict]) -> float:
    return sum(_d(a, b) for a, b in zip(points, points[1:]))


def stay_since(points: list[dict], radius_m: float) -> datetime | None:
    """最後一個點所在的地方,從什麼時候開始待著:往回找,連續落在最後一點半徑內的最早那一點。

    App 只在移動超過門檻時送點,靜止時不送,所以「待了多久」= 現在 − 這個時間。
    """
    if not points:
        return None
    last = points[-1]
    since = last["recorded_at"]
    for p in reversed(points[:-1]):
        if _d(p, last) > radius_m:
            break
        since = p["recorded_at"]
    return since


def stays(points: list[dict], *, radius_m: float, min_minutes: float, now: datetime,
          ongoing: bool = True) -> list[dict]:
    """停留點:連續落在第一點半徑內的一群點,從第一點到「離開的那一點」超過 min_minutes。

    靜止時不會有新的點,所以停留的結束時間是下一群的第一點(離開時送出的點);
    最後一群如果還沒離開(ongoing),結束時間是現在。
    回傳 [{"lat", "lng", "start", "end", "minutes"}],lat/lng 是那一群點的平均。
    """
    result = []
    i = 0
    n = len(points)
    while i < n:
        anchor = points[i]
        j = i + 1
        while j < n and _d(points[j], anchor) <= radius_m:
            j += 1
        group = points[i:j]
        if j < n:
            end = points[j]["recorded_at"]
        else:
            end = now if ongoing else group[-1]["recorded_at"]
        minutes = (end - anchor["recorded_at"]).total_seconds() / 60
        if minutes >= min_minutes:
            result.append({
                "lat": sum(p["lat"] for p in group) / len(group),
                "lng": sum(p["lng"] for p in group) / len(group),
                "start": anchor["recorded_at"],
                "end": end,
                "minutes": round(minutes),
                "ongoing": j >= n and ongoing,
            })
        i = j
    return result
