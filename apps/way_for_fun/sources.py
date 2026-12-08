"""每個資料來源的出處標示。

政府資料開放授權條款第 1 版要求標示「提供機關／單位、年份、開放資料名稱與版本」，並附上授權條款的
連結；沒有標示就視為沒有取得授權。網站的「資料來源與授權」頁用這裡的內容，年份用最後一次匯入的年份。

key 也是 places.source 與 import_runs.source 的值（holidays 只在 import_runs）。
"""

from __future__ import annotations

OGDL_V1 = {"name": "政府資料開放授權條款－第1版", "url": "https://data.gov.tw/license"}

SOURCES: dict[str, dict] = {
    "tourism": {
        "provider": "交通部觀光署",
        "datasets": [{"name": "景點－觀光資訊資料庫", "url": "https://data.gov.tw/dataset/7777"}],
    },
    "museum": {
        "provider": "文化部",
        "datasets": [{"name": "博物館", "url": "https://data.gov.tw/dataset/6242"}],
    },
    "local_culture": {
        "provider": "文化部",
        "datasets": [{"name": "地方文化館", "url": "https://data.gov.tw/dataset/6244"}],
    },
    "parent_child": {
        "provider": "衛生福利部社會及家庭署、桃園市政府婦幼發展局、臺中市政府社會局、新北市政府社會局、臺北市政府社會局",
        "datasets": [
            {"name": "全國親子館(托育資源中心)名冊", "url": "https://data.gov.tw/dataset/160907"},
            {"name": "桃園市親子館名冊", "url": "https://data.gov.tw/dataset/168375"},
            {"name": "臺中市公私協力托育資源中心", "url": "https://data.gov.tw/dataset/83671"},
            {"name": "新北市公共親子中心", "url": "https://data.gov.tw/dataset/123449"},
            {"name": "臺北市嬰幼兒照顧服務_親子館", "url": "https://data.gov.tw/dataset/121336"},
        ],
    },
    "holidays": {
        "provider": "行政院人事行政總處",
        "datasets": [{"name": "中華民國政府行政機關辦公日曆表", "url": "https://data.gov.tw/dataset/14718"}],
    },
}

PLACE_SOURCES = ("tourism", "museum", "local_culture", "parent_child")


def public_list(imports: dict[str, str]) -> list[dict]:
    """給 /api/meta：每個來源的出處、授權與最後匯入時間（沒匯入過是 None）。"""
    return [{"key": key, **info, "license": OGDL_V1, "imported_at": imports.get(key)}
            for key, info in SOURCES.items()]
