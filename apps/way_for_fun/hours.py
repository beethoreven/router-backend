"""營業時間：存在 facts["hours"] 的格式，以及把中文的營業時間文字轉成這個格式。

格式（JSON，時間是 "HH:MM"，結束可以是 "24:00"）：

    {"weekly": [[["09:00", "17:00"]], [], ...],   # 7 天（0 = 週一），空的 = 那天休息；null = 不知道時段
     "closed_weekdays": [0],                       # 有這個鍵 = 知道固定休館日（[] = 沒有固定休館日）
     "closed_on_holidays": true,                   # 政府公告的放假日休館
     "last_entry": "16:00",                        # 最後入場（有寫才有）
     "source": "text"}                             # structured（來源的結構化欄位）/ text / llm / google

parse_text() 只認得常見的寫法，看不懂就回 None（排行程時改用類別的預設值，並標示是假設）。
認得的寫法例如：
    週二至週日（早上9:00~17:00）(每週一及國定假日休館)
    每週一、三、五下午4時至晚上6時;每週六早上9時至12時，下午1時至4時
    週一至週日 9：30 AM ~ 5：30 PM
    09:00-17:00（週一休館）、全天開放、24hr、每日開放
"""

from __future__ import annotations

import re
import unicodedata

DAY_CHARS = "一二三四五六日"
_DAY_INDEX = {c: i for i, c in enumerate(DAY_CHARS)} | {"天": 6}
ALL_DAYS = frozenset(range(7))
WEEKDAYS = frozenset(range(5))
WEEKEND = frozenset({5, 6})

_PREFIX = r"(?:每週|每周|週|周|星期|禮拜)"
_DAY = r"[一二三四五六日天]"
_PM_WORDS = ("下午", "傍晚", "晚上", "晚間", "夜間", "PM")
_AM_WORDS = ("凌晨", "清晨", "早上", "上午", "AM")

_TIME = (r"(?:(?P<{p}1>凌晨|清晨|早上|上午|中午|午間|下午|傍晚|晚上|晚間|夜間|AM|PM)\s*)?"
         r"(?P<{p}h>\d{{1,2}})(?:\s*:\s*(?P<{p}m>\d{{2}})|\s*[時點](?:\s*(?P<{p}mm>\d{{1,2}})\s*分|(?P<{p}half>半))?)"
         r"(?:\s*(?P<{p}2>AM|PM))?")

