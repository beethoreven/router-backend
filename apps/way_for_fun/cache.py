"""地點資料的記憶體快取：推薦與排行程只讀這裡，使用者操作時完全不碰資料庫（Neon 可以一直睡）。

怎麼載入、重試由 shared.snapshot_cache 處理（資料庫是唯一的來源，記憶體只是副本）；這裡只決定
裝什麼：
- 地點：只裝推薦用得到的欄位，排除停用的（active=false）和分類判定不適合親子的（family_place=false）。
  有 LLM 分類（place_classifications）而且原文沒變過的，套上驗證過的類別、室內戶外、設施與年齡限制
  （classification.apply）。description 這種長文字只給離線分類用，不進快取。
- 假日：從昨天起往後約 400 天（排行程最遠查到今天加 100 天）。
- 每個來源最後一次成功匯入的時間（資料來源頁顯示用）。

★ 每天第一個請求會在背景重新載入一次（refresh_if_stale），舊的快照照常服務，所以本機跑完匯入 CLI
  之後，正式環境不用重啟，最慢隔天就拿到新資料。
★ 地點不到一萬筆，半徑查詢直接逐筆比對（先用方框粗篩），不需要空間索引。
★ 同一個地方常在不同來源（或同一個來源）各有一筆（觀光署的「台北植物園」與文化部的「臺北植物園」）。
  載入時合併成一筆（dedupe）：300 公尺內，名稱拿掉縣市與括號後相同；或名稱相近、而且地址或電話相同。
  只是名稱相近的不合併，那常是同一個園區裡不同的館（臺博館本館與古生物館）；每一筆也只併進一筆，
  不會透過「大溪木藝生態博物館」這種總稱把整個園區串成一個。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from types import MappingProxyType
from typing import Mapping

from shared import timeutil
from shared.snapshot_cache import SnapshotCache

from . import classification, config, db, geo, names

log = logging.getLogger(__name__)

HOLIDAY_DAYS_AHEAD = 400
DUPLICATE_METERS = 300
_GRID_DEGREES = 0.003          # 合併時的格子：緯度 0.003 度約 333 公尺，比 DUPLICATE_METERS 大


@dataclass(frozen=True, slots=True)
class Place:
    """快取裡的一個地點（政府開放資料）。facts 的格式見 importers/common.py。"""

    id: int
    source: str
    name: str
    address: str
    county: str
    district: str
    lat: float | None
    lng: float | None
    category: str
    setting: str
    facts: Mapping = field(default_factory=lambda: MappingProxyType({}))
    website: str = ""
    phone: str = ""
    also: tuple = ()               # 合併掉的其他筆的出處：((source, dataset), ...)，地點卡列資料來源用

    @property
    def key(self) -> str:
        """前端與排行程用的地點代號：開放資料是 od:<id>，Google 的地點是 g:<place_id>。"""
        return f"od:{self.id}"


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def _address_key(address: str) -> str:
    return re.sub(r"^\d{3,6}", "", names.normalize_name(address))


def _phone_key(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return digits[-8:] if len(digits) >= 7 else ""


def _same_place(a: Place, b: Place) -> bool:
    if names.name_key(a.name) == names.name_key(b.name):
        return True
    if not names.similar_names(a.name, b.name):
        return False
    address = _address_key(a.address)
    phone = _phone_key(a.phone)
    return bool(address and address == _address_key(b.address)) or bool(phone and phone == _phone_key(b.phone))


def _richness(p: Place) -> tuple:
    """合併時留哪一筆：有營業時間、資料欄位多、類別明確的優先；都一樣就留 id 小的。"""
    return (p.facts.get("hours") is not None, len(p.facts), p.category != "other", -p.id)


def dedupe(places: tuple[Place, ...]) -> tuple[tuple[Place, ...], dict[int, Place]]:
    """同一個地方只留一筆。回傳（留下的地點，原 id → 留下的地點），讓存下來的舊 id 還找得到。

    從資料最完整的開始，每一筆只併進一筆留下來的地點，不會一路串下去：「大溪木藝生態博物館」這種
    總稱跟園區裡每個館的名稱都相近，串下去會把武德殿、壹號館…全部併成一個。
    """
    order = sorted(range(len(places)), key=lambda i: _richness(places[i]), reverse=True)
    rank = {i: r for r, i in enumerate(order)}
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    keeper_of: dict[int, int] = {}
    also: dict[int, list] = defaultdict(list)
    for i in order:
        p = places[i]
        if p.lat is None or p.lng is None:
            keeper_of[i] = i
            continue
        cell = (int(p.lat // _GRID_DEGREES), int(p.lng // _GRID_DEGREES))
        matches = [j for dx in (-1, 0, 1) for dy in (-1, 0, 1) for j in grid.get((cell[0] + dx, cell[1] + dy), ())
                   if geo.distance_m(p.lat, p.lng, places[j].lat, places[j].lng) <= DUPLICATE_METERS
                   and _same_place(p, places[j])]
        if matches:
            keeper = min(matches, key=rank.__getitem__)
            keeper_of[i] = keeper
            also[keeper].append((p.source, str(p.facts.get("dataset") or "")))
        else:
            keeper_of[i] = i
            grid[cell].append(i)
    kept: dict[int, Place] = {
        i: replace(places[i], also=tuple(dict.fromkeys(also[i]))) if also.get(i) else places[i]
        for i in range(len(places)) if keeper_of[i] == i}
    return (tuple(kept[i] for i in sorted(kept)),
            {places[i].id: kept[keeper_of[i]] for i in range(len(places))})


def _place(r) -> Place:
    category, setting, facts = classification.apply(r[8], r[9], r[10] or {}, r[13])
    return Place(id=r[0], source=r[1], name=r[2], address=r[3], county=r[4], district=r[5], lat=r[6],
                 lng=r[7], category=category, setting=setting, facts=_freeze(facts), website=r[11], phone=r[12])


def _read_from_db() -> dict:
    today = timeutil.taipei_today()
    with db.connection() as conn:
        with conn.cursor() as cur:
            # ★ 三句 SELECT 要看到同一個時間點的資料：匯入剛好在中間 commit 時，地點和匯入時間才不會對不上。
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            # 每個地點取最新一筆「內容沒變過」的 LLM 分類（classification.py）；原文改過就退回規則的結果。
            # 現在這一版 prompt 的結果優先：晚收回來的舊版 batch 不會蓋掉新版的分類。
            # 模型拒答、被截斷、JSON 壞掉的那幾筆不算：不能蓋掉同一段原文之前成功的分類。
            # 規則確定不是出遊地點的（family_place=false，例如觀光署的交通場站、溫泉），模型說是也不放回來；
            # 模型很有把握說不是的，也排除。
            cur.execute(
                """SELECT p.id, p.source, p.name, p.address, p.county, p.district, p.lat, p.lng, p.category,
                          p.setting, p.facts, p.website, p.phone, c.verified
                     FROM places p
                     LEFT JOIN LATERAL (
                          SELECT pc.verified FROM place_classifications pc
                           WHERE pc.place_id = p.id AND pc.content_sha256 = p.content_sha256
                             AND NOT (pc.verified ? 'unknown_reason')
                           ORDER BY (pc.prompt_version = %s) DESC, pc.created_at DESC LIMIT 1) c ON true
                    WHERE p.active
                      AND p.family_place IS DISTINCT FROM false
                      AND (c.verified ->> 'family_place')::boolean IS DISTINCT FROM false
                    ORDER BY p.id""", (classification.PROMPT_VERSION,))
            places = tuple(_place(r) for r in cur.fetchall())
            places, by_id = dedupe(places)
            cur.execute("SELECT date, is_holiday, note FROM holidays WHERE date BETWEEN %s AND %s",
                        (today - timedelta(days=1), today + timedelta(days=HOLIDAY_DAYS_AHEAD)))
            holidays = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            cur.execute(
                """SELECT source, max(finished_at) FROM import_runs
                    WHERE status IN ('ok', 'unchanged') GROUP BY source""")
            imports = {r[0]: r[1].isoformat() for r in cur.fetchall() if r[1] is not None}
    return {
        "places": places,
        "by_id": MappingProxyType(by_id),
        "holidays": MappingProxyType(holidays),
        "imports": MappingProxyType(imports),
        "loaded_at": timeutil.now().isoformat(),
        "day": today,
    }


public = SnapshotCache(
    config.APP_NAME,
    load=_read_from_db,
    retry_seconds=lambda: config.get().cache_retry_seconds,
    enabled=lambda: bool(config.get().database_url),
)

_refresh_lock = threading.Lock()
_last_refresh_attempt = 0.0


def refresh_if_stale() -> None:
    """給 before_request 用：快照是台北時間昨天（或更早）載入的，就在背景重新載入一次。

    不等結果、不擋請求；失敗時舊快照照常服務，隔 cache_retry_seconds 秒後的下一個請求再試。
    """
    global _last_refresh_attempt
    snap = public.snapshot()
    if snap is None or snap["day"] >= timeutil.taipei_today():
        return
    now = time.monotonic()
    if now - _last_refresh_attempt < config.get().cache_retry_seconds:
        return
    if not _refresh_lock.acquire(blocking=False):
        return
    _last_refresh_attempt = now
    threading.Thread(target=_refresh, name="way-for-fun-daily-reload", daemon=True).start()


def _refresh() -> None:
    try:
        public.reload()
    except Exception as exc:  # noqa: BLE001 — 失敗只代表今天先用舊資料
        log.warning("[way-for-fun] daily cache reload failed: %s", type(exc).__name__)
    finally:
        _refresh_lock.release()


def warm_up() -> None:
    """before_request：第一次就開始背景載入；之後每天第一個請求在背景重新載入。"""
    public.start_background_loader()
    refresh_if_stale()


def nearby(snapshot: dict, lat: float, lng: float, radius_m: float) -> list[tuple[Place, float]]:
    """半徑內有座標的地點，附上直線距離（公尺），由近到遠。"""
    lat_min, lat_max, lng_min, lng_max = geo.box(lat, lng, radius_m)
    found = []
    for p in snapshot["places"]:
        if p.lat is None or p.lng is None:
            continue
        if not (lat_min <= p.lat <= lat_max and lng_min <= p.lng <= lng_max):
            continue
        d = geo.distance_m(lat, lng, p.lat, p.lng)
        if d <= radius_m:
            found.append((p, d))
    found.sort(key=lambda item: item[1])
    return found


def status() -> dict:
    snap = public.snapshot()
    if snap is None:
        return {"loaded": False, "loaded_at": None, "places": 0, "imports": {}}
    return {"loaded": True, "loaded_at": snap["loaded_at"], "places": len(snap["places"]),
            "imports": dict(snap["imports"])}


def is_holiday(snapshot: dict, day: date) -> bool | None:
    """那天是不是放假日（含週末，扣掉補班日）。

    辦公日曆表列了整年的每一天，所以查不到就是那一年還沒匯入（或不在快取的日期範圍），回 None。
    """
    entry = snapshot["holidays"].get(day)
    return entry[0] if entry is not None else None


def is_public_holiday(snapshot: dict, day: date) -> bool | None:
    """政府公告的放假日（國定假日、補假、調整放假）。「國定假日休館」看的是這個。

    辦公日曆表把一般的週六日也標成放假、但備註是空的；那種日子不算，不然每個週末都會被當成休館。
    查不到（還沒匯入）回 None。
    """
    entry = snapshot["holidays"].get(day)
    if entry is None:
        return None
    holiday, note = entry
    return bool(holiday) and (day.weekday() < 5 or bool(note))


def reset_for_tests() -> None:
    global _last_refresh_attempt
    public.reset_for_tests()
    _last_refresh_attempt = 0.0
