"""匯入器共用：下載（有逾時與大小上限）、文字整理、地點的 upsert 與停用、import_runs 紀錄。

★ 下載的檔案是外部資料：大小有上限、ZIP 先看解壓後大小再讀、只取需要的欄位，絕不執行裡面的東西。
★ 一次匯入是一個交易：寫入新資料、把這次沒出現的地點標成停用，要嘛全部成功、要嘛全部不算。
  筆數比目前少一半以上就整批拒絕（多半是來源壞了或下載不完整），舊資料照常服務。
★ import_runs 用另一條連線寫，匯入失敗時紀錄才不會跟著回滾。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlparse

import requests
from psycopg.types.json import Jsonb

from shared import timeutil

from .. import db

LICENSE = "政府資料開放授權條款－第1版"
TIMEOUT = (15, 120)
MAX_DOWNLOAD_BYTES = 60 * 1024 * 1024
MIN_KEEP_RATIO = 0.5
DESCRIPTION_LIMIT = 2000
SHORT_TEXT_LIMIT = 300


class TooFewRows(RuntimeError):
    """這次的筆數比目前啟用的少一半以上：不更新、不停用任何地點。"""


class DownloadTooLarge(RuntimeError):
    pass


@dataclass(frozen=True)
class Download:
    content: bytes
    last_modified: str = ""


def fetch(url: str, *, if_modified_since: str = "", max_bytes: int = MAX_DOWNLOAD_BYTES) -> Download | None:
    """下載一個檔案。伺服器回 304（沒有更新）時回 None。"""
    headers = {"If-Modified-Since": if_modified_since} if if_modified_since else {}
    with requests.get(url, headers=headers, timeout=TIMEOUT, stream=True) as resp:
        if resp.status_code == 304:
            return None
        resp.raise_for_status()
        chunks, size = [], 0
        for chunk in resp.iter_content(64 * 1024):
            size += len(chunk)
            if size > max_bytes:
                raise DownloadTooLarge(f"{urlparse(url).netloc}: more than {max_bytes} bytes")
            chunks.append(chunk)
        return Download(b"".join(chunks), resp.headers.get("Last-Modified", ""))


def decode_text(raw: bytes) -> str:
    """政府的 CSV 有 UTF-8（可能帶 BOM）也有 Big5。"""
    for encoding in ("utf-8-sig", "cp950", "big5hkscs"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("unknown", raw[:20], 0, 1, "neither UTF-8 nor Big5")


def clean(text, limit: int | None = None) -> str:
    """去掉頭尾空白、把連續空白縮成一個；limit 是最多幾個字。"""
    if text is None:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).replace("\xa0", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\s*\n\s*", "\n", s).strip()
    return s[:limit] if limit else s


def normalize_county(county: str) -> str:
    return clean(county).replace("台", "臺")


def normalize_name(name: str) -> str:
    """比對用的名稱：全半形統一、台→臺、拿掉空白和標點、英文小寫。"""
    s = unicodedata.normalize("NFKC", name or "").replace("台", "臺")
    return re.sub(r"[\W_]+", "", s).lower()


_DISTRICT = re.compile(r"^(?:\d{3,6})?\s*(?P<county>[^\d\s]{2}[縣市])(?P<district>[^\d\s]{1,4}?[區鄉鎮市])")


def split_address(address: str) -> tuple[str, str]:
    """「813高雄市左營區龜山巷157-2號」→（高雄市, 左營區）。認不出來就回空字串。"""
    m = _DISTRICT.match(normalize_county(address))
    if not m:
        return "", ""
    return m.group("county"), m.group("district")


def strip_postcode(address: str) -> str:
    return re.sub(r"^\d{3,6}\s*", "", clean(address))


def http_url(value) -> str:
    """只收 http(s) 網址；其他（javascript:、空白、亂碼）一律當成沒有。"""
    s = clean(value)
    try:
        parsed = urlparse(s)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc or any(c.isspace() for c in s):
        return ""
    return s[:500]


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timeutil.TAIPEI)


@dataclass
class PlaceRow:
    source_id: str
    name: str
    address: str = ""
    county: str = ""
    district: str = ""
    lat: float | None = None
    lng: float | None = None
    category: str = "other"
    setting: str = "unknown"
    family_place: bool | None = None
    facts: dict = field(default_factory=dict)
    description: str = ""
    website: str = ""
    phone: str = ""
    source_updated_at: datetime | None = None

    def content_sha256(self) -> str:
        """分類會用到的內容的雜湊：有變才需要重新分類（importers/classify.py）。"""
        payload = {"name": self.name, "description": self.description, "facts": self.facts,
                   "category": self.category}
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


_UPSERT = """
INSERT INTO places (source, source_id, name, address, county, district, lat, lng, category, setting,
                    family_place, facts, description, website, phone, license, content_sha256, active,
                    source_updated_at, imported_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, true, %s, now())
