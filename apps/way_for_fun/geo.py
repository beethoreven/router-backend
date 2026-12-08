"""座標的小工具：距離、台灣範圍、方框。"""

from __future__ import annotations

import math

EARTH_RADIUS_M = 6_371_000.0

# 台灣本島加上澎湖、金門、馬祖、綠島、蘭嶼、彭佳嶼（不含東沙、南沙：一般人去不了）。
TAIWAN_LAT = (21.85, 26.45)
TAIWAN_LNG = (118.10, 122.10)


def in_taiwan(lat: float, lng: float) -> bool:
    return TAIWAN_LAT[0] <= lat <= TAIWAN_LAT[1] and TAIWAN_LNG[0] <= lng <= TAIWAN_LNG[1]


def valid_coordinate(lat, lng) -> bool:
    """是不是兩個有限的數字、而且落在台灣範圍內（bool 不算數字）。"""
    for v in (lat, lng):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return False
    return in_taiwan(float(lat), float(lng))


def distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """兩點之間的大圓距離（公尺）。"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def box(lat: float, lng: float, radius_m: float) -> tuple[float, float, float, float]:
    """包住半徑 radius_m 圓的經緯度方框 (lat_min, lat_max, lng_min, lng_max)，用來先粗篩再算距離。"""
    dlat = math.degrees(radius_m / EARTH_RADIUS_M)
    dlng = math.degrees(radius_m / (EARTH_RADIUS_M * max(0.01, math.cos(math.radians(lat)))))
    return lat - dlat, lat + dlat, lng - dlng, lng + dlng
