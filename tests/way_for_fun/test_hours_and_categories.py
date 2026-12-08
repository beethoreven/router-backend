"""營業時間文字的解析，以及地點類別的對應。字串都取自實際的開放資料。"""

from __future__ import annotations

import pytest

from apps.way_for_fun import categories, hours

TUE_TO_SUN_9_TO_5 = [[], *[[["09:00", "17:00"]]] * 6]


@pytest.mark.parametrize("text, expected", [
    ("週二至週日（早上9:00~17:00）\n(每週一及國定假日休館)",
     {"weekly": TUE_TO_SUN_9_TO_5, "closed_weekdays": [0], "closed_on_holidays": True}),
    ("週二至週日9：00-17：00", {"weekly": TUE_TO_SUN_9_TO_5, "closed_weekdays": [0]}),
    ("週一及國定假日休館周二至周日 早上9點至5點半",
     {"weekly": [[], *[[["09:00", "17:30"]]] * 6], "closed_weekdays": [0], "closed_on_holidays": True}),
    ("週二休館；週三~週一09:30-17:00",
     {"weekly": [[["09:30", "17:00"]], [], *[[["09:30", "17:00"]]] * 5], "closed_weekdays": [1]}),
    ("週一至週日 9：30 AM ~ 5：30 PM，國定假日照常開放",
     {"weekly": [[["09:30", "17:30"]]] * 7, "closed_weekdays": []}),
    ("全年無休(除夕例外)，上午9點~下午5點", {"weekly": [[["09:00", "17:00"]]] * 7, "closed_weekdays": []}),
    ("每日08:00-17:00 (12:00~13:30休息) 建議來電詢問",
     {"weekly": [[["08:00", "17:00"]]] * 7, "closed_weekdays": []}),
    ("24hr", {"weekly": [[["00:00", "24:00"]]] * 7, "closed_weekdays": []}),
    ("每日開放", {"weekly": None, "closed_weekdays": []}),
])
def test_common_opening_hours_texts(text, expected):
    assert hours.parse_text(text) == {"source": "text", **expected}


def test_different_days_get_their_own_times():
    got = hours.parse_text("每週一、三、五下午4時至晚上6時;每週六早上9時至12時，下午1時至4時")
    assert got["weekly"][0] == [["16:00", "18:00"]]
    assert got["weekly"][1] == []
    assert got["weekly"][5] == [["09:00", "12:00"], ["13:00", "16:00"]]
    assert got["closed_weekdays"] == [1, 3, 6]


def test_bare_weekend_before_a_closing_word_and_last_entry():
    got = hours.parse_text("(上午)08:00-12:00(下午)13:00-17:00六日及國定假日休息")
    assert got["closed_weekdays"] == [5, 6] and got["closed_on_holidays"] is True
    got = hours.parse_text("平假日 10:00~18:00(最後入場時間 17:30）※每週二及除夕當日休館")
    assert got["closed_weekdays"] == [1]          # 「當日休館」不是星期日休館
    assert got["last_entry"] == "17:30"


TUE_TO_SUN = [[], *[[["09:00", "16:00"]]] * 6]
EVERY_DAY_9_TO_5 = [[["09:00", "17:00"]]] * 7


