"""地點類別：每個類別的名稱、室內外、預設停留與營業時間，以及各來源怎麼對應到類別。

對應的順序（先符合的為準）：
1. 名稱關鍵字（NAME_RULES）：比來源的分類可靠，例如觀光署把動物園放在「生態場館類」以外的地方也有。
2. 來源自己的分類：觀光署景點類型代碼（TOURISM_CLASSES，依 TOURISM_CLASS_PRIORITY 挑一個），
   Google 的 primaryType／types（GOOGLE_TYPES）。
3. 都對不到就是 other（年齡分數給中性分，介面標「類別不明」）。

這是規則判斷，之後 LLM 離線分類（importers/classify.py）的結果會覆蓋開放資料地點的類別。
預設營業時間只在 Google 和開放資料都沒有營業時間時才用，排行程時會標示「用了假設值」。
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Category:
    key: str
    label: str
    setting: str             # indoor / outdoor / mixed
    stay_minutes: int        # 想停留多久的預設值（1–3 歲；年齡係數在 planner 裡套）
    default_open: str        # 沒有營業時間資料時的假設，"HH:MM-HH:MM"
    closed_weekdays: tuple[int, ...] = ()   # 假設的固定休館日（0 = 週一）
    closed_on_holidays: bool = False         # 假設政府公告的放假日休館
    last_entry_before_close: int = 0         # 最後入場是關門前幾分鐘


CATEGORIES: dict[str, Category] = {c.key: c for c in (
    Category("parent_child_center", "親子館", "indoor", 90, "09:00-17:00", (0,), True, 30),
    Category("library", "圖書館", "indoor", 60, "09:00-17:00", (0,)),
    Category("park", "公園", "outdoor", 60, "06:00-20:00"),
    Category("botanical_garden", "植物園、花園", "outdoor", 60, "08:00-17:00"),
    Category("aquarium", "水族館", "indoor", 120, "09:00-17:00", (), False, 60),
    Category("indoor_playground", "室內遊戲場", "indoor", 90, "10:00-18:00"),
    Category("mall", "購物中心", "indoor", 90, "11:00-21:30"),
    Category("zoo", "動物園", "outdoor", 150, "09:00-17:00", (), False, 60),
    Category("farm", "休閒農場", "outdoor", 120, "09:00-17:00", (), False, 60),
    Category("easy_trail", "平緩步道", "outdoor", 60, "06:00-18:00"),
    Category("indoor_pool", "室內溫水泳池", "indoor", 60, "09:00-21:00"),
    Category("children_museum", "兒童博物館、科學館", "indoor", 120, "09:00-17:00", (0,), False, 60),
    Category("museum", "博物館、美術館", "indoor", 90, "09:00-17:00", (0,), False, 30),
    Category("playground", "遊戲場", "outdoor", 45, "06:00-20:00"),
    Category("petting_zoo", "牧場、可觸摸動物區", "outdoor", 90, "09:00-17:00", (), False, 60),
    Category("water_park", "戶外水上樂園", "outdoor", 150, "09:30-17:00", (), False, 60),
    Category("beach", "海灘", "outdoor", 90, "06:00-18:00"),
    Category("amusement_park", "遊樂園", "outdoor", 150, "09:30-17:00", (), False, 60),
    Category("performance", "展演場所", "indoor", 90, "10:00-21:00"),
    Category("night_market", "夜市", "outdoor", 60, "17:00-23:00"),
    Category("hiking_trail", "登山步道、森林遊樂區", "outdoor", 120, "06:00-17:00"),
    Category("day_market", "市集、老街", "outdoor", 60, "10:00-18:00"),
    Category("tourist_factory", "觀光工廠", "indoor", 60, "09:00-17:00", (), False, 30),
    Category("heritage", "古蹟、宗教場所", "outdoor", 45, "08:00-17:00"),
    Category("other", "其他", "mixed", 60, "09:00-17:00"),
)}

# 觀光資料標準 V2.1 的景點類型代碼（AttractionClassEnum），名稱照標準原文。
TOURISM_CLASS_NAMES = {
    1: "文化類", 2: "生態類", 3: "文化資產類", 4: "宗教廟宇類", 5: "藝術類", 6: "商圈商店類",
    7: "國家公園類", 8: "國家風景區類", 9: "休閒農業類", 10: "溫泉類", 11: "自然風景類", 12: "遊憩類",
    13: "體育健身類", 14: "觀光工廠類", 15: "都會公園類", 16: "森林遊樂區類", 17: "平地森林園區類",
    18: "國家自然公園類", 19: "公園綠地類", 20: "觀光遊樂業類", 21: "原住民文化類", 22: "客家文化類",
    23: "交通場站類", 24: "水域環境類", 25: "藝文場館類", 26: "生態場館類", 27: "娛樂場館類", 254: "其他",
}

# 代碼 → 類別（名稱關鍵字都對不到時才用）。沒列的代碼歸 other。
TOURISM_CLASSES = {
    19: "park", 15: "park", 17: "easy_trail", 16: "hiking_trail", 18: "hiking_trail", 7: "hiking_trail",
    25: "museum", 26: "museum", 20: "amusement_park", 14: "tourist_factory", 9: "farm",
    1: "heritage", 3: "heritage", 4: "heritage", 21: "heritage", 22: "heritage",
}

# 一個景點有好幾個代碼時，越前面越具體。
TOURISM_CLASS_PRIORITY = (26, 25, 20, 27, 19, 15, 17, 14, 9, 16, 18, 7, 24, 13, 6, 10, 5, 2, 3, 4, 21, 22, 1,
                          11, 8, 12, 23, 254)

# 名稱關鍵字，越前面越優先（例如「水上樂園」要排在「樂園」前面，「夜市」要排在「花園」前面）。
NAME_RULES: tuple[tuple[str, str], ...] = (
    ("parent_child_center", r"親子館|托育資源中心|親子中心|育兒資源中心|兒童福利服務中心"),
    ("water_park", r"水上樂園|水樂園|水世界|戲水樂園"),
    ("night_market", r"夜市"),
    ("zoo", r"動物園"),
    ("aquarium", r"水族館|海洋館|海生館|海洋生物"),
    ("children_museum", r"兒童館|兒童博物館|兒童美術館|兒童藝術|科學館|科教館|探索館|科學教育館|科學博物館|"
                        r"科學工藝博物館|自然科學|天文館|科學中心"),
    ("hiking_trail", r"森林遊樂區"),
    ("indoor_playground", r"室內遊樂|室內遊戲|親子遊戲室|兒童遊戲室|遊戲室|親子樂園|室內樂園"),
    ("amusement_park", r"樂園|主題園區|遊樂場"),
    ("playground", r"遊戲場|共融"),
    ("petting_zoo", r"牧場|可愛動物|動物農場|羊咩咩|乳牛"),
    ("tourist_factory", r"觀光工廠"),
    ("library", r"圖書館|圖書分館|閱覽室"),
    ("mall", r"百貨|購物中心|購物廣場|商場|[Oo][Uu][Tt][Ll][Ee][Tt]"),
    ("beach", r"海水浴場|海灘|沙灘"),
    ("botanical_garden", r"植物園|花園|花卉|蘭花園|玫瑰園|樹木園"),
    ("museum", r"博物館|美術館|文物館|紀念館|藝術館|展示館|故事館|文化館|生活館|陳列館|藝文中心"),
    ("easy_trail", r"親子步道|無障礙步道|木棧道|平地森林"),
    ("park", r"公園|綠地|河濱|森林園區"),
    ("indoor_pool", r"溫水游泳|游泳池|泳池"),
    ("hiking_trail", r"步道|古道|登山|森林遊樂區|自行車道"),
    ("day_market", r"市集|老街|漁市|魚市|市場|商圈"),
    ("farm", r"農場|農園|休閒農業|果園|茶園|花田|菇類"),
    ("heritage", r"[寺宮廟殿祠]|教堂|古厝|故居|洋樓|城門|砲台|遺址|古蹟|書院|牌坊|宗祠"),
)
_NAME_RULES = tuple((key, re.compile(pattern)) for key, pattern in NAME_RULES)


def from_name(name: str) -> str | None:
    for key, pattern in _NAME_RULES:
        if pattern.search(name or ""):
            return key
    return None


def from_tourism(name: str, classes: list[int] | tuple[int, ...]) -> str:
    """觀光署的景點：先看名稱，再看類型代碼。"""
    by_name = from_name(name)
    if by_name:
        return by_name
    for code in TOURISM_CLASS_PRIORITY:
        if code in classes and code in TOURISM_CLASSES:
            return TOURISM_CLASSES[code]
    return "other"


# 觀光署這些類型的景點，名稱也對不到親子類別時，不放進推薦（交通場站、溫泉、球場…）。
TOURISM_NOT_FAMILY_CLASSES = frozenset({10, 23})


def tourism_family_place(category: str, classes: list[int] | tuple[int, ...]) -> bool | None:
    """規則能確定「不適合親子」才回 False；其他回 None（交給 LLM 分類或年齡規則決定）。"""
    if category == "other" and classes and all(c in TOURISM_NOT_FAMILY_CLASSES for c in classes):
        return False
    return None


def from_museum(name: str, museum_type: str) -> str:
    """文化部博物館：自然與科學類多半適合幼兒（科學館、自然史），其他照名稱，預設一般博物館。"""
    by_name = from_name(name)
    if by_name in ("children_museum", "zoo", "aquarium", "library", "park", "botanical_garden"):
        return by_name
    return "museum"


# Google Places 的 type → 類別（primaryType 先比，再依序比 types）。只列 Table A 有的 type。
GOOGLE_TYPES = {
    "zoo": "zoo", "wildlife_park": "zoo", "aquarium": "aquarium", "water_park": "water_park",
    "amusement_park": "amusement_park", "amusement_center": "indoor_playground", "playground": "playground",
    "botanical_garden": "botanical_garden", "garden": "botanical_garden", "park": "park",
    "city_park": "park", "dog_park": "park", "picnic_ground": "park", "national_park": "hiking_trail",
    "state_park": "hiking_trail", "hiking_area": "hiking_trail", "beach": "beach", "library": "library",
    "museum": "museum", "art_gallery": "museum", "planetarium": "children_museum",
    "science_museum": "children_museum", "childrens_museum": "children_museum", "shopping_mall": "mall",
    "department_store": "mall", "farm": "farm", "swimming_pool": "indoor_pool",
    "performing_arts_theater": "performance", "concert_hall": "performance", "movie_theater": "performance",
    "night_market": "night_market", "market": "day_market", "historical_landmark": "heritage",
    "historical_place": "heritage", "cultural_landmark": "heritage", "buddhist_temple": "heritage",
    "hindu_temple": "heritage", "church": "heritage", "place_of_worship": "heritage",
}


# Google 搜尋可能帶回的成人場所（例如被標成 amusement_center 的電子遊戲場），名稱對到就不推薦。
NOT_FAMILY_NAMES = re.compile(r"電子遊戲|電子遊藝|遊藝場|彩券|撞球|網咖|KTV|夜店|酒吧|酒店|賓館|汽車旅館|成人|麻將")


# 車站本身不是出遊地點。Google 偶爾把車站出口旁的小綠地標成 park、名稱卻是車站
#（例如「中山捷運站 （南京西路）」），名稱或類型看得出是車站就不推薦。
# ★ 不擋單純的「車站」兩個字：勝興車站這類古蹟車站是出遊地點。
STATION_NAMES = re.compile(r"捷運站|轉運站|公車站|客運站|站\s*[（(]|號出口")
STATION_TYPES = frozenset({"transit_station", "subway_station", "train_station", "bus_station",
                           "light_rail_station", "bus_stop", "transit_depot"})


def family_name(name: str) -> bool:
    return not NOT_FAMILY_NAMES.search(name or "")


def google_family_place(name: str, primary_type: str | None, types: list[str] | tuple[str, ...]) -> bool:
    """Google 搜尋到的地點能不能推薦：不是成人場所、也不是車站。"""
    if not family_name(name) or STATION_NAMES.search(name or ""):
        return False
    return primary_type not in STATION_TYPES and not STATION_TYPES.intersection(types or ())


def from_google(name: str, primary_type: str | None, types: list[str] | tuple[str, ...]) -> str:
    by_name = from_name(name)
    if by_name:
        return by_name
    for t in ([primary_type] if primary_type else []) + list(types or ()):
        if t in GOOGLE_TYPES:
            return GOOGLE_TYPES[t]
    return "other"


def public_list() -> list[dict]:
    """給 /api/meta 和前端的篩選選單。"""
    return [{"key": c.key, "label": c.label, "setting": c.setting} for c in CATEGORIES.values()]
