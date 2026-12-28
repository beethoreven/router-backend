"""Google 的每月上限：每個計費項目（SKU）一個月最多用到免費額度的 90%，超過就不再呼叫。

為什麼要有這一層：Google 的配額只有「每天」和「每分鐘」，沒有「每個月」。每日配額要夠一天出門用
（20 次），最壞的月費就是它的 30 倍。這裡讓經過本站的請求一個月最多用到免費額度，不會產生費用
（使用者的決定：每個月 $0）。金鑰外流則由 Google Cloud 上的 IP 限制和每日配額擋。

- 計數依 Google 的帳單月份（太平洋時間）。每個 SKU 的單位：Route Matrix 是元素數，其他是呼叫次數。
- 送出前先預留（reserve），Google 回 200 就算用掉；回答失敗就還回去。送出去卻沒有等到回答的（逾時、
  斷線）不知道 Google 有沒有計費，也算用掉（google_maps/client.py）。預留在鎖裡做，同時進來的請求
  不會一起超過上限。
- 計數存在資料庫（google_usage），重新部署不會歸零。程序裡只在記憶體累加，每個請求結束後由背景
  執行緒寫回（flush），不讓回應等資料庫。寫回失敗的留著，下次一起寫。
- ★ 這個月的數字還沒從資料庫讀到時一律不呼叫（fail closed）：寧可暫時不能用，也不要在不知道用了
  多少的情況下花錢。
- 帳單帳戶底下的其他專案也用 Google Maps 時，免費額度是共用的；這裡只算得到本專案自己的用量，
  所以只用到 90%。
"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from shared import timeutil

from . import db

log = logging.getLogger(__name__)

BILLING_TZ = ZoneInfo("America/Los_Angeles")
SHARE = 0.9

# 每月免費額度（docs/SPEC_DRAFT.md 2.6）。
FREE = {
    "nearby_pro": 5_000,
    "text_pro": 5_000,
    "details_enterprise": 1_000,
    "details_essentials": 10_000,
    "autocomplete": 10_000,
    "matrix_elements": 10_000,
    "routes_essentials": 10_000,
    "routes_pro": 5_000,
}
LIMITS = {sku: int(n * SHARE) for sku, n in FREE.items()}

# 一個請求最多用掉多少（推薦、排行程的上限見 recommend.py、planner/）。剩下的不夠一個請求時，
# 先在 routes.py 擋下來，回清楚的訊息，而不是排到一半才用完。
PER_REQUEST = {
    "recommend": {"nearby_pro": 2, "text_pro": 1, "matrix_elements": 120, "routes_essentials": 10},
    "plan": {"details_enterprise": 6, "matrix_elements": 196, "routes_essentials": 30, "routes_pro": 30},
    "autocomplete": {"autocomplete": 1},
    "resolve": {"details_essentials": 1},
}


class MonthlyLimit(Exception):
    """這個月的額度用完了，或還不知道用了多少（資料庫讀不到）。"""


def billing_month(now: datetime | None = None) -> date:
    now = now or datetime.now(BILLING_TZ)
    local = now.astimezone(BILLING_TZ)
    return date(local.year, local.month, 1)


def resets_at(month: date) -> datetime:
    """下一個帳單月份開始的台北時間。太平洋時間 1 日零點，在台灣是同一天的下午四點（美國夏令時間是三點）。"""
    first = (month + timedelta(days=31)).replace(day=1)
    return datetime(first.year, first.month, 1, tzinfo=BILLING_TZ).astimezone(timeutil.TAIPEI)


class Budget:
    def __init__(self, *, month=billing_month, load=None, save=None):
        self._month_fn = month
        self._load_fn = load or _load
        self._save_fn = save or _save
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self.month: date | None = None
        self.used: dict[str, int] = {}       # 這個月已確定用掉的（含還沒寫回的）
        self.reserved: dict[str, int] = {}   # 已送出、還沒回來的
        self.unsaved: dict[str, int] = {}    # 還沒寫回資料庫的

    def _ensure_month(self) -> None:
        """呼叫時要拿著 _lock。換月或第一次用時從資料庫讀這個月的數字。"""
        month = self._month_fn()
        if self.month == month:
            return
        try:
            used = self._load_fn(month)
        except Exception as exc:
            log.warning("[way-for-fun] google budget load failed: %s", type(exc).__name__)
            raise MonthlyLimit("unknown") from None
        self.month = month
        self.used = dict(used)
        self.reserved = {}
        self.unsaved = {}

    def resets_at(self) -> datetime:
        return resets_at(self._month_fn())

    def remaining(self, sku: str) -> int:
        with self._lock:
            self._ensure_month()
            return LIMITS[sku] - self.used.get(sku, 0) - self.reserved.get(sku, 0)

    def check(self, kind: str) -> None:
        """剩下的不夠一個這種請求就丟 MonthlyLimit。"""
        with self._lock:
            self._ensure_month()
            for sku, need in PER_REQUEST[kind].items():
                if LIMITS[sku] - self.used.get(sku, 0) - self.reserved.get(sku, 0) < need:
                    raise MonthlyLimit(sku)

    def reserve(self, sku: str, units: int) -> date:
        """送出前預留。不夠就丟 MonthlyLimit。回傳預留在哪個月（結算時用）。"""
        with self._lock:
            self._ensure_month()
            if LIMITS[sku] - self.used.get(sku, 0) - self.reserved.get(sku, 0) < units:
                raise MonthlyLimit(sku)
            self.reserved[sku] = self.reserved.get(sku, 0) + units
            return self.month

    def settle(self, month: date, sku: str, units: int, *, billed: bool) -> None:
        """呼叫結束：billed 才算用掉，否則把預留還回去。換月了就不再動這個月的數字。"""
        with self._lock:
            if month != self.month:
                return
            self.reserved[sku] = max(0, self.reserved.get(sku, 0) - units)
            if billed:
                self.used[sku] = self.used.get(sku, 0) + units
                self.unsaved[sku] = self.unsaved.get(sku, 0) + units

    def flush(self) -> None:
        """把還沒寫回的數字寫進資料庫。失敗就留著下次寫。

        ★ 一次只有一個在寫。寫的時候別的請求也結束了，它的 flush 會直接放棄，所以放開鎖之後要再看一次有沒有
          新的：不看的話，那些數字要等到下一個請求才寫，程序在那之前重新啟動就不見了。"""
        while self._flush_lock.acquire(blocking=False):
            try:
                saved = self._write_unsaved()
            finally:
                self._flush_lock.release()
            with self._lock:
                if not saved or not self.unsaved:
                    return

    def _write_unsaved(self) -> bool:
        """寫一次。寫失敗回 False，數字留著下次寫。"""
        with self._lock:
            month, pending = self.month, dict(self.unsaved)
            self.unsaved = {}
        if not pending or month is None:
            return True
        try:
            self._save_fn(month, pending)
        except Exception as exc:
            log.warning("[way-for-fun] google budget save failed: %s", type(exc).__name__)
            with self._lock:
                if self.month == month:
                    for sku, n in pending.items():
                        self.unsaved[sku] = self.unsaved.get(sku, 0) + n
            return False
        return True

    def flush_in_background(self) -> None:
        with self._lock:
            if not self.unsaved:
                return
        threading.Thread(target=self.flush, name="way-for-fun-budget", daemon=True).start()


def _load(month: date) -> dict[str, int]:
    with db.connection() as conn:
        rows = conn.execute("SELECT sku, units FROM google_usage WHERE month = %s", (month,)).fetchall()
    return {sku: units for sku, units in rows}


def _save(month: date, pending: dict[str, int]) -> None:
    with db.connection() as conn:
        for sku, units in pending.items():
            conn.execute(
                """INSERT INTO google_usage (month, sku, units) VALUES (%s, %s, %s)
                   ON CONFLICT (month, sku) DO UPDATE SET units = google_usage.units + EXCLUDED.units""",
                (month, sku, units))


budget = Budget()


def reset_for_tests(*, loaded: bool = True) -> None:
    """測試用：loaded=True 時當作這個月從零開始，不碰資料庫。"""
    global budget
    if loaded:
        budget = Budget(load=lambda month: {}, save=lambda month, pending: None)
    else:
        budget = Budget()
