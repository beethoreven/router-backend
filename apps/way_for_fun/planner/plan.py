"""排行程的整個流程與回應格式（POST /api/plan）。

1. 地點 → Stop（stops.py；Google 地點用 Place Details 拿營業時間）。
2. 每種勾選的交通方式各算一次 Route Matrix（家 + 地點兩兩之間）：
   開車 TRAFFIC_UNAWARE；大眾運輸用最早出門時間、允許車種是所選方式的聯集；
   走路有勾就全部算，沒勾只算直線 1 公里內的組合（給「步行即可」）。
3. 搜尋（search.py）→ 最好的行程逐段驗證（verify.py）→ 驗證後的時間寫回時間表重算；某一段不能用就
   重新搜尋，最多 3 輪。三輪後還是不可行就診斷（diagnose.py）。
4. pin（重算存下來的行程）：跳過搜尋，照存下來的順序、交通方式、出門時間直接驗證。

★ 不保存任何使用者輸入和 Google 的內容。回應裡的 pin 是前端要存在瀏覽器的「怎麼排」：
  地點代號、順序、每一段的交通方式、出門時間、停留時間，沒有名稱、營業時間、路線時間。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Callable
from urllib.parse import quote

from shared import timeutil
from shared.payload import PayloadError

from .. import age, cache, config, geo, hours, inputs, modes as modes_mod, sources
from ..google_maps import routing
from ..google_maps.client import Deadline, GoogleError, parallel
from . import diagnose, routine as routine_mod, search as search_mod, stops as stops_mod
from .model import DRIVE, HOME, LIMIT_MINUTES, TRANSIT, WALK, LegTime, Plan, Routine, Stop, TravelTable
from .routine import fmt
from .verify import Verifier, at, transit_details

log = logging.getLogger(__name__)

MAX_ROUNDS = 5            # 有一段不能用而重新搜尋的輪數
ALTERNATIVES = 2
WALK_PAIR_STRAIGHT_METERS = 1000

NOTE_WALK_BETA = "步行路線是 Google 的 Beta 功能，可能缺少人行道或行人路徑的資訊，請小心。"
NOTE_BUS = "公車不保證遇到低地板公車，也不保證推車區有空位。"
NOTE_FAR_DATE = "出遊日超過 7 天，Google 還沒有特殊休館（臨時公休、特殊營業時間）的資訊。"
NOTE_ASSUMED = "部分地點不知道營業時間，用了類別的一般時間（已標示「假設」），出發前請再確認。"
NOTE_ESTIMATE_ALT = "其他方案的交通時間是估計值，選了之後會重新確認。"
NOTE_DISCLAIMER = "作息建議來自醫院和育兒網站的一般建議，不是醫療建議，請依寶寶的實際狀況調整。"
NOTE_UNVERIFIED = "部分路段暫時無法向 Google 確認，先用估計值。"
NOTE_PARTIAL = "這次計算時間不夠，只比較了部分排法，結果或建議可能不是最好的。"
CPU_SECONDS = 8          # 一個請求的搜尋與診斷最多用這麼多秒（共用程序，不能一直佔著 CPU）

MAPS_TRAVEL_MODE = {DRIVE: "driving", TRANSIT: "transit", WALK: "walking"}
SEG_LABEL = {DRIVE: "開車", WALK: "走路"}


@dataclass(frozen=True)
class Pin:
    order: tuple[str, ...]
    legs: tuple[tuple[str, ...], ...]
    depart: int


@dataclass(frozen=True)
class PlanRequest:
    months: int
    lat: float
    lng: float
    modes: tuple[str, ...]
    day: date
    stops: list
    routine: Routine
    pin: Pin | None = None


def parse_pin(raw, stop_keys: list[str]) -> Pin | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise PayloadError("pin 格式不對")
    order, legs = raw.get("order"), raw.get("legs")
    if (not isinstance(order, list) or not all(isinstance(k, str) for k in order)
            or sorted(order) != sorted(stop_keys) or len(set(order)) != len(order)):
        raise PayloadError("pin 的順序要剛好是這次的每個地點")
    if not isinstance(legs, list) or len(legs) != len(order) + 1:
        raise PayloadError("pin 的交通方式要比地點多一段（最後回家）")
    parsed = []
    for leg in legs:
        if (not isinstance(leg, list) or not 1 <= len(leg) <= 2
                or any(not isinstance(m, str) or m not in (DRIVE, TRANSIT, WALK) for m in leg)
                or (len(leg) == 2 and (leg[1] != DRIVE or leg[0] == DRIVE))):
            raise PayloadError("pin 的交通方式格式不對")
        parsed.append(tuple(leg))
    depart = routine_mod._time(raw.get("depart"), "pin 的出門時間")
    return Pin(tuple(order), tuple(parsed), depart)


# ---------------------------------------------------------------- 交通時間表

def build_table(points: dict[int, tuple[float, float]], modes: tuple[str, ...], departure: datetime,
                deadline: Deadline) -> TravelTable:
    """Route Matrix：每種交通方式一次（兩兩之間）。必要的呼叫失敗時丟 GoogleError。"""
    nodes = sorted(points)
    coords = [points[n] for n in nodes]
    table = TravelTable(modes)
    jobs: list[tuple[str, list[int], Callable]] = []
    if "drive" in modes:
        jobs.append((DRIVE, nodes, lambda: routing.matrix(coords, coords, "DRIVE", deadline=deadline)))
    if modes_mod.uses_transit(modes):
        tm = modes_mod.request_transit_modes(modes)
        jobs.append((TRANSIT, nodes, lambda: routing.matrix(coords, coords, "TRANSIT", deadline=deadline,
                                                            departure=departure, transit_modes=tm)))
    if "walk" in modes:
        walk_nodes = nodes
    else:
        walk_nodes = sorted({n for a in nodes for b in nodes if a != b and geo.distance_m(
            *points[a], *points[b]) <= WALK_PAIR_STRAIGHT_METERS for n in (a, b)})
    if walk_nodes:
        wc = [points[n] for n in walk_nodes]
        jobs.append((WALK, walk_nodes, lambda: routing.matrix(wc, wc, "WALK", deadline=deadline)))
    results = parallel([job for _, _, job in jobs], deadline)
    for (mode, ns, _), result in zip(jobs, results):
        if isinstance(result, GoogleError):
            if mode == WALK and "walk" not in modes:
                continue   # 「步行即可」只是加分選項，查不到就不用
            raise result
        for (i, j), leg in result.items():
            a, b = ns[i], ns[j]
            if a != b:
                table.legs[(mode, a, b)] = LegTime(max(1, -(-leg.seconds // 60)), leg.meters)
    return table


# ---------------------------------------------------------------- 輸出

def _place_ref(i: int, stops: dict[int, Stop]) -> dict:
    if i == HOME:
        return {"key": "home", "name": "家"}
    s = stops[i]
    return {"key": s.key, "name": s.name}


def nav_url(a: tuple[float, float], b: tuple[float, float], mode: str) -> str:
    """Google Maps URLs 的導航連結（免費、不用金鑰）。"""
    return ("https://www.google.com/maps/dir/?api=1&origin=" + quote(f"{a[0]:.6f},{a[1]:.6f}")
            + "&destination=" + quote(f"{b[0]:.6f},{b[1]:.6f}") + "&travelmode=" + MAPS_TRAVEL_MODE[mode])


def _segment_label(seg, modes: tuple[str, ...]) -> str:
    if seg.mode == TRANSIT:
        return "、".join(modes_mod.LABELS[m] for m in modes if m in modes_mod.TRANSIT)
    if seg.mode == WALK and seg.walkable:
        return "步行即可"
    return SEG_LABEL[seg.mode]


def timeline(plan: Plan, stops: dict[int, Stop], points, table: TravelTable, verified: dict) -> list[dict]:
    items: list[dict] = [{"type": "depart", "time": fmt(plan.depart)}]
    visits = {v.stop: v for v in plan.visits}
    for li, leg in enumerate(plan.legs):
        segs = []
        for si, (seg, t) in enumerate(leg.timed()):
            c = verified.get((li, si))
            seg_item = {
                "mode": seg.mode, "label": _segment_label(seg, table.modes), "from": _place_ref(seg.frm, stops),
                "to": _place_ref(seg.to, stops), "depart": fmt(t), "arrive": fmt(t + seg.minutes),
                "minutes": seg.minutes, "distance_m": seg.meters, "walkable": seg.walkable,
                "verified": bool(c and c.ok), "navigation_url": nav_url(points[seg.frm], points[seg.to], seg.mode),
            }
            if seg.mode == TRANSIT and c is not None and c.ok:
                seg_item["transit"] = transit_details(c.route)
            if seg.mode == WALK:          # 「步行即可」也是 Google 的步行路線，一樣要附 Beta 警語
                seg_item["note"] = NOTE_WALK_BETA
            segs.append(seg_item)
        fetch = len(leg.segments) == 2
        items.append({"type": "leg", "from": _place_ref(leg.frm, stops), "to": _place_ref(leg.to, stops),
                      "depart": fmt(leg.depart), "arrive": fmt(leg.arrive), "minutes": leg.minutes,
                      "fetch_car": fetch, "segments": segs,
                      **({"note": f"先回到{_place_ref(leg.segments[0].to, stops)['name']}取車（多留 5 分）"}
                         if fetch else {}),
                      **({"home_buffer_minutes": leg.home_slack} if leg.home_slack else {})})
        if leg.to == HOME:
            continue
        v, s = visits[leg.to], stops[leg.to]
        items.append({
            "type": "stop", "key": s.key, "name": s.name, "category": s.category, "category_label": s.category_label,
            "setting": s.setting, "arrive": fmt(v.arrive), "enter": fmt(v.enter), "leave": fmt(v.leave),
            "depart": fmt(v.depart), "stay_minutes": v.stay, "wanted_minutes": s.stay, "wait_minutes": v.wait,
            "hours": [[fmt(a), fmt(b)] for a, b in s.spans], "last_entry": fmt(s.last_entry) if s.last_entry else None,
            "hours_source": s.hours_source, "hours_assumed": s.hours_source == "assumed",
            "booked": {"start": fmt(s.booked[0]), "end": fmt(s.booked[1])} if s.booked else None,
            "nursing_room": s.nursing_room, "maps_url": s.maps_url, "google_content": s.google_content,
            "google_place_id": s.google_place_id, "address": s.address,
        })
    items.append({"type": "home", "time": fmt(plan.home)})
    return items


def summary(plan: Plan, verified: dict | None = None) -> dict:
    """verified：已確認的路段。搭車那幾段走到車站、轉乘的步行只有確認過的才知道多遠，一起算進總步行。"""
    walk = sum(s.meters for leg in plan.legs for s in leg.segments if s.mode == WALK)
    walk += sum(transit_details(c.route)["walk_m"] for c in (verified or {}).values() if c.route is not None)
    return {"depart": fmt(plan.depart), "home": fmt(plan.home), "travel_minutes": plan.travel,
            "limit_minutes": LIMIT_MINUTES, "remaining_minutes": LIMIT_MINUTES - plan.travel,
            "walk_m": walk, "wait_minutes": plan.wait, "score": plan.score}


def pin_of(plan: Plan, stops: dict[int, Stop]) -> dict:
    return {"order": [stops[i].key for i in plan.order], "legs": plan.choices(), "depart": fmt(plan.depart),
            "stays": {stops[i].key: stops[i].stay for i in plan.order}}


# ---------------------------------------------------------------- 主流程

def earliest_depart(req: PlanRequest, now: datetime) -> int:
    local = now.astimezone(timeutil.TAIPEI)
    if req.day == local.date():
        soon = local.hour * 60 + local.minute + 10
        soon = -(-soon // 5) * 5
        return max(req.routine.earliest_depart, soon)
    return req.routine.earliest_depart


def plan(snapshot: dict, req: PlanRequest, *, now: datetime | None = None,
         deadline: Deadline | None = None) -> dict:
    """排不出來回 status=infeasible（不是錯誤）。Google 的必要呼叫失敗時丟 GoogleError。"""
    now = now or timeutil.now()
    today = now.astimezone(timeutil.TAIPEI).date()
    deadline = deadline or Deadline(config.get().request_deadline_seconds)
    weekday = req.day.weekday() < 5 and not snapshot_holiday(snapshot, req.day)
    start = earliest_depart(req, now)
    if start >= req.routine.latest_home:   # 在呼叫任何要計費的 Google API 之前
        raise PayloadError("今天已經來不及出門了，請選別的日期")
    stops, missing, google_details = stops_mod.build(req.stops, snapshot, req.months, req.day, today, deadline)
    base = {"date": req.day.isoformat(), "modes": list(req.modes),
            "age": {"months": req.months, "text": age.describe(req.months)},
            "routine": routine_mod.public(req.routine), "rule": "只用勾選的交通方式；沒勾走路時，1 公里內可以步行即可。"}
    if missing:
        reasons = [diagnose._r("PLACE_NOT_FOUND", missing, "找不到這個地點（資料可能已經更新），請重新從推薦選")]
        return {**base, "status": "infeasible", "reasons": reasons, "suggestions": [],
                "message": "規劃不出來：" + reasons[0]["message"] + "。", "notes": []}

    limits = search_mod.Limits(earliest_depart=start, latest_home=req.routine.latest_home,
                               stop_at=search_mod.cpu_budget(CPU_SECONDS))
    points = {HOME: (req.lat, req.lng)} | {i: (s.lat, s.lng) for i, s in stops.items()}
    departure = max(at(req.day, start), now + timedelta(minutes=5))
    table = build_table(points, req.modes, departure, deadline)

    notes = [NOTE_DISCLAIMER]
    if cache.is_public_holiday(snapshot, req.day) is None:
        notes.append(hours.NOTE_NO_CALENDAR)
    if (req.day - today).days >= 7 and any(s.google_content for s in stops.values()):
        notes.append(NOTE_FAR_DATE)
    if any(s.hours_source == "assumed" for s in stops.values()):
        notes.append(NOTE_ASSUMED)

    verifier = Verifier(points, table, req.day, now, deadline)
    pin_code = ""
    best, verified, unverified, alternatives = None, {}, False, []
    if all(s.open_today for s in stops.values()):
        def candidates() -> list[Plan]:
            nonlocal pin_code
            if req.pin is None:
                return search_mod.search(stops, table, req.routine, limits, weekday=weekday).plans
            key_to_index = {r.key: i for i, r in enumerate(req.stops, start=1)}
            order = tuple(key_to_index[k] for k in req.pin.order)
            # 存下來的出門時間早於這次的最早出門（例如今天已經過了那個時間）就延到最早出門（H6）
            found, pin_code = search_mod.simulate(stops, table, req.routine, limits, order,
                                                  [list(x) for x in req.pin.legs], max(req.pin.depart, start),
                                                  weekday=weekday)
            return [found] if found else []

        best, verified, found, unverified, fail = settle(candidates, verifier, stops, table, req.routine, limits,
                                                         weekday, pin=req.pin is not None)
        if best is None and req.pin is not None:
            pin_code = pin_code or fail
        if best is not None:
            alternatives = distinct_alternatives(best, found)
    if best is None:
        answer = infeasible(stops, table, req, limits, weekday, snapshot, today, now, google_details, pin_code)
        if search_mod.out_of_time(limits):
            log.info("[way-for-fun] plan search ran out of CPU time")
            notes.append(NOTE_PARTIAL)
        return {**base, **answer, "notes": notes, "attribution": [sources.GOOGLE]}
    if search_mod.out_of_time(limits):
        log.info("[way-for-fun] plan search ran out of CPU time")
        notes.append(NOTE_PARTIAL)

    if unverified:
        notes.append(NOTE_UNVERIFIED)
    if any(s.mode == WALK for leg in best.legs for s in leg.segments):
        notes.append(NOTE_WALK_BETA)
    if any(s.mode == TRANSIT for leg in best.legs for s in leg.segments) and "bus" in req.modes:
        notes.append(NOTE_BUS)
    if alternatives:
        notes.append(NOTE_ESTIMATE_ALT)
    attribution = [sources.GOOGLE]   # 交通時間一定來自 Google（Route Matrix 或逐段驗證）
    return {
        **base,
        "status": "ok",
        "summary": summary(best, verified),
        "timeline": timeline(best, stops, points, table, verified),
        "routine_items": best.routine,
        "pin": pin_of(best, stops),
        "alternatives": [{"summary": summary(p), "pin": pin_of(p, stops),
                          "order_names": [stops[i].name for i in p.order]} for p in alternatives],
        "attribution": attribution,
        "notes": notes,
    }


def settle(candidates, verifier: Verifier, stops, table, routine, limits, weekday, *, pin: bool):
    """搜尋 → 逐段驗證 → 驗證後的時間寫回 → 重算；直到行程裡每一段都用「它實際的出發時間」驗證過。

    - 某一段不能用（例如只有台鐵）：開車、走路標成那一段不能用；大眾運輸只排除那個出發分鐘。重新搜尋
      （最多 MAX_ROUNDS 輪）。
    - 重算後後面的段落時間移動了：用新的出發時間再驗證那幾段（每段移動一次，最多「段數 + 2」次；
      Verifier 有每個請求的呼叫上限）。
    - 照驗證後的時間排不下去：重新搜尋（時間表已經更新）。
    - pin：不改順序和交通方式，排不下去就是排不出來。
    沒驗證完（輪數或呼叫上限用完、Google 出錯、CPU 預算用完使重新搜尋找不到東西）時，不說排不出來：
    用目前的時間表重算之前找到的方案，採用第一個還排得進去的，標示「無法確認」，已經確認的段落照樣標示。
    回傳 (行程或 None, 已確認的段落, 候選清單, 是否沒驗證完, 排不出來的原因代碼)。
    """
    last_found: list[Plan] = []
    fail = ""

    def fallback():
        for p in last_found:
            again, _code = search_mod.simulate(stops, table, routine, limits, p.order, p.choices(), p.depart,
                                               weekday=weekday)
            if again is not None:
                return again, verifier.known(again), last_found, True, ""
        return None, {}, last_found, False, fail

    try:
        for _ in range(MAX_ROUNDS):
            found = candidates()
            if not found:
                return (None, {}, [], False, fail) if pin else fallback()
            last_found = found
            plan = found[0]
            for _ in range(len(plan.legs) + 2):
                checked = verifier.check(plan)
                if verifier.apply(plan, checked):
                    fail, plan = "MODE_UNREACHABLE", None      # 有一段不能用：重新搜尋
                    break
                again, code = search_mod.simulate(stops, table, routine, limits, plan.order, plan.choices(),
                                                  plan.depart, weekday=weekday)
                if again is None:
                    fail, plan = code, None                     # 照實際時間排不下去：重新搜尋
                    break
                if verifier.covered(again):
                    return again, verifier.check(again), found, False, ""
                plan = again
            if plan is not None:
                return plan, verifier.known(plan), found, True, ""   # 時間一直移動、沒驗證完
            if pin:
                return None, {}, found, False, fail
        found = candidates()
        if found:
            last_found = found
        for plan in found:
            if verifier.covered(plan):
                again, _code = search_mod.simulate(stops, table, routine, limits, plan.order, plan.choices(),
                                                   plan.depart, weekday=weekday)
                if again is not None and verifier.covered(again):
                    return again, verifier.check(again), found, False, ""
        return fallback()
    except GoogleError as exc:
        # 驗證時 Google 出錯、時間用完或超過每個請求的呼叫上限：用估計值回答，並標示「無法確認」
        log.info("[way-for-fun] plan verification stopped: %s", exc.kind)
        return fallback()


def distinct_alternatives(best: Plan, found: list[Plan]) -> list[Plan]:
    """其他方案：順序或交通方式不同的才算（只差出門時間的不重複列）。"""
    seen = {(best.order, tuple(map(tuple, best.choices())))}
    out = []
    for p in found:
        key = (p.order, tuple(map(tuple, p.choices())))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
        if len(out) == ALTERNATIVES:
            break
    return out


def snapshot_holiday(snapshot: dict, day: date) -> bool:
    entry = snapshot["holidays"].get(day)
    return bool(entry and entry[0])


PIN_REASONS = {
    "MODE_UNREACHABLE": "存下來的交通方式這次走不通（例如某一段找不到只用勾選方式的路線）",
    "TOTAL_TRAVEL_OVER_LIMIT": "照存下來的排法，這次的交通時間超過 4 小時",
    "HOME_TOO_LATE": "照存下來的排法，這次會比最晚到家時間晚",
    "LAST_ENTRY_MISSED": "照存下來的排法，這次趕不上某個地點的最後入場",
    "STAY_TOO_SHORT": "照存下來的排法，這次在某個地點停留不到最短時間",
    "SESSION_CONFLICT": "照存下來的排法，這次趕不上預約的場次",
    "CLOSED_ON_DATE": "有地點這天沒有營業",
}


def infeasible(stops, table, req: PlanRequest, limits, weekday, snapshot, today, now, google_details,
               pin_code: str = "") -> dict:
    if req.pin is not None and all(s.open_today for s in stops.values()):
        # 存下來的排法排不進去：說明原因、請使用者重新排（重新排會用新的搜尋），不給拿掉地點之類的建議
        detail = PIN_REASONS.get(pin_code, "照存下來的順序和交通方式，這次排不進去")
        reasons = [diagnose._r("PIN_NOT_FEASIBLE", [], detail)]
        sugg = [{"action": "replan", "places": [], "result": {}, "message": "按「重新排」用這次的交通狀況重新安排"}]
        return {"status": "infeasible", "reasons": reasons, "suggestions": sugg,
                "message": diagnose.headline(table, reasons, sugg)}
    reasons = diagnose.per_stop(stops, table, req.routine, limits)
    blocking = {"CLOSED_ON_DATE", "MODE_UNREACHABLE", "SINGLE_ROUNDTRIP_OVER_LIMIT"}
    if not any(r["code"] in blocking for r in reasons):
        reasons += diagnose.overall(stops, table, req.routine, limits, weekday)
    finder = diagnose.next_open_day_finder(lambda day: _reopen(stops, day, snapshot, google_details, today),
                                           req.day, today + timedelta(days=inputs.MAX_DAYS_AHEAD))
    soonest = req.routine.wake
    if req.day == now.astimezone(timeutil.TAIPEI).date():
        soonest = max(soonest, earliest_depart(replace(req, routine=replace(req.routine, earliest_depart=0)), now))
    sugg = diagnose.suggestions(stops, table, req.routine, limits, weekday, finder, soonest)
    if not reasons and search_mod.out_of_time(limits):
        reasons.append(diagnose._r("NO_FEASIBLE_PLAN", [],
                                   "這次計算時間不夠，還沒找到排法；可以減少地點或交通方式再試一次"))
    if not reasons:
        reasons.append(diagnose._r("NO_FEASIBLE_PLAN", [],
                                   "找不到同時符合交通方式、營業時間、交通上限和到家時間的排法"))
    return {"status": "infeasible", "reasons": reasons, "suggestions": sugg,
            "message": diagnose.headline(table, reasons, sugg)}


def _reopen(stops: dict[int, Stop], day: date, snapshot: dict, google_details: dict, today: date) -> dict[int, Stop]:
    """改日期的建議：重新算每個地點那天有沒有開。開放資料用 facts；Google 地點用這次已經查到的
    Place Details（不再呼叫 Google；7 天外只看每週時段）。"""
    public_holiday = stops_mod.cache.is_public_holiday(snapshot, day)
    out = {}
    for i, s in stops.items():
        if i in google_details:
            dh = stops_mod.google_hours(s.category, google_details[i], day, today)
        else:
            place = snapshot["by_id"].get(int(s.key[3:]))
            if place is None:
                return {}
            dh = stops_mod.open_data_hours(s.category, place.facts, day, public_holiday)
        out[i] = replace(s, spans=dh.spans, last_entry=dh.last_entry, hours_source=dh.source,
                         closed_reason=dh.closed_reason)
    return out
