"""排行程的資料結構。時間一律是出遊當天（台北時間）從午夜起的分鐘，int。

節點：0 是家，1..n 是地點（依請求裡的順序）。
交通方式（每一段）：drive、transit（使用者勾的公車／捷運的聯集）、walk（有勾走路，或 1 公里內「步行即可」）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

LIMIT_MINUTES = 240            # 整天交通合計的上限（H2）
DRIVE, TRANSIT, WALK = "drive", "transit", "walk"
LEG_MODES = (DRIVE, TRANSIT, WALK)

# 緩衝（不算進 240 分，SPEC 4.3）
ARRIVE_BUFFER = {DRIVE: 15, WALK: 5}
ARRIVE_BUFFER_BUS = 5
ARRIVE_BUFFER_METRO = 10
METRO_ELEVATOR_MINUTES = 3     # 捷運每次進站、出站、轉乘推車搭電梯
DEPART_BUFFER = 10
FETCH_CAR_BUFFER = 5           # 回到停車處取車
HOME_DRIVE_SLACK = 0.10        # 最後開車回家那一段多留 10%（緩衝，不算進 240 分）
HOME_ARRIVE_BUFFER = 0         # 到家不需要緩衝

HOME = 0


@dataclass(frozen=True)
class Stop:
    """一個要去的地點（只在這個請求裡用；Google 的內容不保存）。"""

    index: int                         # 節點編號（1..n）
    key: str                           # od:<id> 或 g:<place_id>
    name: str
    lat: float
    lng: float
    category: str
    category_label: str
    setting: str                       # indoor / outdoor / mixed
    stay: int                          # 想停留多久
    min_stay: int                      # 最短停留（想停留的 50%）
    required: bool = True
    spans: tuple[tuple[int, int], ...] = ()    # 當天的營業時段；空的 = 當天不開
    last_entry: int | None = None
    hours_source: str = ""             # current / regular / open_data / assumed
    closed_reason: str = ""            # 當天休館的原因（空字串 = 有開）
    booked: tuple[int, int] | None = None      # 已預約的場次
    nursing_room: bool = False
    google_place_id: str | None = None
    google_content: bool = False
    maps_url: str = ""
    address: str = ""

    @property
    def open_today(self) -> bool:
        return not self.closed_reason and bool(self.spans)


@dataclass(frozen=True)
class Routine:
    months: int
    wake: int = 7 * 60
    bedtime: int = 20 * 60 + 30
    earliest_depart: int = 8 * 60 + 30
    latest_home: int = 20 * 60
    naps: tuple[tuple[int, int], ...] | None = None    # 手動填的小睡時段；None = 依月齡自動
    feeding: str = "formula"           # breast / formula / mixed / none
    feed_interval: int | None = 210    # 餵奶間隔（分）；None = 不排餵奶
    stroller_flat: bool = True


@dataclass(frozen=True)
class LegTime:
    minutes: int
    meters: int


@dataclass
class TravelTable:
    """{(交通方式, 起點節點, 終點節點): LegTime}，加上使用者勾的交通方式。"""

    modes: tuple[str, ...]                                     # 使用者勾的：drive / bus / metro / walk
    legs: dict[tuple[str, int, int], LegTime] = field(default_factory=dict)
    banned: set[tuple[str, int, int]] = field(default_factory=set)   # 逐段驗證後確定不能用的
    # 大眾運輸在某個出發分鐘找不到只用所選方式的路線：(交通方式, 起點, 終點, 出發分鐘)；只有那個時間不能用
    banned_at: set[tuple[str, int, int, int]] = field(default_factory=set)
    # 大眾運輸那一段的捷運電梯時間（每次進站、轉乘、出站 3 分）。驗證後依實際搭了幾段捷運寫進來；
    # 還沒驗證的段落，有勾捷運就先估一進一出 6 分。
    metro_extra: dict[tuple[int, int], int] = field(default_factory=dict)

    def get(self, mode: str, a: int, b: int) -> LegTime | None:
        if (mode, a, b) in self.banned:
            return None
        return self.legs.get((mode, a, b))

    @property
    def drive(self) -> bool:
        return "drive" in self.modes

    @property
    def transit(self) -> bool:
        return "bus" in self.modes or "metro" in self.modes

    def walk_allowed(self, leg: LegTime) -> bool:
        from .. import modes as modes_mod
        return "walk" in self.modes or leg.meters <= modes_mod.WALK_WITHOUT_MODE_METERS

    def non_drive(self, a: int, b: int) -> list[tuple[str, LegTime]]:
        """不開車從 a 到 b 的選項（只有勾選的方式，加上 1 公里內步行即可）。"""
        found = []
        if self.transit:
            leg = self.get(TRANSIT, a, b)
            if leg is not None:
                found.append((TRANSIT, leg))
        leg = self.get(WALK, a, b)
        if leg is not None and self.walk_allowed(leg):
            found.append((WALK, leg))
        return found

    def drive_leg(self, a: int, b: int) -> LegTime | None:
        return self.get(DRIVE, a, b) if self.drive else None

    def transit_arrive_buffer(self, a: int, b: int) -> int:
        if "metro" not in self.modes:
            return ARRIVE_BUFFER_BUS
        extra = self.metro_extra.get((a, b), 2 * METRO_ELEVATOR_MINUTES)
        return (ARRIVE_BUFFER_METRO if extra else ARRIVE_BUFFER_BUS) + extra


@dataclass(frozen=True)
class Segment:
    """一段實際移動：一種交通方式、從哪個節點到哪個節點。"""

    mode: str
    frm: int
    to: int
    minutes: int
    meters: int
    walkable: bool = False      # 沒勾走路、1 公里內步行即可


@dataclass(slots=True)
class Visit:
    stop: int
    arrive: int          # 抵達（下車、停好車那一刻）
    ready: int           # 抵達緩衝之後
    enter: int           # 入場（等開門、等場次之後）
    leave: int           # 離開場館（停留結束）
    depart: int          # 離開緩衝之後，開始下一段
    stay: int
    wait: int


@dataclass(slots=True)
class Leg:
    """兩個停留點之間（含回去取車那一小段）。"""

    frm: int
    to: int
    segments: tuple[Segment, ...]
    depart: int
    arrive: int
    home_slack: int = 0      # 最後開車回家多留的緩衝（已含在 arrive 裡）

    def timed(self) -> list[tuple[Segment, int]]:
        """每一小段和它的出發時間：回去取車時，非開車那段和開車之間有 5 分取車緩衝。"""
        out, t = [], self.depart
        for i, seg in enumerate(self.segments):
            if i and seg.mode == DRIVE and self.segments[i - 1].mode != DRIVE:
                t += FETCH_CAR_BUFFER
            out.append((seg, t))
            t += seg.minutes
        return out

    @property
    def minutes(self) -> int:
        return sum(s.minutes for s in self.segments)

    @property
    def modes(self) -> tuple[str, ...]:
        return tuple(s.mode for s in self.segments)


@dataclass
class Plan:
    order: tuple[int, ...]
    depart: int
    legs: list[Leg]
    visits: list[Visit]
    home: int
    travel: int
    wait: int
    shortfall: int
    score: float = 0.0
    routine: list[dict] = field(default_factory=list)
    penalties: dict[str, float] = field(default_factory=dict)

    def choices(self) -> list[list[str]]:
        """每一段用的交通方式（存行程用；回去取車那一段是 [非開車, "drive"]）。"""
        return [list(leg.modes) for leg in self.legs]
