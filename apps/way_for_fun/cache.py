"""地點資料的記憶體快取：推薦與排行程只讀這裡，使用者操作時完全不碰資料庫（Neon 可以一直睡）。

怎麼載入、重試由 shared.snapshot_cache 處理（資料庫是唯一的來源，記憶體只是副本）；這裡只決定
裝什麼：
- 地點：只裝推薦用得到的欄位，排除停用的（active=false）和分類判定不適合親子的（family_place=false）。
  description 這種長文字只給離線分類用，不進快取。
- 假日：從昨天起往後約 400 天（排行程最遠查到今天加 100 天）。
- 每個來源最後一次成功匯入的時間（資料來源頁顯示用）。

★ 每天第一個請求會在背景重新載入一次（refresh_if_stale），舊的快照照常服務，所以本機跑完匯入 CLI
  之後，正式環境不用重啟，最慢隔天就拿到新資料。
★ 地點不到一萬筆，半徑查詢直接逐筆比對（先用方框粗篩），不需要空間索引。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from types import MappingProxyType
from typing import Mapping

from shared import timeutil
from shared.snapshot_cache import SnapshotCache

from . import config, db, geo

log = logging.getLogger(__name__)

HOLIDAY_DAYS_AHEAD = 400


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


def _read_from_db() -> dict:
    today = timeutil.taipei_today()
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, source, name, address, county, district, lat, lng, category, setting,
                          facts, website, phone
                     FROM places
                    WHERE active AND family_place IS DISTINCT FROM false
                    ORDER BY id""")
            places = tuple(
                Place(id=r[0], source=r[1], name=r[2], address=r[3], county=r[4], district=r[5],
                      lat=r[6], lng=r[7], category=r[8], setting=r[9], facts=_freeze(r[10] or {}),
                      website=r[11], phone=r[12])
                for r in cur.fetchall())
            cur.execute("SELECT date, is_holiday, note FROM holidays WHERE date BETWEEN %s AND %s",
                        (today - timedelta(days=1), today + timedelta(days=HOLIDAY_DAYS_AHEAD)))
            holidays = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            cur.execute("SELECT DISTINCT EXTRACT(YEAR FROM date)::int FROM holidays")
            holiday_years = frozenset(r[0] for r in cur.fetchall())
            cur.execute(
                """SELECT source, max(finished_at) FROM import_runs
                    WHERE status IN ('ok', 'unchanged') GROUP BY source""")
            imports = {r[0]: r[1].isoformat() for r in cur.fetchall() if r[1] is not None}
    return {
        "places": places,
        "by_id": MappingProxyType({p.id: p for p in places}),
        "holidays": MappingProxyType(holidays),
        "holiday_years": holiday_years,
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
    """那天是不是放假日（含週末，扣掉補班日）。辦公日曆表沒有那一年時回 None（不知道）。"""
    entry = snapshot["holidays"].get(day)
    if entry is not None:
        return entry[0]
    if day.year not in snapshot["holiday_years"]:
        return None
    return day.weekday() >= 5


def reset_for_tests() -> None:
    global _last_refresh_attempt
    public.reset_for_tests()
    _last_refresh_attempt = 0.0
