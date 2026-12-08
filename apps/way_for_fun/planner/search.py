"""搜尋最好的行程（SPEC 4.1 第 4 步、4.2、4.4）。

窮舉地點順序（最多 6! = 720 種）× 出門時間（先 30 分一格，再在最好的附近細到 15 分）。每種順序用
「車子在哪裡」決定每一段能用哪些交通方式：
- 開車：只有車就在目前這個點時才能開，開完車跟著人到下一個點。
- 公車／捷運、走路：車子不動（留在原地）。
- 回去取車：先用非開車的方式回到停車處（多 5 分取車緩衝），再開車到下一個點。
- 最後一段：車在身邊就開回家；車在家就用其他方式回家；車在別處就先去取車再開回家。
- 沒勾開車：完全不會用到車。

依順序往下模擬時間軸（交通 → 抵達緩衝 → 等開門或等場次 → 停留 → 離開緩衝；最後開車回家多留 10%，
取車多 5 分，這些緩衝都不算進 240 分），違反硬限制（H1–H6）
就剪掉。同一個前綴、車子在同一個位置的狀態只留幾個不被支配的（時間早、交通少、成本低），所以前綴
共用的部分只算一次（DFS）。剪枝：目前交通 + 剩下各點最短的進入時間 > 240，或不可能在最晚到家前到家。

完整的行程先用粗略成本排序，前幾十個再算完整的作息分數（routine.evaluate），回傳最好的幾個。
"""

from __future__ import annotations

import heapq
import math
import time
from dataclasses import dataclass, field, replace
from typing import Iterator

from .model import (ARRIVE_BUFFER, DEPART_BUFFER, DRIVE, FETCH_CAR_BUFFER, HOME, HOME_DRIVE_SLACK, LIMIT_MINUTES,
                    TRANSIT, WALK,
                    Leg, Plan, Routine, Segment, Stop, TravelTable, Visit)
from . import routine as routine_mod

COARSE_STEP = 30
REFINE_STEPS = (15,)          # 在最好的出門時間附近再細分（SPEC 4.1：先 30 分一格，再細到 15 分）
KEEP_PER_STATE = 4
KEEP_COMPLETE = 40
POOL = 120                    # 完整行程先用粗略成本留這麼多個，再挑 KEEP_COMPLETE 個算作息分數
RESULTS = 5


@dataclass(frozen=True)
class Limits:
    earliest_depart: int
    latest_home: int
    travel: int = LIMIT_MINUTES
    min_stay_only: bool = False   # 診斷用：停留都縮到最短
    # CPU 預算：這條執行緒的 CPU 時間（time.thread_time()）超過這個值就停止搜尋，回傳目前找到的。
    # 用 CPU 時間而不是牆上時間：等 Google 回應的時間不算，驗證很慢時後面的搜尋才不會被誤砍。
    stop_at: float | None = field(default=None, compare=False)


def cpu_budget(seconds: float) -> float:
    return time.thread_time() + seconds


def out_of_time(limits: Limits) -> bool:
    return limits.stop_at is not None and time.thread_time() > limits.stop_at


class _OutOfTime(Exception):
    pass


@dataclass(slots=True)
class State:
    """搜尋中的部分行程（建立後不再修改；不用 frozen 是因為 frozen 的建構比較慢，這裡是熱點）。"""

    here: int
    car: int | None          # 車在哪個節點；None = 沒勾開車
    clock: int
    travel: int
    wait: int
    shortfall: int
    legs: tuple
    visits: tuple
    cost: float = 0.0

    def __post_init__(self):
        self.cost = self.travel + 0.5 * self.wait + self.shortfall


