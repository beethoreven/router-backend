"""同一個事件只處理一次。

LINE 的文件寫明同一個事件可能送來不只一次：我們回應太慢或失敗之後的重送，或網路的問題。內容一樣，
webhookEventId 也一樣。再處理一次的話，同一句話會再去問一次官方網站、再回一次。

★ 只看 webhookEventId，不看 isRedelivery：標著重送的，可能是我們第一次根本沒收到，那就要照常處理。
★ 只記在記憶體裡。重新啟動之後會忘掉，那時再處理一次也只是白做：replyToken 用過就不能再用。
"""

from __future__ import annotations

import threading

# 最多記幾個。一個 id 幾十個字，LINE 重送通常在幾分鐘內，這個數量夠放好幾天的訊息。
_MAX = 5000

_seen: dict[str, None] = {}
_lock = threading.Lock()


def _id(event: dict) -> str | None:
    value = event.get("webhookEventId")
    return value if isinstance(value, str) and value else None


def first_time(event: dict) -> bool:
    """第一次看到這個事件是 True，並且記下來。同時送來兩次時，只有一個會是 True。"""
    key = _id(event)
    if key is None:
        return True
    with _lock:
        if key in _seen:
            return False
        _seen[key] = None
        if len(_seen) > _MAX:
            del _seen[next(iter(_seen))]
        return True


def forget(event: dict) -> None:
    """沒有回成（LINE 連不上）：忘掉它，LINE 再送來時還能再試一次。"""
    with _lock:
        _seen.pop(_id(event), None)
