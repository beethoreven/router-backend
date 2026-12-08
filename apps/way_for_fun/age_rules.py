"""年齡規則：類別 × 年齡段的適合度分數、一句理由、條件標籤、設施權重。

★ 分數是依 AAP、CDC、WHO、FDA、疾管署、國健署與台灣法規做的設計判斷，不是醫療建議，介面要標示
  （DISCLAIMER）。改了任何分數、理由、標籤或權重，RULE_VERSION 一定要跟著改。
★ 寫成資料、有完整性測試（tests/way_for_fun/test_age_rules.py）：每個類別 × 年齡段都有分數和理由，
  每個標籤都有來源，block 只用在有權威依據的情況。
★ 觀光工廠、古蹟宗教、其他這三類沒有直接的文獻，是比照同類場所推的（JUDGMENT_CATEGORIES）。
  「其他」是類別不明，一律給 1 分：不擋掉，但不會排在已知適合的地點前面。
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

RULE_VERSION = "2026-12-08.1"

DISCLAIMER = "年齡適合度是依公開的育兒與安全建議整理的參考，不是醫療建議。"

SCORE_LABELS = {0: "不建議", 1: "可以去，但不特別適合", 2: "適合", 3: "很適合"}

# 類別 → 年齡段 A–G（0–3 個月、4–5 個月、6–11 個月、1 歲、2 歲、3–4 歲、5–6 歲）的分數。
SCORES: dict[str, tuple[int, ...]] = {
    "parent_child_center": (1, 2, 3, 3, 3, 3, 2),
    "library":             (2, 2, 3, 3, 3, 3, 3),
    "park":                (2, 2, 3, 3, 3, 3, 3),
    "botanical_garden":    (2, 2, 3, 3, 3, 3, 3),
    "aquarium":            (1, 2, 2, 3, 3, 3, 3),
    "indoor_playground":   (0, 1, 2, 3, 3, 3, 3),
    "mall":                (1, 2, 2, 3, 3, 3, 2),
    "zoo":                 (1, 1, 2, 3, 3, 3, 3),
    "farm":                (1, 1, 2, 3, 3, 3, 3),
    "easy_trail":          (1, 2, 2, 2, 3, 3, 3),
    "indoor_pool":         (0, 1, 2, 2, 3, 3, 3),
    "children_museum":     (1, 1, 1, 2, 3, 3, 3),
    "museum":              (1, 1, 1, 1, 2, 2, 3),
    "playground":          (1, 1, 1, 2, 3, 3, 3),
    "petting_zoo":         (0, 0, 1, 2, 2, 2, 3),
    "water_park":          (0, 0, 1, 2, 2, 3, 3),
    "beach":               (0, 0, 1, 2, 2, 3, 3),
    "amusement_park":      (0, 0, 1, 1, 2, 3, 3),
    "performance":         (0, 0, 1, 1, 1, 2, 2),
    "night_market":        (0, 0, 1, 1, 1, 2, 2),
    "hiking_trail":        (0, 1, 1, 1, 1, 2, 2),
    "day_market":          (1, 1, 1, 2, 2, 2, 2),
    "tourist_factory":     (1, 1, 1, 2, 2, 3, 3),
    "heritage":            (1, 1, 1, 1, 1, 2, 2),
    "other":               (1, 1, 1, 1, 1, 1, 1),
}

JUDGMENT_CATEGORIES = frozenset({"tourist_factory", "heritage", "other"})

# 一句理由：類別 → ((適用的年齡段, 理由), ...)，每個年齡段剛好一句。
REASONS: dict[str, tuple[tuple[str, str], ...]] = {
    "parent_child_center": (
        ("A", "這個月齡還不太會玩，主要是換個環境、跟其他爸媽交流"),
        ("B", "可以趴著玩、看別的小孩，室內有冷氣"),
        ("C", "可以爬、可以一起玩，室內有冷氣"),
        ("DEF", "有適合這個年齡的玩具和活動，室內有冷氣"),
        ("G", "多數親子館收到 6 歲，還能玩，但設施偏幼兒"),
    ),
    "library": (
        ("AB", "安靜、有冷氣，可以念繪本給寶寶聽"),
        ("CDEF", "兒童區有繪本和軟墊，適合一起讀故事"),
        ("G", "可以自己挑書，很多館有說故事時間"),
    ),
    "park": (
        ("AB", "推車散步透透氣，注意遮陽"),
        ("C", "可以在草地上爬、看樹看人，注意遮陽"),
        ("DEFG", "空間大可以走跑，很多公園有兒童遊戲場"),
    ),
    "botanical_garden": (
        ("AB", "推車散步、看看綠色植物，注意遮陽"),
        ("C", "可以看花看葉子、推車散步"),
        ("DEFG", "可以認識花草、到處走走"),
    ),
    "aquarium": (
        ("A", "光線暗、人多，這個月齡看不太到，主要是在有冷氣的室內散步"),
        ("BC", "會被會動的魚和燈光吸引，室內有冷氣"),
        ("DEFG", "看魚很吸引這個年齡的孩子，室內有冷氣"),
    ),
    "indoor_playground": (
        ("A", "設施是給會爬會走的孩子用的，這個月齡不建議"),
        ("B", "多半只能在旁邊看，人多病菌也多"),
        ("C", "有爬行區的場地比較適合，選有嬰兒區的"),
        ("DEFG", "可以爬、溜、跳，消耗體力，室內有冷氣"),
    ),
    "mall": (
        ("A", "有冷氣，大型百貨依法要有哺集乳室；人多吵雜，待短一點"),
        ("BC", "有冷氣，大型百貨依法要有哺集乳室，適合短時間逛"),
        ("DEF", "很多購物中心有兒童遊戲區，下雨天也能去"),
        ("G", "可以逛玩具店、遊戲區，但對大孩子吸引力較低"),
    ),
    "zoo": (
        ("AB", "動物離得遠、寶寶看不太到；園區大，大半時間在推車上"),
        ("C", "開始會看會動的動物，園區大，注意推車時間和遮陽"),
        ("DEFG", "看動物最吸引這個年齡，園區大，記得休息和遮陽"),
    ),
    "farm": (
        ("AB", "戶外為主、路面不一定平，寶寶能參與的不多"),
        ("C", "可以看看植物和動物，注意遮陽和防蚊"),
        ("DEFG", "可以採果、看動物、在草地跑跳"),
    ),
    "easy_trail": (
        ("A", "路面平緩才適合推車散步，注意遮陽"),
        ("BCD", "推車可以走的平緩步道，適合透氣散步"),
        ("EFG", "孩子可以自己走一段，大人也輕鬆"),
    ),
    "indoor_pool": (
        ("A", "這個月齡不建議帶去泳池：水溫、消毒水和人多都不適合"),
        ("B", "下水要很小心：注意水溫、消毒水，一定要大人抱著"),
        ("C", "可以讓寶寶玩水，滿 1 歲才建議上游泳課（AAP）"),
        ("D", "滿 1 歲可以開始上游泳課（AAP），玩水時大人要在一臂之內"),
        ("EFG", "可以玩水、上游泳課，大人要在一臂之內"),
    ),
    "children_museum": (
        ("ABC", "展品多是給會走、會動手的孩子，這個年齡參與不多"),
        ("D", "有些展區可以摸、可以按，1 歲開始有興趣"),
        ("EFG", "動手玩的展品很適合這個年齡"),
    ),
    "museum": (
        ("ABC", "安靜、有冷氣，推車散步可以，但寶寶參與不多"),
        ("D", "1 歲好動、展品不能摸，待短一點"),
        ("EF", "部分展覽有兒童導覽或體驗區"),
        ("G", "開始看得懂展覽，可以挑有兒童導覽的"),
    ),
    "playground": (
        ("ABC", "多數遊具是給 2 歲以上的孩子設計的，寶寶能玩的不多"),
        ("D", "可以玩矮的溜滑梯和沙坑，大人要在旁邊"),
        ("EFG", "遊具是為 2–12 歲設計的，正適合這個年齡"),
    ),
    "petting_zoo": (
        ("AB", "5 歲以下接觸動物容易感染病菌（CDC），這個月齡不建議"),
        ("C", "可以遠遠看動物，摸了動物一定要洗手"),
        ("DEF", "可以餵、可以摸，5 歲以下摸完一定要用肥皂洗手（CDC）"),
        ("G", "可以餵、可以摸，摸完要洗手"),
    ),
    "water_park": (
        ("AB", "6 個月以下要避免直接日曬（AAP、FDA），不建議"),
        ("C", "只能玩很淺的幼兒區，注意日曬和水溫"),
        ("DE", "可以玩幼兒戲水區，大人要在一臂之內"),
        ("FG", "可以玩戲水區，注意防曬和補水"),
    ),
    "beach": (
        ("AB", "6 個月以下要避免直接日曬（AAP、FDA），不建議"),
        ("C", "可以坐在陰影下玩沙，注意日曬，別讓沙子進嘴巴"),
        ("DE", "可以玩沙、踏浪，大人要一直在旁邊"),
        ("FG", "玩沙、玩水都很適合，注意防曬和浪況"),
    ),
    "amusement_park": (
        ("AB", "幾乎沒有這個年齡能玩的設施，人多又曬"),
        ("CD", "能玩的設施很少，大多時間在推車上"),
        ("E", "有些幼兒設施可以玩，注意身高限制"),
        ("FG", "設施多有身高限制，這個年齡能玩的變多"),
    ),
    "performance": (
        ("AB", "音量大、場內不能走動，不建議"),
        ("CDE", "一般表演音量大、要坐很久，選兒童劇比較適合"),
        ("FG", "可以看兒童劇或親子音樂會"),
    ),
    "night_market": (
        ("AB", "人多、吵、油煙重，不建議"),
        ("CDE", "人擠、推車難走、吵雜，待短一點"),
        ("FG", "可以吃小吃、玩遊戲攤，注意人多"),
    ),
    "hiking_trail": (
        ("A", "路面不平、推車難走，這個月齡不建議走長步道"),
        ("BCDE", "推車多半不能走，要用背巾或揹架，路程不要太長"),
        ("FG", "孩子可以自己走一段短程步道"),
    ),
    "day_market": (
        ("ABC", "人多吵雜、推車不好走，待短一點"),
        ("DEFG", "可以看看逛逛、吃小吃，注意人多"),
    ),
    "tourist_factory": (
        ("ABC", "有冷氣，但導覽和 DIY 多是給大孩子的"),
        ("DE", "可以參觀，DIY 活動多半是給大一點的孩子"),
        ("FG", "參觀和 DIY 都適合這個年齡"),
    ),
    "heritage": (
        ("ABCDE", "以參觀為主，孩子能參與的不多；廟宇燒香的煙多，待短一點"),
        ("FG", "可以聽故事、認識歷史；廟宇燒香的煙多要注意"),
    ),
    "other": (
        ("ABCDEFG", "類別不明，請自己確認適不適合"),
    ),
}


@dataclass(frozen=True)
class TagRule:
    """一條條件標籤規則：類別、室內外、月齡都符合時，地點卡片上出現這個標籤。"""

    code: str
    level: str                          # block（不建議，分數直接是 0）/ warn / info
    source: str                         # 依據的機構，介面會一起顯示
    first_month: int
    last_month: int
    text: str
    categories: frozenset[str] | None = None   # None = 不限類別
    settings: frozenset[str] | None = None     # None = 不限室內外
    # 行程規劃要遵守或提醒的事（planner 讀）：
    #   avoid_outdoor: (開始, 結束)  戶外停留盡量不要落在這段時間
    #   max_restraint_minutes: N    推車、背巾、汽座連續不要超過 N 分
    planner_effect: Mapping | None = None


_LONG_STROLLER = frozenset({"zoo", "amusement_park", "botanical_garden", "easy_trail", "farm", "mall", "aquarium",
                            "museum", "children_museum", "night_market", "day_market"})
_CROWDED = frozenset({"parent_child_center", "indoor_playground", "mall", "children_museum", "aquarium",
                      "performance", "night_market", "amusement_park", "day_market"})
_ANIMALS = frozenset({"petting_zoo", "farm", "zoo"})
_NOISY = frozenset({"performance", "night_market", "amusement_park"})
_MOSQUITOES = frozenset({"park", "botanical_garden", "easy_trail", "hiking_trail", "farm", "petting_zoo", "zoo"})
_OUTDOOR = frozenset({"outdoor"})

TAG_RULES: tuple[TagRule, ...] = (
    TagRule("SUN_U6M", "block", "AAP、FDA", 0, 5,
            "6 個月以下要避免直接日曬，海灘和戶外水上樂園不建議",
            categories=frozenset({"beach", "water_park"})),
    TagRule("HEAT_MIDDAY", "warn", "AAP", 0, 5,
            "6 個月以下 10–16 時盡量不要曬到太陽，戶外行程排在早上或傍晚",
            settings=_OUTDOOR, planner_effect=MappingProxyType({"avoid_outdoor": ("10:00", "16:00")})),
    TagRule("HEAT_MIDDAY", "warn", "FDA、國健署", 6, 83,
            "戶外行程避開 10–14 時的大太陽",
            settings=_OUTDOOR, planner_effect=MappingProxyType({"avoid_outdoor": ("10:00", "14:00")})),
    TagRule("SUNSCREEN_6M", "info", "FDA、AAP", 0, 5,
            "6 個月以下不建議擦防曬，用帽子、薄長袖、遮陽篷擋太陽",
            settings=_OUTDOOR),
    TagRule("SUNSCREEN_6M", "info", "AAP", 6, 83,
            "出門前擦防曬（SPF 15 以上），再戴帽子",
            settings=_OUTDOOR),
    TagRule("RESTRAINT_60", "info", "WHO", 0, 59,
            "推車、背巾、汽座連續不要超過 1 小時，中間讓孩子下來活動",
            categories=_LONG_STROLLER, planner_effect=MappingProxyType({"max_restraint_minutes": 60})),
    TagRule("CROWD_U5", "warn", "疾管署", 0, 59,
            "人多的場所容易傳染腸病毒，進出都要洗手，流行期更要注意",
            categories=_CROWDED),
    TagRule("ANIMAL_CONTACT_U5", "warn", "美國 CDC", 0, 59,
            "5 歲以下摸動物後要用肥皂洗手，不要在動物區吃東西、吸奶嘴",
            categories=_ANIMALS),
    TagRule("NOISE_EARMUFF", "info", "AAP", 0, 83,
            "吵雜的地方可以幫孩子戴防噪耳罩",
            categories=_NOISY),
    TagRule("REPELLENT", "info", "美國 CDC", 0, 1,
            "2 個月以下不要用防蚊液，用蚊帳和薄長袖防蚊",
            categories=_MOSQUITOES),
    TagRule("REPELLENT", "info", "美國 CDC", 2, 35,
            "可以用防蚊液，但含檸檬桉油（OLE、PMD）的要滿 3 歲；先看產品標示的適用年齡",
            categories=_MOSQUITOES),
    TagRule("REPELLENT", "info", "美國 CDC", 36, 83,
            "記得擦防蚊液，先看產品標示的適用年齡",
            categories=_MOSQUITOES),
)

# 場館自己寫明的服務年齡（facts["ages"]）不包含孩子的月齡時，出現這個 block 標籤。
VENUE_AGE_LIMIT = "VENUE_AGE_LIMIT"
# facts["ages"]["max_months"] 是這個值時，表示原文只寫了下限（例如「3 歲以上」）。
VENUE_AGE_NO_MAX = 1199

FACILITY_LABELS = {
    "nursing_room": "哺集乳室",
    "family_toilet": "親子廁所",
    "diaper_table": "尿布台",
    "toilet": "廁所",
    "accessible_toilet": "無障礙廁所",
    "elevator": "電梯",
    "accessible_route": "無障礙通道（推車好走）",
    "stroller_rental": "嬰兒車租借",
    "drinking_fountain": "飲水機",
    "parking": "停車場",
}

# 設施對這個年齡有多重要：每個年齡段的權重加起來是 1，所以設施分數在 0–1 之間
# （有 = 1、推定有 = 0.5、不知道 = 0）。停車場要看交通方式，只顯示、不計分。
FACILITY_WEIGHTS: dict[str, Mapping[str, float]] = {
    "ABC": MappingProxyType({"nursing_room": 0.30, "family_toilet": 0.20, "diaper_table": 0.15,
                             "accessible_route": 0.15, "elevator": 0.10, "toilet": 0.05, "stroller_rental": 0.05}),
    "DE": MappingProxyType({"nursing_room": 0.10, "family_toilet": 0.25, "diaper_table": 0.10, "toilet": 0.20,
                            "accessible_route": 0.15, "elevator": 0.10, "stroller_rental": 0.10}),
    "FG": MappingProxyType({"family_toilet": 0.30, "toilet": 0.40, "drinking_fountain": 0.15,
                            "accessible_route": 0.15}),
}

# 依法應設、但拿不到樓地板面積所以只能「推定有」的設施。
PRESUMED_NURSING_ROOM = frozenset({"mall", "library", "museum", "children_museum", "parent_child_center"})
PRESUMED_NURSING_ROOM_NOTE = "依《公共場所母乳哺育條例》應設（推定）"
PRESUMED_FAMILY_TOILET = frozenset({"mall"})
PRESUMED_FAMILY_TOILET_TOURISM_CLASS = "觀光遊樂業類"
PRESUMED_FAMILY_TOILET_NOTE = "依《兒童及少年福利與權益保障法》應設（推定）"

REFERENCES = (
    "美國兒科醫學會（AAP）",
    "美國疾病管制與預防中心（CDC）",
    "世界衛生組織（WHO）",
    "美國食品藥物管理局（FDA）",
    "衛生福利部疾病管制署",
    "衛生福利部國民健康署",
    "公共場所母乳哺育條例、兒童及少年福利與權益保障法",
)


def score(category: str, band_index: int) -> int:
    return SCORES.get(category, SCORES["other"])[band_index]


def reason(category: str, band_key: str) -> str:
    for bands, text in REASONS.get(category, REASONS["other"]):
        if band_key in bands:
            return text
    raise KeyError(f"no reason for {category} {band_key}")


def facility_weights(band_key: str) -> Mapping[str, float]:
    return next(w for bands, w in FACILITY_WEIGHTS.items() if band_key in bands)


def public_info() -> dict:
    """給 /api/meta：規則版本、免責聲明、參考的機構。"""
    return {"version": RULE_VERSION, "disclaimer": DISCLAIMER, "references": list(REFERENCES),
            "score_labels": {str(k): v for k, v in SCORE_LABELS.items()}}
