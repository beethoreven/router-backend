"""LLM 離線分類的共用部分（classification.py）：送給模型的文件、輸出格式、引文驗證、套用到地點。

不連網路、不碰資料庫。送出與收回 batch、寫資料庫的部分在 test_classify.py。
"""

from __future__ import annotations

import pytest

from apps.way_for_fun import age_rules, categories
from apps.way_for_fun import classification as cl

ZOO_TEXT = "園區有哺乳室與尿布台，提供嬰兒車租借。兒童動物區開放 3 歲以上孩童餵食體驗。"
ZOO_FACTS = {"classes": ["自然風景類"], "hours_text": "每日 09:00-17:00", "fee_text": "全票 60 元，6 歲以下免費"}
ZOO_DOC = cl.document("臺北市立動物園", ZOO_TEXT, ZOO_FACTS)

NO_AGES = {"kind": "none", "min_number": "", "min_unit": "", "max_number": "", "max_unit": "",
           "max_exclusive": False, "quote": ""}


def output(**overrides) -> dict:
    """模型的一份輸出（照 SCHEMA 的格式）；預設每個值都有原文支持。"""
    base = {
        "category": {"value": "zoo", "quote": "臺北市立動物園"},
        "family_place": {"value": "yes", "quote": "臺北市立動物園"},
        "setting": {"value": "outdoor", "quote": "兒童動物區"},
        "facilities": [],
        "ages": dict(NO_AGES),
        "confidence": "high",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- 文件與雜湊

def test_the_document_has_only_the_original_text():
    facts = dict(ZOO_FACTS, hours={"weekly": {"1": [["09:00", "17:00"]]}}, facilities=["toilet"], free=True)
    doc = cl.document("臺北市立動物園", ZOO_TEXT, facts)
    assert doc.splitlines() == [
        "名稱：臺北市立動物園",
        "觀光署分類：自然風景類",
        "開放時間：每日 09:00-17:00",
        "票價：全票 60 元，6 歲以下免費",
        f"介紹：{ZOO_TEXT}",
    ]
    # 程式解析或推出來的值（每週時段、設施、免費）不送：送了，模型就會拿它當原文抄。
    assert "toilet" not in doc and "weekly" not in doc
    assert cl.document("某館", "", {}) == "名稱：某館"
    assert cl.document("某館", "", {"museum_type": "歷史類"}) == "名稱：某館\n博物館類型：歷史類"


def test_the_hash_changes_only_when_the_text_sent_to_the_model_changes():
    sha = cl.content_sha256("臺北市立動物園", ZOO_TEXT, ZOO_FACTS)
    assert sha == cl.document_sha256(ZOO_DOC)
    # 營業時間的解析結果、設施、免費這類程式算出來的欄位變了，已經付費的分類照樣算數。
    assert cl.content_sha256("臺北市立動物園", ZOO_TEXT, dict(ZOO_FACTS, hours={"x": 1}, free=False)) == sha
    assert cl.content_sha256("臺北市立動物園", ZOO_TEXT + "。", ZOO_FACTS) != sha
    assert cl.content_sha256("臺北市立動物園", ZOO_TEXT, dict(ZOO_FACTS, fee_text="免費")) != sha


def test_normalize_ignores_width_spacing_punctuation_and_tai():
    assert cl.normalize("臺北市　立 動物園！") == cl.normalize("台北市立動物園")
    assert cl.normalize("ＡＢＣ　１２３") == "abc123"
    assert cl.normalize("親子&amp;家庭") == "親子家庭"
    assert cl.normalize("09：00～17：00") == cl.normalize("09:00-17:00")
    assert cl.normalize(None) == ""


def test_normalize_ignores_what_the_real_open_data_text_carries_and_models_drop_or_rewrite():
    # 觀光署介紹裡真的有的：零寬空白、軟連字號、項目符號、〝〞〔〕‧。模型抄的時候會漏掉或換成別的寫法。
    source = cl.normalize("※園區設有​哺乳室­與〝親子廁所〞〔免費〕，臺北‧動物園■")
    for quote in ("園區設有哺乳室", "「親子廁所」（免費）", "台北·動物園"):
        assert cl.normalize(quote) in source, quote
    # 文字和數字還是要一字不差。
    assert cl.normalize("設有育嬰室") not in source
    assert cl.normalize("3歲以上") not in cl.normalize("4 歲以上")


# ---------------------------------------------------------------- 引文驗證

def test_values_backed_by_quotes_are_adopted():
    facilities = [{"key": "nursing_room", "quote": "哺乳室"}, {"key": "diaper_table", "quote": "尿布台"},
                  {"key": "stroller_rental", "quote": "嬰兒車租借"}, {"key": "nursing_room", "quote": "有哺乳室"}]
    v = cl.verify(output(facilities=facilities), ZOO_DOC)
    assert v == {"category": "zoo", "family_place": True, "setting": "outdoor",
                 "facilities": ["diaper_table", "nursing_room", "stroller_rental"], "confidence": "high"}


def test_values_whose_quote_is_not_in_the_text_are_dropped_and_recorded():
    v = cl.verify(output(
        category={"value": "zoo", "quote": "高雄市壽山動物園"},
        setting={"value": "outdoor", "quote": "園"},                       # 太短，什麼都對得上
        facilities=[{"key": "drinking_fountain", "quote": "飲水機"}, {"key": "elevator", "quote": ""}],
    ), ZOO_DOC)
    assert "category" not in v and "setting" not in v and "facilities" not in v
    assert v["family_place"] is True
    assert [r["field"] for r in v["rejected"]] == ["category", "setting", "facilities", "facilities"]
    assert v["rejected"][0] == {"field": "category", "value": "zoo", "quote": "高雄市壽山動物園"}


def test_quotes_match_across_width_spacing_and_punctuation():
    v = cl.verify(output(category={"value": "zoo", "quote": "台北市立 動物園"},
                         facilities=[{"key": "stroller_rental", "quote": "嬰兒車 租借。"}]), ZOO_DOC)
    assert v["category"] == "zoo" and v["facilities"] == ["stroller_rental"]
    assert "rejected" not in v


def test_category_needs_some_confidence_and_not_a_family_place_needs_high():
    low = cl.verify(output(confidence="low"), ZOO_DOC)
    assert "category" not in low and low["setting"] == "outdoor" and low["confidence"] == "low"
    assert cl.verify(output(confidence="medium"), ZOO_DOC)["category"] == "zoo"
    assert cl.verify(output(confidence="maybe"), ZOO_DOC)["confidence"] == "low"

    no = {"value": "no", "quote": "臺北市立動物園"}
    assert "family_place" not in cl.verify(output(family_place=no, confidence="medium"), ZOO_DOC)
    assert cl.verify(output(family_place=no, confidence="high"), ZOO_DOC)["family_place"] is False
    unknown = cl.verify(output(family_place={"value": "unknown", "quote": ""}), ZOO_DOC)
    assert "family_place" not in unknown and "rejected" not in unknown


@pytest.mark.parametrize("value", ["other", "unknown", "spaceship"])
def test_categories_outside_the_list_are_not_adopted(value):
    v = cl.verify(output(category={"value": value, "quote": "臺北市立動物園"}), ZOO_DOC)
    assert "category" not in v


def test_broken_output_does_not_crash():
    v = cl.verify({"category": None, "facilities": [None, {"key": "toilet"}], "ages": None}, ZOO_DOC)
    assert v["confidence"] == "low"
    assert set(v) <= {"confidence", "rejected"}


# ---------------------------------------------------------------- 年齡限制

def _ages(text, **fields) -> dict | None:
    doc = cl.document("某親子館", f"服務對象：{text}的孩子，需預約。", {})
    ages = dict(NO_AGES, kind="limit", quote=text, **fields)
    out = output(category={"value": "parent_child_center", "quote": "某親子館"},
                 family_place={"value": "yes", "quote": "某親子館"},
                 setting={"value": "indoor", "quote": "某親子館"}, ages=ages)
    return cl.verify(out, doc).get("ages")


NO_MAX = age_rules.VENUE_AGE_NO_MAX


@pytest.mark.parametrize("text, fields, expected", [
    ("未滿 3 歲", {"max_number": "3", "max_unit": "歲", "max_exclusive": True}, (0, 35)),
    ("6 歲以下", {"max_number": "6", "max_unit": "歲"}, (0, 83)),
    ("3 歲以上", {"min_number": "3", "min_unit": "歲"}, (36, NO_MAX)),
    ("三歲以上", {"min_number": "三", "min_unit": "歲"}, (36, NO_MAX)),
    ("1.5 歲以上", {"min_number": "1.5", "min_unit": "歲"}, (18, NO_MAX)),
    ("0 至 6 歲", {"min_number": "0", "min_unit": "歲", "max_number": "6", "max_unit": "歲"}, (0, 83)),
    # 單位只寫在後面：沒寫單位的那一邊沿用另一邊的。
    ("0 至 6 歲", {"min_number": "0", "max_number": "6", "max_unit": "歲"}, (0, 83)),
    ("2-12 歲", {"min_number": "2", "max_number": "12", "max_unit": "歲"}, (24, 155)),
    ("6 個月以上", {"min_number": "6", "min_unit": "個月"}, (6, NO_MAX)),
    ("12 個月以下", {"max_number": "12", "max_unit": "個月"}, (0, 12)),
    ("未滿 18 個月", {"max_number": "18", "max_unit": "個月", "max_exclusive": True}, (0, 17)),
    ("十二歲以下", {"max_number": "十二", "max_unit": "歲"}, (0, 155)),
])
def test_ages_are_converted_by_the_program(text, fields, expected):
    ages = _ages(text, **fields)
    assert (ages["min_months"], ages["max_months"]) == expected


@pytest.mark.parametrize("text, fields", [
    ("3 歲以上", {"min_number": "4", "min_unit": "歲"}),                  # 數字不在引文裡
    ("3 歲以上", {"min_number": "3", "min_unit": "個月"}),                # 單位不在引文裡
    ("3 歲以上", {"min_number": "3"}),                                    # 兩邊都沒有單位
    ("6 至 3 歲", {"min_number": "6", "min_unit": "歲", "max_number": "3", "max_unit": "歲"}),
    ("300 歲以下", {"max_number": "300", "max_unit": "歲"}),
    ("幾歲都可以", {}),
    # 抄錯一位數：「12」裡的 2、「十二」裡的二都不是完整的數，不能變成擋人的年齡限制。
    ("12 歲以下", {"max_number": "2", "max_unit": "歲"}),
    ("十二歲以下", {"max_number": "二", "max_unit": "歲"}),
    ("112 年起，3 歲以上", {"min_number": "12", "min_unit": "歲"}),
    # 數字是完整的數、單位也在引文裡，但數字後面不是單位（是樓層）。
    ("2 樓遊戲區，限 3 歲", {"min_number": "2", "min_unit": "歲"}),
])
def test_ages_that_do_not_match_the_quote_are_dropped(text, fields):
    assert _ages(text, **fields) is None


def test_suggested_ages_are_not_limits():
    doc = cl.document("某館", "建議 3 歲以上參加。", {})
    ages = dict(NO_AGES, kind="suggested", min_number="3", min_unit="歲", quote="建議 3 歲以上參加")
    v = cl.verify(output(category={"value": "museum", "quote": "某館"},
                         family_place={"value": "yes", "quote": "某館"},
                         setting={"value": "indoor", "quote": "某館"}, ages=ages), doc)
    assert "ages" not in v and "rejected" not in v


# ---------------------------------------------------------------- 套用到地點

def test_apply_changes_category_and_follows_its_setting():
    category, setting, facts = cl.apply("other", "mixed", {"facilities": ["toilet"]},
                                        {"category": "museum", "facilities": ["nursing_room"], "confidence": "high"})
    assert (category, setting) == ("museum", categories.CATEGORIES["museum"].setting)
    assert facts["facilities"] == ["nursing_room", "toilet"]


def test_apply_uses_the_verified_setting_and_keeps_the_seed_ages():
    original = {"ages": {"min_months": 0, "max_months": 71}}
    category, setting, facts = cl.apply("park", "outdoor", original, {
        "setting": "mixed", "ages": {"min_months": 36, "max_months": NO_MAX}})
    assert (category, setting) == ("park", "mixed")
    assert facts["ages"] == {"min_months": 0, "max_months": 71}   # 人工整理的年齡比較準
    _, _, added = cl.apply("park", "outdoor", {}, {"ages": {"min_months": 36, "max_months": NO_MAX}})
    assert added["ages"] == {"min_months": 36, "max_months": NO_MAX}
    assert original == {"ages": {"min_months": 0, "max_months": 71}}   # 不改到傳進來的 facts


@pytest.mark.parametrize("verified", [None, {}, {"unknown_reason": "refusal"}, {"confidence": "low"}])
def test_apply_without_usable_values_changes_nothing(verified):
    assert cl.apply("park", "outdoor", {"free": True}, verified) == ("park", "outdoor", {"free": True})


# ---------------------------------------------------------------- 輸出格式

def _objects(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from _objects(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _objects(value)


def test_the_schema_is_strict_enough_for_structured_outputs():
    objects = list(_objects(cl.SCHEMA))
    assert len(objects) >= 6
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert sorted(obj["required"]) == sorted(obj["properties"])


def test_the_schema_and_prompt_cover_every_category_and_facility():
    ours = [k for k in categories.CATEGORIES if k != "other"]
    assert cl.SCHEMA["properties"]["category"]["properties"]["value"]["enum"] == [*ours, "unknown"]
    assert sorted(cl.CATEGORY_HINTS) == sorted(ours)
    facility_enum = cl.SCHEMA["properties"]["facilities"]["items"]["properties"]["key"]["enum"]
    assert facility_enum == list(age_rules.FACILITY_LABELS)
    assert sorted(cl.FACILITY_HINTS) == sorted(age_rules.FACILITY_LABELS)
    for key in [*ours, *age_rules.FACILITY_LABELS]:
        assert f"{key}：" in cl.SYSTEM_PROMPT


def test_the_programs_own_labels_are_not_evidence():
    """「名稱」「介紹」這些標籤是程式加的，不是原文：拿來當引文不能佐證任何值。"""
    doc = cl.document("某公園", "綠地很大，有沙坑。", {"hours_text": "全天開放"})
    v = cl.verify(output(category={"value": "zoo", "quote": "名稱"},
                         family_place={"value": "no", "quote": "介紹："},
                         setting={"value": "indoor", "quote": "開放時間"}), doc)
    assert "category" not in v and "family_place" not in v and "setting" not in v
    assert {r["field"] for r in v["rejected"]} == {"category", "family_place", "setting"}


def test_a_quote_may_not_join_two_fields_but_may_span_lines_inside_one():
    doc = cl.document("某公園", "第一段介紹。\n第二段：有哺乳室。", {"fee_text": "免費"})
    joined = cl.verify(output(setting={"value": "outdoor", "quote": "某公園免費"}), doc)     # 名稱接票價
    assert "setting" not in joined
    spanning = cl.verify(output(facilities=[{"key": "nursing_room", "quote": "第一段介紹。第二段：有哺乳室"}]), doc)
    assert spanning["facilities"] == ["nursing_room"]