ON CONFLICT (source, source_id) DO UPDATE SET
    name = EXCLUDED.name, address = EXCLUDED.address, county = EXCLUDED.county,
    district = EXCLUDED.district, lat = EXCLUDED.lat, lng = EXCLUDED.lng, category = EXCLUDED.category,
    setting = EXCLUDED.setting, family_place = EXCLUDED.family_place, facts = EXCLUDED.facts,
    description = EXCLUDED.description, website = EXCLUDED.website, phone = EXCLUDED.phone,
    license = EXCLUDED.license, content_sha256 = EXCLUDED.content_sha256, active = true,
    source_updated_at = EXCLUDED.source_updated_at, imported_at = now()
"""


def save_places(conn, source: str, rows: list[PlaceRow]) -> tuple[int, int]:
    """寫入這次的地點，並停用這次沒出現的。回傳（寫入筆數, 停用筆數）。"""
    ids = [r.source_id for r in rows]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{source}: duplicate source_id")
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM places WHERE source = %s AND active", (source,))
        active_now = cur.fetchone()[0]
        if active_now and len(rows) < active_now * MIN_KEEP_RATIO:
            raise TooFewRows(f"{source}: {len(rows)} rows this time, {active_now} active now")
        cur.executemany(_UPSERT, [
            (source, r.source_id, r.name, r.address, r.county, r.district, r.lat, r.lng, r.category, r.setting,
             r.family_place, Jsonb(r.facts), r.description, r.website, r.phone, LICENSE, r.content_sha256(),
             r.source_updated_at)
            for r in rows])
        cur.execute("UPDATE places SET active = false WHERE source = %s AND active AND NOT (source_id = ANY(%s))",
                    (source, ids))
        deactivated = cur.rowcount
    return len(rows), deactivated


@dataclass
class Run:
    id: int
    source: str
    rows_in: int = 0
    rows_upserted: int = 0
    rows_deactivated: int = 0
    status: str = "ok"
    detail: dict = field(default_factory=dict)


def last_ok_detail(source: str) -> dict:
    """上一次成功（或確認沒更新）的匯入記下的 detail，例如 Last-Modified。"""
    with db.connection() as conn:
        row = conn.execute(
            """SELECT detail FROM import_runs WHERE source = %s AND status IN ('ok', 'unchanged')
               ORDER BY started_at DESC LIMIT 1""", (source,)).fetchone()
    return row[0] if row else {}


@contextmanager
def recording(source: str):
    """`with recording("tourism") as run:` — 結束時把結果寫進 import_runs（失敗也寫）。"""
    with db.connection() as conn:
        run_id = conn.execute("INSERT INTO import_runs (source) VALUES (%s) RETURNING id", (source,)).fetchone()[0]
    run = Run(run_id, source)
    try:
        yield run
    except BaseException as exc:
        with db.connection() as conn:
            conn.execute(
                """UPDATE import_runs SET finished_at = now(), status = 'failed', error_type = %s,
                          rows_in = %s WHERE id = %s""", (type(exc).__name__, run.rows_in, run_id))
        raise
    with db.connection() as conn:
        conn.execute(
            """UPDATE import_runs SET finished_at = now(), status = %s, rows_in = %s, rows_upserted = %s,
                      rows_deactivated = %s, detail = %s WHERE id = %s""",
            (run.status, run.rows_in, run.rows_upserted, run.rows_deactivated, Jsonb(run.detail), run_id))
