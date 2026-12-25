"""讀請求內容的共用工具:大小上限與 gzip 解壓(防壓縮炸彈)。

每支 API 自己決定上限(read_json 的 max_bytes / max_decompressed / max_items);整個 app 的上限是
shared.flask_app.new_app 的 max_content_length。PayloadError 由 shared.flask_app 統一回成 JSON。
"""

from __future__ import annotations

import gzip
import io
import json
import zlib


class PayloadError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.status = status
        self.code = code


def gunzip_limited(data: bytes, limit: int) -> bytes:
    """解壓 gzip,解出來超過 limit 位元組就停止並拒絕(防壓縮炸彈)。"""
    out = io.BytesIO()
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                if out.tell() > limit:
                    raise PayloadError("解壓後超過大小上限", 413, "too_large")
    except (OSError, EOFError, zlib.error) as exc:
        raise PayloadError("不是正確的 gzip 內容") from exc
    return out.getvalue()


def read_raw(request, max_bytes: int) -> bytes:
    """讀請求內容的原始位元組(有上限)。"""
    length = request.content_length
    if length is None or length > max_bytes:
        raise PayloadError("內容太大或沒有標明大小", 413, "too_large")
    raw = request.get_data(cache=False)
    if len(raw) > max_bytes:
        raise PayloadError("內容太大", 413, "too_large")
    return raw


def decode_json(raw: bytes, gzipped: bool, max_decompressed: int | None = None, max_items: int | None = None):
    """原始位元組 → JSON。gzipped 時先解壓(有上限)。

    max_items:逗號與開頭括號最多幾個。每個值前面都有一個,所以這就是解析後最多有幾個值。空的物件只佔
    3 個位元組,解析後卻要幾十個:1.6 MB 的內容可以變成約 40 MB 的記憶體,只限制位元組數擋不住。
    直接數位元組,不用先解析。字串裡的逗號也會算進去,上限要留給它們。
    """
    if gzipped:
        if max_decompressed is None:
            raise PayloadError("這支 API 不接受壓縮的內容")
        raw = gunzip_limited(raw, max_decompressed)
    if max_items is not None and sum(raw.count(mark) for mark in (b",", b"[", b"{")) > max_items:
        raise PayloadError("內容太複雜", 413, "too_large")
    try:
        return json.loads(raw.decode("utf-8"))
    # RecursionError:巢狀太深的 JSON(例如幾十萬層的 [[[…]]])會讓解析器用完堆疊。
    # ValueError:除了 JSONDecodeError(它是 ValueError 的一種),超過 4300 位數的整數也丟 ValueError。
    # 不接住的話每個讀 JSON 的端點都會回 500,而且不需要任何憑證就能觸發。
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PayloadError("內容不是正確的 JSON") from exc


def is_gzipped(request) -> bool:
    return request.headers.get("Content-Encoding", "").lower() == "gzip"


def read_json(request, max_bytes: int, max_decompressed: int | None = None, max_items: int | None = None):
    """讀 JSON 內容。帶 Content-Encoding: gzip 時先解壓(有上限)。max_items 見 decode_json。"""
    return decode_json(read_raw(request, max_bytes), is_gzipped(request), max_decompressed, max_items)
