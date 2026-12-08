"""Places API (New)：附近搜尋、文字搜尋、地址建議、地址轉座標。

用到的 SKU（每月免費額度見 docs/SPEC_DRAFT.md 2.6）：
- searchNearby、searchText：SEARCH_FIELDS 裡最貴的是 Pro（displayName、primaryType…），不要求營業時間
  這類 Enterprise 欄位。
- find_ids（searchText，field mask 只有 places.id）：Text Search Essentials (IDs Only)，不限次數、免費。
- autocomplete：Autocomplete Requests；接著用同一個 session token 呼叫 resolve 時，整段算一次 session。
- resolve（Place Details）：只要 location、shortFormattedAddress、formattedAddress，都是 Essentials。

只搜台灣（includedRegionCodes / regionCode = tw），回應用繁體中文（zh-TW）。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .. import geo
from .client import LANGUAGE, REGION, Deadline, GoogleError, call

log = logging.getLogger(__name__)

NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
TEXT_URL = "https://places.googleapis.com/v1/places:searchText"
AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"

MAX_RADIUS_M = 50_000
MAX_RESULTS = 20

SEARCH_FIELDS = ",".join(f"places.{f}" for f in (
    "id", "displayName", "location", "primaryType", "types", "shortFormattedAddress", "formattedAddress",
    "googleMapsUri", "businessStatus", "accessibilityOptions"))
AUTOCOMPLETE_FIELDS = ("suggestions.placePrediction.placeId,suggestions.placePrediction.text.text,"
                       "suggestions.placePrediction.structuredFormat")
RESOLVE_FIELDS = "id,location,shortFormattedAddress,formattedAddress"

# Google 的 place_id 是英數字加 - 和 _；session token 是前端產生的 UUID。
PLACE_ID = re.compile(r"^[A-Za-z0-9_-]{10,500}$")
SESSION_TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

# 這幾種一定在 Table A（includedTypes 收的清單）裡。其他 type 萬一不被接受（400），用這份重查一次。
SAFE_TYPES = frozenset({"amusement_center", "amusement_park", "aquarium", "library", "museum", "park",
                        "playground", "shopping_mall", "water_park", "zoo"})

_ACCESSIBILITY = {
    "wheelchairAccessibleEntrance": "accessible_route",
    "wheelchairAccessibleRestroom": "accessible_toilet",
    "wheelchairAccessibleParking": "parking",
}


@dataclass(frozen=True)
class GooglePlace:
    """一個 Google 地點（只在這個請求裡用）。"""

    place_id: str
    name: str
    lat: float
    lng: float
    primary_type: str = ""
    types: tuple[str, ...] = ()
    address: str = ""             # shortFormattedAddress
    formatted_address: str = ""   # 完整地址，比對縣市用
    maps_uri: str = ""
    facilities: tuple[str, ...] = ()   # 從 accessibilityOptions 推的設施代號


def _text(value) -> str:
    if isinstance(value, dict):
        value = value.get("text")
    return value if isinstance(value, str) else ""


def _place(item) -> GooglePlace | None:
    if not isinstance(item, dict):
        return None
    place_id = item.get("id")
    loc = item.get("location") or {}
    lat, lng = loc.get("latitude"), loc.get("longitude")
    if not isinstance(place_id, str) or not PLACE_ID.fullmatch(place_id) or not geo.valid_coordinate(lat, lng):
        return None
    if item.get("businessStatus") in ("CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"):
        return None
    access = item.get("accessibilityOptions") if isinstance(item.get("accessibilityOptions"), dict) else {}
    facilities = tuple(v for k, v in _ACCESSIBILITY.items() if access.get(k) is True)
    types = tuple(t for t in item.get("types") or () if isinstance(t, str))
    uri = item.get("googleMapsUri")
    return GooglePlace(
        place_id=place_id,
        name=_text(item.get("displayName"))[:200],
        lat=float(lat), lng=float(lng),
        primary_type=item.get("primaryType") if isinstance(item.get("primaryType"), str) else "",
        types=types,
        address=_text(item.get("shortFormattedAddress"))[:300],
        formatted_address=_text(item.get("formattedAddress"))[:300],
        maps_uri=uri if isinstance(uri, str) and uri.startswith("https://") else "",
        facilities=facilities,
    )


def _places(data) -> list[GooglePlace]:
    items = data.get("places") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [p for p in (_place(i) for i in items) if p is not None and geo.in_taiwan(p.lat, p.lng)]


def _circle(lat: float, lng: float, radius_m: float) -> dict:
    return {"circle": {"center": {"latitude": lat, "longitude": lng},
                       "radius": float(min(max(radius_m, 1.0), MAX_RADIUS_M))}}


def nearby(lat: float, lng: float, radius_m: float, included_types: list[str], *,
           deadline: Deadline) -> list[GooglePlace]:
    """附近的熱門地點（最多 20 個）。included_types 必須是 Table A 的 type。"""

    def body(types):
        return {"includedTypes": sorted(types), "maxResultCount": MAX_RESULTS,
                "locationRestriction": _circle(lat, lng, radius_m), "rankPreference": "POPULARITY",
                "languageCode": LANGUAGE, "regionCode": REGION}

    try:
        data = call("POST", NEARBY_URL, field_mask=SEARCH_FIELDS, deadline=deadline, body=body(included_types))
    except GoogleError as exc:
        safe = [t for t in included_types if t in SAFE_TYPES]
        if exc.kind != "http" or exc.status != 400 or not safe or len(safe) == len(included_types):
            raise
        log.warning("[way-for-fun] Google searchNearby rejected the type list, retrying with the safe types")
        data = call("POST", NEARBY_URL, field_mask=SEARCH_FIELDS, deadline=deadline, body=body(safe))
    return _places(data)


def text_search(query: str, lat: float, lng: float, radius_m: float, *, deadline: Deadline) -> list[GooglePlace]:
    """關鍵字搜尋（例如「親子館」），偏向出發地附近；結果可能在半徑外，由呼叫端自己篩。"""
    data = call("POST", TEXT_URL, field_mask=SEARCH_FIELDS, deadline=deadline, body={
        "textQuery": query, "pageSize": MAX_RESULTS, "locationBias": _circle(lat, lng, radius_m),
        "languageCode": LANGUAGE, "regionCode": REGION})
    return _places(data)


def find_ids(query: str, lat: float, lng: float, radius_m: float = 300, *, deadline: Deadline) -> list[str]:
    """Text Search（IDs Only，免費）：只要 place_id，用來幫開放資料的地點找到 Google 上的同一個地點。"""
    data = call("POST", TEXT_URL, field_mask="places.id", deadline=deadline, body={
        "textQuery": query, "pageSize": 3, "locationBias": _circle(lat, lng, radius_m),
        "languageCode": LANGUAGE, "regionCode": REGION})
    items = data.get("places") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [i["id"] for i in items if isinstance(i, dict) and isinstance(i.get("id"), str) and i["id"]]


def autocomplete(text: str, session_token: str, *, deadline: Deadline) -> list[dict]:
    """輸入地址時的建議（只限台灣）。"""
    data = call("POST", AUTOCOMPLETE_URL, field_mask=AUTOCOMPLETE_FIELDS, deadline=deadline, body={
        "input": text, "sessionToken": session_token, "includedRegionCodes": [REGION],
        "languageCode": LANGUAGE, "regionCode": REGION})
    suggestions = data.get("suggestions") if isinstance(data, dict) else None
    result = []
    for s in suggestions if isinstance(suggestions, list) else []:
        p = s.get("placePrediction") if isinstance(s, dict) else None
        if not isinstance(p, dict) or not isinstance(p.get("placeId"), str) or not PLACE_ID.fullmatch(p["placeId"]):
            continue
        fmt = p.get("structuredFormat") if isinstance(p.get("structuredFormat"), dict) else {}
        text_all = _text(p.get("text"))
        result.append({
            "place_id": p["placeId"],
            "text": text_all[:300],
            "main": (_text(fmt.get("mainText")) or text_all)[:200],
            "secondary": _text(fmt.get("secondaryText"))[:200],
        })
    return result


def resolve(place_id: str, session_token: str | None, *, deadline: Deadline) -> dict | None:
    """選好的地址 → 座標和簡短地址。不在台灣範圍內回 None。"""
    params = {"languageCode": LANGUAGE, "regionCode": REGION}
    if session_token:
        params["sessionToken"] = session_token
    data = call("GET", DETAILS_URL.format(place_id=place_id), field_mask=RESOLVE_FIELDS, deadline=deadline,
                params=params)
    loc = data.get("location") if isinstance(data, dict) else None
    lat, lng = (loc or {}).get("latitude"), (loc or {}).get("longitude")
    if not geo.valid_coordinate(lat, lng) or not geo.in_taiwan(lat, lng):
        return None
    label = _text(data.get("shortFormattedAddress")) or _text(data.get("formattedAddress"))
    return {"place_id": place_id, "lat": float(lat), "lng": float(lng), "label": label[:200]}
