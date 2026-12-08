"""LLM 離線分類的共用部分：送給模型的文件、輸出格式、引文驗證，以及快取怎麼套用結果。

分工：
    importers/classify.py   本機 CLI：挑要分類的地點，用 Message Batches API 送給 Claude，
                            結果寫進 place_classifications。只有它會 import anthropic。
    這個模組                 匯入器和地點快取（cache.py）都會用到：文件的格式與雜湊、輸出的 JSON schema、
                            引文驗證、把驗證過的結果套到地點上。不連網路，也不 import anthropic。

★ 只送政府開放資料的文字（名稱、觀光署分類、開放時間與票價的文字、介紹），不送 Google 的任何內容：
  Google 條款不允許把它的內容交給 LLM 再把結果存起來。
★ 模型給的每個值都要附原文的引文。引文正規化之後不是原文的子字串，那個值就當作不知道（verify）。
  模型只負責「抄」：年齡只抄原文的數字和單位，換算成月由程式做。
★ 營業時間不交給模型：結構化的結果沒辦法用引文驗證，排行程時又以 Google 的營業時間為主。
  只用正規式解析得到的（hours.py）。
★ 文件的雜湊（content_sha256）只算送給模型的文字。匯入器改了營業時間的解析或類別規則，
  已經付費的分類不會失效；原文有變才需要重新分類。
"""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from typing import Mapping

from . import age_rules, categories

MODEL = "claude-haiku-5-5"
# 系統提示或輸出格式有實質修改時就改這個版本：分類 CLI 會把每一筆用新版本重跑一次。
PROMPT_VERSION = "2026-12-08"

CONFIDENCE = ("high", "medium", "low")
SETTINGS = ("indoor", "outdoor", "mixed")
AGE_UNITS = ("歲", "個月")

# 給模型看的類別說明。鍵要跟 categories.CATEGORIES 一致（other 除外：模型對不到就回 unknown）。
CATEGORY_HINTS = {
    "parent_child_center": "親子館、托育資源中心、兒童遊戲室（政府或公益單位經營）",
    "library": "圖書館、兒童圖書室",
    "park": "公園、都會公園、河濱公園、親水公園、綠地",
    "botanical_garden": "植物園、花園、花海、庭園",
    "aquarium": "水族館、海洋館",
    "indoor_playground": "室內兒童樂園、室內遊戲場（通常收費）",
    "mall": "購物中心、百貨公司、商場、Outlet",
    "zoo": "動物園",
    "farm": "休閒農場、觀光果園、茶園、農場（原文沒寫可以餵食或觸摸動物）",
    "easy_trail": "平坦好走的步道、自行車道、環湖或河濱步道（可以推嬰兒車）",
    "indoor_pool": "室內溫水游泳池",
    "children_museum": "兒童博物館、科學館、科教館、探索館、天文館",
    "museum": "博物館、美術館、文物館、紀念館、展示館、藝文展覽空間",
    "playground": "遊戲場、共融遊戲場、兒童遊樂設施",
    "petting_zoo": "牧場、可以餵食或觸摸動物的農場或園區",
    "water_park": "戶外水上樂園、戲水區",
    "beach": "海灘、海水浴場、沙灘",
    "amusement_park": "遊樂園、主題樂園（有機械遊樂設施）",
    "performance": "劇院、音樂廳、展演廳",
    "night_market": "夜市",
    "hiking_trail": "登山步道、森林遊樂區、山區步道、要爬坡的步道",
    "day_market": "市集、老街、商圈、觀光市場",
    "tourist_factory": "觀光工廠",
    "heritage": "古蹟、歷史建築、寺廟、教堂、紀念碑、聚落",
}

# 給模型看的設施說明。鍵要跟 age_rules.FACILITY_LABELS 一致。
FACILITY_HINTS = {
    "nursing_room": "哺集乳室、哺乳室",
    "family_toilet": "親子廁所",
    "diaper_table": "尿布台、換尿布的地方",
    "toilet": "廁所、洗手間",
    "accessible_toilet": "無障礙廁所",
    "elevator": "電梯",
    "accessible_route": "無障礙通道、無障礙坡道、可以推嬰兒車的路線",
    "stroller_rental": "嬰兒車或推車租借",
    "drinking_fountain": "飲水機",
    "parking": "停車場",
}


def _category_lines() -> str:
    return "\n".join(f"   {key}：{CATEGORY_HINTS[key]}" for key in categories.CATEGORIES if key != "other")


def _facility_lines() -> str:
    return "\n".join(f"   {key}：{FACILITY_HINTS[key]}" for key in age_rules.FACILITY_LABELS)


