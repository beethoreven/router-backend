"""檢查請求內容（推薦、排行程、地址共用）。格式不對一律丟 PayloadError（回 400 bad_request）。

★ 錯誤訊息只說哪個欄位不對，不回顯使用者送來的值（裡面可能有家的座標）。
"""

from __future__ import annotations

from datetime import date, timedelta

from shared import timeutil
from shared.payload import PayloadError, read_json

from . import age, geo, modes
from .google_maps import places as gplaces

MAX_DAYS_AHEAD = 99      # Google 大眾運輸的出發時間最遠 100 天；當天的出門時間可能比現在晚，所以留一天
MAX_INPUT_CHARS = 100


def body(request, max_bytes: int = 4096) -> dict:
    data = read_json(request, max_bytes)
    if not isinstance(data, dict):
        raise PayloadError("內容要是 JSON 物件")
    return data


def months(data: dict) -> int:
    value = data.get("age_months")
    if not age.valid_months(value):
        raise PayloadError(f"年齡要填 0 到 {age.MAX_MONTHS} 個月的整數")
    return value


def point(data: dict, key: str = "origin") -> tuple[float, float]:
    value = data.get(key)
    lat = value.get("lat") if isinstance(value, dict) else None
    lng = value.get("lng") if isinstance(value, dict) else None
    if not geo.valid_coordinate(lat, lng) or not geo.in_taiwan(lat, lng):
        raise PayloadError("出發地要是台灣範圍內的座標")
    return float(lat), float(lng)


def travel_modes(data: dict) -> tuple[str, ...]:
    parsed = modes.parse(data.get("modes"))
    if parsed is None:
        raise PayloadError("交通方式要從開車、公車、捷運、走路裡選，至少一種")
    return parsed


def trip_day(data: dict, today: date | None = None) -> date:
    today = today or timeutil.taipei_today()
    value = data.get("date")
    try:
        day = date.fromisoformat(value) if isinstance(value, str) and len(value) == 10 else None
    except ValueError:
        day = None
    if day is None or not today <= day <= today + timedelta(days=MAX_DAYS_AHEAD):
        raise PayloadError(f"出遊日期要是今天到 {MAX_DAYS_AHEAD} 天內的日期（YYYY-MM-DD）")
    return day


def search_text(data: dict) -> str:
    value = data.get("input")
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or len(text) > MAX_INPUT_CHARS:
        raise PayloadError(f"地址要填 1 到 {MAX_INPUT_CHARS} 個字")
    return text


def session_token(data: dict, required: bool) -> str | None:
    value = data.get("session_token")
    if value is None and not required:
        return None
    if not isinstance(value, str) or not gplaces.SESSION_TOKEN.match(value):
        raise PayloadError("session_token 格式不對")
    return value


def place_id(data: dict) -> str:
    value = data.get("place_id")
    if not isinstance(value, str) or not gplaces.PLACE_ID.fullmatch(value):
        raise PayloadError("place_id 格式不對")
    return value
