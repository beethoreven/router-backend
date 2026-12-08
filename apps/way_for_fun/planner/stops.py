"""請求裡的地點 → Stop：座標、類別、想停留多久、當天的營業時段（SPEC 4.1 第 1 步、4.3）。

- 開放資料的地點（od:<id>）：從記憶體快取拿；營業時間用 facts["hours"]，再套休館規則（固定休館日、
  政府公告的放假日休館）。開放資料沒有座標的（部分親子館）用請求裡附的 location（推薦結果裡的座標）。
- Google 的地點（g:<place_id>）：Place Details（Enterprise）拿名稱、座標、類型、營業時間
  （7 天內用 currentOpeningHours，含特殊營業日；更遠用 regularOpeningHours）。
- 營業時間都不知道時用類別的預設值，標示「用了假設值」。
★ Google 的內容只在這個請求裡用，不保存。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date

from shared.payload import PayloadError

from .. import cache, categories, geo, hours as hours_mod, names, suitability
from ..google_maps import details as gdetails, places as gplaces
from ..google_maps.client import Deadline, GoogleError, parallel
from ..google_maps.places import PLACE_ID
from .model import Stop
from .routine import _time

log = logging.getLogger(__name__)

MAX_STOPS = 6
MIN_STAY, MAX_STAY = 15, 480
DAY_MINUTES = 24 * 60

AGE_FACTORS = ((11, 0.8), (35, 1.0), (83, 1.15))   # 未滿 12 個月、1–3 歲、3–6 歲


@dataclass(frozen=True)
class StopRequest:
    key: str
    stay: int | None
    required: bool
    booked: tuple[int, int] | None
    location: tuple[float, float] | None


def parse(raw) -> list[StopRequest]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_STOPS:
        raise PayloadError(f"地點要選 1 到 {MAX_STOPS} 個")
    found, keys = [], set()
    for item in raw:
        if not isinstance(item, dict):
            raise PayloadError("地點格式不對")
        key = item.get("key")
        if not isinstance(key, str) or not _valid_key(key):
            raise PayloadError("地點代號格式不對")
        if key in keys:
            raise PayloadError("同一個地點選了兩次")
        keys.add(key)
        stay = item.get("stay_minutes")
        if stay is not None and (not isinstance(stay, int) or isinstance(stay, bool) or not MIN_STAY <= stay <= MAX_STAY):
            raise PayloadError(f"停留時間要是 {MIN_STAY} 到 {MAX_STAY} 分鐘")
        required = item.get("required", True)
        if not isinstance(required, bool):
            raise PayloadError("必去要是 true 或 false")
        booked = None
        if item.get("booked") is not None:
            b = item["booked"]
            if not isinstance(b, dict):
                raise PayloadError("預約的場次格式不對")
            start, end = _time(b.get("start"), "場次開始"), _time(b.get("end"), "場次結束")
            if end - start < MIN_STAY:
                raise PayloadError(f"場次至少要 {MIN_STAY} 分鐘")
            booked = (start, end)
        location = None
        if item.get("location") is not None:
            loc = item["location"]
            lat = loc.get("lat") if isinstance(loc, dict) else None
            lng = loc.get("lng") if isinstance(loc, dict) else None
            if not geo.valid_coordinate(lat, lng) or not geo.in_taiwan(lat, lng):
                raise PayloadError("地點的座標要在台灣範圍內")
            location = (float(lat), float(lng))
        found.append(StopRequest(key, stay, required, booked, location))
    return found


def _valid_key(key: str) -> bool:
    if key.startswith("od:"):
        return key[3:].isascii() and key[3:].isdigit() and len(key) <= 15
    if key.startswith("g:"):
        return bool(PLACE_ID.fullmatch(key[2:]))
    return False


def default_stay(category: str, months: int) -> int:
    base = categories.CATEGORIES[category].stay_minutes
    factor = next(f for last, f in AGE_FACTORS if months <= last)
    return int(round(base * factor / 5) * 5)


def _hhmm(value) -> int | None:
    try:
        h, m = str(value).split(":")
        return min(int(h) * 60 + int(m), DAY_MINUTES)
    except (ValueError, TypeError):
        return None


def _default_spans(category: str) -> tuple[tuple[int, int], ...]:
    a, b = categories.CATEGORIES[category].default_open.split("-")
    return ((_hhmm(a), _hhmm(b)),)


def _last_entry(category: str, spans, explicit) -> int | None:
    if explicit is not None:
        return explicit
    before = categories.CATEGORIES[category].last_entry_before_close
    if before and spans:
        return spans[-1][1] - before
    return None


@dataclass(frozen=True)
class DayHours:
    spans: tuple[tuple[int, int], ...]
    last_entry: int | None
    source: str
    closed_reason: str


def open_data_hours(category: str, facts, day: date, public_holiday: bool | None) -> DayHours:
    h = facts.get("hours") if hasattr(facts, "get") else None
    cat = categories.CATEGORIES[category]
    explicit_last = _hhmm(h.get("last_entry")) if h and h.get("last_entry") else None
    if h and h.get("temporarily_closed"):
        return DayHours((), None, "open_data", "暫停開放（依開放資料）")
    closed = hours_mod.closed_on(h, day, public_holiday)
    if closed:
        return DayHours((), None, "open_data", "這天休館（依開放資料的開放時間）")
    weekly = h.get("weekly") if h else None
    if isinstance(weekly, (list, tuple)) and len(weekly) == 7:
        spans = tuple(s for s in ((_hhmm(a), _hhmm(b)) for a, b in weekly[day.weekday()])
                      if s[0] is not None and s[1] is not None and s[1] > s[0])
        if spans:
            return DayHours(spans, _last_entry(category, spans, explicit_last), "open_data", "")
    # 不知道時段：用類別的預設值。固定休館日有資料就照資料，沒有才用類別的假設。
    if closed is None:
        if day.weekday() in cat.closed_weekdays:
            return DayHours((), None, "assumed", f"{cat.label}通常週{'一二三四五六日'[day.weekday()]}休館（假設）")
        if cat.closed_on_holidays and public_holiday:
            return DayHours((), None, "assumed", f"{cat.label}通常國定假日休館（假設）")
    spans = _default_spans(category)
    return DayHours(spans, _last_entry(category, spans, explicit_last), "assumed", "")


def google_hours(category: str, d: gdetails.PlaceDetails, day: date, today: date) -> DayHours:
    if d.business_status in ("CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"):
        return DayHours((), None, "google", "Google 顯示這個地點已停業或暫停營業")
    spans, source = gdetails.spans_on(d, day, today)
    if spans is None:
        default = _default_spans(category)
        return DayHours(default, _last_entry(category, default, None), "assumed", "")
    if not spans:
        return DayHours((), None, source, "Google 顯示這天沒有營業")
    spans = tuple(spans)
    return DayHours(spans, _last_entry(category, spans, None), source, "")


MATCH_METERS = 300      # Google 找到的地點離開放資料的座標多遠以內才算同一個


def match_google(name: str, address: str, lat: float, lng: float, *, deadline: Deadline
                 ) -> gdetails.PlaceDetails | None:
    """開放資料的地點不知道營業時間時：Text Search（IDs Only，免費）找 place_id，再用 Place Details 查營業時間。

    名稱要相近、距離在 300 m 內才採用；比不上、或 Google 出錯就回 None（照樣用類別的假設值，不讓整個行程失敗）。
    ★ 拿到的內容只在這個請求裡用，不寫回資料庫（Google 條款）。"""
    try:
        ids = gplaces.find_ids(f"{name} {address}".strip(), lat, lng, deadline=deadline)
        if not ids:
            return None
        d = gdetails.details(ids[0], deadline=deadline)
    except GoogleError as exc:
        log.info("[way-for-fun] open-data hours lookup failed: %s", exc.kind)
        return None
    if d is None or not names.similar_names(name, d.name):
        return None
    if geo.distance_m(lat, lng, d.lat, d.lng) > MATCH_METERS:
        return None
    return d


def build(requests: list[StopRequest], snapshot: dict, months: int, day: date, today: date,
          deadline: Deadline) -> tuple[dict[int, Stop], list[str], dict[int, gdetails.PlaceDetails]]:
    """回傳 ({節點編號: Stop}, 找不到的地點代號, {節點編號: Google 的 Place Details})。

    Stop.key 一律用請求裡的代號（開放資料合併過的地點也一樣），前端存的 pin 才對得起來。
    Google 呼叫失敗時丟 GoogleError。"""
    public_holiday = cache.is_public_holiday(snapshot, day)
    google_keys = [r.key[2:] for r in requests if r.key.startswith("g:")]
    fetched: dict[str, gdetails.PlaceDetails | None] = {}
    if google_keys:
        results = parallel([(lambda pid=pid: gdetails.details(pid, deadline=deadline)) for pid in google_keys],
                           deadline, at_most=3)
        for pid, result in zip(google_keys, results):
            if isinstance(result, GoogleError):
                if result.kind == "http" and result.status in (400, 404):
                    fetched[pid] = None
                    continue
                raise result
            fetched[pid] = result
    # 開放資料的地點營業時間不明（用假設值）的，找 Google 上的同一個地點補營業時間
    unknown: dict[str, tuple] = {}
    for r in requests:
        place = snapshot["by_id"].get(int(r.key[3:])) if r.key.startswith("od:") else None
        if place is None or place.lat is None:
            continue
        category = place.category if place.category in categories.CATEGORIES else "other"
        if open_data_hours(category, place.facts, day, public_holiday).source == "assumed":
            unknown[r.key] = (place.name, place.address or "", place.lat, place.lng)
    matched: dict[str, gdetails.PlaceDetails | None] = {}
    if unknown:
        jobs = [(lambda a=args: match_google(*a, deadline=deadline)) for args in unknown.values()]
        for key, result in zip(unknown, parallel(jobs, deadline, at_most=3)):
            matched[key] = None if isinstance(result, GoogleError) else result
    stops: dict[int, Stop] = {}
    missing: list[str] = []
    details_by_index: dict[int, gdetails.PlaceDetails] = {}
    for index, r in enumerate(requests, start=1):
        if r.key.startswith("od:"):
            place = snapshot["by_id"].get(int(r.key[3:]))
            if place is None:
                missing.append(r.key)
                continue
            lat, lng = (place.lat, place.lng) if place.lat is not None else (r.location or (None, None))
            if lat is None:
                missing.append(r.key)
                continue
            category = place.category if place.category in categories.CATEGORIES else "other"
            dh = open_data_hours(category, place.facts, day, public_holiday)
            facilities = suitability.facilities_for(category, place.facts)
            name, setting, address = place.name, place.setting or categories.CATEGORIES[category].setting, place.address
            google_id, google_content, maps_url = None, False, _maps_search(name, address, lat, lng)
            d = matched.get(r.key)
            if d is not None:
                gh = google_hours(category, d, day, today)
                if gh.source != "assumed":
                    dh, google_id, google_content = gh, d.place_id, True
                    maps_url = d.maps_uri or _maps_search(name, "", lat, lng, d.place_id)
                    details_by_index[index] = d
        else:
            d = fetched.get(r.key[2:])
            if d is None:
                missing.append(r.key)
                continue
            category = categories.from_google(d.name, d.primary_type, d.types)
            dh = google_hours(category, d, day, today)
            facilities = suitability.facilities_for(category, {})
            lat, lng, name, address = d.lat, d.lng, d.name, d.address
            setting = categories.CATEGORIES[category].setting
            google_id, google_content = d.place_id, True
            maps_url = d.maps_uri or _maps_search(name, "", lat, lng, d.place_id)
            details_by_index[index] = d
        stay = r.stay or default_stay(category, months)
        if r.booked is not None:
            stay = min(stay, r.booked[1] - r.booked[0])
        stops[index] = Stop(
            index=index, key=r.key, name=name, lat=lat, lng=lng, category=category,
            category_label=categories.CATEGORIES[category].label, setting=setting, stay=stay,
            min_stay=min(stay, max(MIN_STAY, math.ceil(stay * 0.5))), required=r.required, spans=dh.spans,
            last_entry=dh.last_entry, hours_source=dh.source, closed_reason=dh.closed_reason, booked=r.booked,
            nursing_room=any(f.key == "nursing_room" and f.status == "yes" for f in facilities),
            google_place_id=google_id, google_content=google_content, maps_url=maps_url, address=address)
    return stops, missing, details_by_index


def _maps_search(name: str, address: str, lat: float, lng: float, place_id: str | None = None) -> str:
    from urllib.parse import quote
    url = "https://www.google.com/maps/search/?api=1&query="
    if place_id:
        return url + quote(f"{lat:.6f},{lng:.6f}") + "&query_place_id=" + quote(place_id)
    query = f"{name} {address}".strip() if address else f"{lat:.6f},{lng:.6f}"
    return url + quote(query)
