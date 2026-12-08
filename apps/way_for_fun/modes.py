"""交通方式：使用者可以勾的四種，以及怎麼檢查 Google 的大眾運輸路線只用了勾選的方式。

規則（docs/SPEC_DRAFT.md 1.4、4.5）：
- 只用勾選的方式。公車、捷運那一段裡走到車站、轉乘時走路，本來就是搭車的一部分。
- 沒勾「走路」時，步行路線 1 公里內的那一段也可以直接走（「步行即可」）。Google 的大眾運輸路線整條
  都是走路時，也套用同一個 1 公里規則。
- Google 的 allowedTravelModes 只是偏好，回來的路線還是可能混到別的運具，所以每一個 TRANSIT 步驟都要
  檢查 vehicle.type 和業者；有一步不在允許清單裡，整條路線就不能用。
- 捷運包含輕軌、桃園機場捷運、貓空纜車；公車只算市區公車（公路客運、國道客運不算）。
- 絕不自動換交通方式：找不到只用勾選方式的路線，就是「到不了」。

★ 台灣各系統在 Google 被歸成哪種車種查不到文件：這張表要用真的路線實測校準，結果寫成測試。
  Google 也可能把客運標成 BUS，這種情況目前分不出來（已知限制）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

MODES = ("drive", "bus", "metro", "walk")
LABELS = {"drive": "開車", "bus": "公車", "metro": "捷運", "walk": "走路"}
TRANSIT = frozenset({"bus", "metro"})
WALK_WITHOUT_MODE_METERS = 1000

# 送給 Google 的偏好（只是偏好，回來的路線照樣逐步檢查）。
_REQUEST_MODES = {"bus": ("BUS",), "metro": ("SUBWAY", "LIGHT_RAIL")}
# 只勾捷運、找不到路線時，加上 RAIL 再查一次：機場捷運可能被 Google 歸成火車類（回來的台鐵會被淘汰）。
METRO_RAIL_RETRY = ("SUBWAY", "LIGHT_RAIL", "RAIL")

BUS_VEHICLES = frozenset({"BUS", "TROLLEYBUS"})
METRO_VEHICLES = frozenset({"SUBWAY", "METRO_RAIL", "MONORAIL", "TRAM"})
# 這兩類要看業者：纜車只有貓空纜車（臺北捷運）算捷運；火車類只有捷運公司經營的（機場捷運）算。
GONDOLA_VEHICLES = frozenset({"GONDOLA_LIFT", "CABLE_CAR"})
RAIL_VEHICLES = frozenset({"HEAVY_RAIL", "COMMUTER_TRAIN", "RAIL"})

_VEHICLE_LABELS = {
    "BUS": "公車", "TROLLEYBUS": "公車", "INTERCITY_BUS": "客運", "SHARE_TAXI": "共乘計程車",
    "HEAVY_RAIL": "火車", "COMMUTER_TRAIN": "火車", "RAIL": "火車", "LONG_DISTANCE_TRAIN": "火車",
    "HIGH_SPEED_TRAIN": "高鐵", "FERRY": "渡輪", "GONDOLA_LIFT": "纜車", "CABLE_CAR": "纜車",
    "FUNICULAR": "纜車", "SUBWAY": "捷運", "METRO_RAIL": "捷運", "MONORAIL": "捷運", "TRAM": "輕軌",
}


def parse(values) -> tuple[str, ...] | None:
    """請求裡的交通方式清單 → 依固定順序排好的 tuple；格式不對回 None。"""
    if not isinstance(values, list) or not values or len(values) > len(MODES):
        return None
    if any(not isinstance(v, str) or v not in MODES for v in values) or len(set(values)) != len(values):
        return None
    return tuple(m for m in MODES if m in values)


def uses_transit(modes: Iterable[str]) -> bool:
    return any(m in TRANSIT for m in modes)


def request_transit_modes(modes: Iterable[str]) -> tuple[str, ...]:
    found: list[str] = []
    for m in MODES:
        if m in modes and m in _REQUEST_MODES:
            found.extend(v for v in _REQUEST_MODES[m] if v not in found)
    return tuple(found)


def _lower_all(texts: Iterable[str]) -> list[str]:
    return [(t or "").lower() for t in texts]


def _is_metro_agency(agencies: Iterable[str]) -> bool:
    return any("捷運" in a or "metro" in a or "mrt" in a or "rapid transit" in a for a in _lower_all(agencies))


def _is_taipei_metro(agencies: Iterable[str]) -> bool:
    return any(("臺北" in a or "台北" in a or "taipei" in a) and ("捷運" in a or "metro" in a or "rapid transit" in a)
               for a in _lower_all(agencies))


def step_mode(vehicle_type: str, agencies: Iterable[str] = (), line_name: str = "") -> str | None:
    """一個大眾運輸步驟算哪一種交通方式：bus、metro，或 None（不是使用者能勾的任何一種）。"""
    agencies = list(agencies)
    if vehicle_type in BUS_VEHICLES:
        return "bus"
    if vehicle_type in METRO_VEHICLES:
        return "metro"
    if vehicle_type in GONDOLA_VEHICLES:
        line = (line_name or "").lower()
        return "metro" if ("貓空" in line or "maokong" in line or _is_taipei_metro(agencies)) else None
    if vehicle_type in RAIL_VEHICLES:
        return "metro" if _is_metro_agency(agencies) else None
    return None


def vehicle_label(vehicle_type: str) -> str:
    return _VEHICLE_LABELS.get(vehicle_type, "其他交通工具")


@dataclass(frozen=True)
class RouteCheck:
    ok: bool
    reason: str = ""          # 不能用時，給人看的原因
    walk_only: bool = False   # 整條都是走路（套用 1 公里規則）


def check_route(route, modes: Iterable[str]) -> RouteCheck:
    """route 是 google_maps.routing.TransitRoute（有 steps、meters）。"""
    modes = set(modes)
    transit_steps = [s for s in route.steps if s.travel_mode == "TRANSIT"]
    if not transit_steps:
        if "walk" in modes or route.meters <= WALK_WITHOUT_MODE_METERS:
            return RouteCheck(True, walk_only=True)
        return RouteCheck(False, "Google 給的路線整段都要走路，超過 1 公里", walk_only=True)
    for step in transit_steps:
        kind = step_mode(step.vehicle_type, step.agencies, step.line_name)
        if kind is None or kind not in modes:
            label = LABELS[kind] if kind else vehicle_label(step.vehicle_type)
            return RouteCheck(False, f"找到的路線要搭{label}")
    return RouteCheck(True)
