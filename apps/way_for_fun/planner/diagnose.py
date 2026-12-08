"""排不出來時：先列每個地點自己的原因，再列整體的原因，最多給 3 個建議（SPEC 1.5）。

原因代碼：MODE_UNREACHABLE、SINGLE_ROUNDTRIP_OVER_LIMIT、TOTAL_TRAVEL_OVER_LIMIT、CLOSED_ON_DATE、
LAST_ENTRY_MISSED、SESSION_CONFLICT、HOME_TOO_LATE、STAY_TOO_SHORT。另有 PLACE_NOT_FOUND（地點代號找不到）、
PIN_NOT_FEASIBLE（存下來的排法排不進去）、NO_FEASIBLE_PLAN（其他原因都不成立時的總結）。

建議（依序試，能排出來的才列，最多 3 個）：
1. 拿掉 1 個地點（先拿可有可無的），不行再拿掉 2 個。
2. 提早出門（最早出門改成起床時間）。
3. 停留都縮到最短（想停留的一半）。
4. 改日期：因為休館排不出來時，列出接下來 30 天內每個地點都有開的第一天。
★ 絕不建議換交通方式（「改開車就可以」）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from itertools import combinations
from typing import Callable

from .. import modes as modes_mod
from .model import HOME, LIMIT_MINUTES, Routine, Stop, TravelTable
from .routine import fmt
from .search import Limits, out_of_time, relaxed, search

MAX_SUGGESTIONS = 3
DATE_LOOKAHEAD = 30


def _r(code, places, message, limit=None, actual=None) -> dict:
    over = actual - limit if isinstance(limit, int) and isinstance(actual, int) else None
    return {"code": code, "places": places, "limit": limit, "actual": actual,
            "over_by": over if over is None or over > 0 else None, "message": message}


def _hm(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h} 小時 {m} 分" if h and m else f"{h} 小時" if h else f"{m} 分"


def modes_text(modes: tuple[str, ...]) -> str:
    return "、".join(modes_mod.LABELS[m] for m in modes)


def round_trip(table: TravelTable, i: int) -> int | None:
    """家 → i → 家 只用勾選方式的最短來回；車一定要開回家，所以開車就是來回都開。"""
    best = None
    go, back = table.drive_leg(HOME, i), table.drive_leg(i, HOME)
    if go is not None and back is not None:
        best = go.minutes + back.minutes
    nd_go = [leg.minutes for _, leg in table.non_drive(HOME, i)]
    nd_back = [leg.minutes for _, leg in table.non_drive(i, HOME)]
    if nd_go and nd_back:
        t = min(nd_go) + min(nd_back)
        best = t if best is None else min(best, t)
    return best


def reachable(table: TravelTable, i: int, nodes) -> bool:
    """只用勾選的方式，有沒有任何一段能進到 i、也有任何一段能離開 i（可以經過別的地點）。

    只是必要條件：用來判斷「完全到不了」，不會把「要經過另一個地點才到得了」誤判成到不了。
    """
    others = [n for n in list(nodes) + [HOME] if n != i]

    def any_leg(a, b):
        return bool(table.non_drive(a, b)) or table.drive_leg(a, b) is not None
    return any(any_leg(a, i) for a in others) and any(any_leg(i, b) for b in others)


def shortest_from_home(table: TravelTable, nodes) -> dict[int, int]:
    """從家出發、只用勾選的方式（可以經過別的地點）到每個節點最短要多久（Dijkstra）。

    開車不管車在哪裡都當成可以開，所以這是下界：用它判斷「最快也來不及」不會冤枉任何地點。
    """
    import heapq
    all_nodes = [HOME] + [n for n in nodes if n != HOME]
    best = {HOME: 0}
    heap = [(0, HOME)]
    while heap:
        d, a = heapq.heappop(heap)
        if d > best.get(a, 10 ** 9):
            continue
        for b in all_nodes:
            if b == a:
                continue
            options = [leg.minutes for _, leg in table.non_drive(a, b)]
            drive = table.drive_leg(a, b)
            if drive is not None:
                options.append(drive.minutes)
            if options and d + min(options) < best.get(b, 10 ** 9):
                best[b] = d + min(options)
                heapq.heappush(heap, (best[b], b))
    return best


def per_stop(stops: dict[int, Stop], table: TravelTable, routine: Routine, limits: Limits) -> list[dict]:
    reasons = []
    mt = modes_text(table.modes)
    soonest = shortest_from_home(table, stops)
    for i, s in stops.items():
        if not s.open_today:
            reasons.append(_r("CLOSED_ON_DATE", [s.key], f"{s.name}：{s.closed_reason or '這天沒有營業'}"))
            continue
        if not reachable(table, i, stops):
            reasons.append(_r("MODE_UNREACHABLE", [s.key], f"{s.name}：找不到只用{mt}的路線"))
            continue
        rt = round_trip(table, i)
        if rt is not None and rt > LIMIT_MINUTES:
            reasons.append(_r("SINGLE_ROUNDTRIP_OVER_LIMIT", [s.key],
                              f"{s.name}：光是來回就要 {rt} 分，超過 4 小時 {rt - LIMIT_MINUTES} 分",
                              LIMIT_MINUTES, rt))
            continue
        go = soonest.get(i)
        if go is None:
            continue
        earliest_arrival = limits.earliest_depart + go + 5
        if s.booked is not None and earliest_arrival > s.booked[0]:
            reasons.append(_r("SESSION_CONFLICT", [s.key],
                              f"{s.name}：預約的場次 {fmt(s.booked[0])} 開始，最快 {fmt(earliest_arrival)} 才到得了"))
            continue
        if s.booked is not None:
            continue    # 有預約場次就照場次（跟搜尋一樣，不看一般的最後入場）
        cutoff = s.last_entry if s.last_entry is not None else (s.spans[-1][1] - s.min_stay if s.spans else None)
        if cutoff is not None and earliest_arrival > cutoff:
            word = "停止入場" if s.last_entry is not None else "關門前來不及停留"
            reasons.append(_r("LAST_ENTRY_MISSED", [s.key],
                              f"{s.name}：{fmt(cutoff)} {word}，最快 {fmt(earliest_arrival)} 才到得了"))
    return reasons


def _result_text(plan) -> str:
    return f"交通 {plan.travel} 分，{fmt(plan.home)} 到家"


def overall(stops: dict[int, Stop], table: TravelTable, routine: Routine, limits: Limits, weekday: bool) -> list[dict]:
    """放寬限制找「最接近可行」的排法，說明差多少。"""
    reasons = []
    loose = relaxed(limits, travel=10 ** 6, latest_home=24 * 60 - 1)
    result = search(stops, table, routine, loose, weekday=weekday)
    found = result.plans
    if not found and result.truncated:
        return reasons          # CPU 預算用完：不下結論（回應會說明建議可能不完整）
    if not found:
        shortest_result = search(stops, table, routine, relaxed(loose, min_stay_only=True), weekday=weekday)
        shortest = shortest_result.plans
        if not shortest and shortest_result.truncated:
            return reasons
        if shortest:
            # 照想停留的時間排不進營業時間，但縮短停留就排得進去（建議裡會有「停留縮到最短」）
            reasons.append(_r("STAY_TOO_SHORT", [s.key for s in stops.values()],
                              "照想停留的時間，營業時間內放不下每個地點；縮短停留時間就排得進去"))
            found = shortest
    if not found:
        # 連交通上限、到家時間都放掉、停留縮到最短還是排不出來：看是營業時間的問題，還是地點之間根本串不起來
        all_day = {i: replace(s, spans=((0, 24 * 60),), last_entry=None, booked=None) for i, s in stops.items()}
        all_day_result = search(all_day, table, routine, relaxed(loose, earliest_depart=0, min_stay_only=True),
                                weekday=weekday)
        if not all_day_result.plans and all_day_result.truncated:
            return reasons
        if all_day_result.plans:
            reasons.append(_r("STAY_TOO_SHORT", [s.key for s in stops.values()],
                              "營業時間內放不下每個地點的停留時間（就算縮到最短也一樣）"))
        else:
            reasons.append(_r("MODE_UNREACHABLE", [s.key for s in stops.values()],
                              f"找不到只用{modes_text(table.modes)}把這些地點串起來、最後回到家的走法"))
        return reasons
    by_travel = min(found, key=lambda p: p.travel)
    if by_travel.travel > limits.travel:
        reasons.append(_r("TOTAL_TRAVEL_OVER_LIMIT", [], f"其他排法最少也要交通 {by_travel.travel} 分，"
                                                       f"超過 4 小時 {_hm(by_travel.travel - limits.travel)}",
                          limits.travel, by_travel.travel))
    by_home = min(found, key=lambda p: p.home)
    if by_home.home > limits.latest_home:
        reasons.append(_r("HOME_TOO_LATE", [], f"最早 {fmt(by_home.home)} 才到家，比最晚到家時間 "
                                              f"{fmt(limits.latest_home)} 晚", limits.latest_home, by_home.home))
    return reasons


def suggestions(stops: dict[int, Stop], table: TravelTable, routine: Routine, limits: Limits, weekday: bool,
                next_open_day: Callable[[], date | None] | None, soonest: int | None = None) -> list[dict]:
    """soonest：最早能出門的時間（起床時間；出遊日是今天時不早於現在）。"""
    out: list[dict] = []

    def feasible(subset: dict[int, Stop], lim: Limits = limits):
        if not subset or out_of_time(limits):
            return None          # CPU 預算用完就不再試新的建議
        found = search(subset, table, routine, lim, weekday=weekday).plans
        return found[0] if found else None

    # 1. 拿掉地點：可有可無的、休館的、到不了的先拿
    def priority(i: int) -> tuple:
        s = stops[i]
        return (s.required, s.open_today, reachable(table, i, stops))

    order = sorted(stops, key=priority)
    for k in (1, 2):
        if len(stops) - k < 1 or len(out) >= MAX_SUGGESTIONS:
            break
        tried = 0
        for removed in combinations(order, k):
            if any(stops[i].required for i in removed) and any(not stops[j].required for j in order
                                                                if j not in removed):
                continue   # 還有可有可無的沒拿，先不動必去的
            tried += 1
            if tried > 15 or out_of_time(limits):
                break
            plan = feasible({i: s for i, s in stops.items() if i not in removed})
            if plan is not None:
                names = "、".join(stops[i].name for i in removed)
                out.append({"action": "remove", "places": [stops[i].key for i in removed],
                            "result": {"travel_minutes": plan.travel, "home": fmt(plan.home)},
                            "message": f"拿掉 {names} 就可以：{_result_text(plan)}"})
                if len(out) >= MAX_SUGGESTIONS:
                    return out
        if out:
            break
    # 2. 提早出門
    soonest = routine.wake if soonest is None else soonest
    if soonest < limits.earliest_depart and len(out) < MAX_SUGGESTIONS:
        plan = feasible(stops, relaxed(limits, earliest_depart=soonest))
        if plan is not None:
            out.append({"action": "earlier_depart", "places": [], "result": {"depart": fmt(plan.depart),
                        "travel_minutes": plan.travel, "home": fmt(plan.home)},
                        "message": f"{fmt(plan.depart)} 出門就可以：{_result_text(plan)}"})
    # 3. 停留縮到最短
    if len(out) < MAX_SUGGESTIONS:
        plan = feasible(stops, relaxed(limits, min_stay_only=True))
        if plan is not None:
            out.append({"action": "shorter_stays", "places": [], "result": {"travel_minutes": plan.travel,
                        "home": fmt(plan.home)},
                        "message": f"每個地點都只停留最短時間（想停留的一半）就可以：{_result_text(plan)}"})
    # 4. 改日期
    if len(out) < MAX_SUGGESTIONS and next_open_day is not None and any(not s.open_today for s in stops.values()):
        day = next_open_day()
        if day is not None:
            out.append({"action": "change_date", "places": [], "result": {"date": day.isoformat()},
                        "message": f"{day.month}/{day.day}（週{'一二三四五六日'[day.weekday()]}）每個地點都有開，可以改那天"})
    return out[:MAX_SUGGESTIONS]


def headline(table: TravelTable, reasons: list[dict], sugg: list[dict]) -> str:
    """一段給人看的中文說明，例如「規劃不出來（只搭公車）：① …；② …。建議：…」。"""
    marks = "①②③④⑤⑥⑦⑧⑨⑩"
    parts = [f"{marks[i] if i < len(marks) else '・'} {r['message']}" for i, r in enumerate(reasons)]
    text = f"規劃不出來（只用{modes_text(table.modes)}）"
    if parts:
        text += "：" + "；".join(parts)
    if sugg:
        text += "。建議：" + "；".join(s["message"] for s in sugg)
    return text + "。"


def next_open_day_finder(rebuild: Callable[[date], dict[int, Stop]], start: date,
                         last: date) -> Callable[[], date | None]:
    """rebuild(day) 重新算那天每個地點的營業時段（不呼叫 Google 以外的服務；Google 地點只看每週時段）。"""
    def find() -> date | None:
        day = start + timedelta(days=1)
        while day <= min(last, start + timedelta(days=DATE_LOOKAHEAD)):
            stops = rebuild(day)
            if stops and all(s.open_today for s in stops.values()):
                return day
            day += timedelta(days=1)
        return None
    return find