class Reject(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def leg_options(table: TravelTable, a: int, b: int, car: int | None,
                final: bool) -> Iterator[tuple[tuple[Segment, ...], int | None, int]]:
    """從 a 到 b 的每一種走法：(各段, 之後車在哪, 額外的緩衝分鐘)。"""
    def seg(mode, x, y, leg):
        walkable = mode == WALK and "walk" not in table.modes
        return Segment(mode, x, y, leg.minutes, leg.meters, walkable)

    if car is not None and car == a:
        leg = table.drive_leg(a, b)
        if leg is not None:
            yield (seg(DRIVE, a, b, leg),), b, 0
        if not final or a == HOME:
            for mode, leg in table.non_drive(a, b):
                yield (seg(mode, a, b, leg),), car, 0
        return
    if car is None or (final and car == HOME):
        for mode, leg in table.non_drive(a, b):
            yield (seg(mode, a, b, leg),), car, 0
        return
    if not final:
        for mode, leg in table.non_drive(a, b):
            yield (seg(mode, a, b, leg),), car, 0
    # （下一站就是停車處時，上面的非開車選項走過去、車就在那裡。）
    if car != b:
        drive = table.drive_leg(car, b)
        if drive is not None:
            for mode, leg in table.non_drive(a, car):
                yield (seg(mode, a, car, leg), seg(DRIVE, car, b, drive)), b, FETCH_CAR_BUFFER


def arrive_buffer(table: TravelTable, segments: tuple[Segment, ...]) -> int:
    last = segments[-1]
    if last.mode == TRANSIT:
        return table.transit_arrive_buffer(last.frm, last.to)
    return ARRIVE_BUFFER[last.mode]


def home_slack(segments: tuple[Segment, ...]) -> int:
    last = segments[-1]
    return math.ceil(last.minutes * HOME_DRIVE_SLACK) if last.mode == DRIVE and last.to == HOME else 0


def _visit_window(stop: Stop, ready: int, limits: Limits) -> tuple[int, int]:
    """(入場時間, 最晚要離開的時間)；做不到丟 Reject。"""
    if not stop.open_today:
        raise Reject("CLOSED_ON_DATE")
    if stop.booked is not None:
        start, end = stop.booked
        if ready > start:
            raise Reject("SESSION_CONFLICT")
        return start, end
    missed_entry = False
    for open_at, close_at in stop.spans:
        enter = max(ready, open_at)
        if stop.last_entry is not None and enter > stop.last_entry and close_at > stop.last_entry:
            missed_entry = True
            continue
        if enter + stop.min_stay <= close_at:
            return enter, close_at
        missed_entry = missed_entry or enter >= close_at
    raise Reject("LAST_ENTRY_MISSED" if missed_entry else "STAY_TOO_SHORT")


def advance(state: State, b: int, segments: tuple[Segment, ...], car_after: int | None, extra: int,
            table: TravelTable, stops: dict[int, Stop], limits: Limits) -> State:
    minutes = sum(s.minutes for s in segments)
    travel = state.travel + minutes
    if travel > limits.travel:
        raise Reject("TOTAL_TRAVEL_OVER_LIMIT")
    depart = state.clock
    slack = home_slack(segments) if b == HOME else 0
    arrive = depart + minutes + extra + slack
    leg = Leg(state.here, b, segments, depart, arrive, slack)
    if table.banned_at:
        # 大眾運輸在某個出發分鐘驗證過沒有只用所選方式的路線：只有那個時間不能用，別的時間照樣試
        for seg, t in leg.timed():
            if (seg.mode, seg.frm, seg.to, t) in table.banned_at:
                raise Reject("MODE_UNREACHABLE")
    car = b if car_after is not None and car_after == b else car_after
    if b == HOME:
        if arrive > limits.latest_home:
            raise Reject("HOME_TOO_LATE")
        return State(HOME, car, arrive, travel, state.wait, state.shortfall, state.legs + (leg,), state.visits)
    stop = stops[b]
    ready = arrive + arrive_buffer(table, segments)
    enter, end_limit = _visit_window(stop, ready, limits)
    desired = stop.min_stay if limits.min_stay_only else stop.stay
    stay = min(desired, end_limit - enter)
    if stay < stop.min_stay:
        raise Reject("STAY_TOO_SHORT")
    leave = enter + stay
    visit = Visit(b, arrive, ready, enter, leave, leave + DEPART_BUFFER, stay, enter - ready)
    if visit.depart > limits.latest_home:
        raise Reject("HOME_TOO_LATE")
    return State(b, car, visit.depart, travel, state.wait + visit.wait, state.shortfall + (stop.stay - stay),
                 state.legs + (leg,), state.visits + (visit,))


def to_plan(state: State, depart: int) -> Plan:
    return Plan(order=tuple(v.stop for v in state.visits), depart=depart, legs=list(state.legs),
                visits=list(state.visits), home=state.clock, travel=state.travel, wait=state.wait,
                shortfall=state.shortfall)


def _start(table: TravelTable, depart: int) -> State:
    return State(HOME, HOME if table.drive else None, depart, 0, 0, 0, (), ())


def _prune(states: list[State]) -> list[State]:
    by_car: dict[int | None, list[State]] = {}
    for s in states:
        by_car.setdefault(s.car, []).append(s)
    kept: list[State] = []
    for group in by_car.values():
        group.sort(key=lambda s: (s.cost, s.clock))
        front: list[State] = []
        for s in group:
            if any(f.clock <= s.clock and f.travel <= s.travel and f.cost <= s.cost for f in front):
                continue
            front.append(s)
            if len(front) == KEEP_PER_STATE:
                break
        # 依成本只留幾個時，時間最早、交通最少的那個一定要留：後面的最後入場、場次、到家時間、240 分
        # 看的是這兩個，剪掉它可能讓唯一排得進去的走法消失
        for extra in (min(group, key=lambda s: (s.clock, s.cost)), min(group, key=lambda s: (s.travel, s.cost))):
            if all(extra is not f for f in front):
                front.append(extra)
        kept.extend(front)
    return kept


def _min_in(table: TravelTable, nodes: list[int]) -> dict[int, int]:
    """每個節點最短的進入時間（任何方式、任何起點），剪枝用的下界。"""
    best = {}
    for n in nodes:
        values = [leg.minutes for (mode, a, b), leg in table.legs.items()
                  if b == n and a != n and (mode, a, b) not in table.banned
                  and (mode != DRIVE or table.drive) and (mode != TRANSIT or table.transit)
                  and (mode != WALK or table.walk_allowed(leg))]
        best[n] = min(values) if values else 10 ** 6
    return best


@dataclass
class SearchResult:
    plans: list[Plan]
    rejects: dict[str, int]
    explored: int
    truncated: bool = False       # CPU 預算用完，只比較了部分排法


def search(stops: dict[int, Stop], table: TravelTable, routine: Routine, limits: Limits, *, weekday: bool,
           departs: list[int] | None = None) -> SearchResult:
    """回傳最好的幾個行程（依完整分數排序）。stops 只放這次要排的地點。

    分支定界：完整行程只留粗略成本最低的 POOL 個（heap）；部分行程的成本加上剩下交通的下界
    已經比 heap 裡最差的還高，就不往下算。
    """
    nodes = sorted(stops)
    min_in = _min_in(table, nodes + [HOME])
    rejects: dict[str, int] = {}
    pool: list[tuple[float, int, State, int]] = []    # max-heap（存負的成本）：(-粗略成本, -序號, 狀態, 出門時間)
    counter = 0
    explored = 0
    options_cache: dict[tuple, list] = {}
    late_after = routine.bedtime - routine_mod.LATE_HOME_BEFORE_BED

    def options(a, b, car, final):
        key = (a, b, car, final)
        found = options_cache.get(key)
        if found is None:
            found = options_cache[key] = list(leg_options(table, a, b, car, final))
        return found

    def lower_bound(remaining: frozenset[int]) -> int:
        return sum(min_in[n] for n in remaining) + min_in[HOME]

    def bound() -> float:
        return -pool[0][0] if len(pool) >= POOL else float("inf")

    def reject(code: str) -> None:
        rejects[code] = rejects.get(code, 0) + 1

    calls = 0

    def dfs(states: list[State], remaining: frozenset[int], depart: int) -> None:
        nonlocal explored, counter, calls
        calls += 1
        if calls % 256 == 0 and out_of_time(limits):
            raise _OutOfTime
        if not remaining:
            for s in states:
                for segments, car_after, extra in options(s.here, HOME, s.car, True):
                    explored += 1
                    try:
                        end = advance(s, HOME, segments, car_after, extra, table, stops, limits)
                    except Reject as exc:
                        reject(exc.code)
                        continue
                    if end.car not in (None, HOME):
                        continue
                    rough = end.cost + max(0, end.clock - late_after) * 1.5
                    if rough >= bound():
                        continue
                    counter += 1
                    item = (-rough, -counter, end, depart)
                    if len(pool) < POOL:
                        heapq.heappush(pool, item)
                    else:
                        heapq.heapreplace(pool, item)
            return
        lb = lower_bound(remaining)
        for b in sorted(remaining):
            nxt: list[State] = []
            for s in states:
                if s.travel + lb > limits.travel:
                    reject("TOTAL_TRAVEL_OVER_LIMIT")
                    continue
                if s.cost + lb >= bound():
                    continue
                for segments, car_after, extra in options(s.here, b, s.car, False):
                    explored += 1
                    try:
                        nxt.append(advance(s, b, segments, car_after, extra, table, stops, limits))
                    except Reject as exc:
                        reject(exc.code)
            if nxt:
                dfs(_prune(nxt), remaining - {b}, depart)

    tried: set[int] = set()

    def run(times) -> None:
        for d in times:
            if d not in tried:
                tried.add(d)
                dfs([_start(table, d)], frozenset(nodes), d)

    def best_depart() -> int | None:
        return max(pool)[3] if pool else None

    truncated = False
    try:
        if out_of_time(limits):
            raise _OutOfTime
        if departs is None:
            # 出門時間從最早出門一路試到最晚到家前 30 分：晚開門的地點、下午的預約場次也排得到，不會白等
            last = max(limits.earliest_depart, limits.latest_home - 30)
            run(range(limits.earliest_depart, last + 1, COARSE_STEP))
            for step in REFINE_STEPS:
                best = best_depart()
                if best is None:
                    break
                run(t for t in (best - step, best + step) if limits.earliest_depart <= t <= last)
        else:
            run(departs)
    except _OutOfTime:
        truncated = True

    ranked = sorted(pool, key=lambda item: (-item[0], -item[1]))
    evaluated: list[Plan] = []
    seen: set = set()
    for _, _, state, depart in ranked:
        plan = to_plan(state, depart)
        sig = (plan.order, tuple(tuple(l.modes) for l in plan.legs), plan.depart)
        if sig in seen:
            continue
        seen.add(sig)
        routine_mod.evaluate(plan, stops, routine, weekday=weekday)
        evaluated.append(plan)
        if len(evaluated) == KEEP_COMPLETE:
            break
    evaluated.sort(key=lambda p: (p.score, p.home, p.travel, _walk_meters(p)))
    return SearchResult(evaluated[:RESULTS], rejects, explored, truncated)


def _walk_meters(plan: Plan) -> int:
    return sum(s.meters for leg in plan.legs for s in leg.segments if s.mode == WALK)


def simulate(stops: dict[int, Stop], table: TravelTable, routine: Routine, limits: Limits, order: tuple[int, ...],
             choices: list[list[str]], depart: int, *, weekday: bool) -> tuple[Plan | None, str]:
    """照固定的順序、每一段的交通方式、出門時間模擬一次（重算存下來的行程、逐段驗證後重算用）。

    回傳 (行程, "") 或 (None, 原因代碼)。
    """
    if len(choices) != len(order) + 1:
        return None, "BAD_PIN"
    state = _start(table, depart)
    targets = list(order) + [HOME]
    for b, wanted in zip(targets, choices):
        final = b == HOME
        match = None
        for segments, car_after, extra in leg_options(table, state.here, b, state.car, final):
            if [s.mode for s in segments] == list(wanted):
                match = (segments, car_after, extra)
                break
        if match is None:
            return None, "MODE_UNREACHABLE"
        try:
            state = advance(state, b, *match, table, stops, limits)
        except Reject as exc:
            return None, exc.code
    if state.car not in (None, HOME):
        return None, "MODE_UNREACHABLE"
    plan = to_plan(state, depart)
    routine_mod.evaluate(plan, stops, routine, weekday=weekday)
    return plan, ""


def relaxed(limits: Limits, **changes) -> Limits:
    return replace(limits, **changes)
