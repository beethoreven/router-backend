"""家人名單、24 小時軌跡與最後連線時間的記憶體副本。

目的是讓熱路徑(每次請求的權限檢查、心跳、讀地圖、讀軌跡)完全不碰資料庫,Neon 才能休眠:
只有「有人移動、送了新的點」與管理員改名單時才會叫醒資料庫。

- **資料庫是唯一的來源,記憶體只是副本。** 名單只會整份從資料庫重新載入(管理員改完先寫資料庫,
  成功後呼叫 reload());位置點先寫進資料庫,成功後才加進記憶體。
- **最後連線時間只在記憶體。** 心跳不寫資料庫;重啟後由每個人最後一個點的時間重建,所以重啟後
  在原地沒動的人會暫時顯示比較舊的時間,等下一次心跳(最多 30 分鐘)就恢復。
- **權限每次請求都查這裡。** 通行證只證明「是誰」;是不是成員、是不是管理員看這份名單。
  移出名單的人,管理員按下的那一刻起就進不來(reload 在同一個請求裡完成)。
- **重新載入時有人正好送來新的點**(管理員改名單、有人登入都會重新載入):讀資料庫的期間存進去的點記在
  _stored_meanwhile,載入完再補上;已經讀到的不重複加。
- **每個人最後的位置一直留著**(last_point),不管多久以前:App 靜止時不送點,待在同一個地方超過
  trail_hours 小時的人,地圖上還是要看得到。軌跡(points)只算 trail_hours 小時內的。
- **重啟後自動重建。** 第一個請求在背景開一條執行緒載入。失敗時第一次等 cache_retry_seconds 秒,
  之後每次加倍,最長 BACKGROUND_RETRY_MAX_SECONDS(30 分鐘):好幾個 App 共用一個行程、保活讓它不休眠,
  資料庫一直連不上(Neon 額度用完、連線字串錯了)時,不能每 30 秒連一次直到下次部署(同 shared.snapshot_cache)。
  還沒載入完成時,請求回 503(暫時無法使用),App 晚點再試;請求端的 ensure_loaded 不受退避影響
  (最多每 5 秒試一次),所以資料庫恢復後下一個請求就會載入,背景執行緒醒來看到已載入就結束。
- 只能一個 worker(router-backend 的規則),記憶體裡的狀態才會一致。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

from shared import timeutil

from . import config, db, versions

log = logging.getLogger(__name__)

REQUEST_RETRY_MIN_SECONDS = 5
BACKGROUND_RETRY_MAX_SECONDS = 30 * 60


class FamilyState:
    def __init__(self):
        self._lock = threading.RLock()
        self._load_lock = threading.Lock()
        self._loader_started = False
        self._last_attempt = 0.0
        self.reset_for_tests()

    def reset_for_tests(self) -> None:
        with self._lock:
            self.loaded = False
            self.members: dict[int, dict] = {}
            self.app_versions: dict[str, dict] = {}
            self._by_sub: dict[str, int] = {}
            self._points: dict[int, list[dict]] = {}
            self._stored_meanwhile: list[tuple[int, list[dict]]] | None = None  # 只有載入中才不是 None
            self._last_seen: dict[int, datetime] = {}
            self._last_app_at: dict[int, datetime] = {}
            self._loader_started = False
            self._last_attempt = 0.0

    # ── 載入 ──

    def _load(self) -> None:
        cfg = config.get()
        since = timeutil.now() - timedelta(hours=cfg.trail_hours)
        with self._lock:
            self._stored_meanwhile = []
        try:
            with db.connection() as conn:
                with conn.cursor() as cur:
                    users = db.all_users(cur)
                    rows = db.recent_points(cur, since, cfg.max_stored_points)
                    app_versions = versions.all_rows(cur)
            points: dict[int, list[dict]] = {}
            for user_id, lat, lng, acc, recorded_at, source in rows:
                points.setdefault(user_id, []).append(
                    {"lat": lat, "lng": lng, "accuracy_m": acc, "recorded_at": recorded_at, "source": source})
            with self._lock:
                self.members = {u["id"]: u for u in users}
                self.app_versions = app_versions
                self._by_sub = {u["google_sub"]: u["id"] for u in users if u["google_sub"]}
                self._points = points
                for user_id, new_points in self._stored_meanwhile:
                    self._merge(user_id, new_points)
                for user_id, pts in points.items():
                    self._bump(self._last_seen, user_id, pts[-1]["recorded_at"])
                    app_pts = [p for p in pts if p["source"] != "web"]
                    if app_pts:
                        self._bump(self._last_app_at, user_id, app_pts[-1]["recorded_at"])
                self.loaded = True
        finally:
            with self._lock:
                self._stored_meanwhile = None

    def reload(self) -> None:
        """從資料庫重新載入(管理員改完名單後呼叫)。失敗就丟出例外,讓那個請求回錯誤。"""
        with self._load_lock:
            self._load()

    def ensure_loaded(self) -> bool:
        """已載入就回 True。還沒的話試一次(最多每 5 秒一次、不排隊等別人載入),成功回 True。"""
        if self.loaded:
            return True
        now = time.monotonic()
        if now - self._last_attempt < REQUEST_RETRY_MIN_SECONDS:
            return False
        if not self._load_lock.acquire(blocking=False):
            return False
        try:
            self._last_attempt = now
            self._load()
            return True
        except Exception as exc:  # noqa: BLE001 — 資料庫還在醒來之類;回 503,晚點再試
            log.warning("[find-my-family] family state failed to load: %s", type(exc).__name__)
            return False
        finally:
            self._load_lock.release()

    def start_background_loader(self) -> None:
        """before_request 用:第一個請求開一條執行緒,載入成功為止。"""
        if self.loaded or self._loader_started:
            return
        with self._lock:
            if self._loader_started:
                return
            self._loader_started = True
        threading.Thread(target=self._retry_until_loaded, name="find-my-family-state", daemon=True).start()

    def _retry_until_loaded(self) -> None:
        delay = max(1, config.get().cache_retry_seconds)
        while not self.loaded:
            with self._load_lock:
                if self.loaded:
                    return
                try:
                    self._load()
                    return
                except Exception as exc:  # noqa: BLE001
                    log.warning("[find-my-family] family state failed to load, retrying in %s s: %s",
                                delay, type(exc).__name__)
            time.sleep(delay)
            delay = min(delay * 2, BACKGROUND_RETRY_MAX_SECONDS)

    # ── 查詢 ──

    def member_by_sub(self, sub: str) -> dict | None:
        with self._lock:
            user_id = self._by_sub.get(sub)
            return self.members.get(user_id) if user_id is not None else None

    def knows_email(self, email: str) -> bool:
        """這個 email 在不在名單上(包含已移出的)。"""
        with self._lock:
            return any(m["email"] == email for m in self.members.values())

    def active_members(self) -> list[dict]:
        with self._lock:
            return [m for m in self.members.values() if m["status"] == "active"]

    def points(self, user_id: int) -> list[dict]:
        """trail_hours 小時內的點。"""
        cutoff = timeutil.now() - timedelta(hours=config.get().trail_hours)
        with self._lock:
            return [p for p in self._points.get(user_id, []) if p["recorded_at"] >= cutoff]

    def last_point(self, user_id: int) -> dict | None:
        """最後的位置,可能是 trail_hours 小時以前的。"""
        with self._lock:
            pts = self._points.get(user_id)
            return pts[-1] if pts else None

    def last_seen(self, user_id: int) -> datetime | None:
        with self._lock:
            return self._last_seen.get(user_id)

    def last_app_at(self, user_id: int) -> datetime | None:
        with self._lock:
            return self._last_app_at.get(user_id)

    # ── 更新(資料庫寫入成功之後) ──

    @staticmethod
    def _bump(table: dict, user_id: int, at: datetime) -> None:
        if table.get(user_id) is None or at > table[user_id]:
            table[user_id] = at

    def seen(self, user_id: int, source: str, at: datetime) -> None:
        """有回報(心跳或位置):更新最後連線時間。"""
        with self._lock:
            self._bump(self._last_seen, user_id, at)
            if source != "web":
                self._bump(self._last_app_at, user_id, at)

    def add_points(self, user_id: int, new_points: list[dict]) -> None:
        with self._lock:
            if self._stored_meanwhile is not None:
                self._stored_meanwhile.append((user_id, new_points))
            self._merge(user_id, new_points)

    def _merge(self, user_id: int, new_points: list[dict]) -> None:
        """同一個點只留一個:剛寫進資料庫的點,可能正好已經由重新載入讀進來了。"""
        cutoff = timeutil.now() - timedelta(hours=config.get().trail_hours)
        merged = {(p["recorded_at"], p["source"]): p for p in self._points.get(user_id, []) + new_points}
        pts = sorted(merged.values(), key=lambda p: p["recorded_at"])
        self._points[user_id] = [p for p in pts if p["recorded_at"] >= cutoff] or pts[-1:]

    def drop_points(self, user_id: int) -> None:
        with self._lock:
            self._points.pop(user_id, None)


family = FamilyState()