SYSTEM_PROMPT = f"""你要替台灣的出遊地點資料分類，給一個「帶 0 到 6 歲幼兒出遊」的推薦網站使用。
使用者訊息是政府開放資料裡的一筆地點：名稱、分類、開放時間、票價、介紹。只能根據這段文字判斷，不要用你自己知道的其他資訊。

規則：
1. 每個值都要附 quote：從使用者訊息逐字複製、能支持這個值的一小段原文（2 到 40 個字）。不要改字、不要翻譯、不要把不相連的兩段接在一起。
2. 原文沒有寫、或你沒有把握時，值用 unknown（年齡用 none；設施不要列），quote 用空字串。寧可回答 unknown，不要猜。
3. category：從下面選一個最符合的；都不符合就用 unknown。
{_category_lines()}
4. family_place：這個地點能不能當作一般家庭出遊的目的地。
   yes：開放一般民眾參觀或遊玩（公園、博物館、古蹟、步道、農場、商圈都算，不論適不適合幼兒）。
   no：不是出遊的目的地，例如只提供住宿或餐飲、只接受團體預約、殯葬設施、軍事或管制區、原文寫明已經停止開放。
   unknown：看不出來。
5. setting：主要的活動在室內（indoor）、戶外（outdoor），或兩者都有（mixed）。
6. facilities：只列原文明確寫「有」的設施，每一項附原文。可以用的代碼：
{_facility_lines()}
7. ages：原文寫明服務對象、入場或參加活動的年齡限制時，kind 用 limit；只是「建議」「適合」幾歲時用 suggested；沒寫年齡用 none。
   min_number、max_number 只抄原文的數字（例如 "3"、"0.5"、"三"），沒寫就用空字串；min_unit、max_unit 是原文的單位（歲或個月），沒寫就用空字串。
   原文是「未滿」這種不包含上限的寫法時，max_exclusive 用 true，其他情況用 false。
   「未滿 X 歲需家長陪同」「X 歲以下免費」這類陪同或票價的規定，不是年齡限制。
8. confidence：你對 category 的把握（high、medium、low）。"""


def _choice(values: list[str] | tuple[str, ...]) -> dict:
    return {"type": "object",
            "properties": {"value": {"type": "string", "enum": list(values)}, "quote": {"type": "string"}},
            "required": ["value", "quote"], "additionalProperties": False}


