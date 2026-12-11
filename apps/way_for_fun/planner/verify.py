"""逐段驗證（SPEC 4.1 第 5 步）：用每一段實際的出發時間呼叫 Compute Routes。

- 開車：TRAFFIC_AWARE（Pro SKU）。最後回家那一段多留的 10% 是緩衝（search.home_slack），不算進 240 分。
- 大眾運輸：帶 departureTime、computeAlternativeRoutes、LESS_WALKING，逐步檢查車種（modes.check_route）；
  只勾捷運、找不到路線時加上 RAIL 再查一次（機場捷運可能被歸成火車類，回來的台鐵照樣淘汰）。
- 走路：步行路線（Beta，畫面上附警語）。

驗證後的時間寫回交通時間表；某一段找不到只用勾選方式的路線，就把那個組合標成不能用。
★ 結果只在這個請求裡用（Google 條款不允許跨請求保存路線時間）。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from shared import timeutil

from .. import modes as modes_mod
from ..google_maps import legs as glegs
from ..google_maps import routing
from ..google_maps.client import Deadline, GoogleError, parallel
from .model import DRIVE, METRO_ELEVATOR_MINUTES, TRANSIT, WALK, LegTime, Plan, Segment, TravelTable


MAX_CALLS = 30      # 一個排行程請求最多驗證幾段（Compute Routes 次數）
AT_MOST = 4         # 一次最多同時佔用幾條共用的 Google 執行緒


@dataclass(frozen=True)
class Checked:
    ok: bool
    minutes: int = 0
    meters: int = 0
    reason: str = ""
    route: routing.TransitRoute | None = None
    departure: datetime | None = None
    calls: int = 1          # 這次驗證實際打了幾次 Compute Routes（捷運找不到時會多查一次 RAIL）


def at(day: date, minutes: int) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=timeutil.TAIPEI) + timedelta(minutes=minutes)


def _best_transit(routes, allowed, depart: datetime) -> tuple[routing.TransitRoute | None, int | None, str]:
    best, best_s, reason = None, None, ""
    for r in routes:
        check = modes_mod.check_route(r, allowed)
        if not check.ok:
            reason = reason or check.reason
            continue
        if check.walk_only:
            # 整條都是走路的「大眾運輸路線」不算搭車：那一段改由走路（或 1 公里內步行即可）的選項負責，
            # 才會標示「步行即可」、附步行 Beta 警語、用走路的抵達緩衝。
            reason = reason or "Google 給的大眾運輸路線整段都是走路"
            continue
        seconds = r.door_to_door_seconds(depart)
        if best_s is None or seconds < best_s:
            best, best_s = r, seconds
    if not routes:
        reason = "找不到大眾運輸路線"
    return best, best_s, reason


class Verifier:
    def __init__(self, points: dict[int, tuple[float, float]], table: TravelTable, day: date, now: datetime,
                 deadline: Deadline):
        self.points = points
        self.table = table
        self.day = day
        self.now = now
        self.deadline = deadline
        self.cache: dict[tuple, Checked] = {}
        self.calls = 0

    def _key(self, seg: Segment, depart: int) -> tuple:
        # 大眾運輸的時間包含等某一班車，同一個 15 分格子裡晚幾分出發可能趕不上那班：用實際的出發分鐘。
        # 開車、走路跟出發時間關係小，15 分一格共用。
        if seg.mode == TRANSIT:
            return (seg.mode, seg.frm, seg.to, depart)
        return (seg.mode, seg.frm, seg.to, depart // 15)

    def _job(self, seg: Segment, depart: int):
        origin, dest = self.points[seg.frm], self.points[seg.to]
        when = at(self.day, depart)
        future = when if when > self.now + timedelta(minutes=1) else self.now + timedelta(minutes=5)
        allowed = self.table.modes

        def run() -> Checked:
            if seg.mode == DRIVE:
                leg = glegs.route(origin, dest, "DRIVE", future, deadline=self.deadline)
                if leg is None:
                    return Checked(False, reason="找不到開車路線")
                return Checked(True, max(1, math.ceil(leg.seconds / 60)), leg.meters, departure=when)
            if seg.mode == WALK:
                leg = glegs.route(origin, dest, "WALK", future, deadline=self.deadline)
                if leg is None:
                    return Checked(False, reason="找不到步行路線")
                if "walk" not in allowed and leg.meters > modes_mod.WALK_WITHOUT_MODE_METERS:
                    return Checked(False, reason="步行路線超過 1 公里，沒有勾走路")
                return Checked(True, max(1, math.ceil(leg.seconds / 60)), leg.meters, departure=when)
            request_modes = modes_mod.request_transit_modes(allowed)
            routes = routing.transit_routes(origin, dest, future, request_modes, deadline=self.deadline)
            best, seconds, reason = _best_transit(routes, allowed, future)
            calls = 1
            if best is None and "metro" in allowed:
                calls = 2
                retry = routing.transit_routes(origin, dest, future, modes_mod.METRO_RAIL_RETRY,
                                               deadline=self.deadline)
                best, seconds, reason2 = _best_transit(retry, allowed, future)
                reason = reason2 if retry else reason
            if best is None:
                return Checked(False, reason=reason or "找不到只用所選交通方式的路線", calls=calls)
            return Checked(True, max(1, math.ceil(seconds / 60)), best.meters, route=best, departure=future,
                           calls=calls)

        return run

    def covered(self, plan: Plan) -> bool:
        """這個行程的每一段，在它現在的出發時間（15 分一格）都已經驗證過、可以用，而且用的就是驗證的時間。"""
        for leg in plan.legs:
            for seg, t in leg.timed():
                c = self.cache.get(self._key(seg, t))
                if c is None or not c.ok or c.minutes != seg.minutes:
                    return False
        return True

    def known(self, plan: Plan) -> dict[tuple[int, int], Checked]:
        """已經驗證過、而且時間跟行程用的一致的段落（沒驗證完的行程，也把確定的那幾段標成已確認）。"""
        out = {}
        for li, leg in enumerate(plan.legs):
            for si, (seg, t) in enumerate(leg.timed()):
                c = self.cache.get(self._key(seg, t))
                if c is not None and c.ok and c.minutes == seg.minutes:
                    out[(li, si)] = c
        return out

    def check(self, plan: Plan) -> dict[tuple[int, int], Checked]:
        """{(第幾段, 段內第幾小段): Checked}。呼叫失敗（逾時、Google 出錯）時丟 GoogleError。"""
        todo: list[tuple[tuple[int, int], tuple, Segment, int]] = []
        for li, leg in enumerate(plan.legs):
            for si, (seg, t) in enumerate(leg.timed()):
                todo.append(((li, si), self._key(seg, t), seg, t))
        missing = {}
        for _, key, seg, t in todo:
            if key not in self.cache and key not in missing:
                missing[key] = (seg, t)
        if missing:
            # 大眾運輸有勾捷運時一段最多打 2 次（捷運找不到會再查一次 RAIL），先用最多的次數算預算
            worst = sum(2 if seg.mode == TRANSIT and "metro" in self.table.modes else 1 for seg, _ in missing.values())
            if self.calls + worst > MAX_CALLS:
                # 一個請求最多打這麼多次 Compute Routes：超過就用估計值回答（標示無法確認），不讓費用沒有上限
                raise GoogleError("budget")
            results = parallel([self._job(seg, t) for seg, t in missing.values()], self.deadline,
                               at_most=AT_MOST)
            for key, result in zip(missing, results):
                if isinstance(result, GoogleError):
                    self.calls += worst      # 不知道打了幾次，照最多算
                    raise result
                self.calls += result.calls
                self.cache[key] = result
        return {pos: self.cache[key] for pos, key, _, _ in todo}

    def apply(self, plan: Plan, checked: dict[tuple[int, int], Checked]) -> bool:
        """把驗證結果寫回交通時間表。回傳有沒有任何一段被判定不能用。"""
        banned = False
        for (li, si), c in checked.items():
            seg, t = plan.legs[li].timed()[si]
            key = (seg.mode, seg.frm, seg.to)
            if not c.ok:
                failed_before = any(k[:3] == key for k in self.table.banned_at)
                if seg.mode == TRANSIT and not failed_before:
                    # 大眾運輸找不到路線可能只是那個時間沒有車：第一次只排除那個出發分鐘，換個時間再試；
                    # 換了時間還是找不到，才當成這一段只用所選方式到不了
                    self.table.banned_at.add(key + (t,))
                else:
                    self.table.banned.add(key)
                banned = True
            else:
                self.table.legs[key] = LegTime(c.minutes, c.meters)
                if seg.mode == TRANSIT and c.route is not None:
                    self.table.metro_extra[(seg.frm, seg.to)] = metro_extra(c.route)
        return banned


def metro_extra(route: routing.TransitRoute) -> int:
    """捷運推車搭電梯：每次進站（含轉乘）3 分，最後出站 3 分。"""
    boardings = sum(1 for s in route.steps if s.travel_mode == "TRANSIT"
                    and modes_mod.step_mode(s.vehicle_type, s.agencies, s.line_name, s.line_short_name) == "metro")
    return (boardings + 1) * METRO_ELEVATOR_MINUTES if boardings else 0


_CJK = re.compile(r"[\u3400-\u9fff]")


def line_label(name: str, short: str) -> str:
    """路線要顯示的名字。公車的 nameShort 是路線號碼（307），比較好認；但台灣捷運的 nameShort
    是英文（Tamsui-Xinyi Line），name 才是中文（淡水信義線）。nameShort 沒有數字、name 有中文時用 name。"""
    if short and (any(ch.isdigit() for ch in short) or not _CJK.search(name or "")):
        return short
    return name or short


def transit_details(route: routing.TransitRoute | None) -> dict | None:
    """大眾運輸那一段的每一班車（路線、上下車站、班距）、轉乘次數、步行距離。"""
    if route is None:
        return None
    rides, walk_m = [], 0
    for s in route.steps:
        if s.travel_mode == "TRANSIT":
            rides.append({
                "kind": modes_mod.step_mode(s.vehicle_type, s.agencies, s.line_name, s.line_short_name) or "other",
                "vehicle": modes_mod.vehicle_label(s.vehicle_type, s.line_short_name),
                "line": line_label(s.line_name, s.line_short_name),
                "headsign": s.headsign,
                "from_stop": s.departure_stop,
                "to_stop": s.arrival_stop,
                "depart": s.departure_time.astimezone(timeutil.TAIPEI).strftime("%H:%M") if s.departure_time else "",
                "arrive": s.arrival_time.astimezone(timeutil.TAIPEI).strftime("%H:%M") if s.arrival_time else "",
                "headway_minutes": round(s.headway_seconds / 60) if s.headway_seconds else None,
                "stops": s.stop_count,
            })
        else:
            walk_m += s.meters
    metro_boardings = sum(1 for r in rides if r["kind"] == "metro")
    return {"rides": rides, "transfers": max(0, len(rides) - 1), "walk_m": walk_m, "metro_boardings": metro_boardings}
