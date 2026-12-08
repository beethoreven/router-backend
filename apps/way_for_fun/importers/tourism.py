"""交通部觀光署「景點－觀光資訊資料庫」（data.gov.tw 7777）：全國的景點骨幹，每天更新。

下載 Attraction-json.zip（約 3 MB，解壓後約 16 MB），讀其中三個檔：
    AttractionList.json             基本資料（名稱、座標、類型代碼、營業時間文字、設施代碼…）
    AttractionServiceTimeList.json  結構化的營業時段（只有少數景點有）
    AttractionFeeList.json          結構化的收費（只有少數景點有）

- 只收 ServiceStatus = 1（正常營運）、座標在台灣範圍內的景點；其他的這次不出現，會被標成停用。
- 先用 If-Modified-Since 問有沒有更新；沒有就記一筆 unchanged，不重新寫入。
- 類別先用名稱關鍵字、再用類型代碼判斷（categories.from_tourism）；之後 LLM 分類會覆蓋。
"""

from __future__ import annotations

import io
import json
import zipfile

from .. import categories, db, geo, hours, names
from . import common

SOURCE = "tourism"
URL = "https://media.taiwan.net.tw/XMLReleaseAll_public/v2.0/Zh_tw/Attraction-json.zip"
MAX_MEMBER_BYTES = 100 * 1024 * 1024

# 觀光資料標準 V2.1 的設施代碼（FacilityEnum）裡跟帶寶寶出門有關的。
FACILITIES = {
    1: "toilet", 2: "family_toilet", 3: "nursing_room", 4: "drinking_fountain", 5: "elevator",
    10: "parking", 20: "accessible_route", 21: "accessible_toilet", 56: "stroller_rental",
}


def _member(z: zipfile.ZipFile, name: str) -> dict:
    info = z.getinfo(name)
    if info.file_size > MAX_MEMBER_BYTES:
        raise common.DownloadTooLarge(f"{name}: {info.file_size} bytes after unzipping")
    return json.loads(z.read(info).decode("utf-8-sig"))


def _ints(values) -> list[int]:
    return [v for v in values or [] if isinstance(v, int) and not isinstance(v, bool)]


def parse(zip_bytes: bytes) -> list[common.PlaceRow]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        attractions = _member(z, "AttractionList.json").get("Attractions") or []
        members = set(z.namelist())
        service = {}
        if "AttractionServiceTimeList.json" in members:
            for item in _member(z, "AttractionServiceTimeList.json").get("AttractionServiceTimes") or []:
                service[item.get("AttractionID")] = item.get("ServiceTimes") or []
        fees = {}
        if "AttractionFeeList.json" in members:
            for item in _member(z, "AttractionFeeList.json").get("AttractionFees") or []:
                fees[item.get("AttractionID")] = item.get("Fees") or []

    rows = []
    for a in attractions:
        if not isinstance(a, dict) or a.get("ServiceStatus") != 1:
            continue
        source_id = common.clean(a.get("AttractionID"))
        name = names.strip_county_label(common.clean(a.get("AttractionName"), 120))
        lat, lng = a.get("PositionLat"), a.get("PositionLon")
        if not source_id or not name or not geo.valid_coordinate(lat, lng):
            continue
        classes = _ints(a.get("AttractionClasses"))
        category = categories.from_tourism(name, classes)
        hours_text = common.clean(a.get("ServiceTimeInfo"), common.SHORT_TEXT_LIMIT)
        fee_text = common.clean(a.get("FeeInfo"), common.SHORT_TEXT_LIMIT)
        facts: dict = {"classes": [categories.TOURISM_CLASS_NAMES.get(c, str(c)) for c in classes]}
        parsed_hours = hours.from_tourism_service_times(service.get(source_id)) or hours.parse_text(hours_text)
        if parsed_hours:
            facts["hours"] = parsed_hours
        if hours_text:
            facts["hours_text"] = hours_text
        if fee_text:
            facts["fee_text"] = fee_text
        free = a.get("IsAccessibleForFree")
        fee_list = fees.get(source_id) or []
        if free in (0, 1):
            facts["free"] = bool(free)
        elif fee_list and all(f.get("Price") == 0 for f in fee_list if isinstance(f, dict)):
            facts["free"] = True
        facilities = sorted({FACILITIES[c] for c in _ints(a.get("Facilities")) if c in FACILITIES})
        if facilities:
            facts["facilities"] = facilities
        visit = a.get("VisitDuration")
        if isinstance(visit, int) and not isinstance(visit, bool) and 0 < visit <= 600:
            facts["visit_minutes"] = visit
        reservation_urls = [common.http_url(u.get("URL") if isinstance(u, dict) else u)
                            for u in a.get("ReservationURLs") or []]
        reservation_urls = [u for u in reservation_urls if u]
        if reservation_urls:
            facts["reservation_url"] = reservation_urls[0]
        if reservation_urls or hours.needs_reservation(hours_text):
            facts["reservation"] = True

        address = a.get("PostalAddress") or {}
        county = common.normalize_county(address.get("City"))
        district = common.clean(address.get("Town"))
        street = common.clean(address.get("StreetAddress"))
        phones = [common.clean(t.get("Tel")) for t in a.get("Telephones") or [] if isinstance(t, dict)]
        rows.append(common.PlaceRow(
            source_id=source_id,
            name=name,
            address=(county + district + street) if street and not street.startswith(county) else street,
            county=county,
            district=district,
            lat=float(lat),
            lng=float(lng),
            category=category,
            setting=categories.CATEGORIES[category].setting,
            family_place=categories.tourism_family_place(category, classes),
            facts=facts,
            description=common.clean(a.get("Description"), common.DESCRIPTION_LIMIT),
            website=common.http_url(a.get("WebsiteURL")),
            phone=next((p for p in phones if p), "")[:40],
            source_updated_at=common.parse_time(a.get("UpdateTime")),
        ))
    return rows


def run(*, force: bool = False) -> common.Run:
    with common.recording(SOURCE) as rec:
        since = "" if force else common.last_ok_detail(SOURCE).get("last_modified", "")
        download = common.fetch(URL, if_modified_since=since)
        if download is None:
            rec.status = "unchanged"
            rec.detail = {"last_modified": since}
            return rec
        rows = parse(download.content)
        rec.rows_in = len(rows)
        with db.connection() as conn:
            rec.rows_upserted, rec.rows_deactivated = common.save_places(conn, SOURCE, rows)
        rec.detail = {"last_modified": download.last_modified}
    return rec
