"""開放資料匯入器：解析（小型的假資料，格式照實際檔案）、寫入與停用、匯入紀錄、CLI。從不連外。"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date

import pytest

from apps.way_for_fun import names
from apps.way_for_fun.importers import common, holidays, museum, parent_child, tourism


def _attraction(aid, name, *, status=1, lat=25.03, lng=121.56, classes=(19,), **extra):
    base = {"AttractionID": aid, "AttractionName": name, "Description": f"{name}的介紹",
            "PositionLat": lat, "PositionLon": lng, "AttractionClasses": list(classes),
            "PostalAddress": {"City": "台北市", "Town": "大安區", "StreetAddress": "某路1號"},
            "Telephones": [{"Tel": "(02)1234-5678"}], "ServiceTimeInfo": "", "Facilities": [],
            "ServiceStatus": status, "IsAccessibleForFree": None, "FeeInfo": "", "WebsiteURL": "",
            "ReservationURLs": [], "VisitDuration": None, "UpdateTime": "2026-12-01T10:00:00+08:00"}
    base.update(extra)
    return base


def tourism_zip(attractions, service_times=(), fees=()) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("AttractionList.json", json.dumps({"Attractions": list(attractions)}, ensure_ascii=False))
        z.writestr("AttractionServiceTimeList.json",
                   json.dumps({"AttractionServiceTimes": list(service_times)}, ensure_ascii=False))
        z.writestr("AttractionFeeList.json", json.dumps({"AttractionFees": list(fees)}, ensure_ascii=False))
    return buf.getvalue()


SAMPLE_ZIP = tourism_zip(
    [
        _attraction("A1", "大安森林公園", ServiceTimeInfo="全天開放", Facilities=[1, 3, 56, 99],
                    IsAccessibleForFree=1, WebsiteURL="https://example.org/park"),
        _attraction("A2", "永久停業的館", status=0),
        _attraction("A3", "座標錯誤", lat=0, lng=0),
        _attraction("A4", "某某觀光工廠", classes=(14,), ServiceTimeInfo="採預約制",
                    ReservationURLs=[{"URL": "javascript:alert(1)"}], WebsiteURL="javascript:alert(1)"),
        _attraction("A5", "某車站", classes=(23,)),
    ],
    service_times=[{"AttractionID": "A4", "ServiceTimes": [
        {"ServiceDays": ["Tuesday"], "StartTime": "09:00:00", "EndTime": "16:00:00",
         "EffectiveDate": None, "ExpireDate": None}]}],
    fees=[{"AttractionID": "A5", "Fees": [{"Name": "免費", "Price": 0}]}],
)


def test_tourism_parse_keeps_open_places_inside_taiwan():
    rows = {r.source_id: r for r in tourism.parse(SAMPLE_ZIP)}
    assert sorted(rows) == ["A1", "A4", "A5"]
    park = rows["A1"]
    assert park.category == "park" and park.setting == "outdoor"
    assert park.county == "臺北市" and park.district == "大安區" and park.address == "臺北市大安區某路1號"
    assert park.facts["hours"]["weekly"][0] == [["00:00", "24:00"]]
    assert park.facts["facilities"] == ["nursing_room", "stroller_rental", "toilet"]
    assert park.facts["free"] is True and park.facts["classes"] == ["公園綠地類"]
    assert park.website == "https://example.org/park"
    factory = rows["A4"]
    assert factory.category == "tourist_factory"
    assert factory.facts["hours"]["source"] == "structured"       # 結構化時段比文字優先
    assert factory.facts["reservation"] is True and "reservation_url" not in factory.facts
    assert factory.website == ""
    station = rows["A5"]
    assert station.family_place is False and station.facts["free"] is True


@pytest.mark.parametrize("raw, shown, key", [
    ("新北:卡滋爆米花觀光工廠樂園", "卡滋爆米花觀光工廠樂園", "卡滋爆米花觀光工廠樂園"),
    ("台東：池上鄉農會觀光工廠金色豐收館", "池上鄉農會觀光工廠金色豐收館", "池上鄉農會觀光工廠金色豐收館"),
    ("雲林布袋戲館(開放日期請見粉絲專頁)", "雲林布袋戲館(開放日期請見粉絲專頁)", "雲林布袋戲館"),
    ("臺北市立動物園", "臺北市立動物園", "動物園"),
    ("台北植物園", "台北植物園", "臺北植物園"),
    ("新北投溫泉博物館", "新北投溫泉博物館", "新北投溫泉博物館"),     # 「新北」後面沒有冒號，不是縣市標籤
    ("(展覽)", "(展覽)", "展覽"),                                   # 整個名稱都在括號裡：括號不拿掉
])
def test_county_labels_and_remarks_are_not_part_of_the_name(raw, shown, key):
    assert names.strip_county_label(raw) == shown
    assert names.name_key(raw) == key


def test_tourism_zip_members_have_a_size_limit(monkeypatch):
    monkeypatch.setattr(tourism, "MAX_MEMBER_BYTES", 100)
    with pytest.raises(common.DownloadTooLarge):
        tourism.parse(SAMPLE_ZIP)


def test_museum_parse():
    raw = json.dumps([
        {"name": "國立臺灣科學教育館", "mainTypePk": "m-1", "type": "自然與科學", "address": "111臺北市士林區士商路189號",
         "latitude": "25.0964", "longitude": "121.5157", "ticketPrice": "全票100元", "website": "https://www.ntsec.gov.tw",
         "phone": "02-66101234", "intro": "科學館", "cityName": "臺北市"},
        {"name": "沒有座標的館", "mainTypePk": "m-2", "latitude": "", "longitude": "", "address": "", "cityName": "臺北市"},
    ], ensure_ascii=False).encode()
    rows = museum.parse(raw)
    assert len(rows) == 1
    r = rows[0]
    assert (r.source_id, r.category, r.county, r.district) == ("m-1", "children_museum", "臺北市", "士林區")
    assert r.address == "臺北市士林區士商路189號" and r.facts == {"museum_type": "自然與科學", "fee_text": "全票100元"}


PC_TAOYUAN = ("館名,地址,連絡電話,服務時間,服務對象,服務內容\n"
              "桃園市桃園親子館,桃園市桃園區三民路一段200號,03 3398607,"
              "\"週二至週日（早上9:00~17:00）\n(每週一及國定假日休館)\",6歲以下(國小一年級前)之學齡前兒童,遊戲區\n")
PC_TAICHUNG = json.dumps([{"辦理單位": "臺中市大甲親子館", "地址": "臺中市大甲區中山里7鄰水源路169號", "行政區": "大甲區",
                           "X坐標": "212160.84", "Y坐標": "2692848.18", "服務時間": "週二至週日9：00-17：00",
                           "相關網址": "https://parent-child.taichung.gov.tw/", "連絡電話": "(04)26869399",
                           "聯絡人": "某督導", "電子郵件": "someone@example.com"}], ensure_ascii=False)
PC_NEW_TAIPEI = ("no,title,place,county,countycode,town,areacode,address,open_day,can_use_time,facility_planning,"
                 "class_character,contact,localcallservice,extension,can_reserve,capacity_parent_child_pair\n"
                 "1,萬里野柳公共親子中心,野柳國小,新北市,65000,萬里區,65000280,野柳里港東路167號,103年6月29日,"
                 "每週一、三、五、六早上8點至下午4點,圖書區,海洋,某老師,(02)24922512,24,請先行電話詢問/預約,12\n")
PC_TAIPEI = "機構類型,機構名稱,地址,行政區代碼,電話\n親子館,臺北市大安親子館,臺北市大安區延吉街246巷10號1至3樓,63000030,(02)23254399\n"


def _pc_downloads():
    return {"taoyuan": PC_TAOYUAN.encode("cp950"), "taichung": PC_TAICHUNG.encode("utf-8-sig"),
            "new_taipei": PC_NEW_TAIPEI.encode("utf-8-sig"), "taipei": PC_TAIPEI.encode("utf-8")}


def test_parent_child_datasets():
    rows = {r.name: r for r in parent_child.parse_all(_pc_downloads())}
    assert sorted(rows) == sorted(["桃園市桃園親子館", "臺中市大甲親子館", "臺北市大安親子館", "萬里野柳公共親子中心"])
    taoyuan = rows["桃園市桃園親子館"]
    assert taoyuan.source_id == "taoyuan:桃園市桃園親子館" and taoyuan.lat is None
    assert taoyuan.facts["hours"]["closed_on_holidays"] is True
    assert taoyuan.facts["ages"] == {"min_months": 0, "max_months": 83}
    taichung = rows["臺中市大甲親子館"]
    assert taichung.lat == pytest.approx(24.3411, abs=1e-3) and taichung.lng == pytest.approx(120.6271, abs=1e-3)
    assert "某督導" not in json.dumps(taichung.facts, ensure_ascii=False)
    assert "someone@example.com" not in json.dumps(taichung.facts) + taichung.website + taichung.phone
    new_taipei = rows["萬里野柳公共親子中心"]
    assert new_taipei.address == "新北市萬里區野柳里港東路167號" and new_taipei.district == "萬里區"
    assert new_taipei.facts["reservation"] is True and new_taipei.facts["capacity_pairs"] == 12
    assert new_taipei.facts["hours"]["weekly"][1] == []
    assert "某老師" not in json.dumps(new_taipei.facts, ensure_ascii=False)
    assert rows["臺北市大安親子館"].facts == {"dataset": "taipei"}
    assert all(r.category == "parent_child_center" and r.family_place is True for r in rows.values())


def _calendar(year: int, *, drop_last=False) -> bytes:
    lines = ["西元日期,星期,是否放假,備註"]
    day = date(year, 1, 1)
    while day.year == year:
        off = "2" if day.weekday() >= 5 or day == date(year, 1, 1) else "0"
        note = "開國紀念日" if day == date(year, 1, 1) else ""
        lines.append(f"{day:%Y%m%d},{'一二三四五六日'[day.weekday()]},{off},{note}")
        day = date.fromordinal(day.toordinal() + 1)
    if drop_last:
        lines.pop()
    return ("\n".join(lines) + "\n").encode("utf-8-sig")


def test_holiday_files_are_picked_per_year():
    url = "https://www.dgpa.gov.tw/FileConversion?filename=dgpa/files/{}/x.csv"
    meta = {"result": {"distribution": [
        {"resourceDescription": "115年中華民國政府行政機關辦公日曆表", "resourceDownloadUrl": url.format("202506")},
        {"resourceDescription": "115年中華民國政府行政機關辦公日曆表_Google行事曆專用",
         "resourceDownloadUrl": url.format("202507")},
        {"resourceDescription": "115年中華民國政府行政機關辦公日曆表(1151020更新)",
         "resourceDownloadUrl": url.format("202610")},
        {"resourceDescription": "116年中華民國政府行政機關辦公日曆表", "resourceDownloadUrl": url.format("202607")},
        {"resourceDescription": "114年中華民國政府行政機關辦公日曆表", "resourceDownloadUrl": url.format("202407")},
        {"resourceDescription": "117年中華民國政府行政機關辦公日曆表", "resourceDownloadUrl": "http://insecure/x.csv"},
    ]}}
    assert holidays.pick_files(meta, {2026, 2027, 2028}) == {2026: url.format("202610"), 2027: url.format("202607")}


def test_holiday_calendar_must_cover_the_whole_year():
    days = holidays.parse(_calendar(2026), 2026)
    assert len(days) == 365 and days[0] == (date(2026, 1, 1), True, "開國紀念日")
    with pytest.raises(ValueError, match="364 days"):
        holidays.parse(_calendar(2026, drop_last=True), 2026)


# ---------------- 寫進資料庫 ----------------

def _row(source_id, name="某地點", **kw):
    return common.PlaceRow(source_id=source_id, name=name, lat=25.0, lng=121.5, **kw)


def test_save_places_upserts_and_deactivates_what_is_gone(db_config):
    from apps.way_for_fun import db

    with db.connection() as conn:
        assert common.save_places(conn, "tourism", [_row("a"), _row("b"), _row("c")]) == (3, 0)
    with db.connection() as conn:
        assert common.save_places(conn, "tourism", [_row("a", "改名了"), _row("b")]) == (2, 1)
        rows = conn.execute("SELECT source_id, name, active FROM places ORDER BY source_id").fetchall()
    assert rows == [("a", "改名了", True), ("b", "某地點", True), ("c", "某地點", False)]
    with db.connection() as conn:   # 停用的回來了就重新啟用
        common.save_places(conn, "tourism", [_row("a"), _row("b"), _row("c")])
        assert conn.execute("SELECT count(*) FROM places WHERE active").fetchone()[0] == 3


def test_a_much_smaller_import_is_refused(db_config):
    from apps.way_for_fun import db

    with db.connection() as conn:
        common.save_places(conn, "tourism", [_row(str(i)) for i in range(10)])
    with pytest.raises(common.TooFewRows):
        with db.connection() as conn:
            common.save_places(conn, "tourism", [_row("0"), _row("1")])
    with db.connection() as conn:
        assert conn.execute("SELECT count(*) FROM places WHERE active").fetchone()[0] == 10


def test_allow_shrink_lets_a_confirmed_smaller_import_through(db_config, monkeypatch):
    from apps.way_for_fun import db

    with db.connection() as conn:
        common.save_places(conn, "tourism", [_row(str(i)) for i in range(10)])
    monkeypatch.setattr(common, "allow_shrink", True)
    with db.connection() as conn:
        assert common.save_places(conn, "tourism", [_row("0"), _row("1")]) == (2, 8)


def test_tourism_run_records_the_import_and_skips_when_unchanged(db_config, monkeypatch):
    from apps.way_for_fun import db

    calls = []

    def fake_fetch(url, *, if_modified_since="", max_bytes=0):
        calls.append(if_modified_since)
        if if_modified_since == "Tue, 08 Dec 2026 06:30:19 GMT":
            return None
        return common.Download(SAMPLE_ZIP, "Tue, 08 Dec 2026 06:30:19 GMT")

    monkeypatch.setattr(common, "fetch", fake_fetch)
    first = tourism.run()
    assert (first.status, first.rows_in, first.rows_upserted) == ("ok", 3, 3)
    second = tourism.run()
    assert second.status == "unchanged" and calls == ["", "Tue, 08 Dec 2026 06:30:19 GMT"]
    tourism.run(force=True)
    assert calls[-1] == ""
    with db.connection() as conn:
        runs = conn.execute("SELECT status, rows_in FROM import_runs ORDER BY id").fetchall()
    assert runs == [("ok", 3), ("unchanged", 0), ("ok", 3)]


def test_a_failed_import_is_recorded_and_changes_nothing(db_config, monkeypatch):
    from apps.way_for_fun import db

    monkeypatch.setattr(common, "fetch", lambda url, **kw: common.Download(b"not a zip"))
    with pytest.raises(zipfile.BadZipFile):
        tourism.run()
    with db.connection() as conn:
        assert conn.execute("SELECT status, error_type FROM import_runs").fetchall() == [("failed", "BadZipFile")]
        assert conn.execute("SELECT count(*) FROM places").fetchone()[0] == 0


def test_parent_child_and_holiday_runs(db_config, monkeypatch):
    from apps.way_for_fun import db, cache
    from shared import timeutil

    year = timeutil.taipei_today().year
    downloads = {parent_child.URLS[k]: v for k, v in _pc_downloads().items()}
    meta = {"result": {"distribution": [
        {"resourceDescription": f"{year - 1911}年中華民國政府行政機關辦公日曆表",
         "resourceDownloadUrl": "https://www.dgpa.gov.tw/this-year.csv"}]}}
    downloads[holidays.METADATA_URL] = json.dumps(meta, ensure_ascii=False).encode()
    downloads["https://www.dgpa.gov.tw/this-year.csv"] = _calendar(year)
    monkeypatch.setattr(common, "fetch", lambda url, **kw: common.Download(downloads[url]))

    assert parent_child.run().rows_upserted == 4
    assert holidays.run().rows_upserted in (365, 366)
    snap = cache.public.reload()
    assert {p.name for p in snap["places"]} >= {"臺中市大甲親子館", "桃園市桃園親子館"}
    today = timeutil.taipei_today()
    assert cache.is_holiday(snap, today) is (today.weekday() >= 5 or (today.month, today.day) == (1, 1))
    with db.connection() as conn:
        assert conn.execute("SELECT count(*) FROM holidays").fetchone()[0] in (365, 366)


def test_cli_runs_each_source_and_reports_failures(monkeypatch, capsys):
    from apps.way_for_fun.importers import cli

    monkeypatch.setattr(cli, "configure", lambda: None)
    ok = common.Run(1, "tourism", rows_in=3, rows_upserted=3)

    def broken(**kw):
        raise RuntimeError("source is down")

    monkeypatch.setattr(cli, "IMPORTERS", {"tourism": lambda **kw: ok, "museum": broken})
    assert cli.main(["all"]) == 1
    out = capsys.readouterr().out
    assert "✓ tourism" in out and "✗ museum" in out and "舊資料保留不動" in out
    assert cli.main(["tourism"]) == 0
