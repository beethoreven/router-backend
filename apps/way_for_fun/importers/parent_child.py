"""親子館：桃園、臺中、新北、臺北四個縣市自己的資料集。

對 1 歲以下的寶寶，親子館是最重要的地點類別，但全國名冊只有 PDF（沒有開放授權、沒有座標），
data.gov.tw 上的全國 CSV 又停在 111 年。所以接縣市自己的資料集：

    桃園市親子館名冊（168375）              Big5 CSV：館名、地址、電話、服務時間、服務對象
    臺中市公私協力托育資源中心（83671）     JSON：名稱、地址、TWD97 坐標、服務時間、網址
    新北市公共親子中心（123449）            CSV：名稱、地址（要接上縣市與區）、開放時間、預約方式
    臺北市嬰幼兒照顧服務_親子館（121336）  CSV：名稱、地址、電話（沒有時間）

- 只有臺中有座標；其他縣市的親子館沒有座標，推薦時靠 Google 找到同名的館，再用這裡補上休館日、
  服務年齡、預約方式（recommend.py 依正規化名稱加縣市比對）。
- 聯絡人姓名、個人信箱這類欄位不存。
- 四個資料集要全部下載成功才更新（一起成功或一起不算），免得一個縣市暫時壞掉就被整批停用。
"""

from __future__ import annotations

import csv
import io
import json
import re

from .. import db, geo, hours
from . import common

SOURCE = "parent_child"
URLS = {
    "taoyuan": "https://opendata.tycg.gov.tw/api/dataset/1de9adba-f41b-43f0-901f-c7f2f65700a7/resource/"
               "d471d968-0855-40ed-996c-5f04b4ffcaaa/download",
    "taichung": "https://newdatacenter.taichung.gov.tw/api/v1/no-auth/resource.download?"
                "rid=7f11077e-24ed-4fca-b4c8-9dd746e9de50",
    "new_taipei": "https://data.ntpc.gov.tw/api/datasets/4182946c-9f01-4676-9992-d40047b232cf/csv/file",
    "taipei": "https://data.taipei/api/dataset/fd4779d0-827d-4ab3-8f65-2a356abad6d9/resource/"
              "5c09f39f-79cc-45b8-be8e-9b3ea8b220e3/download",
}

_UNDER_SIX = re.compile(r"(?:0\s*[-~至到]\s*)?6\s*歲以下|未滿\s*7\s*歲|學齡前")


def _csv_rows(raw: bytes) -> list[dict]:
    reader = csv.DictReader(io.StringIO(common.decode_text(raw)))
    return [{common.clean(k): v for k, v in row.items() if k} for row in reader]


def _row(dataset: str, name: str, address: str, county: str, *, district: str = "", phone: str = "",
         hours_text: str = "", ages_text: str = "", website: str = "", lat=None, lng=None,
         extra: dict | None = None) -> common.PlaceRow | None:
    name = common.clean(name, 120)
    if not name:
        return None
    address = common.strip_postcode(address)
    parsed_county, parsed_district = common.split_address(address)
    facts: dict = {"dataset": dataset}
    hours_text = common.clean(hours_text, common.SHORT_TEXT_LIMIT)
    if hours_text:
        facts["hours_text"] = hours_text
        parsed = hours.parse_text(hours_text)
        if parsed:
            facts["hours"] = parsed
        if hours.needs_reservation(hours_text):
            facts["reservation"] = True
    ages_text = common.clean(ages_text, common.SHORT_TEXT_LIMIT)
    if ages_text:
        facts["ages_text"] = ages_text
        if _UNDER_SIX.search(ages_text):
            facts["ages"] = {"min_months": 0, "max_months": 83}
    facts.update(extra or {})
    return common.PlaceRow(
        source_id=f"{dataset}:{common.normalize_name(name)}",
        name=name,
        address=address,
        county=parsed_county or county,
        district=parsed_district or common.clean(district),
        lat=lat,
        lng=lng,
        category="parent_child_center",
        setting="indoor",
        family_place=True,
        facts=facts,
        website=common.http_url(website),
        phone=common.clean(phone, 40),
    )