SCHEMA = {
    "type": "object",
    "properties": {
        "category": _choice([*(k for k in categories.CATEGORIES if k != "other"), "unknown"]),
        "family_place": _choice(["yes", "no", "unknown"]),
        "setting": _choice([*SETTINGS, "unknown"]),
        "facilities": {
            "type": "array",
            "items": {"type": "object",
                      "properties": {"key": {"type": "string", "enum": list(age_rules.FACILITY_LABELS)},
                                     "quote": {"type": "string"}},
                      "required": ["key", "quote"], "additionalProperties": False},
        },
        "ages": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["limit", "suggested", "none"]},
                "min_number": {"type": "string"},
                "min_unit": {"type": "string", "enum": [*AGE_UNITS, ""]},
                "max_number": {"type": "string"},
                "max_unit": {"type": "string", "enum": [*AGE_UNITS, ""]},
                "max_exclusive": {"type": "boolean"},
                "quote": {"type": "string"},
            },
            "required": ["kind", "min_number", "min_unit", "max_number", "max_unit", "max_exclusive", "quote"],
            "additionalProperties": False,
        },
        "confidence": {"type": "string", "enum": list(CONFIDENCE)},
    },
    "required": ["category", "family_place", "setting", "facilities", "ages", "confidence"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------- 文件與雜湊

_LABELS = ("名稱", "觀光署分類", "博物館類型", "開放時間", "票價", "介紹")


def document(name: str, description: str, facts: Mapping) -> str:
    """送給模型的文字。只放原文，不放程式解析或推出來的值。"""
    lines = [f"名稱：{name}"]
    classes = [str(c) for c in facts.get("classes") or ()]
    if classes:
        lines.append("觀光署分類：" + "、".join(classes))
    if facts.get("museum_type"):
        lines.append(f"博物館類型：{facts['museum_type']}")
    if facts.get("hours_text"):
        lines.append(f"開放時間：{facts['hours_text']}")
    if facts.get("fee_text"):
        lines.append(f"票價：{facts['fee_text']}")
    if description:
        lines.append(f"介紹：{description}")
    return "\n".join(lines)


def _fields(doc: str) -> list[str]:
    """document() 的文字拆回各欄的原文，拿掉程式自己加的標籤（「名稱：」「介紹：」…）。

    引文只能出自原文：標籤是程式寫的，拿「名稱」兩個字當引文不能佐證任何值。
    欄位裡本來就有換行（介紹常常有），沒有標籤開頭的行接在上一欄後面。
    """
    fields: list[list[str]] = []
    for line in doc.split("\n"):
        label, sep, rest = line.partition("：")
        if sep and label in _LABELS:
            fields.append([rest])
        elif fields:
            fields[-1].append(line)
        else:
            fields.append([line])
    return ["\n".join(f) for f in fields]


def document_sha256(doc: str) -> str:
    return hashlib.sha256(doc.encode()).hexdigest()


def content_sha256(name: str, description: str, facts: Mapping) -> str:
    """places.content_sha256：匯入時算好存起來，快取靠它判斷分類結果還算不算數。"""
    return document_sha256(document(name, description, facts))


# ---------------------------------------------------------------- 引文驗證

def normalize(text: str) -> str:
    """比對引文用：只留文字和數字（Unicode 的 L、N 類），其他一律不看。

    模型抄引文時常把標點和符號換成別的寫法（全形半形、〝〞換成「」、‧換成·、〔〕換成（）、波浪號、
    破折號），也會漏掉看不見的字元。觀光署的介紹裡就有零寬空白（U+200B）、軟連字號、私用區字元和
    ※■●◆這類項目符號；只比對文字和數字，這些都不會讓正確的引文被當成對不上。
    """
    text = unicodedata.normalize("NFKC", html.unescape(text or "")).replace("臺", "台").casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] in "LN")


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _number(text: str) -> float | None:
    """原文的數字：阿拉伯數字（可以有小數）或 99 以內的中文數字。"""
    text = unicodedata.normalize("NFKC", text or "").strip()
    if re.fullmatch(r"\d{1,3}(\.\d)?", text):
        return float(text)
    if text in _CN_DIGITS:
        return float(_CN_DIGITS[text])
    m = re.fullmatch(r"([一二三四五六七八九])?十([一二三四五六七八九])?", text)
    if m:
        return float(_CN_DIGITS.get(m.group(1), 1) * 10 + _CN_DIGITS.get(m.group(2), 0))
    return None


def _months(number: float, unit: str, *, upper: bool, exclusive: bool) -> int:
    """原文的年齡換成月。上限以「整歲」計：「6 歲以下」包含 6 歲的孩子，是 83 個月。"""
    if unit == "個月":
        return int(number) - (1 if upper and exclusive else 0)
    if not upper:
        return round(number * 12)
    if number == int(number):
        return int(number) * 12 - 1 if exclusive else (int(number) + 1) * 12 - 1
    return round(number * 12) - (1 if exclusive else 0)


_CN_NUMERALS = "〇零一二三四五六七八九十兩"


def _number_in(raw: str, quote: str) -> tuple[bool, bool]:
    """數字是不是引文裡一個完整的數（「12 歲」的 2、「十二」的二都不算），以及它後面是不是緊接著單位。"""
    text = "".join(ch for ch in unicodedata.normalize("NFKC", quote).replace("臺", "台")
                   if not ch.isspace() and unicodedata.category(ch) != "Cf")
    raw = unicodedata.normalize("NFKC", raw).strip()
    after_digits = "0-9." + (_CN_NUMERALS if raw[:1] in _CN_NUMERALS else "")
    found = adjacent = False
    for m in re.finditer(rf"(?<![0-9.{_CN_NUMERALS}]){re.escape(raw)}(?![{after_digits}])", text):
        found = True
        if re.match(r"(足?歲|個?月)", text[m.end():]):
            adjacent = True
    return found, adjacent


