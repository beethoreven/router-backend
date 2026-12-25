"""你在哪兒的設定,只在啟動時從 FIND_MY_FAMILY__* 環境變數讀一次(經由 AppSettings)。

其他模組一律用 `config.get()` 取值,不讀 os.environ。

回報門檻(多遠送一個點、多久送一次心跳)由 `GET /api/v1/config` 下發給 App 與網頁,
App 不寫死:改門檻只要改環境變數,不用發新版 App,之後的 iOS 版也照同一份。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from router.settings import AppSettings


@dataclass(frozen=True)
class FindMyFamilyConfig:
    # ★ 沒有預設值也沒有備援:沒設就是連不上,不會退回任何本機資料庫。
    database_url: str = field(default="", repr=False)
    # Google Cloud 的「網頁應用程式」用戶端 ID。網頁登入用它;App 登入時帶的 serverClientId
    # 也是它,所以 App 送來的 ID token 的 aud 一樣是這個值。
    google_client_id: str = ""
    # 通行證的簽章金鑰。換掉它,所有人都要重新登入。
    session_secret: str = field(default="", repr=False)
    # 允許呼叫 API 的網頁來源。App 的請求不是瀏覽器發的,不受 CORS 影響。
    allowed_origins: tuple[str, ...] = ()
    # 第一位管理員:第一次登入時自動加進名單,永遠是管理員,不能被移出。
    first_admin_email: str = ""
    db_timeout_seconds: int = 20
    # 家人名單與 24 小時軌跡的記憶體副本載入失敗時,隔幾秒再試。
    cache_retry_seconds: int = 30

    # ── 回報規則(下發給 App 與網頁) ──
    report_distance_m: int = 50
    heartbeat_minutes: int = 30
    # 超過這麼久沒有任何回報(位置或心跳),地圖上顯示「失去聯絡」。
    offline_after_minutes: int = 60
    # 這個人的手機在這麼久之內回報過,網頁送來的位置就不採用(筆電的定位常常只靠 Wi-Fi,不準)。
    web_ignore_minutes: int = 30

    # ── 軌跡 ──
    trail_hours: int = 24
    # 停在同一個地方(半徑內)超過這麼久,軌跡上標成停留點。
    stay_minutes: int = 15
    stay_radius_m: int = 100

    # ── 防護 ──
    # 每個帳號每分鐘最多幾次請求(位置、心跳、讀地圖合計)。
    requests_per_minute: int = 120
    # 一次最多送幾個點(離線時累積的點一起補送)。
    max_points_per_upload: int = 500
    # 每個人 trail_hours 小時內最多存幾個點。正常的手機最快 15 秒一個點,一天最多 5,760 個。
    max_stored_points: int = 10_000
    # 兩點之間超過這個速度就當作定位錯誤,不收(約 1080 km/h,坐飛機也不會被擋)。
    max_speed_mps: int = 300
    # 同一個 Google 帳號一天最多嘗試登入幾次(不在名單上的人不能一直叫醒資料庫)。
    login_attempts_per_day: int = 20
    # 不在名單上的帳號,全部加起來一天最多幾次會查資料庫並留下登入紀錄;之後直接拒絕。
    unknown_logins_per_day: int = 20
    login_log_retention_days: int = 30
    audit_retention_days: int = 180

    # ── App 版本 ──
    # Android App 的 Release 在哪個公開的 repo(用來查最新版本);空白就不查。
    app_repo: str = "beethoreven/find-my-family-app"
    latest_release_ttl_seconds: int = 3600

    # 第一個請求進來時在背景載入記憶體副本。只有測試會關掉。
    start_cache_loader: bool = True

    @classmethod
    def from_settings(cls, s: AppSettings) -> "FindMyFamilyConfig":
        d = cls()
        return cls(
            database_url=s.text("DATABASE_URL"),
            google_client_id=s.text("GOOGLE_CLIENT_ID"),
            session_secret=s.text("SESSION_SECRET"),
            allowed_origins=s.origins(),
            first_admin_email=s.text("FIRST_ADMIN_EMAIL").lower(),
            db_timeout_seconds=s.int("DB_TIMEOUT_SECONDS", d.db_timeout_seconds),
            cache_retry_seconds=s.int("CACHE_RETRY_SECONDS", d.cache_retry_seconds),
            report_distance_m=s.int("REPORT_DISTANCE_M", d.report_distance_m),
            heartbeat_minutes=s.int("HEARTBEAT_MINUTES", d.heartbeat_minutes),
            offline_after_minutes=s.int("OFFLINE_AFTER_MINUTES", d.offline_after_minutes),
            web_ignore_minutes=s.int("WEB_IGNORE_MINUTES", d.web_ignore_minutes),
            trail_hours=s.int("TRAIL_HOURS", d.trail_hours),
            stay_minutes=s.int("STAY_MINUTES", d.stay_minutes),
            stay_radius_m=s.int("STAY_RADIUS_M", d.stay_radius_m),
            requests_per_minute=s.int("REQUESTS_PER_MINUTE", d.requests_per_minute),
            max_points_per_upload=s.int("MAX_POINTS_PER_UPLOAD", d.max_points_per_upload),
            max_stored_points=s.int("MAX_STORED_POINTS", d.max_stored_points),
            max_speed_mps=s.int("MAX_SPEED_MPS", d.max_speed_mps),
            login_attempts_per_day=s.int("LOGIN_ATTEMPTS_PER_DAY", d.login_attempts_per_day),
            unknown_logins_per_day=s.int("UNKNOWN_LOGINS_PER_DAY", d.unknown_logins_per_day),
            login_log_retention_days=s.int("LOGIN_LOG_RETENTION_DAYS", d.login_log_retention_days),
            audit_retention_days=s.int("AUDIT_RETENTION_DAYS", d.audit_retention_days),
            app_repo=s.text("APP_REPO", d.app_repo),
            latest_release_ttl_seconds=s.int("LATEST_RELEASE_TTL_SECONDS", d.latest_release_ttl_seconds),
            start_cache_loader=s.text("START_CACHE_LOADER", "1") != "0",
        )

    def public(self) -> dict:
        """給 App 與網頁的回報規則(GET /api/v1/config)。"""
        return {
            "report_distance_m": self.report_distance_m,
            "heartbeat_minutes": self.heartbeat_minutes,
            "offline_after_minutes": self.offline_after_minutes,
            "web_ignore_minutes": self.web_ignore_minutes,
            "trail_hours": self.trail_hours,
            "max_points_per_upload": self.max_points_per_upload,
        }


_current = FindMyFamilyConfig()


def set_current(cfg: FindMyFamilyConfig) -> None:
    global _current
    _current = cfg


def get() -> FindMyFamilyConfig:
    return _current
