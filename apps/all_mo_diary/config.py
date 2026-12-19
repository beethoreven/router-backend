"""The diary's settings, read once from the ALL_MO_DIARY__* environment variables (via AppSettings).

Modules read settings through `config.get()`, never from os.environ. The value is set by
create_app() before any request, and is also what background threads (the cache loader) read, so
it lives in this module rather than in a request context. One diary app per process, so one value.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from router.settings import AppSettings


@dataclass(frozen=True)
class DiaryConfig:
    database_url: str = field(default="", repr=False)
    google_client_id: str = ""
    session_secret: str = field(default="", repr=False)
    allowed_origins: tuple[str, ...] = ()
    first_admin_email: str = ""
    # Font files go to a GitHub Release: "owner/repo" and a token that can
    # write to that repository only.
    fonts_repo: str = ""
    github_token: str = field(default="", repr=False)
    # The app's own releases ("owner/repo"): the newest one is offered in the daily check. Empty: off.
    app_repo: str = ""
    latest_release_ttl_seconds: int = 3600
    db_timeout_seconds: int = 20
    cache_retry_seconds: int = 30
    daily_check_limit: int = 10
    feedback_daily_limit: int = 3
    # Converting an old export file (each one is the user's whole diary, held in memory).
    convert_daily_limit: int = 5
    feedback_retention_days: int = 90
    feedback_table_limit_mb: int = 150
    session_idle_days: int = 90
    # Admin sessions also end this many days after sign-in, however active (shared.admin_auth max_days).
    session_max_days: int = 180
    auth_cache_ttl_seconds: int = 30
    # Tests turn the background cache loader off.
    start_cache_loader: bool = True

    @classmethod
    def from_settings(cls, s: AppSettings) -> "DiaryConfig":
        return cls(
            database_url=s.text("DATABASE_URL"),
            google_client_id=s.text("GOOGLE_CLIENT_ID"),
            session_secret=s.text("SESSION_SECRET"),
            allowed_origins=s.origins(),
            first_admin_email=s.text("FIRST_ADMIN_EMAIL").lower(),
            fonts_repo=s.text("FONTS_REPO"),
            github_token=s.text("GITHUB_TOKEN"),
            app_repo=s.text("APP_REPO"),
            latest_release_ttl_seconds=s.int("LATEST_RELEASE_TTL_SECONDS", 3600),
            db_timeout_seconds=s.int("DB_TIMEOUT_SECONDS", 20),
            cache_retry_seconds=s.int("CACHE_RETRY_SECONDS", 30),
            daily_check_limit=s.int("DAILY_CHECK_LIMIT", 10),
            feedback_daily_limit=s.int("FEEDBACK_DAILY_LIMIT", 3),
            convert_daily_limit=s.int("CONVERT_DAILY_LIMIT", 5),
            feedback_retention_days=s.int("FEEDBACK_RETENTION_DAYS", 90),
            feedback_table_limit_mb=s.int("FEEDBACK_TABLE_LIMIT_MB", 150),
            session_idle_days=s.int("SESSION_IDLE_DAYS", 90),
            session_max_days=s.int("SESSION_MAX_DAYS", 180),
            auth_cache_ttl_seconds=s.int("AUTH_CACHE_TTL_SECONDS", 30),
            start_cache_loader=s.text("START_CACHE_LOADER", "1") != "0",
        )


_current = DiaryConfig()


def set_current(cfg: DiaryConfig) -> None:
    global _current
    _current = cfg


def get() -> DiaryConfig:
    return _current