def _ages(ages: Mapping, quote_norm: str, quote: str | None = None) -> dict | None:
    """模型抄下的年齡限制 → {"min_months", "max_months"}；對不上引文或不合理就回 None。

    數字要是引文裡完整的一個數，而且至少有一邊的數字後面緊接著單位：抄錯一位數（「12 歲」抄成 2）
    會變成擋人的年齡限制，不能只看是不是子字串。
    """
    quote = quote_norm if quote is None else quote
    any_adjacent = False
    units = {side: ages.get(f"{side}_unit") or "" for side in ("min", "max")}
    # 「0 至 6 歲」「2-12 歲」只在後面寫一次單位：沒寫單位的那一邊沿用另一邊的。
    units = {"min": units["min"] or units["max"], "max": units["max"] or units["min"]}
    bounds = []
    for side in ("min", "max"):
        raw, unit = str(ages.get(f"{side}_number") or ""), units[side]
        if not raw:
            bounds.append(None)
            continue
        number = _number(raw)
        if number is None or unit not in AGE_UNITS or normalize(raw) not in quote_norm:
            return None
        found, adjacent = _number_in(raw, quote)
        if not found:
            return None
        any_adjacent = any_adjacent or adjacent
        if ("月" if unit == "個月" else unit) not in quote_norm:
            return None
        bounds.append(_months(number, unit, upper=side == "max", exclusive=bool(ages.get("max_exclusive"))))
    first, last = bounds
    if (first is None and last is None) or not any_adjacent:
        return None
    first = 0 if first is None else first
    last = age_rules.VENUE_AGE_NO_MAX if last is None else last
    if not (0 <= first <= 216 and first <= last and (last <= 216 or last == age_rules.VENUE_AGE_NO_MAX)):
        return None
    return {"min_months": first, "max_months": last}


def verify(output: Mapping, doc: str) -> dict:
    """模型的輸出 → 真正採用的值（存進 place_classifications.verified）。

    沒採用的值不寫；引文對不上原文的記在 rejected。類別要模型有一定把握（high、medium）才採用；
    「不是出遊地點」會讓地點整個不出現在推薦裡，所以要 high 才採用。
    """
    sources = [s for s in (normalize(f) for f in _fields(doc)) if s]
    verified: dict = {}
    rejected: list[dict] = []
    confidence = output.get("confidence") if output.get("confidence") in CONFIDENCE else "low"

    def supported(field: str, value, quote) -> str | None:
        q = normalize(str(quote or ""))
        if len(q) >= 2 and any(q in s for s in sources):
            return q
        rejected.append({"field": field, "value": value, "quote": str(quote or "")[:80]})
        return None

    category = (output.get("category") or {}).get("value")
    if category in categories.CATEGORIES and category != "other" and confidence in ("high", "medium"):
        if supported("category", category, output["category"].get("quote")):
            verified["category"] = category

    family = (output.get("family_place") or {}).get("value")
    if family == "yes" or (family == "no" and confidence == "high"):
        if supported("family_place", family, output["family_place"].get("quote")):
            verified["family_place"] = family == "yes"

    setting = (output.get("setting") or {}).get("value")
    if setting in SETTINGS and supported("setting", setting, output["setting"].get("quote")):
        verified["setting"] = setting

    facilities = []
    for item in output.get("facilities") or ():
        key = (item or {}).get("key")
        if key in age_rules.FACILITY_LABELS and supported("facilities", key, item.get("quote")):
            facilities.append(key)
    if facilities:
        verified["facilities"] = sorted(set(facilities))

    ages = output.get("ages") or {}
    if ages.get("kind") == "limit":
        quote = supported("ages", "limit", ages.get("quote"))
        if quote:
            parsed = _ages(ages, quote, str(ages.get("quote") or ""))
            if parsed:
                verified["ages"] = parsed
            else:
                rejected.append({"field": "ages", "value": "unparsed", "quote": str(ages.get("quote") or "")[:80]})

    verified["confidence"] = confidence
    if rejected:
        verified["rejected"] = rejected
    return verified


# ---------------------------------------------------------------- 套用到地點（cache.py）

def apply(category: str, setting: str, facts: Mapping, verified: Mapping | None) -> tuple[str, str, dict]:
    """把驗證過的分類套到一個地點上，回傳（類別, 室內戶外, facts）。

    設施是聯集；場館寫明的年齡只在原本沒有時補上（親子館名冊的年齡是人工整理的，比較準）。
    換了類別、模型又沒說室內戶外時，室內戶外跟著新類別的預設值。
    """
    facts = dict(facts)
    if not verified:
        return category, setting, facts
    new_category = verified.get("category")
    if new_category in categories.CATEGORIES and new_category != category:
        category = new_category
        setting = categories.CATEGORIES[category].setting
    if verified.get("setting") in SETTINGS:
        setting = verified["setting"]
    extra = [k for k in verified.get("facilities") or () if k in age_rules.FACILITY_LABELS]
    if extra:
        facts["facilities"] = sorted(set(facts.get("facilities") or ()) | set(extra))
    ages = verified.get("ages")
    if isinstance(ages, Mapping) and "ages" not in facts:
        facts["ages"] = {"min_months": ages["min_months"], "max_months": ages["max_months"]}
    return category, setting, facts
