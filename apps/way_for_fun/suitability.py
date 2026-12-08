"""依孩子的月齡算一個地點的適合度：分數（0–3）、一句理由、條件標籤、設施。

規則資料都在 age_rules.py，這裡只負責套用。
★ 設施不加進適合度分數，而是在推薦排序時另外占 15%（recommend.py）。卡片上的適合度就是規則表的
  分數，看得懂為什麼是這個分數。
★ Google 的地點也用同一套規則，但只在請求當下算，不存（Google 條款）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from . import age, age_rules

_LEVEL_ORDER = {"block": 0, "warn": 1, "info": 2}


@dataclass(frozen=True)
class Tag:
    code: str
    level: str
    text: str
    source: str
    planner_effect: Mapping | None = None

    def public(self) -> dict:
        return {"code": self.code, "level": self.level, "text": self.text, "source": self.source}


@dataclass(frozen=True)
class Facility:
    key: str
    label: str
    status: str    # yes（資料寫有）/ presumed（依法應設，推定有）
    note: str = ""

    def public(self) -> dict:
        return {"key": self.key, "label": self.label, "status": self.status, "note": self.note}


@dataclass(frozen=True)
class Assessment:
    score: int                 # 0–3；有 block 標籤時是 0
    label: str
    reason: str
    category_known: bool       # False = 類別不明（other）
    judgment: bool             # 這個類別的分數是比照同類場所推的
    blocked: bool
    tags: tuple[Tag, ...]
    facilities: tuple[Facility, ...]
    facility_score: float      # 0–1

    def public(self) -> dict:
        return {"score": self.score, "label": self.label, "reason": self.reason,
                "category_known": self.category_known, "judgment": self.judgment}


def _age_range_text(first: int, last: int) -> str:
    if last >= age_rules.VENUE_AGE_NO_MAX:
        return f"{age.describe(first)}以上"
    if first == 0 and (last + 1) % 12 == 0:
        return f"未滿 {(last + 1) // 12} 歲"
    return f"{age.describe(first)}到 {age.describe(last)}"


def _venue_age_limit(months: int, facts: Mapping) -> Tag | None:
    ages = facts.get("ages")
    if not isinstance(ages, Mapping):
        return None
    first, last = ages.get("min_months"), ages.get("max_months")
    if not isinstance(first, int) or not isinstance(last, int):
        return None
    if first <= months <= last:
        return None
    text = _age_range_text(first, last)
    space = " " if text[:1].isdigit() else ""
    return Tag(age_rules.VENUE_AGE_LIMIT, "block", f"場館寫明服務{space}{text}的孩子", "場館公告")


def tags_for(category: str, setting: str, months: int, facts: Mapping | None = None) -> tuple[Tag, ...]:
    found = []
    venue = _venue_age_limit(months, facts or {})
    if venue:
        found.append(venue)
    for rule in age_rules.TAG_RULES:
        if not rule.first_month <= months <= rule.last_month:
            continue
        if rule.categories is not None and category not in rule.categories:
            continue
        if rule.settings is not None and setting not in rule.settings:
            continue
        found.append(Tag(rule.code, rule.level, rule.text, rule.source, rule.planner_effect))
    found.sort(key=lambda t: _LEVEL_ORDER[t.level])
    return tuple(found)


def facilities_for(category: str, facts: Mapping | None = None, extra: Iterable[str] = ()) -> tuple[Facility, ...]:
    """資料寫有的設施，加上依法應設而推定有的設施。extra 是請求當下從 Google 得到的（不存）。"""
    facts = facts or {}
    known = [k for k in list(facts.get("facilities") or ()) + list(extra) if k in age_rules.FACILITY_LABELS]
    result = {k: Facility(k, age_rules.FACILITY_LABELS[k], "yes") for k in dict.fromkeys(known)}
    if category in age_rules.PRESUMED_NURSING_ROOM and "nursing_room" not in result:
        result["nursing_room"] = Facility("nursing_room", age_rules.FACILITY_LABELS["nursing_room"], "presumed",
                                          age_rules.PRESUMED_NURSING_ROOM_NOTE)
    classes = facts.get("classes") or ()
    if "family_toilet" not in result and (
            category in age_rules.PRESUMED_FAMILY_TOILET
            or (category == "amusement_park" and age_rules.PRESUMED_FAMILY_TOILET_TOURISM_CLASS in classes)):
        result["family_toilet"] = Facility("family_toilet", age_rules.FACILITY_LABELS["family_toilet"], "presumed",
                                           age_rules.PRESUMED_FAMILY_TOILET_NOTE)
    return tuple(result.values())


def facility_score(facilities: Iterable[Facility], band_key: str) -> float:
    weights = age_rules.facility_weights(band_key)
    total = sum(weights.get(f.key, 0.0) * (1.0 if f.status == "yes" else 0.5) for f in facilities)
    return round(min(total, 1.0), 4)


def assess(category: str, setting: str, months: int, facts: Mapping | None = None, *,
           extra_facilities: Iterable[str] = ()) -> Assessment:
    if category not in age_rules.SCORES:
        category = "other"
    band = age.band_for(months)
    band_index = age.BANDS.index(band)
    tags = tags_for(category, setting, months, facts)
    blocking = [t for t in tags if t.level == "block"]
    base = age_rules.score(category, band_index)
    score = 0 if blocking else base
    reason = age_rules.reason(category, band.key)
    if blocking and blocking[0].code == age_rules.VENUE_AGE_LIMIT:
        reason = blocking[0].text
    facilities = facilities_for(category, facts, extra_facilities)
    return Assessment(
        score=score,
        label=age_rules.SCORE_LABELS[score],
        reason=reason,
        category_known=category != "other",
        judgment=category in age_rules.JUDGMENT_CATEGORIES,
        blocked=bool(blocking),
        tags=tags,
        facilities=facilities,
        facility_score=facility_score(facilities, band.key),
    )
