"""文化部「博物館」（data.gov.tw 6242）：全國的公私立博物館，有座標、沒有營業時間。

- 每一筆的 mainTypePk 都不一樣（名稱雖然叫 type，實際是每一館的代號），拿來當 source_id。
- 沒有座標的（約 1 成）跳過。
- ★ 文化部原本的開放資料平台已在 2026-11-16 關閉，下載點 cloud.culture.tw 隨時可能失效：
  下載失敗時這次匯入記成失敗，舊資料照常服務。
"""

from __future__ import annotations

import json

from .. import categories, db, geo
from . import common

SOURCE = "museum"
URL = "https://cloud.culture.tw/frontsite/trans/emapOpenDataAction.do?method=exportEmapJson&typeId=H"


def _float(value) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse(raw: bytes) -> list[common.PlaceRow]:
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, list):
        raise ValueError("museum list is not a JSON array")
    rows = []
    for m in data:
        if not isinstance(m, dict):
            continue
        source_id = common.clean(m.get("mainTypePk"))
        name = common.clean(m.get("name"), 120)
        lat, lng = _float(m.get("latitude")), _float(m.get("longitude"))
        if not source_id or not name or lat is None or lng is None or not geo.valid_coordinate(lat, lng):
            continue
        museum_type = common.clean(m.get("type"))
        category = categories.from_museum(name, museum_type)
        address = common.strip_postcode(m.get("address"))
        county, district = common.split_address(address)
        facts: dict = {}
        if museum_type:
            facts["museum_type"] = museum_type
        fee_text = common.clean(m.get("ticketPrice"), common.SHORT_TEXT_LIMIT)
        if fee_text:
            facts["fee_text"] = fee_text
        rows.append(common.PlaceRow(
            source_id=source_id,
            name=name,
            address=address,
            county=county or common.normalize_county(m.get("cityName")),
            district=district,
            lat=lat,
            lng=lng,
            category=category,
            setting=categories.CATEGORIES[category].setting,
            facts=facts,
            description=common.clean(m.get("intro"), common.DESCRIPTION_LIMIT),
            website=common.http_url(m.get("website")),
            phone=common.clean(m.get("phone"), 40),
        ))
    return rows


def run(*, force: bool = False) -> common.Run:
    del force  # 這個來源沒有 Last-Modified，每次都整批比對
    with common.recording(SOURCE) as rec:
        download = common.fetch(URL)
        rows = parse(download.content)
        rec.rows_in = len(rows)
        with db.connection() as conn:
            rec.rows_upserted, rec.rows_deactivated = common.save_places(conn, SOURCE, rows)
    return rec
