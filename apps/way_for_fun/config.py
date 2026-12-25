"""寶寶走走的設定，只在啟動時從 WAY_FOR_FUN__* 環境變數讀一次（經由 AppSettings）。

    WAY_FOR_FUN__DATABASE_URL          Neon 的連線字串（-pooler 那一個）：地點資料、假日、匯入紀錄
    WAY_FOR_FUN__GOOGLE_MAPS_API_KEY   伺服器用的 Google 金鑰，只開 Places API (New) 和 Routes API
    WAY_FOR_FUN__ALLOWED_ORIGINS       網站的來源，例如 https://way-for-fun.github.io
    WAY_FOR_FUN__FAMILY_KEY            家人通行碼，至少 32 個字元的亂數。除了 /ready 和 /api/meta，
                                       每支 API 都要帶（routes.require_family_key）

其他設定都有預設值（見下面的欄位）。前四個缺任何一個時，app 照樣載入，但每個請求都回
503 not_configured（app.py），/way-for-fun/ready 會列出缺哪些。

其他模組一律用 `config.get()` 取值，不讀 os.environ。

★ WAY_FOR_FUN__ANTHROPIC_API_KEY 只給本機的匯入 CLI 用（importers/classify.py），不放到 Render。
  它刻意不加進 router/settings.py 的 PER_APP_KEYS：那份清單裡的鍵只要沒帶前綴就會讓整個服務
  起不來，而很多人的 shell 本來就 export 了沒有前綴的 ANTHROPIC_API_KEY。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from router.settings import AppSettings, env_prefix

APP_NAME = "way-for-fun"
# 通行碼太短就猜得到；短於這個長度當成沒設。
MIN_FAMILY_KEY_CHARS = 32


@dataclass(frozen=True)
class WayForFunConfig:
    # ★ 沒有預設值也沒有備援：沒設就是連不上，不會退回任何本機資料庫。
    database_url: str = field(default="", repr=False)
    google_maps_api_key: str = field(default="", repr=False)
    allowed_origins: tuple[str, ...] = ()
    family_key: str = field(default="", repr=False)
    # 只有本機的 LLM 分類 CLI 會用到。base_url 明確寫出來，不吃 shell 裡的 ANTHROPIC_BASE_URL。
    anthropic_api_key: str = field(default="", repr=False)
    anthropic_base_url: str = "https://api.anthropic.com"
    # 全站共用的每日上限（「一天」以台北時間計）。每日上限是費用的第二道防線，
    # 第一道是 Google Cloud 上設的每日配額。
    recommend_daily_limit: int = 40
    plan_daily_limit: int = 40
    autocomplete_daily_limit: int = 300
    resolve_daily_limit: int = 100
    # 呼叫 Google 一次最多等幾秒；一個推薦或排行程請求全部的 Google 呼叫最多花幾秒。
    google_timeout_seconds: int = 10
    request_deadline_seconds: int = 20
    # 資料庫一句查詢最多等幾秒；地點快取載入失敗時隔幾秒再試。
    db_timeout_seconds: int = 20
    cache_retry_seconds: int = 30
    # 第一個請求進來時在背景載入地點快取。只有測試會關掉。
    start_cache_loader: bool = True

    @classmethod
    def from_settings(cls, s: AppSettings) -> "WayForFunConfig":
        return cls(
            database_url=s.text("DATABASE_URL"),
            google_maps_api_key=s.text("GOOGLE_MAPS_API_KEY"),
            allowed_origins=s.origins(),
            family_key=s.text("FAMILY_KEY"),
            anthropic_api_key=s.text("ANTHROPIC_API_KEY"),
            anthropic_base_url=s.text("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/"),
            recommend_daily_limit=s.int("RECOMMEND_DAILY_LIMIT", 40),
            plan_daily_limit=s.int("PLAN_DAILY_LIMIT", 40),
            autocomplete_daily_limit=s.int("AUTOCOMPLETE_DAILY_LIMIT", 300),
            resolve_daily_limit=s.int("RESOLVE_DAILY_LIMIT", 100),
            google_timeout_seconds=s.int("GOOGLE_TIMEOUT_SECONDS", 10),
            request_deadline_seconds=s.int("REQUEST_DEADLINE_SECONDS", 20),
            db_timeout_seconds=s.int("DB_TIMEOUT_SECONDS", 20),
            cache_retry_seconds=s.int("CACHE_RETRY_SECONDS", 30),
            start_cache_loader=s.text("START_CACHE_LOADER", "1") != "0",
        )

    def missing(self) -> list[str]:
        """沒設的必要設定（只有名稱，絕不含值）。"""
        required = {
            "DATABASE_URL": self.database_url,
            "GOOGLE_MAPS_API_KEY": self.google_maps_api_key,
            "ALLOWED_ORIGINS": self.allowed_origins,
            "FAMILY_KEY": self.family_key,
        }
        names = [f"{env_prefix(APP_NAME)}{k}" for k, v in required.items() if not v]
        if 0 < len(self.family_key) < MIN_FAMILY_KEY_CHARS:
            names.append(f"{env_prefix(APP_NAME)}FAMILY_KEY (at least {MIN_FAMILY_KEY_CHARS} characters)")
        return names


_current = WayForFunConfig()


def set_current(cfg: WayForFunConfig) -> None:
    global _current
    _current = cfg


def get() -> WayForFunConfig:
    return _current
