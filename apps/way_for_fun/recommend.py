"""推薦：依孩子的年齡和出發地，找交通來回 4 小時內、適合這個年齡的地點（docs/SPEC_DRAFT.md 1.2）。

流程：
1. 候選：快取裡有座標的開放資料地點（搜尋半徑看交通方式），加上 Google 的附近搜尋和「親子館」文字搜尋。
   Google 找到的跟開放資料是同一個地方時合併（很近而且名稱相近）；開放資料裡沒有座標的親子館，用名稱和
   縣市對上 Google 的結果，座標用 Google 的（只在這個請求裡用）。
2. 依年齡規則算適合度（suitability.py）。0 分的放進「不建議」；開放資料寫明那天休館的另外列出。
3. 依「適合度、直線距離估的交通時間、設施」挑最多 40 個候選，同一類最多 8 個（不然附近的公園會占滿）。
4. 每種交通方式各打一次 Route Matrix 算去程，回程當成一樣長（估計）：
   - 有勾開車：來回都開車（車一定要開回家，所以單一地點不會「開車去、搭車回」）。
   - 其他方式：取勾選方式裡最快的；沒勾走路時，步行路線 1 公里內也可以走（「步行即可」）。
   - 只要有一種組合來回 ≤ 240 分就算可以到。
5. 依 0.55 × 適合度 + 0.30 × 交通（越近越高）+ 0.15 × 設施 排序。前 10 名用 Compute Routes 確認大眾運輸
   找得到只用所選交通方式的路線（Route Matrix 看不到車種）；找不到、又沒有別的方式可到，就不推薦。
6. 回傳最多 20 個，同一類最多 5 個（名額不夠時再補）。

★ Google 的內容（名稱、地址、類別、路線時間）只在這個請求裡用，不寫進資料庫、不跨請求保留。
★ 交通時間都是估計值，排行程時才逐段用實際的出發時間算。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Callable, Mapping
from urllib.parse import quote

from shared import timeutil

from . import age, age_rules, cache, categories, config, geo, hours, modes as modes_mod, names, sources, suitability
from .google_maps import places as gplaces
from .google_maps import routing
from .google_maps.client import Deadline, GoogleError, parallel

LIMIT_MINUTES = 240
MAX_RESULTS = 20
MAX_RESULTS_PER_CATEGORY = 5
MAX_CANDIDATES = 40
MAX_CANDIDATES_PER_CATEGORY = 8
MAX_SIDE_LIST = 10
VERIFY_TOP = 10
WEIGHTS = (0.55, 0.30, 0.15)   # 適合度、交通、設施
SAME_PLACE_METERS = 300
ESTIMATE_SLACK = 1.25          # 直線距離估的時間很粗，挑候選時放寬一點
DEPART_AT = time(9, 0)         # 推薦時假設的出門時間（大眾運輸要用）
PARENT_CHILD_QUERY = "親子館"

# 搜尋半徑（直線公里）：開車單程 2 小時、大眾運輸、走路各自大概到得了的範圍。
SEARCH_RADIUS_KM = {"drive": 100, "bus": 40, "metro": 40, "walk": 8}

# 依年齡段要找的 Google 地點類型（類別 → Table A 的 type）。只找這個年齡段 2 分以上的類別。
GOOGLE_SEARCH_TYPES = {
    "zoo": ("zoo", "wildlife_park"),
    "aquarium": ("aquarium",),
    "water_park": ("water_park",),
    "amusement_park": ("amusement_park",),
    "indoor_playground": ("amusement_center",),
    "playground": ("playground",),
    "botanical_garden": ("botanical_garden", "garden"),
    "park": ("park",),
    "library": ("library",),
    "museum": ("museum",),
    "children_museum": ("museum",),
    "mall": ("shopping_mall",),
    "farm": ("farm",),
    "beach": ("beach",),
    "hiking_trail": ("hiking_area",),
}

NOTE_DISCLAIMER = age_rules.DISCLAIMER
NOTE_ESTIMATE = "交通時間是估計值，來回用去程乘以 2 算；排行程時會依實際出發時間重算。"
NOTE_TRANSIT = "大眾運輸標示「已確認」的，已檢查過路線只用所選的交通方式；其他是估計。"
NOTE_WALK_BETA = "步行路線是 Google 的 Beta 功能，可能缺少人行道或行人路徑的資訊，請小心。"
NOTE_GOOGLE_DOWN = "Google 地點暫時查不到，這次只列出政府開放資料的地點。"
NOTE_VERIFY_FAILED = "部分大眾運輸路線暫時無法確認，先顯示估計值。"


@dataclass(frozen=True)
class Request:
    months: int
    lat: float
    lng: float
    modes: tuple[str, ...]
    day: date


@dataclass
class Candidate:
    key: str
    name: str
    lat: float
    lng: float
    category: str
    setting: str
    address: str
    facts: Mapping
    source: str                                  # 開放資料的來源，或 google
    distance_m: float
    place: cache.Place | None = None
    google: gplaces.GooglePlace | None = None
    assessment: suitability.Assessment | None = None
    pre_score: float = 0.0
    legs: dict[str, routing.Leg] = field(default_factory=dict)   # drive / transit / walk 的去程
    transit_verified_seconds: int | None = None
    transit_failed: str = ""


def departure_time(day: date, now: datetime) -> datetime:
    planned = datetime.combine(day, DEPART_AT, tzinfo=timeutil.TAIPEI)
    soonest = (now + timedelta(minutes=10)).astimezone(timeutil.TAIPEI).replace(second=0, microsecond=0)
    return max(planned, soonest)


def search_radius_m(modes: tuple[str, ...]) -> int:
    return max(SEARCH_RADIUS_KM[m] for m in modes) * 1000


def search_types(band_index: int) -> list[str]:
    found: set[str] = set()
    for category, types in GOOGLE_SEARCH_TYPES.items():
        if age_rules.score(category, band_index) >= 2:
            found.update(types)
    return sorted(found)


def estimate_one_way_minutes(kind: str, km: float) -> float:
    """直線距離粗估的單程分鐘，只用來挑候選，不給使用者看。"""
    if kind == "drive":
        return 8 + km * 1.3
    if kind == "transit":
        return 15 + km * 3.0
    return km * 19.5   # 走路：推車約時速 4 公里，路線比直線長三成


def estimated_round_trip(km: float, modes: tuple[str, ...]) -> float:
    options = []
    if "drive" in modes:
        options.append(2 * estimate_one_way_minutes("drive", km))
    others = []
    if modes_mod.uses_transit(modes):
        others.append(estimate_one_way_minutes("transit", km))
    if "walk" in modes or km * 1000 <= modes_mod.WALK_WITHOUT_MODE_METERS:
        others.append(estimate_one_way_minutes("walk", km))
    if others:
        options.append(2 * min(others))
    return min(options) if options else math.inf


def _minutes(seconds: int) -> int:
    return max(1, math.ceil(seconds / 60))


def _rank(assessment: suitability.Assessment, round_trip_minutes: float) -> float:
    travel = max(0.0, 1.0 - round_trip_minutes / LIMIT_MINUTES)
    return (WEIGHTS[0] * assessment.score / 3 + WEIGHTS[1] * travel
            + WEIGHTS[2] * assessment.facility_score)


# ---------------------------------------------------------------- 候選

def _from_place(place: cache.Place, distance_m: float, *, lat=None, lng=None,
                google: gplaces.GooglePlace | None = None) -> Candidate:
    return Candidate(
        key=place.key, name=place.name, lat=place.lat if lat is None else lat, lng=place.lng if lng is None else lng,
        category=place.category, setting=place.setting, address=place.address, facts=place.facts,
        source=place.source, distance_m=distance_m, place=place, google=google)


def _from_google(g: gplaces.GooglePlace, distance_m: float) -> Candidate:
    category = categories.from_google(g.name, g.primary_type, g.types)
    return Candidate(
        key=f"g:{g.place_id}", name=g.name, lat=g.lat, lng=g.lng, category=category,
        setting=categories.CATEGORIES[category].setting, address=g.address, facts={}, source="google",
        distance_m=distance_m, google=g)


def _match_located(g: gplaces.GooglePlace, located: list[tuple[cache.Place, float]]) -> cache.Place | None:
    """Google 的地點是不是開放資料裡已經有的：300 公尺內、名稱相近，取最近的。"""
    dlat = SAME_PLACE_METERS / 111_000
    dlng = dlat / max(0.2, math.cos(math.radians(g.lat)))
    best, best_d = None, math.inf
    for place, _ in located:
        if abs(place.lat - g.lat) > dlat or abs(place.lng - g.lng) > dlng:
            continue
        d = geo.distance_m(g.lat, g.lng, place.lat, place.lng)
        if d <= SAME_PLACE_METERS and d < best_d and names.similar_names(place.name, g.name):
            best, best_d = place, d
    return best


def _match_unlocated(g: gplaces.GooglePlace, unlocated: list[cache.Place]) -> cache.Place | None:
    """開放資料裡沒有座標的親子館：名稱相近、而且在同一個縣市。"""
    county = names.county_in(g.formatted_address or g.address)
    if not county:
        return None
    for place in unlocated:
        if names.normalize_county(place.county) == county and names.similar_names(place.name, g.name):
            return place
    return None


def gather(snapshot: dict, req: Request, google_found: list[gplaces.GooglePlace], radius_m: float) -> list[Candidate]:
    located = cache.nearby(snapshot, req.lat, req.lng, radius_m)
    found: dict[str, Candidate] = {p.key: _from_place(p, d) for p, d in located}
    unlocated = [p for p in snapshot["places"] if p.lat is None and p.source == "parent_child"]
    for g in google_found:
        if not categories.google_family_place(g.name, g.primary_type, g.types):
            continue
        distance = geo.distance_m(req.lat, req.lng, g.lat, g.lng)
        same = _match_located(g, located)
        if same is not None:
            c = found[same.key]
            if c.google is None:
                c.google = g
                if c.category == "other":
                    c.category = categories.from_google(g.name, g.primary_type, g.types)
                    c.setting = categories.CATEGORIES[c.category].setting
            continue
        same = _match_unlocated(g, unlocated)
        if same is not None:
            if same.key not in found:
                found[same.key] = _from_place(same, distance, lat=g.lat, lng=g.lng, google=g)
            continue
        found.setdefault(f"g:{g.place_id}", _from_google(g, distance))
    return list(found.values())


def _search_google(req: Request, band_index: int, radius_m: float,
                   deadline: Deadline) -> tuple[list[gplaces.GooglePlace], bool]:
    google_radius = min(radius_m, gplaces.MAX_RADIUS_M)
    calls: list[Callable[[], list[gplaces.GooglePlace]]] = []
    types = search_types(band_index)
    if types:
        calls.append(lambda: gplaces.nearby(req.lat, req.lng, google_radius, types, deadline=deadline))
    if age_rules.score("parent_child_center", band_index) >= 2:
        calls.append(lambda: gplaces.text_search(PARENT_CHILD_QUERY, req.lat, req.lng, google_radius,
                                                 deadline=deadline))
    found: dict[str, gplaces.GooglePlace] = {}
    ok = True
    for result in parallel(calls, deadline):
        if isinstance(result, GoogleError):
            ok = False
            continue
        for p in result:
            if geo.distance_m(req.lat, req.lng, p.lat, p.lng) <= radius_m:
                found.setdefault(p.place_id, p)
    return list(found.values()), ok


# ---------------------------------------------------------------- 交通

def _matrices(selected: list[Candidate], req: Request, depart: datetime, deadline: Deadline) -> None:
    origin = [(req.lat, req.lng)]
    dests = [(c.lat, c.lng) for c in selected]
    walk_index = [i for i, c in enumerate(selected)
                  if "walk" in req.modes or c.distance_m <= modes_mod.WALK_WITHOUT_MODE_METERS]
    jobs: list[tuple[str, Callable[[], dict]]] = []
    if "drive" in req.modes:
        jobs.append(("drive", lambda: routing.matrix(origin, dests, "DRIVE", deadline=deadline)))
    if modes_mod.uses_transit(req.modes):
        transit_modes = modes_mod.request_transit_modes(req.modes)
        jobs.append(("transit", lambda: routing.matrix(origin, dests, "TRANSIT", deadline=deadline, departure=depart,
                                                       transit_modes=transit_modes)))
    if walk_index:
        walk_dests = [dests[i] for i in walk_index]
        jobs.append(("walk", lambda: routing.matrix(origin, walk_dests, "WALK", deadline=deadline)))
    results = parallel([job for _, job in jobs], deadline)
    for (kind, _), result in zip(jobs, results):
        if isinstance(result, GoogleError):
            raise result
        for (_, j), leg in result.items():
            selected[walk_index[j] if kind == "walk" else j].legs[kind] = leg


def _best_allowed(routes: list[routing.TransitRoute], allowed: tuple[str, ...],
                  depart: datetime) -> tuple[int | None, str]:
    best, reason = None, ""
    for route in routes:
        check = modes_mod.check_route(route, allowed)
        if not check.ok:
            reason = reason or check.reason
            continue
        seconds = route.door_to_door_seconds(depart)
        if best is None or seconds < best:
            best = seconds
    if not routes:
        reason = "找不到大眾運輸路線"
    return best, reason


def _verify_transit(top: list[Candidate], req: Request, depart: datetime, deadline: Deadline) -> bool:
    """回傳是不是每一個都確認成功（有呼叫失敗時，那幾個維持估計值）。"""
    request_modes = modes_mod.request_transit_modes(req.modes)
    retry_modes = request_modes + ("RAIL",) if "metro" in req.modes else ()

    def job(c: Candidate):
        def run():
            routes = routing.transit_routes((req.lat, req.lng), (c.lat, c.lng), depart, request_modes,
                                            deadline=deadline)
            best, reason = _best_allowed(routes, req.modes, depart)
            if best is None and retry_modes:
                # 機場捷運可能被 Google 歸成火車類：加上 RAIL 再查一次，回來的台鐵照樣會被淘汰。
                retry = routing.transit_routes((req.lat, req.lng), (c.lat, c.lng), depart, retry_modes,
                                               deadline=deadline)
                best, reason2 = _best_allowed(retry, req.modes, depart)
                reason = reason2 if retry else reason
            return best, reason
        return run

    all_ok = True
    for c, result in zip(top, parallel([job(c) for c in top], deadline)):
        if isinstance(result, GoogleError):
            all_ok = False
            continue
        best, reason = result
        if best is None:
            c.transit_failed = reason or "找不到只用所選交通方式的路線"
        else:
            c.transit_verified_seconds = best
    return all_ok


def travel(c: Candidate, modes: tuple[str, ...]) -> tuple[list[dict], int | None]:
    """這個地點每種交通方式一行，以及可以到的組合裡最短的來回分鐘（都到不了是 None）。"""
    lines: list[dict] = []
    best: int | None = None
    if "drive" in modes:
        leg = c.legs.get("drive")
        if leg:
            m = _minutes(leg.seconds)
            lines.append({"mode": "drive", "label": "開車", "one_way_minutes": m, "round_trip_minutes": 2 * m,
                          "distance_m": leg.meters, "status": "estimated"})
            best = 2 * m
        else:
            lines.append({"mode": "drive", "label": "開車", "status": "no_route"})
    other: int | None = None
    if modes_mod.uses_transit(modes):
        label = "、".join(modes_mod.LABELS[m] for m in modes if m in modes_mod.TRANSIT)
        leg = c.legs.get("transit")
        if c.transit_failed:
            lines.append({"mode": "transit", "label": label, "status": "unavailable", "note": c.transit_failed})
        elif c.transit_verified_seconds is not None or leg:
            verified = c.transit_verified_seconds is not None
            m = _minutes(c.transit_verified_seconds if verified else leg.seconds)
            lines.append({"mode": "transit", "label": label, "one_way_minutes": m, "round_trip_minutes": 2 * m,
                          "status": "verified" if verified else "estimated"})
            other = m
        else:
            lines.append({"mode": "transit", "label": label, "status": "no_route"})
    walk = c.legs.get("walk")
    if walk and ("walk" in modes or walk.meters <= modes_mod.WALK_WITHOUT_MODE_METERS):
        m = _minutes(walk.seconds)
        chosen = "walk" in modes
        lines.append({"mode": "walk", "label": "走路" if chosen else "步行即可", "one_way_minutes": m,
                      "round_trip_minutes": 2 * m, "distance_m": walk.meters,
                      "status": "estimated" if chosen else "walkable"})
        other = m if other is None else min(other, m)
    elif "walk" in modes:
        lines.append({"mode": "walk", "label": "走路", "status": "no_route"})
    if other is not None:
        best = 2 * other if best is None else min(best, 2 * other)
    return lines, best


# ---------------------------------------------------------------- 輸出

def maps_url(c: Candidate) -> str:
    if c.google and c.google.maps_uri:
        return c.google.maps_uri
    if c.google:
        return ("https://www.google.com/maps/search/?api=1&query=" + quote(f"{c.lat:.6f},{c.lng:.6f}")
                + "&query_place_id=" + quote(c.google.place_id))
    query = f"{c.name} {c.address}".strip() if c.address else f"{c.lat:.6f},{c.lng:.6f}"
    return "https://www.google.com/maps/search/?api=1&query=" + quote(query)


def _info(c: Candidate) -> dict:
    """開放資料裡給人看的補充資訊（Google 的地點沒有）。"""
    if c.place is None:
        return {}
    facts = c.facts
    info = {k: facts[k] for k in ("hours_text", "fee_text", "ages_text", "reservation_note") if facts.get(k)}
    if facts.get("free") is True:
        info["free"] = True
    if facts.get("reservation"):
        info["reservation"] = True
    if c.place.website:
        info["website"] = c.place.website
    if c.place.phone:
        info["phone"] = c.place.phone
    return info


def _sources(c: Candidate) -> list[dict]:
    labels = []
    if c.place is not None:
        labels.append(sources.place_label(c.source, c.facts))
        labels += [sources.place_label(src, {"dataset": dataset}) for src, dataset in c.place.also]
    if c.google is not None:
        labels.append(sources.GOOGLE)
    return list({(x["key"], x["label"]): x for x in labels}.values())


def card(c: Candidate, *, lines: list[dict] | None = None, best: int | None = None, score: float | None = None,
         note: str = "") -> dict:
    a = c.assessment
    google_content = c.place is None
    result = {
        "key": c.key,
        "name": c.name,
        "category": c.category,
        "category_label": categories.CATEGORIES[c.category].label,
        "setting": c.setting,
        "address": c.address,
        "location": {"lat": round(c.lat, 6), "lng": round(c.lng, 6)},
        "distance_km": round(c.distance_m / 1000, 1),
        "suitability": a.public(),
        "tags": [t.public() for t in a.tags],
        "facilities": [f.public() for f in a.facilities],
        "info": _info(c),
        "sources": _sources(c),
        "google_content": google_content,
        "google_place_id": c.google.place_id if c.google else None,
        "maps_url": maps_url(c),
    }
    if lines is not None:
        result["travel"] = {"lines": lines, "best_round_trip_minutes": best}
    if score is not None:
        result["score"] = round(score, 4)
    if note:
        result["note"] = note
    return result


def _cap_per_category(ranked: list[Candidate], limit: int, per_category: int) -> list[Candidate]:
    picked, overflow, counts = [], [], {}
    for c in ranked:
        if counts.get(c.category, 0) < per_category:
            counts[c.category] = counts.get(c.category, 0) + 1
            picked.append(c)
        else:
            overflow.append(c)
        if len(picked) == limit:
            return picked
    return (picked + overflow)[:limit]


# ---------------------------------------------------------------- 主流程

def _closed_note(c: Candidate) -> str:
    if (c.facts.get("hours") or {}).get("temporarily_closed"):
        return "暫停開放（依開放資料的開放時間）"
    return "這天休館（依開放資料的開放時間）"


def recommend(snapshot: dict, req: Request, *, now: datetime | None = None,
              deadline: Deadline | None = None) -> dict:
    """Google 的必要呼叫（Route Matrix）失敗時丟 GoogleError；搜尋或確認失敗時改用能用的部分並加註。"""
    deadline = deadline or Deadline(config.get().request_deadline_seconds)
    band = age.band_for(req.months)
    band_index = age.BANDS.index(band)
    radius_m = search_radius_m(req.modes)
    depart = departure_time(req.day, now or timeutil.now())
    notes = [NOTE_DISCLAIMER, NOTE_ESTIMATE]
    partial = False      # 這份結果少了一部分（Google 查不到、大眾運輸確認失敗）：前端給「重新查詢」

    google_found, google_ok = _search_google(req, band_index, radius_m, deadline)
    if not google_ok:
        notes.append(NOTE_GOOGLE_DOWN)
        partial = True
    candidates = gather(snapshot, req, google_found, radius_m)

    public_holiday = cache.is_public_holiday(snapshot, req.day)
    if public_holiday is None:
        notes.append(hours.NOTE_NO_CALENDAR)
    unsuitable, closed, pool = [], [], []
    for c in candidates:
        extra = c.google.facilities if c.google else ()
        c.assessment = suitability.assess(c.category, c.setting, req.months, c.facts, extra_facilities=extra)
        km = c.distance_m / 1000
        estimate = estimated_round_trip(km, req.modes)
        if estimate > LIMIT_MINUTES * ESTIMATE_SLACK:
            continue
        c.pre_score = _rank(c.assessment, estimate)
        if c.assessment.score == 0:
            unsuitable.append(c)
        elif c.place is not None and hours.closed_on(c.facts.get("hours"), req.day, public_holiday):
            closed.append(c)
        else:
            pool.append(c)

    pool.sort(key=lambda c: (-c.pre_score, c.distance_m))
    selected = _cap_per_category(pool, MAX_CANDIDATES, MAX_CANDIDATES_PER_CATEGORY)
    _matrices(selected, req, depart, deadline)

    def ranked() -> tuple[list[tuple[Candidate, list[dict], int, float]], int]:
        good, dropped = [], 0
        for c in selected:
            lines, best = travel(c, req.modes)
            if best is None or best > LIMIT_MINUTES:
                dropped += 1
                continue
            good.append((c, lines, best, _rank(c.assessment, best)))
        good.sort(key=lambda item: (-item[3], item[2]))
        return good, dropped

    good, _ = ranked()
    if modes_mod.uses_transit(req.modes):
        to_verify = [c for c, _, _, _ in good[:VERIFY_TOP] if "transit" in c.legs]
        if to_verify and not _verify_transit(to_verify, req, depart, deadline):
            notes.append(NOTE_VERIFY_FAILED)
            partial = True
        notes.append(NOTE_TRANSIT)
        good, _ = ranked()
    good_dropped = len(selected) - len(good)

    by_key = {c.key: (lines, best, score) for c, lines, best, score in good}
    top = _cap_per_category([c for c, _, _, _ in good], MAX_RESULTS, MAX_RESULTS_PER_CATEGORY)
    places = []
    for c in top:
        lines, best, score = by_key[c.key]
        places.append(card(c, lines=lines, best=best, score=score))
    if any(line["mode"] == "walk" and "one_way_minutes" in line
           for p in places for line in p["travel"]["lines"]):
        notes.append(NOTE_WALK_BETA)

    unsuitable.sort(key=lambda c: c.distance_m)
    closed.sort(key=lambda c: (-c.pre_score, c.distance_m))
    return {
        "status": "ok",
        "age": {"months": req.months, "text": age.describe(req.months), "band": band.key,
                "band_label": band.label},
        "date": req.day.isoformat(),
        "modes": list(req.modes),
        "departure": depart.isoformat(),
        "rule_version": age_rules.RULE_VERSION,
        "places": places,
        "not_recommended": [card(c) for c in unsuitable[:MAX_SIDE_LIST]],
        "closed": [card(c, note=_closed_note(c)) for c in closed[:MAX_SIDE_LIST]],
        "excluded": {"over_limit_or_unreachable": good_dropped},
        "notes": notes,
        "partial": partial,
    }
