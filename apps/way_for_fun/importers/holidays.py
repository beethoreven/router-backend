"""行政院人事行政總處「中華民國政府行政機關辦公日曆表」（data.gov.tw 14718）：哪天放假、哪天補班。

每年一個 CSV（西元日期、星期、是否放假、備註），涵蓋整年的每一天；是否放假 2 = 放假、0 = 上班。
下載網址每年都不一樣，所以先讀 data.gov.tw 的資料集描述（metadata API），找出今年和明年的檔案
（「Google行事曆專用」那種格式不用）；同一年有「更新」版就用最新的一份。

- 一年的天數不對（不是 365 或 366 天）就整年不更新。
- 只取「是否放假」與備註；排行程時用來判斷「政府公告的放假日休館」與連假。
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import date

from shared import timeutil

from .. import db
from . import common

SOURCE = "holidays"
METADATA_URL = "https://data.gov.tw/api/v2/rest/dataset/14718"
_TITLE = re.compile(r"^(?P<roc>\d{3})年(?:中華民國)?政府(?:行政)?機關辦公日曆表(?:\((?P<updated>\d+)更新\))?$")
_PATH_MONTH = re.compile(r"files/(\d{6})/")


def pick_files(metadata: dict, years: set[int]) -> dict[int, str]:
    """metadata API 的回應 → {西元年: 下載網址}，每年挑最新的一份一般格式。"""
    best: dict[int, tuple[tuple, str]] = {}
    for dist in (metadata.get("result") or {}).get("distribution") or []:
        title = common.clean(dist.get("resourceDescription"))
        m = _TITLE.match(title)
        url = dist.get("resourceDownloadUrl") or ""
        if not m or not url.startswith("https://"):
            continue
        year = int(m.group("roc")) + 1911
        if year not in years:
            continue
        path_month = _PATH_MONTH.search(url)
        rank = (m.group("updated") or "", path_month.group(1) if path_month else "")
        if year not in best or rank > best[year][0]:
            best[year] = (rank, url)
    return {year: url for year, (_, url) in best.items()}


def parse(raw: bytes, year: int) -> list[tuple[date, bool, str]]:
    reader = csv.reader(io.StringIO(common.decode_text(raw)))
    header = [common.clean(h) for h in next(reader, [])]
    try:
        i_date, i_off, i_note = header.index("西元日期"), header.index("是否放假"), header.index("備註")
    except ValueError:
        raise ValueError(f"holiday calendar {year}: unexpected columns") from None
    days = []
    for row in reader:
        if len(row) <= max(i_date, i_off):
            continue
        text = common.clean(row[i_date])
        if not re.fullmatch(r"\d{8}", text):
            continue
        day = date(int(text[:4]), int(text[4:6]), int(text[6:]))
        if day.year != year:
            continue
        note = common.clean(row[i_note], 40) if len(row) > i_note else ""
        days.append((day, common.clean(row[i_off]) == "2", note))
    expected = (date(year + 1, 1, 1) - date(year, 1, 1)).days
    if len({d for d, _, _ in days}) != expected:
        raise ValueError(f"holiday calendar {year}: {len(days)} days, expected {expected}")
    return days


def run(*, force: bool = False) -> common.Run:
    del force
    this_year = timeutil.taipei_today().year
    with common.recording(SOURCE) as rec:
        meta = common.fetch(METADATA_URL, max_bytes=2 * 1024 * 1024)
        files = pick_files(json.loads(meta.content.decode("utf-8")), {this_year, this_year + 1})
        if this_year not in files:
            raise ValueError(f"no holiday calendar for {this_year}")
        parsed = {year: parse(common.fetch(url, max_bytes=1024 * 1024).content, year)
                  for year, url in sorted(files.items())}
        with db.connection() as conn:
            with conn.cursor() as cur:
                for year, days in parsed.items():
                    cur.execute("DELETE FROM holidays WHERE date BETWEEN %s AND %s",
                                (date(year, 1, 1), date(year, 12, 31)))
                    cur.executemany("INSERT INTO holidays (date, is_holiday, note) VALUES (%s, %s, %s)", days)
        rec.rows_in = rec.rows_upserted = sum(len(d) for d in parsed.values())
        rec.detail = {"years": sorted(parsed)}
    return rec
