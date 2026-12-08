"""Routes API：Route Matrix（一次算很多組起訖點）與 Compute Routes（大眾運輸路線的每一步）。

SKU：
- computeRouteMatrix：開車用 TRAFFIC_UNAWARE、不要求路況欄位 → Essentials，每個元素計一次。
  大眾運輸一次最多 100 個元素，其他 625 個（起訖點用座標，不受 50 個地址／place_id 的限制）。
- computeRoutes（大眾運輸）→ Essentials。

格式：departureTime 是 RFC 3339（UTC、Z 結尾）；duration 是 "123s" 這種字串。
★ JSON 會省略值是 0 的欄位（originIndex 0、distanceMeters 0），讀的時候一定要給預設值。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .client import LANGUAGE, REGION, Deadline, call

MATRIX_URL = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"
ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
MATRIX_FIELDS = "originIndex,destinationIndex,duration,distanceMeters,condition,status"
TRANSIT_ROUTE_FIELDS = ("routes.duration,routes.distanceMeters,routes.legs.steps.travelMode,"
                        "routes.legs.steps.staticDuration,routes.legs.steps.distanceMeters,"
                        "routes.legs.steps.transitDetails")
MAX_ELEMENTS = {"TRANSIT": 100}
DEFAULT_MAX_ELEMENTS = 625

Point = tuple[float, float]


@dataclass(frozen=True)
class Leg:
    seconds: int
    meters: int


def rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_duration(value) -> int | None:
    if not isinstance(value, str) or not value.endswith("s"):
        return None
    try:
        return round(float(value[:-1]))
    except ValueError:
        return None


def parse_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else None


def _latlng(point: Point) -> dict:
    return {"latLng": {"latitude": point[0], "longitude": point[1]}}


def _matrix_body(origins, destinations, travel_mode, departure, transit_modes) -> dict:
    body = {
        "origins": [{"waypoint": {"location": _latlng(p)}} for p in origins],
        "destinations": [{"waypoint": {"location": _latlng(p)}} for p in destinations],
        "travelMode": travel_mode,
        "languageCode": LANGUAGE,
        "regionCode": REGION,
    }
    if travel_mode == "DRIVE":
        body["routingPreference"] = "TRAFFIC_UNAWARE"
    if travel_mode == "TRANSIT":
        body["departureTime"] = rfc3339(departure)
        body["transitPreferences"] = {"allowedTravelModes": list(transit_modes), "routingPreference": "LESS_WALKING"}
    return body


def matrix(origins: list[Point], destinations: list[Point], travel_mode: str, *, deadline: Deadline,
           departure: datetime | None = None, transit_modes: tuple[str, ...] = ()) -> dict[tuple[int, int], Leg]:
    """{(起點序號, 終點序號): Leg}；找不到路線的組合不會出現在結果裡。

    travel_mode：DRIVE / WALK / TRANSIT。TRANSIT 一定要給 departure 和 transit_modes。
    元素太多時分批送（依序，不並行：一般用途都在一批之內）。
    """
    if not origins or not destinations:
        return {}
    if travel_mode == "TRANSIT" and (departure is None or not transit_modes):
        raise ValueError("TRANSIT needs a departure time and transit modes")
    per_batch = max(1, MAX_ELEMENTS.get(travel_mode, DEFAULT_MAX_ELEMENTS) // len(origins))
    result: dict[tuple[int, int], Leg] = {}
    for start in range(0, len(destinations), per_batch):
        batch = destinations[start:start + per_batch]
        data = call("POST", MATRIX_URL, field_mask=MATRIX_FIELDS, deadline=deadline,
                    body=_matrix_body(origins, batch, travel_mode, departure, transit_modes))
        for e in data if isinstance(data, list) else []:
            if not isinstance(e, dict) or e.get("condition") != "ROUTE_EXISTS":
                continue
            if isinstance(e.get("status"), dict) and e["status"].get("code"):
                continue
            seconds = parse_duration(e.get("duration"))
            i, j = e.get("originIndex", 0), e.get("destinationIndex", 0)
            if seconds is None or not isinstance(i, int) or not isinstance(j, int):
                continue
            if not (0 <= i < len(origins) and 0 <= j < len(batch)):
                continue
            meters = e.get("distanceMeters", 0)
            result[(i, start + j)] = Leg(seconds, meters if isinstance(meters, int) else 0)
    return result


@dataclass(frozen=True)
class TransitStep:
    travel_mode: str                    # WALK / TRANSIT
    seconds: int
    meters: int
    vehicle_type: str = ""
    vehicle_name: str = ""
    agencies: tuple[str, ...] = ()
    line_name: str = ""
    line_short_name: str = ""
    headsign: str = ""
    departure_stop: str = ""
    arrival_stop: str = ""
    departure_time: datetime | None = None
    arrival_time: datetime | None = None
    headway_seconds: int | None = None
    stop_count: int = 0


@dataclass(frozen=True)
class TransitRoute:
    seconds: int
    meters: int
    steps: tuple[TransitStep, ...]

    def door_to_door_seconds(self, depart: datetime) -> int:
        """從預定出發時間算到抵達：走路照步行時間，搭車照班次的上下車時間，所以包含等車。"""
        if not self.steps:
            return self.seconds
        t = depart
        for step in self.steps:
            if step.travel_mode == "TRANSIT" and step.departure_time is not None and step.departure_time > t:
                t = step.departure_time
            if step.travel_mode == "TRANSIT" and step.arrival_time is not None and step.arrival_time >= t:
                t = step.arrival_time
            else:
                t += timedelta(seconds=step.seconds)
        return int((t - depart).total_seconds())


def _str(value, limit: int = 200) -> str:
    if isinstance(value, dict):
        value = value.get("text")
    return value[:limit] if isinstance(value, str) else ""


def _step(raw: dict) -> TransitStep | None:
    mode = raw.get("travelMode")
    if mode not in ("WALK", "TRANSIT"):
        mode = str(mode or "")
    seconds = parse_duration(raw.get("staticDuration")) or 0
    meters = raw.get("distanceMeters", 0)
    meters = meters if isinstance(meters, int) else 0
    details = raw.get("transitDetails") if isinstance(raw.get("transitDetails"), dict) else {}
    if mode != "TRANSIT":
        return TransitStep(mode, seconds, meters)
    stops = details.get("stopDetails") if isinstance(details.get("stopDetails"), dict) else {}
    line = details.get("transitLine") if isinstance(details.get("transitLine"), dict) else {}
    vehicle = line.get("vehicle") if isinstance(line.get("vehicle"), dict) else {}
    agencies = tuple(_str(a.get("name")) for a in line.get("agencies") or () if isinstance(a, dict))
    stop_count = details.get("stopCount", 0)
    return TransitStep(
        travel_mode="TRANSIT",
        seconds=seconds,
        meters=meters,
        vehicle_type=str(vehicle.get("type") or "TRANSIT_VEHICLE_TYPE_UNSPECIFIED"),
        vehicle_name=_str(vehicle.get("name")),
        agencies=agencies,
        line_name=_str(line.get("name")),
        line_short_name=_str(line.get("nameShort")),
        headsign=_str(details.get("headsign")),
        departure_stop=_str((stops.get("departureStop") or {}).get("name")),
        arrival_stop=_str((stops.get("arrivalStop") or {}).get("name")),
        departure_time=parse_time(stops.get("departureTime")),
        arrival_time=parse_time(stops.get("arrivalTime")),
        headway_seconds=parse_duration(details.get("headway")),
        stop_count=stop_count if isinstance(stop_count, int) else 0,
    )


def transit_routes(origin: Point, destination: Point, departure: datetime, transit_modes: tuple[str, ...], *,
                   deadline: Deadline) -> list[TransitRoute]:
    """大眾運輸的路線（含替代路線，最多 3 條），每一步都有車種和業者，供 modes.check_route 檢查。"""
    data = call("POST", ROUTES_URL, field_mask=TRANSIT_ROUTE_FIELDS, deadline=deadline, body={
        "origin": {"location": _latlng(origin)},
        "destination": {"location": _latlng(destination)},
        "travelMode": "TRANSIT",
        "departureTime": rfc3339(departure),
        "computeAlternativeRoutes": True,
        "transitPreferences": {"allowedTravelModes": list(transit_modes), "routingPreference": "LESS_WALKING"},
        "languageCode": LANGUAGE,
        "regionCode": REGION,
    })
    routes = []
    for r in (data.get("routes") if isinstance(data, dict) else None) or ():
        if not isinstance(r, dict):
            continue
        steps = []
        for leg in r.get("legs") or ():
            for raw in (leg.get("steps") if isinstance(leg, dict) else None) or ():
                step = _step(raw) if isinstance(raw, dict) else None
                if step is not None:
                    steps.append(step)
        seconds = parse_duration(r.get("duration"))
        if seconds is None:
            continue
        meters = r.get("distanceMeters", 0)
        routes.append(TransitRoute(seconds, meters if isinstance(meters, int) else 0, tuple(steps)))
    return routes
