"""Place Details（Enterprise）：排行程時拿 Google 地點的名稱、座標、類型和營業時間。

SKU：currentOpeningHours、regularOpeningHours 是 Enterprise 欄位（每月免費 1,000 次），一個地點一次。
★ 這些內容只在這個請求裡用，不寫進資料庫、不跨請求保留（Google 條款）。

營業時間的格式（Places API (New)）：
    periods: [{"open": {"day": 0, "hour": 9, "minute": 0, "date": {...}}, "close": {...}}]
    day 0 = 週日。currentOpeningHours 是今天起 7 天、含特殊營業日，每個時段帶 date；
    regularOpeningHours 是一般的每週時段。整天開放是只有 open（day 0、00:00）沒有 close 的一個時段。
★ JSON 會省略值是 0 的欄位（day 0、hour 0、minute 0），讀的時候一定要給預設值。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .. import geo
from .client import LANGUAGE, REGION, Deadline, call
from .places import DETAILS_URL, PLACE_ID

DETAILS_FIELDS = ("id,displayName,location,primaryType,types,shortFormattedAddress,formattedAddress,"
                  "googleMapsUri,businessStatus,currentOpeningHours,regularOpeningHours")

DAY_MINUTES = 24 * 60


@dataclass(frozen=True)
class PlaceDetails:
    place_id: str
    name: str
    lat: float
    lng: float
    primary_type: str = ""
    types: tuple[str, ...] = ()
    address: str = ""
    maps_uri: str = ""
    business_status: str = ""
    current_periods: tuple = ()     # currentOpeningHours.periods（原樣）
    regular_periods: tuple = ()     # regularOpeningHours.periods（原樣）
    has_current: bool = False
    has_regular: bool = False


def _text(value) -> str:
    if isinstance(value, dict):
        value = value.get("text")
    return value if isinstance(value, str) else ""


def _periods(hours) -> tuple[tuple, bool]:
    if not isinstance(hours, dict):
        return (), False
    periods = hours.get("periods")
    if not isinstance(periods, list):
        return (), False
    return tuple(p for p in periods if isinstance(p, dict)), True


def details(place_id: str, *, deadline: Deadline) -> PlaceDetails | None:
    """不在台灣、座標不對時回 None；Google 找不到（404）時丟 GoogleError（http 404）。"""
    if not PLACE_ID.fullmatch(place_id):
        return None
    data = call("GET", DETAILS_URL.format(place_id=place_id), field_mask=DETAILS_FIELDS, deadline=deadline,
                params={"languageCode": LANGUAGE, "regionCode": REGION})
    if not isinstance(data, dict):
        return None
    loc = data.get("location") or {}
    lat, lng = loc.get("latitude"), loc.get("longitude")
    if not geo.valid_coordinate(lat, lng) or not geo.in_taiwan(lat, lng):
        return None
    current, has_current = _periods(data.get("currentOpeningHours"))
    regular, has_regular = _periods(data.get("regularOpeningHours"))
    uri = data.get("googleMapsUri")
    return PlaceDetails(
        place_id=place_id,
        name=_text(data.get("displayName"))[:200],
        lat=float(lat), lng=float(lng),
        primary_type=data.get("primaryType") if isinstance(data.get("primaryType"), str) else "",
        types=tuple(t for t in data.get("types") or () if isinstance(t, str)),
        address=_text(data.get("shortFormattedAddress"))[:300] or _text(data.get("formattedAddress"))[:300],
        maps_uri=uri if isinstance(uri, str) and uri.startswith("https://") else "",
        business_status=data.get("businessStatus") if isinstance(data.get("businessStatus"), str) else "",
        current_periods=current, regular_periods=regular, has_current=has_current, has_regular=has_regular,
    )


def _point(p) -> tuple[int, int] | None:
    """{"day", "hour", "minute"} → (星期，0 = 週一；從午夜起的分鐘)。"""
    if not isinstance(p, dict):
        return None
    day, hour, minute = p.get("day", 0), p.get("hour", 0), p.get("minute", 0)
    if not all(isinstance(v, int) for v in (day, hour, minute)) or not (0 <= day <= 6 and 0 <= hour <= 24):
        return None
    return (day + 6) % 7, min(hour * 60 + minute, DAY_MINUTES)


def _date(p) -> date | None:
    d = p.get("date") if isinstance(p, dict) else None
    if not isinstance(d, dict):
        return None
    try:
        return date(d.get("year"), d.get("month"), d.get("day"))
    except (TypeError, ValueError):
        return None


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for a, b in sorted(s for s in spans if s[1] > s[0]):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _spans_by_weekday(periods, weekday: int) -> list[tuple[int, int]]:
    """每週時段 → 那個星期幾的時段。跨夜、跨好幾天的時段（例如週五 09:00 到週日 18:00）也算進中間那幾天。"""
    spans = []
    for p in periods:
        start = _point(p.get("open"))
        if start is None:
            continue
        if p.get("close") is None:
            if start[1] == 0:
                return [(0, DAY_MINUTES)]   # 整天開放：只有 open（00:00）沒有 close
            continue
        end = _point(p.get("close"))
        if end is None:
            continue
        days = (end[0] - start[0]) % 7
        if days == 0 and end[1] <= start[1]:
            days = 7                         # 開一整週（同一天開、同一天關）
        offset = (weekday - start[0]) % 7
        if days == 0:
            if offset == 0:
                spans.append((start[1], end[1]))
        elif offset == 0:
            spans.append((start[1], DAY_MINUTES))
        elif offset < days:
            spans.append((0, DAY_MINUTES))
        elif offset == days and end[1] > 0:
            spans.append((0, end[1]))
    return _merge(spans)


def _spans_by_date(periods, day: date) -> list[tuple[int, int]]:
    spans = []
    for p in periods:
        start = _point(p.get("open"))
        start_date = _date(p.get("open"))
        if start is None or start_date is None:
            continue
        if p.get("close") is None:
            if start_date <= day:
                return [(0, DAY_MINUTES)]
            continue
        end = _point(p.get("close"))
        end_date = _date(p.get("close")) or start_date
        if end is None or end_date < start_date:
            continue
        if start_date == day == end_date:
            spans.append((start[1], end[1]))
        elif start_date == day:
            spans.append((start[1], DAY_MINUTES))
        elif start_date < day < end_date:
            spans.append((0, DAY_MINUTES))
        elif start_date < day == end_date and end[1] > 0:
            spans.append((0, end[1]))
    return _merge(spans)


def covered_dates(periods) -> set[date]:
    found = set()
    for p in periods:
        for key in ("open", "close"):
            d = _date(p.get(key))
            if d is not None:
                found.add(d)
    return found


def spans_on(d: PlaceDetails, day: date, today: date) -> tuple[list[tuple[int, int]] | None, str]:
    """那天的營業時段（分鐘）與資料來源：current（含特殊營業日）、regular，或 (None, "") 表示不知道。

    currentOpeningHours 只涵蓋今天起 7 天；那天在範圍內就用它（有特殊休館也會反映），否則用每週時段。
    """
    in_window = today <= day < today + timedelta(days=7)
    if d.has_current and in_window and d.current_periods:
        dates = covered_dates(d.current_periods)
        if not dates:
            return _spans_by_weekday(d.current_periods, day.weekday()), "current"
        # 整天開放的時段只有 open 帶日期（沒有 close）：之後每一天都是整天開放，不能因為「那天沒出現」當成休息
        always_open = any(p.get("close") is None and _date(p.get("open")) is not None
                          and _date(p.get("open")) <= day for p in d.current_periods)
        if day in dates or always_open:
            return _spans_by_date(d.current_periods, day), "current"
        return [], "current"   # 7 天內、那天沒有任何時段 = 休息
    if d.has_regular and d.regular_periods:
        return _spans_by_weekday(d.regular_periods, day.weekday()), "regular"
    if d.has_regular:
        return [], "regular"   # 有每週營業時間欄位但沒有任何時段：Google 認為不營業
    if d.has_current and in_window:
        return [], "current"
    return None, ""            # 只有 7 天內的營業時間、出遊日在 7 天外：不知道
