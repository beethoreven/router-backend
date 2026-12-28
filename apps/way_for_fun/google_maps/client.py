"""呼叫 Google 的共用部分：金鑰、field mask、逾時、錯誤、同時送出好幾個呼叫。

- 金鑰放在 X-Goog-Api-Key 標頭，不放網址（網址可能進 log）。
- 每次都帶 field mask：它決定計費的 SKU，也避免拿到用不到的資料。
- 每個呼叫都有逾時；一個推薦或排行程請求的所有呼叫共用一個 Deadline（config.request_deadline_seconds），
  不會讓 router 共用的 16 條執行緒被 Google 卡住。
- User-Agent 用 requests 的預設值，不帶專案名稱。
- 出錯一律丟 GoogleError；log 只記哪支 API、HTTP 狀態碼和 Google 的錯誤代碼，
  不記回應內容（可能有地點資料）、請求內容（有使用者的座標）或金鑰。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Callable, TypeVar
from urllib.parse import urlparse

import requests
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from .. import config, google_budget

log = logging.getLogger(__name__)

T = TypeVar("T")

# 剩不到這麼多秒就不再送新的呼叫。
MIN_SECONDS = 0.5
MAX_PARALLEL = 6
LANGUAGE = "zh-TW"
REGION = "tw"


class GoogleError(Exception):
    """kind：timeout / network / http / bad_response / deadline / monthly_limit（google_budget.py）。"""

    def __init__(self, kind: str, status: int | None = None, google_status: str = ""):
        super().__init__(" ".join(str(x) for x in (kind, status, google_status) if x))
        self.kind = kind
        self.status = status
        self.google_status = google_status


class Deadline:
    """一個請求的所有 Google 呼叫共用的時限，也記下這個請求已經有幾個呼叫被 Google 計費。

    billed：Google 回了 200、或送出去卻沒有等到回答的呼叫數（明白回答失敗的不計費）。routes.py 用它決定
    出錯時要不要把每日額度還回去：可能已經花了 Google 的錢就不還，不然出錯的請求可以無限次花錢。
    ★ 請求結束（回應或出錯）時一定要 close()：時間到只是不等了，排在共用執行緒池裡、還沒開始的呼叫
      仍會被執行。close() 之後 call() 一律不送；close() 當下還在路上的呼叫算「可能已計費」，不還額度。"""

    def __init__(self, seconds: float):
        self._end = time.monotonic() + seconds
        self._lock = threading.Lock()
        self.billed = 0
        self._in_flight = 0
        self._closed = False

    def remaining(self) -> float:
        return self._end - time.monotonic()

    def count_billed(self) -> None:
        with self._lock:
            self.billed += 1

    def start_call(self) -> None:
        """送出前登記。請求已經結束就丟 GoogleError("deadline")，不送。"""
        with self._lock:
            if self._closed:
                raise GoogleError("deadline")
            self._in_flight += 1

    def end_call(self, *, billed: bool) -> None:
        with self._lock:
            self._in_flight -= 1
            if billed:
                self.billed += 1

    def close(self) -> bool:
        """請求結束：之後不再送任何呼叫。回傳「確定沒有讓 Google 計費」（可以還額度）。"""
        with self._lock:
            self._closed = True
            return self.billed == 0 and self._in_flight == 0


_local = threading.local()


def _session() -> requests.Session:
    session = getattr(_local, "session", None)
    if session is None:
        session = _local.session = requests.Session()
    return session


def send(method: str, url: str, *, headers: dict, body: dict | None, params: dict | None,
         timeout: float) -> tuple[int, object]:
    """真正送出 HTTP 的地方（測試換成假的）。回 (狀態碼, 解析後的 JSON；不是 JSON 時是 None)。"""
    resp = _session().request(method, url, headers=headers, json=body, params=params,
                              timeout=(min(5.0, timeout), timeout))
    try:
        data = resp.json()
    except ValueError:
        data = None
    return resp.status_code, data


def _api_name(url: str) -> str:
    path = urlparse(url).path
    return path.rsplit("/", 1)[-1] if ":" in path else "places/{id}"


def billing_unit(url: str, field_mask: str, body: dict | None) -> tuple[str | None, int]:
    """這個呼叫算哪個計費項目、幾個單位（google_budget.py）。不計費的回 (None, 0)。
    ★ 新增或改了呼叫（網址、field mask、routingPreference）要一起改這裡，測試會檢查每個呼叫都有對應。"""
    path = urlparse(url).path
    if path.endswith(":searchNearby"):
        return "nearby_pro", 1
    if path.endswith(":searchText"):
        return (None, 0) if field_mask == "places.id" else ("text_pro", 1)   # IDs Only 免費
    if path.endswith(":autocomplete"):
        return "autocomplete", 1
    if path.endswith(":computeRouteMatrix"):
        body = body or {}
        return "matrix_elements", max(1, len(body.get("origins", ())) * len(body.get("destinations", ())))
    if path.endswith(":computeRoutes"):
        return ("routes_pro" if (body or {}).get("routingPreference") == "TRAFFIC_AWARE"
                else "routes_essentials"), 1
    if path.startswith("/v1/places/"):
        hours = "OpeningHours" in field_mask
        return ("details_enterprise" if hours else "details_essentials"), 1
    raise ValueError(f"unknown Google API: {path}")


def _never_sent(exc: requests.RequestException) -> bool:
    """連線沒有建立起來，請求確定沒有送到 Google。其他的（等不到回答、中途斷線）不知道有沒有計費。"""
    if isinstance(exc, (requests.ConnectTimeout, requests.exceptions.SSLError)):
        return True
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(reason, (NewConnectionError, ConnectTimeoutError))


def call(method: str, url: str, *, field_mask: str, deadline: Deadline, body: dict | None = None,
         params: dict | None = None):
    remaining = deadline.remaining()
    if remaining < MIN_SECONDS:
        raise GoogleError("deadline")
    cfg = config.get()
    headers = {"X-Goog-Api-Key": cfg.google_maps_api_key, "X-Goog-FieldMask": field_mask}
    if body is not None:
        headers["Content-Type"] = "application/json"
    sku, units = billing_unit(url, field_mask, body)
    month = None
    if sku is not None:
        try:
            month = google_budget.budget.reserve(sku, units)
        except google_budget.MonthlyLimit:
            raise GoogleError("monthly_limit") from None
    try:
        deadline.start_call()
    except GoogleError:
        if sku is not None:
            google_budget.budget.settle(month, sku, units, billed=False)
        raise
    billed = False
    try:
        status, data = send(method, url, headers=headers, body=body, params=params,
                            timeout=min(float(cfg.google_timeout_seconds), remaining))
        billed = status == 200
    except requests.RequestException as exc:
        # ★ 沒有等到回答，不代表 Google 沒有計費：確定沒送出去的才不算。寧可少用一點，也不要超過免費額度。
        billed = not _never_sent(exc)
        timed_out = isinstance(exc, requests.Timeout)
        log.warning("[way-for-fun] Google %s %s", _api_name(url),
                    "timed out" if timed_out else f"failed: {type(exc).__name__}")
        raise GoogleError("timeout" if timed_out else "network") from None
    finally:
        deadline.end_call(billed=billed)
        if sku is not None:
            google_budget.budget.settle(month, sku, units, billed=billed)
    if status != 200:
        google_status = ""
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            google_status = str(data["error"].get("status", ""))[:40]
        log.warning("[way-for-fun] Google %s answered %s %s", _api_name(url), status, google_status)
        raise GoogleError("http", status, google_status)
    if data is None:
        raise GoogleError("bad_response")
    return data


_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()


def _get_pool() -> ThreadPoolExecutor:
    """第一次用到時才建（不在 import 或 create_app 時開執行緒）。"""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL, thread_name_prefix="way-for-fun-google")
    return _pool


def parallel(calls: list[Callable[[], T]], deadline: Deadline, *, at_most: int | None = None
             ) -> list[T | GoogleError]:
    """同時送出好幾個呼叫，等到全部回來或時間用完。每個位置是結果，或那個呼叫的 GoogleError。

    at_most：這一批同時最多佔用幾條執行緒（共用的 MAX_PARALLEL 條要留給同時進來的其他請求）。"""
    if not calls:
        return []
    if at_most is not None and len(calls) > at_most:
        out: list[T | GoogleError] = []
        for i in range(0, len(calls), at_most):
            out += parallel(calls[i:i + at_most], deadline)
        return out
    if len(calls) == 1:
        try:
            return [calls[0]()]
        except GoogleError as exc:
            return [exc]
    futures = [_get_pool().submit(c) for c in calls]
    results: list[T | GoogleError] = []
    for future in futures:
        try:
            results.append(future.result(timeout=max(0.0, deadline.remaining())))
        except FuturesTimeout:
            # 時間到：還在排隊的取消掉，不要在沒人要結果時才送出（會計費，也佔住共用的執行緒）。
            future.cancel()
            results.append(GoogleError("deadline"))
        except GoogleError as exc:
            results.append(exc)
    return results