def parse_taoyuan(raw: bytes) -> list[common.PlaceRow]:
    rows = []
    for r in _csv_rows(raw):
        row = _row("taoyuan", r.get("館名"), r.get("地址"), "桃園市", phone=r.get("連絡電話", ""),
                   hours_text=r.get("服務時間", ""), ages_text=r.get("服務對象", ""))
        if row:
            rows.append(row)
    return rows


def parse_taichung(raw: bytes) -> list[common.PlaceRow]:
    data = json.loads(raw.decode("utf-8-sig"))
    rows = []
    for r in data if isinstance(data, list) else []:
        if not isinstance(r, dict):
            continue
        lat = lng = None
        try:
            x, y = float(r.get("X坐標")), float(r.get("Y坐標"))
            lat, lng = geo.twd97_to_wgs84(x, y)
            if not geo.in_taiwan(lat, lng):
                lat = lng = None
        except (TypeError, ValueError):
            pass
        row = _row("taichung", r.get("辦理單位"), r.get("地址"), "臺中市", district=r.get("行政區", ""),
                   phone=r.get("連絡電話", ""), hours_text=r.get("服務時間", ""), website=r.get("相關網址", ""),
                   lat=lat, lng=lng)
        if row:
            rows.append(row)
    return rows


def parse_new_taipei(raw: bytes) -> list[common.PlaceRow]:
    rows = []
    for r in _csv_rows(raw):
        county = common.normalize_county(r.get("county", "")) or "新北市"
        town = common.clean(r.get("town"))
        street = re.sub(r"^\(里\)", "", common.clean(r.get("address")))
        address = street if street.startswith(county) else f"{county}{town}{street}"
        extra = {}
        reserve = common.clean(r.get("can_reserve"), 100)
        if reserve:
            extra["reservation_note"] = reserve
            if "預約" in reserve:
                extra["reservation"] = True
        capacity = common.clean(r.get("capacity_parent_child_pair"))
        if capacity.isdigit():
            extra["capacity_pairs"] = int(capacity)
        row = _row("new_taipei", r.get("title"), address, county, district=town,
                   phone=r.get("localcallservice", ""), hours_text=r.get("can_use_time", ""), extra=extra)
        if row:
            rows.append(row)
    return rows


def parse_taipei(raw: bytes) -> list[common.PlaceRow]:
    rows = []
    for r in _csv_rows(raw):
        if common.clean(r.get("機構類型")) not in ("", "親子館"):
            continue
        row = _row("taipei", r.get("機構名稱"), r.get("地址"), "臺北市", phone=r.get("電話", ""))
        if row:
            rows.append(row)
    return rows


PARSERS = {"taoyuan": parse_taoyuan, "taichung": parse_taichung, "new_taipei": parse_new_taipei,
           "taipei": parse_taipei}


def parse_all(downloads: dict[str, bytes]) -> list[common.PlaceRow]:
    rows: dict[str, common.PlaceRow] = {}
    for dataset, parser in PARSERS.items():
        for row in parser(downloads[dataset]):
            rows.setdefault(row.source_id, row)   # 同一份資料重複列的館只留第一筆
    return list(rows.values())


def run(*, force: bool = False) -> common.Run:
    del force  # 這幾個來源沒有可靠的 Last-Modified，每次都整批比對
    with common.recording(SOURCE) as rec:
        downloads = {}
        for dataset, url in URLS.items():
            download = common.fetch(url, max_bytes=5 * 1024 * 1024)
            downloads[dataset] = download.content
        rows = parse_all(downloads)
        rec.rows_in = len(rows)
        with db.connection() as conn:
            rec.rows_upserted, rec.rows_deactivated = common.save_places(conn, SOURCE, rows)
        rec.detail = {"datasets": {d: sum(1 for r in rows if r.facts["dataset"] == d) for d in URLS}}
    return rec