@pytest.mark.parametrize("text, weekly, closed, extra", [
    # 休館字眼只關掉緊接在前面的日子；「本園仍然開放」「均照常營業」不是休館
    ("動物園開放時間為每週二至週日(週一休園)上午9點至下午5點,售票時間至下午4:30,這段時間民眾均可入場。"
     "週一若逢國定假期或連續假期,為服務遊客,本園仍然開放。",
     TUE_TO_SUN_9_TO_5, [0], {"last_entry": "16:30"}),
    # 中文數字的時間、時間寫在前面的最後入館
    ("每週二至週日上午九時至下午四時為原則,每週一、除夕及春節初一休館,週一逢國定假日及連續假期均照常營業。"
     "下午三時三十分為最晚入館時間。",
     TUE_TO_SUN, [0], {"last_entry": "15:30"}),
    # 「例假日」是週末；「若逢國定假日…則為正常營業」不是國定假日休館
    ("平日10:30~17:30例假日及國定假日10:30~18:30【週二休館】※若逢農曆春節、國定假日、寒暑假,則為正常營業。",
     [[["10:30", "17:30"]], [], *[[["10:30", "17:30"]]] * 3, *[[["10:30", "18:30"]]] * 2], [1], {}),
    # 「(除夕休館)」「休館日另行公告」「全年無休(除夕除外)」都不是每週固定休館
    ("週一至週日 09:00~17:00(休館日/特定休館日請另行於勝昌中草藥探索館官網公告)", EVERY_DAY_9_TO_5, [], {}),
    ("周一~周日 09:00~17:00(除夕休館)", EVERY_DAY_9_TO_5, [], {}),
    ("免門票參觀開放時間:8:30 -17:30全年無休(除夕除外)(其他休館日將於網站公告)",
     [[["08:30", "17:30"]]] * 7, [], {}),
    ("每週一到週日(週三休館) 早上09:00-下午17:00(最晚入館15:30)",
     [*EVERY_DAY_9_TO_5[:2], [], *EVERY_DAY_9_TO_5[3:]], [2], {"last_entry": "15:30"}),
    ("周一至周日皆無休館每日8:30-18:00(16:00後停止售票)", [[["08:30", "18:00"]]] * 7, [], {"last_entry": "16:00"}),
    # 沒寫「週」的休館日、休館字眼寫在前面
    ("09:00-18:00一公休", [[], *[[["09:00", "18:00"]]] * 6], [0], {}),
    ("09:00-17:00日公休", [*EVERY_DAY_9_TO_5[:6], []], [6], {}),
    ("開館時間:11:00-17:00,休館時間:周一、民俗節日、選舉日(實際開館時間,以現場公告為主。)",
     [[], *[[["11:00", "17:00"]]] * 6], [0], {}),
    # 「國定例假日」是國定假日：同一段寫著週二至週日開放
    ("週二至週日 08:30 – 17:30(週一及國定例假日休館,特定連假或光復節除外)",
     [[], *[[["08:30", "17:30"]]] * 6], [0], {"closed_on_holidays": True}),
    ("週二至週六 10:00~17:30週日、週一與國定例假日休館",
     [[], *[[["10:00", "17:30"]]] * 5, []], [0, 6], {"closed_on_holidays": True}),
    ("上午9:00~下午5:00(每週一公休)(逢連續假期不公休,以公告為主)", TUE_TO_SUN_9_TO_5, [0], {}),
    ("週一∼週五9:00∼16:00/(12:00∼13:30休息) 例假日休館(網站/公告)為準",
     [*[[["09:00", "16:00"]]] * 5, [], []], [5, 6], {}),
    # 每月一次的休館、休息時間、只給國定假日的時段，都不影響每週的時段
    ("每月第一個週一休館 09:00-17:00", EVERY_DAY_9_TO_5, [], {}),
    ("09:00-17:00 休息時間:12:00-13:00", EVERY_DAY_9_TO_5, [], {}),
    ("週一至週五 09:00-17:00 國定假日 10:00-16:00", [*EVERY_DAY_9_TO_5[:5], [], []], [5, 6], {}),
    ("週一休館(逢國定假日照常開放，次日休館) 09:00-17:00", TUE_TO_SUN_9_TO_5, [0], {}),
    ("【暫時休館 網路商店正常營運!】詳情請上官網上午9:00 - 下午5:00", [[]] * 7, list(range(7)),
     {"temporarily_closed": True}),
    # 「十一點整」「10 a.m.」「&nbsp」
    ("周三至周一,早上十一點整至晚上九點整", [[["11:00", "21:00"]], [], *[[["11:00", "21:00"]]] * 5], [1], {}),
    ("週二至週日09:00&nbsp-18:00", [[], *[[["09:00", "18:00"]]] * 6], [0], {}),
    ("周一-週五10 a.m.-5 p.m. (採預約制)", [*[[["10:00", "17:00"]]] * 5, [], []], [5, 6], {}),
    # 國定假日跟前面的日子隔著括號：只有國定假日休館
    ("週二~週日(國定假日休館)", None, [], {"closed_on_holidays": True}),
])
def test_real_opening_hours_texts(text, weekly, closed, extra):
    assert hours.parse_text(text) == {"source": "text", "weekly": weekly, "closed_weekdays": closed, **extra}


