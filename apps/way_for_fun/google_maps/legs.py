"""Compute Routes：排行程逐段驗證時，開車和走路那幾段用實際的出發時間算一次。

SKU：
- 開車用 TRAFFIC_AWARE（依出發時間估路況）→ Compute Routes Pro（每月免費 5,000 次）。
- 走路 → Compute Routes Essentials。走路路線是 Google 的 Beta 功能，畫面上一律附警語。
大眾運輸那幾段用 routing.transit_routes（要逐步檢查車種）。

★ 路線時間只在這個請求裡用，不寫進資料庫、不跨請求保留。
"""

from __future__ import annotations

from datetime import datetime

from .client import LANGUAGE, REGION, Deadline, call
from .routing import Leg, Point, _latlng, parse_duration, rfc3339

ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
FIELDS = "routes.duration,routes.distanceMeters"


def route(origin: Point, destination: Point, travel_mode: str, departure: datetime, *,
          deadline: Deadline) -> Leg | None:
    """travel_mode：DRIVE / WALK。找不到路線回 None。

    ★ TRAFFIC_AWARE 的出發時間不能是過去：呼叫端要保證 departure 在現在之後（過去的時間不帶）。
    """
    body = {
        "origin": {"location": _latlng(origin)},
        "destination": {"location": _latlng(destination)},
        "travelMode": travel_mode,
        "languageCode": LANGUAGE,
        "regionCode": REGION,
    }
    if travel_mode == "DRIVE":
        body["routingPreference"] = "TRAFFIC_AWARE"
        body["departureTime"] = rfc3339(departure)
    data = call("POST", ROUTES_URL, field_mask=FIELDS, deadline=deadline, body=body)
    routes = data.get("routes") if isinstance(data, dict) else None
    if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
        return None
    seconds = parse_duration(routes[0].get("duration"))
    if seconds is None:
        return None
    meters = routes[0].get("distanceMeters", 0)
    return Leg(seconds, meters if isinstance(meters, int) else 0)
