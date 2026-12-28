"""走勢圖：網址怎麼簽、LINE 來抓的時候怎麼畫。

    指令 → ImageReply（要畫哪一支）→ 簽名網址 → 回覆給 LINE
    LINE 照網址來抓 → 驗簽 → 查五年資料 → draw 畫成 PNG

## 為什麼回的是網址

LINE 的圖片訊息**只收網址**（HTTPS），不收檔案本身。所以 bot 回的是一個
指向這個後端的網址，看訊息的那台裝置上的 LINE 再來抓（路由在 app.py 的
/line/img/...）。

這也剛好解決 5 秒的問題：五年資料要打六次證交所（一年一次），webhook 裡
等不起。webhook 只簽一個網址就回，慢的那一段發生在 LINE 來抓圖的時候。

## 網址帶簽名

這裡的資料都是公開的，簽名不是為了保密，是為了不讓這支路由變成「任何人
給個代號就替他去打六次證交所」的公開代理——證交所會擋打太兇的 IP，被擋了
整個 bot 就查不到股價。只有 bot 自己回出去的網址畫得出圖。

## 同一支股票一小時只畫一次

LINE 的預覽圖與原圖是同一個網址，會抓兩次；群組裡每個人的裝置也各抓一次。
所以畫好的圖照「代號＋日期＋幾點」放在記憶體裡，跟資料的快取同樣是一小時。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import threading
import time
from dataclasses import dataclass
from functools import lru_cache

from ..stock_utils import market


@dataclass(frozen=True)
class ImageReply:
    """handler 回給 app.py 的「這次要回一張圖」。

    handler 不碰 HTTP，不知道自己的網址長什麼樣，所以只講要畫什麼；
    網址由 app.py 在請求裡組（見 sign）。

    spec  t2330    2330 的五年走勢
    """
    spec: str

    @classmethod
    def trend(cls, code: str) -> ImageReply:
        return cls(f"t{code}")


# ── 簽名 ─────────────────────────────────────────────────────────

_TOKEN = re.compile(r"(t[0-9A-Z]{1,10})\.([0-9]{1,12})\.([A-Za-z0-9_-]{22})")


def _key(secret: str) -> bytes:
    """從 channel secret 導出一把只給圖片網址用的鑰匙。

    同一把 secret 也拿來驗 webhook 的簽章。分開導出，兩種簽名就不可能互相
    冒用——就算哪天格式碰巧長得一樣。
    """
    return hmac.new(secret.encode(), b"mama-stocker/line-image", hashlib.sha256).digest()


def _mac(secret: str, body: str) -> str:
    raw = hmac.new(_key(secret), body.encode(), hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def sign(spec: str, secret: str, *, issued: int | None = None, valid_for: int | None = None) -> str:
    """spec → 放進網址的那一段：'t2330.1790922600.<22 碼簽名>'。

    ★ 帶發出時間是為了讓每次查詢的網址都不一樣：LINE 會照網址快取圖片，
      網址固定的話，明天再問同一支股票會看到今天的圖。
    ★ valid_for 是幾秒後失效，不給就是 MAX_AGE。要更早失效時，做法是把發出時間往前寫：驗證那邊只有一種規則。
    """
    if issued is None:
        issued = int(time.time())
    if valid_for is not None:
        issued -= MAX_AGE - valid_for
    body = f"{spec}.{issued}"
    return f"{body}.{_mac(secret, body)}"


# 網址發出之後多久內畫得出圖，超過就當作無效。
#
# 簽名只證明網址是 bot 發的。沒有期限的話，一個網址就是一支永久的「替拿到它的人畫最新走勢」
# 的入口：render 畫的是來抓那一刻的圖，不是發出那一刻的。期限也不能太短：來抓圖的是看訊息
# 的那台裝置上的 LINE，裝置上沒有快取時（換手機、清快取、回頭翻很久以前的訊息）會再來抓，
# 過期的就顯示不出來。三十天：比一般回頭翻聊天紀錄的時間長，又不是永久。
MAX_AGE = 30 * 86400
# 發出時間比現在晚多少以內還算有效：發出與來抓可能是不同次部署的主機，時鐘會差一點。
_CLOCK_SKEW = 300


def verify(token: str, secret: str, *, now: float | None = None) -> str | None:
    """驗簽與期限。都過了回 spec，不然回 None。"""
    m = _TOKEN.fullmatch(token)
    if not m:
        return None
    spec, issued, sig = m.groups()
    if not hmac.compare_digest(sig, _mac(secret, f"{spec}.{issued}")):
        return None
    age = (time.time() if now is None else now) - int(issued)
    if not -_CLOCK_SKEW <= age <= MAX_AGE:
        return None
    return spec


# ── 來抓的時候 ───────────────────────────────────────────────────

_drawn: dict[tuple, bytes] = {}
_drawing: dict[tuple, threading.Lock] = {}
_guard = threading.Lock()

# 同一張圖已經有人在畫時，後到的最多等幾秒。
_WAIT_SECONDS = 25


def render(spec: str) -> bytes | None:
    """spec → PNG。沒有這個代號是 None；資料抓不到、或等太久就拋錯。"""
    sym = market.by_code(spec[1:])
    if sym is None:
        return None
    now = market.now()
    key = (sym.code, now.date(), now.hour)
    png = _drawn.get(key)
    if png is not None:
        return png
    # ★ 一張圖一把鎖：預覽圖與原圖幾乎同時來抓，不鎖的話兩邊各打六次證交所。
    #   不能所有圖共用一把——某一支股票卡住時，別支股票的圖不該跟著排隊。
    #   等也要有期限：拿不到鎖就放棄，不要把處理請求的執行緒一個個佔滿。
    with _guard:
        lock = _drawing.setdefault(key, threading.Lock())
    if not lock.acquire(timeout=_WAIT_SECONDS):
        raise TimeoutError(f"{sym.code} 等了 {_WAIT_SECONDS} 秒還在畫")
    try:
        png = _drawn.get(key)
        if png is None:
            started = time.perf_counter()
            months = market.five_year_monthly(sym)
            fetched = time.perf_counter()
            # 在這裡才 import：Pillow 只有畫圖用得到，問股價的請求不必載它。
            from . import draw

            png = draw.trend_png(sym.name, sym.code, months, now=now)
            print(
                f"[trend] {sym.code} 查資料 {fetched - started:.1f} s"
                f"（{sum(1 for m in months if m[2] is not None)}/60 個月有資料）"
                f"｜畫圖 {time.perf_counter() - fetched:.1f} s",
                flush=True,
            )
            with _guard:
                _store(key, png)
        return png
    finally:
        lock.release()


@lru_cache(maxsize=32)
def unavailable(spec: str) -> bytes:
    """畫不出來時給使用者看的圖。只寫代號：名稱也在官方的表上，這時不一定查得到。"""
    from . import draw

    return draw.notice_png(f"{spec[1:]} 走勢", [
        "現在查不到資料，可能是證交所或櫃買中心的網站暫時連不上，", "請稍後再問一次。"])


def _store(key: tuple, png: bytes) -> None:
    """把畫好的圖放進快取，並清掉比它舊的小時。呼叫端要握著 _guard。

    ★ 只清「比我舊」的，不清「跟我不同」的。10:59 開始畫、11:00 之後才畫完
      的那張，如果清掉所有不同小時的，會把別人剛畫好的 11 點的圖連同正在用的
      鎖一起刪掉（之後有人來要 11 點的圖，就會兩邊同時重畫）。而它自己已經
      是舊小時的圖，沒有人會再來要，不必放進去。
    """
    stamp = key[1:]
    if any(k[1:] > stamp for k in _drawn):
        return
    for table in (_drawn, _drawing):
        for old in [k for k in table if k[1:] < stamp]:
            del table[old]
    _drawn[key] = png
