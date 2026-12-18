"""依來源 IP 的限流：每分鐘上限、每天的份額、屢犯的封鎖一陣子。另外提供全站共用的每分鐘計數。

這個網站不登入，「是誰」只能用來源 IP 判斷。全站共用的每日上限（routes.py）保護的是 Google 的
費用，但一個人就能把它用完，讓所有人整天都不能用。這裡讓每個 IP 只能用掉其中一部分，而且一分鐘內
一直打的會被封鎖 10 分鐘。演算法照 boo-king-king-backend 的 ip_limit.py。

★ 隱私：IP 只當成記憶體裡計數的鍵，不寫 log、不寫資料庫，重啟就清空；超過一分鐘沒動靜的計數會被清掉，
  每天的份額台北時間午夜清空。SPEC 寫的「不記錄 IP」指的是不保存，這裡沒有違反。
★ 狀態只在記憶體，router 只有一個 gunicorn worker，所以計數是一致的。重啟或部署會歸零，
  真正的費用上限是 Google Cloud 上的每日配額。

## 使用者的 IP 怎麼拿

Render 前面有兩層代理：Cloudflare 與 Render 自己的負載平衡（10.x）。它們會把**使用者自己送來的
X-Forwarded-For 原封不動留在最前面**，再接上真正的來源 IP。所以第一段是使用者愛寫什麼就寫什麼，
拿它來限流的話，攻擊者每次換一個假 IP 就繞過了。實際收到的長這樣：

    <使用者自己寫的…>, <真正的來源>, <Cloudflare 連到 Render 的位址>, <Render 負載平衡 10.x>

正確的讀法是從右邊往左：先跳過私有網段，再跳過**最多一個** Cloudflare 位址（連到 Render 的那一跳），
接下來那一段就是真正的來源（client_ip）。
★ 只能跳過一個 Cloudflare 位址：從 Cloudflare Workers 送來的請求，真正的來源本身就是 Cloudflare 的
  位址。要是把 Cloudflare 的位址全部跳過，就會讀到攻擊者自己寫的那一段，每次換一個假 IP 就繞過限流。
  照現在的讀法，所有從 Workers 來的請求擠在同一個來源下一起被限流。

★ 要是哪天 Cloudflare 多了新的網段而這裡沒更新，錯的方向是「把 Cloudflare 的位址當成使用者」：
  很多人會擠在同一個 IP 下一起被限流（看得見的 429），而不是讓攻擊者繞過。
★ 要是哪天 Render 改了代理的層數，要照實際收到的標頭改這裡和 test_api 的 _xff。
  網段清單來自 https://www.cloudflare.com/ips/。

## IPv6 以 /64 為單位計算

一條 IPv6 連線通常拿到一整個 /64，使用者可以在裡面隨便換位址。照完整位址算的話，每個請求換一個位址
就永遠不會被限流，所以 IPv6 一律算到 /64 那一層（limit_key）。
"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import deque
from datetime import date

from shared import timeutil

WINDOW_SECONDS = 60.0
# 10 分鐘內被擋 3 次就封鎖 10 分鐘。偶爾連按幾下不會被封；持續在打的會。
STRIKES_TO_BLOCK = 3
STRIKE_WINDOW_SECONDS = 600.0
BLOCK_SECONDS = 600.0
# 記憶體上限：記住的來源超過這麼多就先清掉閒置的，還是太多就整份清空。
# 清空等於暫時不限流（寧可放過，也不要讓這一層自己把記憶體吃光）。
MAX_TRACKED_KEYS = 10_000

_lock = threading.Lock()


class Limiter:
    """一組限流的狀態（每分鐘、封鎖、每天的份額）。"""

    __slots__ = ("hits", "strikes", "blocked_until", "day", "daily")

    def __init__(self) -> None:
        self.hits: dict[tuple[str, str], deque] = {}     # (種類, 來源) -> 時間
        self.strikes: dict[str, deque] = {}               # 來源 -> 被擋的時間
        self.blocked_until: dict[str, float] = {}         # 來源 -> 封鎖到什麼時候
        self.day: date | None = None
        self.daily: dict[tuple[str, str], int] = {}      # (種類, 來源) -> 今天用了幾次

    def reset(self) -> None:
        with _lock:
            self.hits.clear()
            self.strikes.clear()
            self.blocked_until.clear()
            self.daily.clear()
            self.day = None


# 代理自己的位址：Cloudflare 公布的網段（https://www.cloudflare.com/ips/）加上私有網段
# （Render 內部的負載平衡是 10.x）。從右往左讀 X-Forwarded-For 時跳過這些。
_PROXY_NETS = tuple(ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
    "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
))


def _is_proxy(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    if addr.is_private or addr.is_loopback or addr.is_link_local:
        return True
    return any(addr in net for net in _PROXY_NETS)


def _is_private(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


def client_ip(request) -> str:
    """拿來限流的來源 IP。規則見檔案開頭。"""
    header = request.headers.get("X-Forwarded-For") or ""
    parts = [p.strip() for p in header.split(",") if p.strip()]
    if not parts:
        # 沒帶標頭（本機、測試）就用連線的來源位址。
        return (request.remote_addr or "unknown")[:64]
    i = len(parts) - 1
    while i > 0 and _is_private(parts[i]):
        i -= 1
    if i > 0 and _is_proxy(parts[i]):
        i -= 1   # Cloudflare 連到 Render 的那一跳；只跳這一個
    # ★ 不會讀到比這更左邊的段落：那些是使用者自己寫的。
    return parts[i][:64]


def limit_key(ip: str) -> str:
    """限流用的來源識別：IPv4 是位址本身，IPv6 是它所在的 /64。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return ip