@pytest.mark.parametrize("text", ["請電話洽詢", "預約制", "11上旬-12月上旬", "", None])
def test_texts_without_hours_give_nothing(text):
    assert hours.parse_text(text) is None


def test_reservation_words():
    assert hours.needs_reservation("開放時間：周一至周日8:00-17:00參觀方式：採預約制")
    assert not hours.needs_reservation("每日開放")


def test_structured_service_times():
    got = hours.from_tourism_service_times([
        {"ServiceDays": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
         "StartTime": "06:00:00", "EndTime": "20:00:00", "EffectiveDate": None, "ExpireDate": None},
        {"ServiceDays": ["Saturday", "Sunday", "PublicHolidays"],
         "StartTime": "04:00:00", "EndTime": "20:00:00", "EffectiveDate": None, "ExpireDate": None},
        {"ServiceDays": ["Monday"], "StartTime": "01:00:00", "EndTime": "02:00:00",
         "EffectiveDate": "2026-07-01", "ExpireDate": "2026-08-31"},   # 有期限的時段不採用
    ])
    assert got["weekly"][0] == [["06:00", "20:00"]]
    assert got["weekly"][6] == [["04:00", "20:00"]]
    assert got["closed_weekdays"] == [] and got["source"] == "structured"
    assert hours.from_tourism_service_times([]) is None


@pytest.mark.parametrize("name, expected", [
    ("臺中市大甲親子館", "parent_child_center"),
    ("新竹縣托育資源中心", "parent_child_center"),
    ("六福水樂園", "water_park"),
    ("臺北市立兒童新樂園", "amusement_park"),
    ("太平山國家森林遊樂區", "hiking_trail"),
    ("花園夜市", "night_market"),
    ("屏東和平共融遊戲場", "playground"),
    ("竹東台泥親子公園", "park"),
    ("國立自然科學博物館", "children_museum"),
    ("國立臺灣博物館", "museum"),
    ("飛牛牧場", "petting_zoo"),
    ("台茂購物中心", "mall"),
    ("Mitsui Outlet Park 林口", "mall"),
    ("Xpark 八景島水族館", "aquarium"),
    ("北極殿", "heritage"),
    ("沒有關鍵字", None),
])
def test_name_keywords(name, expected):
    assert categories.from_name(name) == expected


def test_tourism_classes_are_used_when_the_name_says_nothing():
    assert categories.from_tourism("宜蘭餅發明館", [14]) == "tourist_factory"
    assert categories.from_tourism("某某景點", [12, 19]) == "park"          # 19 比 12 具體
    assert categories.from_tourism("某某景點", [12]) == "other"
    assert categories.tourism_family_place("other", [23]) is False          # 交通場站
    assert categories.tourism_family_place("park", [23, 19]) is None


def test_google_types():
    assert categories.from_google("Some Place", "zoo", ["zoo", "tourist_attraction"]) == "zoo"
    assert categories.from_google("Somewhere", None, ["tourist_attraction", "park"]) == "park"
    assert categories.from_google("大安親子館", "community_center", []) == "parent_child_center"
    assert categories.from_google("Nothing", "restaurant", ["food"]) == "other"


def test_every_category_has_sane_defaults():
    for c in categories.CATEGORIES.values():
        start, end = c.default_open.split("-")
        assert start < end and c.stay_minutes > 0 and c.setting in ("indoor", "outdoor", "mixed")
    assert set(categories.TOURISM_CLASSES.values()) <= set(categories.CATEGORIES)
    assert set(categories.GOOGLE_TYPES.values()) <= set(categories.CATEGORIES)
    assert {key for key, _ in categories.NAME_RULES} <= set(categories.CATEGORIES)
