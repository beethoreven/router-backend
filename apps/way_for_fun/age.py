"""寶寶的年齡：內部一律用整數月，範圍 0–83（0 個月到 6 歲 11 個月，年齡規則有研究依據的範圍）。

前端讓使用者選「月」或「歲」，歲換成 floor(歲 × 12) 個月（偏保守），送到後端的一律是月。
年齡段 A–G 的依據見 docs/SPEC_DRAFT.md 3.1。
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_MONTHS = 83


@dataclass(frozen=True)
class Band:
    key: str
    first_month: int
    last_month: int
    label: str


BANDS = (
    Band("A", 0, 3, "0–3 個月"),
    Band("B", 4, 5, "4–5 個月"),
    Band("C", 6, 11, "6–11 個月"),
    Band("D", 12, 23, "1 歲（12–23 個月）"),
    Band("E", 24, 35, "2 歲（24–35 個月）"),
    Band("F", 36, 59, "3–4 歲"),
    Band("G", 60, 83, "5–6 歲"),
)
BAND_KEYS = "".join(b.key for b in BANDS)


def valid_months(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_MONTHS


def band_for(months: int) -> Band:
    if not valid_months(months):
        raise ValueError(f"age must be 0–{MAX_MONTHS} months")
    return next(b for b in BANDS if b.first_month <= months <= b.last_month)


def describe(months: int) -> str:
    """給人看的年齡：「6 個月」「1 歲」「2 歲 3 個月」。"""
    years, rest = divmod(months, 12)
    if years == 0:
        return f"{rest} 個月"
    return f"{years} 歲" if rest == 0 else f"{years} 歲 {rest} 個月"


def public_list() -> list[dict]:
    return [{"key": b.key, "label": b.label, "first_month": b.first_month, "last_month": b.last_month}
            for b in BANDS]
