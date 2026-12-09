"""寶寶作息：預設值、請求裡的作息設定，以及排進時間軸的小睡、餵奶、午餐（SPEC 1.1、4.3）。

預設值來自醫院和育兒網站（不是實證研究），全部都可以改。

| 月齡  | 小睡                       | 清醒時間上限 | 餵食                         |
| 0–3   | 4–5 次                     | 1.5 小時      | 2.5 小時一次                 |
| 4–8   | 3 次（60–90、60–90、30–45） | 2.5 小時      | 3.5 小時一次                 |
| 9–11  | 2 次                       | 3.5 小時      | 3.5 小時一次 + 副食品 3 次   |
| 12–17 | 2 → 1 次                   | 4.5 小時      | 3 餐 2 點心                  |
| 18–35 | 1 次                       | 5.5 小時      | 3 餐 1–2 點心                |
| 36+   | 0–1 次                     | —            | 3 餐                         |

兩條規則（不要改掉）：
- 只在行駛中允許在汽座小睡；絕不排「停好車讓寶寶在車上繼續睡」（AAP：到了要移到平坦的地方）。
- 餵奶只排在停留點或家裡，不排在行駛中。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from shared.payload import PayloadError

from .model import DRIVE, TRANSIT, WALK, Plan, Routine, Stop

FEEDINGS = ("breast", "formula", "mixed", "none")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

LUNCH_WINDOW = (11 * 60 + 30, 13 * 60 + 30)
LUNCH_MINUTES = 45
FEED_MINUTES = 20
FEED_EARLY = 45                # 到停留點時，離下一次餵奶不到這麼久就先餵
HEAT_WINDOW = (10 * 60, 14 * 60)
CAR_SEAT_SOFT = 90             # 連續坐汽座超過這麼久開始扣分並建議休息
CAR_SEAT_HARD = 120            # 慣例（不是實證）：超過 2 小時建議中途休息
LATE_HOME_BEFORE_BED = 90
WALK_SOFT_METERS = 800

# 依月齡：(清醒時間上限, 一次小睡多久)；None = 不排小睡
_NAP_RULES = ((3, 90, 60), (8, 150, 75), (11, 210, 75), (17, 270, 90), (35, 330, 100))
# 依月齡的預設餵奶間隔（只有喝奶的才排）
_FEED_RULES = ((3, 150), (11, 210), (17, 240))

# 小睡地點的適合度（SPEC 4.3）
NAP_QUALITY = {"home": 1.0, "drive": 0.9, "drive_young": 0.3, "walk": 0.8, "transit": 0.6,
               "outdoor": 0.8, "indoor": 0.2, "mixed": 0.5, "fetch": 0.3}

W = {"wait": 0.5, "shortfall": 1.0, "late_home": 1.5, "walk_meter": 0.02, "car_seat": 1.0, "heat": 0.3,
     "peak_transit": 0.5, "nap_quality": 1.0, "nap_interrupted": 15.0, "overdue_feed": 2.0, "nursing_bonus": 10.0,
     "lunch_missing": 60.0}
# SPEC 4.3 的「清醒時間超過上限」不另外扣分：自動小睡一定照月齡的清醒上限排，睡在不適合的地方
# 由 nap_quality 和 nap_interrupted 扣分。
PEAK = ((7 * 60, 9 * 60), (17 * 60, 19 * 60 + 30))


def nap_rule(months: int) -> tuple[int, int] | None:
    for last, awake, length in _NAP_RULES:
        if months <= last:
            return awake, length
    return None


def default_feed_interval(months: int) -> int | None:
    for last, interval in _FEED_RULES:
        if months <= last:
            return interval
    return None


def fmt(minutes: int) -> str:
    minutes = max(0, minutes)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _time(value, name: str) -> int:
    m = _HHMM.match(value) if isinstance(value, str) else None
    if m is None:
        raise PayloadError(f"{name} 要是 HH:MM")
    return int(m.group(1)) * 60 + int(m.group(2))


def parse(data, months: int) -> Routine:
    """請求裡的 routine（可以整個不給）→ Routine。沒給的欄位用預設值。"""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise PayloadError("作息設定要是 JSON 物件")
    wake = _time(data["wake"], "起床時間") if "wake" in data else 7 * 60
    bedtime = _time(data["bedtime"], "就寢時間") if "bedtime" in data else 20 * 60 + 30
    if not wake + 6 * 60 <= bedtime:
        raise PayloadError("就寢時間要比起床時間晚 6 小時以上")
    earliest = _time(data["earliest_depart"], "最早出門時間") if "earliest_depart" in data else wake + 90
    latest = _time(data["latest_home"], "最晚到家時間") if "latest_home" in data else bedtime - 30
    if not wake <= earliest < latest <= 23 * 60 + 59:
        raise PayloadError("最早出門時間要在起床之後、比最晚到家時間早")
    naps = None
    if "naps" in data and data["naps"] != "auto":
        raw = data["naps"]
        if not isinstance(raw, list) or len(raw) > 5:
            raise PayloadError("小睡時段最多 5 段")
        parsed = []
        for item in raw:
            if not isinstance(item, dict):
                raise PayloadError("小睡時段格式不對")
            start, end = _time(item.get("start"), "小睡開始"), _time(item.get("end"), "小睡結束")
            if not wake <= start < end <= bedtime:
                raise PayloadError("小睡時段要在起床和就寢之間")
            parsed.append((start, end))
        naps = tuple(sorted(parsed))
        if any(a[1] > b[0] for a, b in zip(naps, naps[1:])):
            raise PayloadError("小睡時段不能重疊")
    feeding = data.get("feeding", "formula" if months < 12 else "none")
    if feeding not in FEEDINGS:
        raise PayloadError("餵食方式要是 breast、formula、mixed 或 none")
    interval = None
    if feeding != "none":
        interval = data.get("feed_interval_minutes", default_feed_interval(months) or 240)
        if not isinstance(interval, int) or isinstance(interval, bool) or not 60 <= interval <= 360:
            raise PayloadError("餵奶間隔要是 60 到 360 分鐘")
    flat = data.get("stroller_flat", True)
    if not isinstance(flat, bool):
        raise PayloadError("推車能不能平躺要是 true 或 false")
    return Routine(months=months, wake=wake, bedtime=bedtime, earliest_depart=earliest, latest_home=latest,
                   naps=naps, feeding=feeding, feed_interval=interval, stroller_flat=flat)


def public(r: Routine) -> dict:
    return {"wake": fmt(r.wake), "bedtime": fmt(r.bedtime), "earliest_depart": fmt(r.earliest_depart),
            "latest_home": fmt(r.latest_home),
            "naps": "auto" if r.naps is None else [{"start": fmt(a), "end": fmt(b)} for a, b in r.naps],
            "feeding": r.feeding, "feed_interval_minutes": r.feed_interval, "stroller_flat": r.stroller_flat}


# ---------------------------------------------------------------- 時間軸上的作息

@dataclass(frozen=True)
class Block:
    start: int
    end: int
    kind: str            # home / drive / transit / walk / stop
    setting: str = ""    # 停留點的室內外
    stop: int | None = None
    nursing: bool = False
    name: str = ""


def blocks(plan: Plan, stops: dict[int, Stop], routine: Routine) -> list[Block]:
    """整天切成一塊一塊：出門前在家、每一段移動、每個停留點（含緩衝）、到家之後。"""
    out = [Block(routine.wake, plan.depart, "home")]
    visits = {v.stop: v for v in plan.visits}
    for leg in plan.legs:
        prev_end = leg.depart
        for seg, t in leg.timed():
            if t > prev_end:
                out.append(Block(prev_end, t, "fetch"))   # 回到停車處、把寶寶放上汽座
            out.append(Block(t, t + seg.minutes, seg.mode))
            prev_end = t + seg.minutes
        if leg.arrive > prev_end and len(out) > 1:
            # 回家開車多留的 10%：算在開車裡（不是回去取車）
            last = out[-1]
            out[-1] = Block(last.start, leg.arrive, last.kind, last.setting, last.stop, last.nursing, last.name)
        if leg.to in visits:
            v = visits[leg.to]
            s = stops[leg.to]
            out.append(Block(v.arrive, v.depart, "stop", s.setting, s.index, s.nursing_room, s.name))
    out.append(Block(plan.home, max(plan.home, routine.bedtime), "home"))
    return [b for b in out if b.end > b.start]


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> int:
    return max(0, min(a[1], b[1]) - max(a[0], b[0]))


def _nap_quality(block: Block, routine: Routine) -> float:
    if block.kind == "home":
        return NAP_QUALITY["home"]
    if block.kind == DRIVE:
        return NAP_QUALITY["drive"] if routine.months >= 4 else NAP_QUALITY["drive_young"]
    if block.kind == "stop":
        return NAP_QUALITY.get(block.setting, 0.5) if routine.stroller_flat or routine.months >= 6 else 0.3
    return NAP_QUALITY.get(block.kind, 0.5)


def _place_word(block: Block) -> str:
    return {"home": "在家", DRIVE: "開車途中（汽座）", TRANSIT: "搭車途中", WALK: "推車散步時",
            "fetch": "回去取車時"}.get(
        block.kind, f"在{block.name}（推車）" if block.kind == "stop" else "")


def _block_at(bl: list[Block], t: int) -> Block | None:
    for b in bl:
        if b.start <= t < b.end:
            return b
    return None


MOVING = (DRIVE, TRANSIT, WALK)


def _where_words(covered: list[Block]) -> str:
    """睡在哪裡：依序列出每個地方（同一種連續的只寫一次），例如「搭車途中 → 在二二八和平公園（推車）」。
    ★ 不能只寫第一塊：小睡常從車上睡到下車進場館，只寫「搭車途中」會讓人以為整段都在車上。"""
    words: list[str] = []
    for b in covered:
        w = _place_word(b)
        if w and (not words or words[-1] != w):
            words.append(w)
    return " → ".join(words)


def _naps(bl: list[Block], routine: Routine, plan: Plan, out: list[dict], pen: dict) -> list[tuple[int, int]]:
    """排出建議的小睡，回傳每段小睡的時間（給餵奶避開）。"""
    spans: list[tuple[int, int]] = []

    def add_nap(start: int, length: int) -> None:
        end = start + length
        covered = [b for b in bl if b.start < end and b.end > start]
        if not covered:
            return
        spans.append((start, end))
        # 適合度依每一塊實際睡在哪裡的分鐘加權
        quality = sum(_overlap((b.start, b.end), (start, end)) * _nap_quality(b, routine) for b in covered)
        minutes = sum(_overlap((b.start, b.end), (start, end)) for b in covered)
        pen["nap_quality"] = pen.get("nap_quality", 0) + (minutes - quality) * W["nap_quality"]
        # 睡到一半換地方（上車、下車、進場館）就算被打斷一次
        changes = sum(1 for a, b in zip(covered, covered[1:]) if a.kind != b.kind)
        if changes:
            pen["nap_interrupted"] = pen.get("nap_interrupted", 0) + changes * W["nap_interrupted"]
        car_then_stop = any(a.kind == DRIVE and b.kind != DRIVE for a, b in zip(covered, covered[1:]))
        if start < plan.home and end > plan.depart:
            note = "可能會被打斷（上下車、換推車）" if changes else ""
            if car_then_stop:
                note = "到了要把寶寶移到推車或平坦的地方，不要讓寶寶留在汽座上繼續睡"
            out.append({"kind": "nap", "start": fmt(start), "end": fmt(end), "where": _where_words(covered),
                        "note": note})

    if routine.naps is not None:
        for start, end in routine.naps:
            add_nap(start, end - start)
        return spans
    rule = nap_rule(routine.months)
    if rule is None:
        return spans
    awake_max, length = rule
    t = routine.wake + awake_max
    while t + length <= routine.bedtime - 60:
        add_nap(t, length)
        t += length + awake_max
    return spans


def _avoid_naps(start: int, block: Block, naps: list[tuple[int, int]]) -> tuple[int, bool]:
    """餵奶不要排在小睡中間：移到睡醒之後；在這個地方等不到睡醒，就移到睡著之前。
    兩邊都放不下才留在原處，回傳 (開始時間, 是否還是跟小睡重疊)。"""
    for a, b in naps:
        if _overlap((start, start + FEED_MINUTES), (a, b)) == 0:
            continue
        if b + FEED_MINUTES <= block.end:
            return b, False
        if a - FEED_MINUTES >= block.start:
            return a - FEED_MINUTES, False
        return start, True
    return start, False


def _feeds(bl: list[Block], routine: Routine, plan: Plan, out: list[dict], pen: dict,
           naps: list[tuple[int, int]] = ()) -> None:
    """餵奶只排在家裡或停留點。到了一個地方、下一次快到了（45 分內）就先餵；
    同一個地方待很久時，之後每一次都照間隔（不會每次都提早 45 分）。
    碰到小睡時移到睡醒之後或睡著之前（_avoid_naps）。"""
    if routine.feed_interval is None:
        return
    interval = routine.feed_interval
    last = routine.wake          # 起床先餵
    for b in bl:
        if b.kind not in ("home", "stop"):
            continue
        while True:
            due = last + interval
            start = due if due - FEED_EARLY >= b.start else b.start
            start, during_nap = _avoid_naps(start, b, list(naps))
            if start + FEED_MINUTES > b.end or start >= routine.bedtime:
                break
            overdue = max(0, start - due)
            pen["overdue_feed"] = pen.get("overdue_feed", 0) + overdue * W["overdue_feed"]
            if b.kind == "stop" and b.nursing:
                pen["nursing_bonus"] = pen.get("nursing_bonus", 0) - W["nursing_bonus"]
            if plan.depart <= start < plan.home:
                where = f"在{b.name}" + ("（有哺集乳室）" if b.nursing else "") if b.kind == "stop" else "在家"
                notes = [f"比預定晚 {overdue} 分"] if overdue >= 15 else []
                if during_nap:
                    notes.append("跟小睡重疊：寶寶睡著的話，等醒來再餵")
                out.append({"kind": "feed", "start": fmt(start), "end": fmt(start + FEED_MINUTES), "where": where,
                            "note": "；".join(notes)})
            last = start


def _lunch(bl: list[Block], routine: Routine, plan: Plan, out: list[dict], pen: dict) -> None:
    """6 個月以上：11:30–13:30 之間要有 45 分鐘待在一個地方（停留點，或出門前、到家後在家）。"""
    if routine.months < 6 or not _overlap((plan.depart, plan.home), LUNCH_WINDOW):
        return
    for b in bl:
        if b.kind not in ("stop", "home"):
            continue
        window = (max(b.start, LUNCH_WINDOW[0]), min(b.end, LUNCH_WINDOW[1]))
        if window[1] - window[0] >= LUNCH_MINUTES:
            if b.kind == "stop":
                out.append({"kind": "lunch", "start": fmt(window[0]), "end": fmt(window[0] + LUNCH_MINUTES),
                            "where": f"在{b.name}", "note": ""})
            return
    pen["lunch_missing"] = W["lunch_missing"]
    out.append({"kind": "lunch", "start": "", "end": "", "where": "",
                "note": "11:30–13:30 之間找不到 45 分鐘的空檔吃午餐"})


def _car_seat(bl: list[Block], out: list[dict], pen: dict) -> None:
    run_start, run_end = None, None
    for b in bl + [Block(10 ** 6, 10 ** 6 + 1, "home")]:
        if b.kind == DRIVE and (run_end is None or b.start <= run_end):
            run_start = b.start if run_start is None else run_start
            run_end = b.end
            continue
        if run_start is not None:
            length = run_end - run_start
            if length > CAR_SEAT_SOFT:
                pen["car_seat"] = pen.get("car_seat", 0) + (length - CAR_SEAT_SOFT) * W["car_seat"]
                out.append({"kind": "rest", "start": fmt(run_start), "end": fmt(run_end), "where": "開車途中",
                            "note": ("連續坐汽座超過 2 小時（慣例，不是實證），建議中途停下來休息"
                                     if length > CAR_SEAT_HARD else "連續坐汽座超過 90 分，建議中途讓寶寶下車活動")})
            run_start, run_end = None, None


def evaluate(plan: Plan, stops: dict[int, Stop], routine: Routine, *, weekday: bool) -> None:
    """依作息和軟限制算分數（換算成等效分鐘，越低越好），並排出建議的小睡、餵奶、午餐時段。"""
    pen: dict[str, float] = {"travel": float(plan.travel), "wait": plan.wait * W["wait"],
                             "shortfall": plan.shortfall * W["shortfall"]}
    out: list[dict] = []
    bl = blocks(plan, stops, routine)
    late = plan.home - (routine.bedtime - LATE_HOME_BEFORE_BED)
    if late > 0:
        pen["late_home"] = late * W["late_home"]
    for leg in plan.legs:
        for seg, t in leg.timed():
            if seg.mode == WALK and seg.meters > WALK_SOFT_METERS:
                pen["walk"] = pen.get("walk", 0) + (seg.meters - WALK_SOFT_METERS) * W["walk_meter"]
            if seg.mode == TRANSIT and weekday:
                peak = sum(_overlap((t, t + seg.minutes), p) for p in PEAK)
                pen["peak_transit"] = pen.get("peak_transit", 0) + peak * W["peak_transit"]
    for v in plan.visits:
        if stops[v.stop].setting == "outdoor":
            heat = _overlap((v.enter, v.leave), HEAT_WINDOW)
            if heat:
                pen["heat"] = pen.get("heat", 0) + heat * W["heat"]
    naps = _naps(bl, routine, plan, out, pen)
    _feeds(bl, routine, plan, out, pen, naps)
    _lunch(bl, routine, plan, out, pen)
    _car_seat(bl, out, pen)
    out.sort(key=lambda x: (x["start"] == "", x["start"]))
    plan.routine = out
    plan.penalties = {k: round(v, 1) for k, v in pen.items() if v}
    plan.score = round(sum(pen.values()), 2)