def _prune(dq: deque, now: float, window: float) -> None:
    while dq and now - dq[0] > window:
        dq.popleft()


def _trim(state: Limiter, now: float) -> None:
    if len(state.hits) > MAX_TRACKED_KEYS:
        for k in [k for k, dq in state.hits.items() if not dq or now - dq[-1] > WINDOW_SECONDS]:
            del state.hits[k]
        if len(state.hits) > MAX_TRACKED_KEYS:
            state.hits.clear()
            state.strikes.clear()
    if len(state.daily) > MAX_TRACKED_KEYS:
        state.daily.clear()
    if len(state.blocked_until) > MAX_TRACKED_KEYS:
        for k in [k for k, until in state.blocked_until.items() if until <= now]:
            del state.blocked_until[k]
        if len(state.blocked_until) > MAX_TRACKED_KEYS:
            state.blocked_until.clear()
    if len(state.strikes) > MAX_TRACKED_KEYS:
        for k in [k for k, dq in state.strikes.items() if not dq or now - dq[-1] > STRIKE_WINDOW_SECONDS]:
            del state.strikes[k]
        if len(state.strikes) > MAX_TRACKED_KEYS:
            state.strikes.clear()


def check(state: Limiter, key: str, kind: str, per_minute: int, *, block: bool = True) -> int | None:
    """記一次請求。被擋時回傳建議的重試秒數，否則 None。

    block=True：一分鐘內超過上限、10 分鐘內累積 STRIKES_TO_BLOCK 次的來源，封鎖 BLOCK_SECONDS 秒
    （同一組 state 的所有 kind 一起封）。全站共用的計數用 block=False。
    """
    now = time.monotonic()
    with _lock:
        if block:
            until = state.blocked_until.get(key)
            if until is not None:
                if until > now:
                    return int(until - now) + 1
                del state.blocked_until[key]
        _trim(state, now)
        dq = state.hits.setdefault((kind, key), deque())
        _prune(dq, now, WINDOW_SECONDS)
        if len(dq) < per_minute:
            dq.append(now)
            return None
        if block:
            strikes = state.strikes.setdefault(key, deque())
            _prune(strikes, now, STRIKE_WINDOW_SECONDS)
            strikes.append(now)
            if len(strikes) >= STRIKES_TO_BLOCK:
                state.blocked_until[key] = now + BLOCK_SECONDS
                strikes.clear()
                return int(BLOCK_SECONDS)
        return max(1, int(WINDOW_SECONDS - (now - dq[0])) + 1)


def _roll(state: Limiter) -> None:
    today = timeutil.taipei_today()
    if state.day != today:
        state.day = today
        state.daily.clear()


def take_daily(state: Limiter, key: str, kind: str, limit: int) -> bool:
    """今天這個來源的份額還有就扣一次並回 True；用完了回 False（不扣）。"""
    with _lock:
        _roll(state)
        _trim(state, time.monotonic())
        used = state.daily.get((kind, key), 0)
        if used >= limit:
            return False
        state.daily[(kind, key)] = used + 1
        return True


def give_back_daily(state: Limiter, key: str, kind: str) -> None:
    with _lock:
        _roll(state)
        used = state.daily.get((kind, key), 0)
        if used > 0:
            state.daily[(kind, key)] = used - 1


def used_daily(state: Limiter, key: str, kind: str) -> int:
    with _lock:
        _roll(state)
        return state.daily.get((kind, key), 0)
