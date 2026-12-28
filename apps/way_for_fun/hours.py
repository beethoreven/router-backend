"""營業時間：存在 facts["hours"] 的格式，以及把中文的營業時間文字轉成這個格式。

格式（JSON，時間是 "HH:MM"，結束可以是 "24:00"）：

    {"weekly": [[["09:00", "17:00"]], [], ...],   # 7 天（0 = 週一），空的 = 那天休息；null = 不知道時段
     "closed_weekdays": [0],                       # 有這個鍵 = 知道固定休館日（[] = 沒有固定休館日）
     "closed_on_holidays": true,                   # 政府公告的放假日休館
     "last_entry": "16:00",                        # 最後入場（有寫才有）
     "temporarily_closed": true,                   # 文字開頭就寫暫停開放（這時 7 天都是空的）
     "source": "text"}                             # structured（來源的結構化欄位）/ text / llm / google

parse_text() 只認得常見的寫法，看不懂就回 None（排行程時改用類別的預設值，並標示是假設）。
認得的寫法例如：
    週二至週日（早上9:00~17:00）(每週一及國定假日休館)
    每週一、三、五下午4時至晚上6時;每週六早上9時至12時，下午1時至4時
    週一至週日 9：30 AM ~ 5：30 PM
    09:00-17:00（週一休館）、09:00-18:00一公休、休館日：週一、全天開放、24hr、每日開放
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Mapping

DAY_CHARS = "一二三四五六日"
_DAY_INDEX = {c: i for i, c in enumerate(DAY_CHARS)} | {"天": 6}
ALL_DAYS = frozenset(range(7))
WEEKDAYS = frozenset(range(5))
WEEKEND = frozenset({5, 6})

_PREFIX = r"(?:每週|每周|週|周|星期|禮拜)"
_DAY = r"[一二三四五六日天]"
_DAY_UNIT = r"(?:六日|[一二三四五六日天])"   # 「週六日」= 週六、週日
_PM_WORDS = ("下午", "傍晚", "晚上", "晚間", "夜間", "PM")

_TIME = (r"(?:(?P<{p}1>凌晨|清晨|早上|上午|中午|午間|下午|傍晚|晚上|晚間|夜間|AM|PM)\s*)?"
         r"(?P<{p}h>\d{{1,2}})(?:\s*:\s*(?P<{p}m>\d{{2}})|\s*[時點](?:\s*(?P<{p}mm>\d{{1,2}})\s*分|(?P<{p}half>半)|整)?"
         r"|(?=\s*(?:AM|PM)\b))"
         r"(?:\s*(?P<{p}2>AM|PM))?")

_ENTRY = r"(?:入場|入館|入園|售票|進場|進館)"
_TOKEN = re.compile(
    "|".join([
        r"(?P<sep>[;；。\n]|※)",
        # 最後入場：「最後入館時間下午4:30」「停止入園時間為16:00」「售票時間至下午4:30」
        r"(?P<last>(?:最[後晚]" + _ENTRY + r"|停止" + _ENTRY + r"|售票(?:時間)?\s*(?:至|到))(?:時間)?\s*(?:為|:)?\s*"
        + _TIME.format(p="l") + ")",
        # 時間寫在前面：「下午3時30分為最晚入館時間」「16:00後停止售票」「16:30前入館」
        r"(?P<lastpre>" + _TIME.format(p="k") + r"\s*(?:(?:為|是)?\s*最[後晚]" + _ENTRY + r"|(?:後|以後)?\s*停止" + _ENTRY
        + r"|前\s*(?:入場|入館|入園|進場|進館)))",
        r"(?P<interval>" + _TIME.format(p="a") + r"\s*(?:~|-|—|–|至|到)\s*" + _TIME.format(p="b") + ")",
        r"(?P<always>全天候?開放|全日開放|24\s*小時|二十四小時|24\s*HR|24\s*H\b|全天)",
        # 「國定例假日休館」多半是國定假日（同一段常寫著週二至週日開放），所以不當成週末。
        r"(?P<holiday>國定例假日|國定假日|國定紀念日|連續假日|連續假期|國定假期)",
        # 否定的休館字眼：「逢連續假期不公休」「周一至周日皆無休館」「國定假日照常開放」
        r"(?P<open>皆無休館?|無休館|無公休|不公休|不休館|不休園|不休息|照常開放|照常營業|照常開館|照常服務|正常營業|正常開放"
        r"|仍然開放|仍開放)",
        r"(?P<closed>休館|休園|公休|閉館|不開放|休息|休業|午休|停止開放|暫停開放)",
        r"(?P<range>" + _PREFIX + r"\s*(?P<r1>" + _DAY + r")\s*(?:至|到|~|-|—|–)\s*" + _PREFIX + r"?\s*(?P<r2>" + _DAY + r"))",
        r"(?P<list>" + _PREFIX + r"\s*(?P<l>" + _DAY_UNIT + r"(?:\s*[、,及和與]\s*" + _PREFIX + r"?\s*" + _DAY_UNIT
        + r")*))",
        # 沒有「週」的「六日及國定假日休息」「09:00-18:00一公休」：兩個字以上，或單獨一個字但前面是
        # 空白、標點或時間（不能吃到「當日休館」「31日休館」「初一休館」）。
        r"(?P<bare>(?P<b>(?:(?<=:\d\d)|(?<![^\s(（,，、:]))[一二三四五六日](?:\s*、?\s*[一二三四五六日])*"
        r"|[一二三四五六日](?:\s*、?\s*[一二三四五六日])+)"
        r"(?=\s*(?:及|、|和)?\s*(?:國定例假日|國定假日|例假日)?\s*(?:休館|休園|公休|休息|閉館)))",
        r"(?P<every>每日|每天|天天|全年無休|全年開放|全年|平假日|平日及假日|平、假日)",
        r"(?P<weekdays>平日|非假日)",
        # 「例假日」是週末（加上國定假日）：後面接的時段是週末的時段。
        r"(?P<weekend>例假日|週休二日|週末|假日)",
    ]),
    re.IGNORECASE,
)


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8,
              "九": 9}
# 「上午九時至下午四時」「三時三十分」：時、點、分前面的中文數字（「週五時段」「初一」這種不換）。
_CN_TIME = re.compile(r"(?<![週周期拜初])([零〇一二兩三四五六七八九十]{1,3})(?=\s*[時點分])")


def _cn_number(s: str) -> int | None:
    if "十" in s:
        tens, _, ones = s.partition("十")
        t = _CN_DIGITS.get(tens) if tens else 1
        o = _CN_DIGITS.get(ones) if ones else 0
        return None if t is None or o is None else t * 10 + o
    return _CN_DIGITS.get(s) if len(s) == 1 else None


def _cn_time(m) -> str:
    n = _cn_number(m.group(1))
    return str(n) if n is not None and n <= 59 else m.group(0)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", html.unescape(text or "")).replace("&nbsp", " ")
    text = _CN_TIME.sub(_cn_time, text)
    text = text.replace("\xa0", " ").replace("～", "~").replace("〜", "~").replace("∼", "~").replace("─", "-")
    text = re.sub(r"\b(?:a\.m\.|am\b)", "AM", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(?:p\.m\.|pm\b)", "PM", text, flags=re.IGNORECASE)
    return text


_TEMPORARILY_CLOSED = re.compile(r"^[\s【\[(（「]*(?:暫時休館|暫停開放|暫不開放|暫停營業|暫時關閉|停止營業|停業|歇業)")
# 「每月雙週二公休」「每月第一個週一休館」「隔週一公休」：不是每週固定休館。
_NOT_WEEKLY = re.compile(r"(?:雙|單|隔|第|個|每月)\s*$")
# 休館字眼後面接日子：「休館日：週一」「休館時間:周一」「公休日 :週三」
_CLOSED_LABEL = re.compile(r"\s*(?:(?:日|時間|日期)\s*(?:為|是|:)?|為|是|:)\s*")
_DAY_GROUPS = ("range", "list", "bare", "every", "weekdays", "weekend")
# 日子跟後面的「國定假日」連在一起：「週一及國定假日休館」關週一；「週二~週日(國定假日休館)」不關週二到週日。
_JOINED = re.compile(r"\s*(?:及|、|和|與|或|,)?\s*")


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


@dataclass
class _Days:
    days: frozenset[int]
    end: int              # 在文字裡結束的位置
    closable: bool        # 「全年無休」「每日」這種明說每天開的，不會被後面的休館字眼關掉


# 休館字眼只套用到緊接在前面的日子：「每週一、除夕及春節初一休館」「(每周一)休館」。
_CLOSE_GAP = 12
# 「12:00~13:30休息」是午休：時段緊接休息字眼、中間沒有括號、而且不長。
_BREAK_MAX_MINUTES = 180


def _is_break(m, nxt, text: str, span: tuple[int, int]) -> bool:
    if nxt is None or not nxt.group("closed"):
        return False
    gap = text[m.end():nxt.start()]
    if len(gap) > 3 or any(c in gap for c in "(（[【"):
        return False
    return span[1] - span[0] <= _BREAK_MAX_MINUTES


def parse_text(text: str) -> dict | None:
    """中文的營業時間文字 → hours 格式；看不出任何資訊就回 None。

    一句一句（；。換行 ※ 分句）往下讀：
    - 日子（週二至週日、平日、例假日、全年無休…）先記著，下一個時段就是這些日子的時段；
      同一句後面再出現沒有日子的時段，沿用上一批日子（「9:00-12:00、13:00-17:00」）。
    - 休館字眼只關掉緊接在前面的那一批日子（「週二至週日(週一休園)」只關週一）；
      寫成「休館日：週一」時，關掉後面的日子。
    - 只有國定假日的時段（「國定假日 10:00-17:00」）記不下來，略過。
    - 一句結束時還沒用掉的日子，給下一句開頭的時段用（「週二至週日\n9:00-17:00」）。
    - 完全沒提日子的時段是每天的預設時段；有提到時段、卻沒提到的那天視為不開。
    """
    norm = _normalize(text)
    if not norm.strip():
        return None
    if _TEMPORARILY_CLOSED.match(norm):
        return {"source": "text", "weekly": [[] for _ in range(7)], "closed_weekdays": list(range(7)),
                "temporarily_closed": True}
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

    carried: list[_Days] = []
    for clause in clauses:
        groups: list[_Days] = carried
        carried = []
        last_target: frozenset[int] = frozenset()
        holiday_pending = False
        closing = False            # 「休館日：」之後的日子都是休館日
        skip_closed_until = -1     # 午休、「每月第一個週一」後面的休館字眼不關任何一天
        skip_interval_at = -1      # 「休息時間:12:00-13:00」的時段不是營業時間
        for i, m in enumerate(clause):
            nxt = clause[i + 1] if i + 1 < len(clause) else None
            if i > 0 or not (m.group("interval") or m.group("always")):
                groups = [g for g in groups if g.end >= 0]
            if m.group("last") or m.group("lastpre"):
                minutes = _minutes(m, "l" if m.group("last") else "k")
                if minutes is not None:
                    last_entry = minutes
                    found_anything = True
                closing = False
            elif m.group("interval") or m.group("always"):
                closing = False
                span = _interval(m) if m.group("interval") else (0, 24 * 60)
                if span is None or m.start() == skip_interval_at:
                    continue
                if m.group("interval") and _is_break(m, nxt, norm, span):
                    skip_closed_until = nxt.start()
                    continue
                if holiday_pending and not groups:
                    holiday_pending, last_target = False, frozenset()   # 只給國定假日的時段
                    continue
                found_anything = True
                target = frozenset().union(*(g.days for g in groups)) if groups else last_target
                if target:
                    for d in target:
                        explicit.setdefault(d, []).append(span)
                else:
                    default_intervals.append(span)
                last_target = target
                groups, holiday_pending = [], False
            elif m.group("holiday"):
                if closing:
                    closed_on_holidays = found_anything = True
                else:
                    holiday_pending = True
                    if groups and not _JOINED.fullmatch(norm, groups[-1].end, m.start()):
                        groups[-1].closable = False
            elif m.group("open"):
                holiday_pending = closing = False
            elif m.group("closed"):
                if m.start() <= skip_closed_until:
                    skip_closed_until = -1
                elif groups and groups[-1].closable and m.start() - groups[-1].end <= _CLOSE_GAP:
                    closed |= groups.pop().days
                    found_anything = True
                elif nxt is not None and _CLOSED_LABEL.fullmatch(norm, m.end(), nxt.start()):
                    if nxt.group("interval"):
                        span = _interval(nxt)
                        if span is not None and span[1] - span[0] <= _BREAK_MAX_MINUTES:
                            skip_interval_at = nxt.start()
                    elif nxt.group("holiday") or any(nxt.group(k) for k in _DAY_GROUPS):
                        closing = True
                if holiday_pending:
                    closed_on_holidays = True
                    found_anything = True
                    holiday_pending = False
            elif closing:
                closed |= _days(m)
                open_days_known = found_anything = True
            elif _NOT_WEEKLY.search(norm, max(0, m.start() - 3), m.start()):
                skip_closed_until = m.end() + _CLOSE_GAP
            else:
                groups.append(_Days(_days(m), m.end(), closable=not m.group("every")))
                open_days_known = True
                found_anything = True
        # 這一句最後還沒用掉的日子，留給下一句開頭的時段（位置設成 -1：只在下一句的第一個時段有效）。
        carried = [_Days(g.days, -1, g.closable) for g in groups]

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
            # 沒有時段時不推「沒提到的那天休息」：「7~8月週日亦有開設」「周六、日需來電預約」都不是只開那幾天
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


# 辦公日曆還沒有匯入那一天時，不知道是不是放假日，「國定假日休館」就沒辦法算進去：推薦和排行程都要說。
NOTE_NO_CALENDAR = "還沒有這一天的政府辦公日曆，國定假日休館還沒有算進去，出發前請再確認。"

RESERVATION = re.compile(r"預約制|需預約|須預約|採預約|事先預約|預約參觀|預約入園|線上預約|提前預約")


def closed_on(hours, day: date, public_holiday: bool | None) -> bool | None:
    """依 facts["hours"] 判斷那天休不休館：True 休館、False 有開、None 不知道。

    public_holiday 用 cache.is_public_holiday（一般週末不算放假日）。
    """
    if not isinstance(hours, Mapping):
        return None
    if hours.get("closed_on_holidays") and public_holiday:
        return True
    weekly = hours.get("weekly")
    if isinstance(weekly, (list, tuple)) and len(weekly) == 7:
        return not weekly[day.weekday()]
    closed = hours.get("closed_weekdays")
    if isinstance(closed, (list, tuple)):
        return day.weekday() in closed
    return None


def needs_reservation(text: str) -> bool:
    return bool(RESERVATION.search(_normalize(text)))
