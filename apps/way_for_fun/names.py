"""地點名稱與地址的正規化。

匯入時用來產生 source_id（importers），推薦時用來比對 Google 找到的地點跟開放資料是不是同一個地方
（recommend.py）。兩邊一定要用同一套規則，所以放在這裡，不放在只給本機 CLI 用的 importers 裡。
"""

from __future__ import annotations

import re
import unicodedata

# 22 個縣市，用來從地址或名稱的開頭認出縣市（臺 一律用正體的「臺」）。
COUNTIES = (
    "臺北市", "新北市", "桃園市", "臺中市", "臺南市", "高雄市", "基隆市", "新竹市", "嘉義市",
    "新竹縣", "苗栗縣", "彰化縣", "南投縣", "雲林縣", "嘉義縣", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣",
    "澎湖縣", "金門縣", "連江縣",
)


def _plain(text) -> str:
    s = unicodedata.normalize("NFKC", "" if text is None else str(text)).replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def normalize_county(county: str) -> str:
    return _plain(county).replace("台", "臺")


def normalize_name(name: str) -> str:
    """比對用的名稱：全半形統一、台→臺、拿掉空白和標點、英文小寫。"""
    s = unicodedata.normalize("NFKC", name or "").replace("台", "臺")
    return re.sub(r"[\W_]+", "", s).lower()


_DISTRICT = re.compile(r"^(?:\d{3,6})?\s*(?P<county>[^\d\s]{2}[縣市])(?P<district>[^\d\s]{1,4}?[區鄉鎮市])")


def split_address(address: str) -> tuple[str, str]:
    """「813高雄市左營區龜山巷157-2號」→（高雄市, 左營區）。認不出來就回空字串。"""
    m = _DISTRICT.match(normalize_county(address))
    if not m:
        return "", ""
    return m.group("county"), m.group("district")


def county_in(text: str) -> str:
    """文字（例如 Google 的完整地址「800台灣高雄市新興區…」）裡第一個出現的縣市，沒有就回空字串。"""
    s = normalize_county(text)
    found = [(s.find(c), c) for c in COUNTIES if c in s]
    return min(found)[1] if found else ""


# 「臺北市立動物園」的「市立」跟縣市共用一個「市」字，所以縣市後面可以直接接「立」。
_NAME_PREFIX = re.compile("^(?:(?:" + "|".join(COUNTIES) + r")立?)?(?:市立|縣立|公立)?")
# 觀光署觀光工廠那幾筆的名稱開頭是「新北:」「台東:」這種縣市標籤。
_COUNTY_LABEL = re.compile(r"^\s*(?:[臺台]北|新北|桃園|[臺台]中|[臺台]南|高雄|基隆|新竹|苗栗|彰化|南投|雲林|嘉義|屏東"
                           r"|宜蘭|花蓮|[臺台]東|澎湖|金門|連江|馬祖)\s*[:：]\s*")
# 名稱裡括號中的補充說明：「雲林布袋戲館(開放日期請見粉絲專頁)」「國立臺灣史前文化博物館(康樂本館)」
_REMARK = re.compile(r"[(（\[【][^)）\]】]*[)）\]】]")


def strip_county_label(name: str) -> str:
    """「新北:卡滋爆米花觀光工廠樂園」→「卡滋爆米花觀光工廠樂園」（顯示用的名稱）。"""
    stripped = _COUNTY_LABEL.sub("", name or "", count=1).strip()
    return stripped or (name or "")


def name_key(name: str) -> str:
    """比對同一個地點用：正規化後再拿掉縣市標籤、括號裡的補充說明、開頭的縣市和「市立」這類字
    （「臺北市大同親子館」→「大同親子館」）。"""
    plain = _plain(strip_county_label(name))
    core = normalize_name(_REMARK.sub("", plain)) or normalize_name(plain)
    return _NAME_PREFIX.sub("", core, count=1)


def similar_names(a: str, b: str) -> bool:
    """兩個名稱指的可能是同一個地方：拿掉縣市後相同，或其中一個包含另一個（至少 3 個字）。"""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    shorter, longer = sorted((ka, kb), key=len)
    return len(shorter) >= 3 and shorter in longer