_TOKEN = re.compile(
    "|".join([
        r"(?P<sep>[;；。\n]|※)",
        r"(?P<last>最後(?:入場|入館|入園|售票|進場)(?:時間)?\s*:?\s*" + _TIME.format(p="l") + ")",
        r"(?P<interval>" + _TIME.format(p="a") + r"\s*(?:~|-|—|–|至|到)\s*" + _TIME.format(p="b") + ")",
        r"(?P<always>全天候?開放|全日開放|24\s*小時|二十四小時|24\s*HR|24\s*H\b|全天)",
        r"(?P<holiday>國定假日|國定例假日|例假日|國定紀念日|連續假日|國定假期)",
        r"(?P<closed>休館|休園|公休|閉館|不開放|休息|休業|停止開放|暫停開放)",
        r"(?P<range>" + _PREFIX + r"\s*(?P<r1>" + _DAY + r")\s*(?:至|到|~|-|—|–)\s*" + _PREFIX + r"?\s*(?P<r2>" + _DAY + r"))",
        r"(?P<list>" + _PREFIX + r"\s*(?P<l>" + _DAY + r"(?:\s*[、,及和與]\s*" + _PREFIX + r"?\s*" + _DAY + r")*))",
        # 沒有「週」的「六日及國定假日休息」：兩個字以上，或單獨一個字但前面是空白或標點
        # （不能吃到「當日休館」「31日休館」「初一休館」）。
        r"(?P<bare>(?P<b>(?<![^\s(（,，、:])[一二三四五六日](?:\s*、?\s*[一二三四五六日])*"
        r"|[一二三四五六日](?:\s*、?\s*[一二三四五六日])+)"
        r"(?=\s*(?:及|、|和)?\s*(?:國定假日|例假日)?\s*(?:休館|休園|公休|休息|閉館)))",
        r"(?P<every>每日|每天|天天|全年無休|全年開放|全年|平假日|平日及假日|平、假日)",
        r"(?P<weekdays>平日|非假日)",
        r"(?P<weekend>週末|假日)",
    ]),
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("\xa0", " ").replace("～", "~").replace("〜", "~")
    text = re.sub(r"\b(a\.m\.|am)\b", "AM", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(p\.m\.|pm)\b", "PM", text, flags=re.IGNORECASE)
    return text


def _minutes(m, p: str) -> int | None:
    hour = int(m.group(f"{p}h"))
    minute = m.group(f"{p}m") or m.group(f"{p}mm")
    minute = 30 if m.group(f"{p}half") else int(minute) if minute else 0
    period = (m.group(f"{p}1") or m.group(f"{p}2") or "").upper()
    if period in _PM_WORDS and hour < 12:
        hour += 12
    elif period in ("中午", "午間") and hour < 11:
        hour += 12
    elif period == "AM" and hour == 12:
        hour = 0
    if hour > 24 or minute > 59 or (hour == 24 and minute):
        return None
    return hour * 60 + minute


def _has_period(m, p: str) -> bool:
    return bool(m.group(f"{p}1") or m.group(f"{p}2"))


def _interval(m) -> tuple[int, int] | None:
    start, end = _minutes(m, "a"), _minutes(m, "b")
    if start is None or end is None:
        return None
    if end <= start and not _has_period(m, "b") and end < 12 * 60 and end + 12 * 60 > start:
        end += 12 * 60   # 「早上9點至5點半」：沒寫下午的第二個時間比較早，就是下午
    if end <= start:
        end = 24 * 60    # 跨夜（夜市 17:00-01:00）：一天的行程只需要到午夜
    return (start, min(end, 24 * 60))


def _days(m) -> frozenset[int]:
    if m.group("range"):
        a, b = _DAY_INDEX[m.group("r1")], _DAY_INDEX[m.group("r2")]
        return frozenset(range(a, b + 1)) if a <= b else frozenset(list(range(a, 7)) + list(range(0, b + 1)))
    if m.group("list"):
        return frozenset(_DAY_INDEX[c] for c in m.group("l") if c in _DAY_INDEX)
    if m.group("bare"):
        return frozenset(_DAY_INDEX[c] for c in m.group("b") if c in _DAY_INDEX)
    if m.group("every"):
        return ALL_DAYS
    if m.group("weekdays"):
        return WEEKDAYS
    return WEEKEND


def _fmt(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_text(text: str) -> dict | None:
    """中文的營業時間文字 → hours 格式；看不出任何資訊就回 None。"""
    norm = _normalize(text)
    if not norm.strip():
        return None
    explicit: dict[int, list[tuple[int, int]]] = {}
    default_intervals: list[tuple[int, int]] = []
    closed: set[int] = set()
    open_days_known = False
    closed_on_holidays = False
    last_entry = None
    found_anything = False

    clauses: list[list] = [[]]
    for m in _TOKEN.finditer(norm):
        if m.group("sep"):
            clauses.append([])
        else:
            clauses[-1].append(m)

    for clause in clauses:
        recent: set[int] = set()
        recent_holiday = False
        group: set[int] = set()
        for i, m in enumerate(clause):
            nxt = clause[i + 1] if i + 1 < len(clause) else None
            if m.group("last"):
                last_entry = _minutes(m, "l")
                found_anything = True
            elif m.group("interval") or m.group("always"):
                if m.group("interval"):
                    # 「12:00~13:30休息」是午休，不是營業時段。
                    if nxt is not None and nxt.group("closed") and nxt.start() - m.end() <= 3:
                        continue
                    span = _interval(m)
                    if span is None:
                        continue
                else:
                    span = (0, 24 * 60)
                found_anything = True
                target = recent or group
                if target:
                    for d in target:
                        explicit.setdefault(d, []).append(span)
                    group = set(target)
                else:
                    default_intervals.append(span)
                recent = set()
            elif m.group("holiday"):
                recent_holiday = True
            elif m.group("closed"):
                if recent or recent_holiday:
                    found_anything = True
                closed |= recent
                closed_on_holidays |= recent_holiday
                recent, recent_holiday = set(), False
            else:
                days = _days(m)
                if group and not recent and explicit:
                    group = set()
                recent |= days
        if recent:
            open_days_known = True   # 「每日開放」「全年無休」：知道哪幾天開，不知道時段
            found_anything = True

    if not found_anything:
        return None
    result: dict = {"source": "text"}
    if explicit or default_intervals:
        weekly = []
        for d in range(7):
            if d in closed:
                spans = []
            elif d in explicit:
                spans = explicit[d]
            elif default_intervals:
                spans = default_intervals
            else:
                spans = []   # 只寫了「週二至週日 9:00-17:00」：沒提到的那天不開
            weekly.append([[_fmt(a), _fmt(b)] for a, b in sorted(set(spans))])
        result["weekly"] = weekly
        result["closed_weekdays"] = [d for d in range(7) if not weekly[d]]
    else:
        result["weekly"] = None
        if closed or open_days_known:
            result["closed_weekdays"] = sorted(closed)
    if closed_on_holidays:
        result["closed_on_holidays"] = True
    if last_entry is not None:
        result["last_entry"] = _fmt(last_entry)
    return result


_DAY_KEYS = {"Monday": 0, "Tuesday": 1, "Wednesday": 2, "Thursday": 3, "Friday": 4, "Saturday": 5, "Sunday": 6}


def from_tourism_service_times(service_times: list[dict]) -> dict | None:
    """觀光署 AttractionServiceTimeList 的結構化時段 → hours 格式（只取沒有有效期限的時段）。"""
    weekly: dict[int, list[tuple[int, int]]] = {}
    for st in service_times or []:
        if st.get("EffectiveDate") or st.get("ExpireDate"):
            continue
        try:
            start = _hhmm(st.get("StartTime"))
            end = _hhmm(st.get("EndTime"))
        except ValueError:
            continue
        if start is None or end is None:
            continue
        if end <= start:
            end = 24 * 60
        for day in st.get("ServiceDays") or []:
            if day in _DAY_KEYS:
                weekly.setdefault(_DAY_KEYS[day], []).append((start, end))
    if not weekly:
        return None
    result = {
        "weekly": [[[_fmt(a), _fmt(b)] for a, b in sorted(set(weekly.get(d, [])))] for d in range(7)],
        "source": "structured",
    }
    result["closed_weekdays"] = [d for d in range(7) if not result["weekly"][d]]
    return result


def _hhmm(value) -> int | None:
    if not value:
        return None
    parts = str(value).split(":")
    hour, minute = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    if not (0 <= hour <= 24 and 0 <= minute < 60):
        raise ValueError(value)
    return min(hour * 60 + minute, 24 * 60)


RESERVATION = re.compile(r"預約制|需預約|須預約|採預約|事先預約|預約參觀|預約入園|線上預約|提前預約")


def needs_reservation(text: str) -> bool:
    return bool(RESERVATION.search(_normalize(text)))
