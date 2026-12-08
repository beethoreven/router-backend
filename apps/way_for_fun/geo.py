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


# TWD97 橫麥卡托二度分帶（中央經線 121°E，臺中市資料用的 X/Y 坐標）→ WGS84 經緯度。
# TWD97 用 GRS80 橢球，和 WGS84 差距在公分等級，這裡直接當成 WGS84。
_A = 6378137.0
_F = 1 / 298.257222101
_K0 = 0.9999
_LON0 = math.radians(121.0)
_FALSE_EASTING = 250000.0


def twd97_to_wgs84(x: float, y: float) -> tuple[float, float]:
    """TWD97 TM2 的 (X, Y) 公尺 → (緯度, 經度)。"""
    e2 = _F * (2 - _F)
    ep2 = e2 / (1 - e2)
    m = y / _K0
    mu = m / (_A * (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256))
    e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))
    phi1 = (mu + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu)
            + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu)
            + (151 * e1 ** 3 / 96) * math.sin(6 * mu)
            + (1097 * e1 ** 4 / 512) * math.sin(8 * mu))
    sin1, cos1, tan1 = math.sin(phi1), math.cos(phi1), math.tan(phi1)
    c1 = ep2 * cos1 ** 2
    t1 = tan1 ** 2
    n1 = _A / math.sqrt(1 - e2 * sin1 ** 2)
    r1 = _A * (1 - e2) / (1 - e2 * sin1 ** 2) ** 1.5
    d = (x - _FALSE_EASTING) / (n1 * _K0)
    lat = phi1 - (n1 * tan1 / r1) * (
        d ** 2 / 2
        - (5 + 3 * t1 + 10 * c1 - 4 * c1 ** 2 - 9 * ep2) * d ** 4 / 24
        + (61 + 90 * t1 + 298 * c1 + 45 * t1 ** 2 - 252 * ep2 - 3 * c1 ** 2) * d ** 6 / 720)
    lon = _LON0 + (d - (1 + 2 * t1 + c1) * d ** 3 / 6
                   + (5 - 2 * c1 + 28 * t1 - 3 * c1 ** 2 + 8 * ep2 + 24 * t1 ** 2) * d ** 5 / 120) / cos1
    return math.degrees(lat), math.degrees(lon)
