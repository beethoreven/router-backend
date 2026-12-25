"""fireless-war's settings, read once from the FIRELESS_WAR__* environment variables (via AppSettings).

    FIRELESS_WAR__GOOGLE_CLIENT_ID        OAuth client ID the web page signs in with (token audience)
    FIRELESS_WAR__PERMITTED_USERS         comma-separated GM emails (compared lower-case)
    FIRELESS_WAR__SERVICE_ACCOUNT_JSON    the service account key file's contents (read-only Sheets/Drive)
    FIRELESS_WAR__DRIVE_FOLDER_ID         Drive folder holding the session files
    FIRELESS_WAR__APPS_SCRIPT_URL         Apps Script web app (/exec) that copies the template
    FIRELESS_WAR__APPS_SCRIPT_SECRET      must equal the SECRET script property of the Apps Script project
                                          (code: apps_script/session_files.gs in the fireless-war repo)
    FIRELESS_WAR__ALLOWED_ORIGINS         exact web origins, e.g. https://fireless-war.github.io

    FIRELESS_WAR__DEMO_DRIVE_FOLDER_ID    the same three for the public demo, in its own Google account
    FIRELESS_WAR__DEMO_APPS_SCRIPT_URL    (the same script, deployed there with its own properties)
    FIRELESS_WAR__DEMO_APPS_SCRIPT_SECRET

No defaults are written here: a missing required value makes every request answer 503 not_configured
(see app.py) instead of quietly using a value baked into the code. The demo's three only close the demo.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

from router.settings import AppSettings, ConfigError, env_prefix

SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
)

VALID_DAYS = ["1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "Final"]
VALID_TYPES = ["Morning", "Report"]
# Final has no Morning, only Report (the end-of-game result).
DAYS_WITHOUT_MORNING = ["Final"]

# Must match the FILENAME_PREFIX script property of each Apps Script project (apps_script/session_files.gs
# in the fireless-war repo): find_record searches Drive for exactly these names.
RECORD_FILENAME_PREFIX = "FirelessWar_"
DEMO_RECORD_FILENAME_PREFIX = "FirelessWar_Demo_"


@dataclass(frozen=True)
class SessionFiles:
    """Where one version keeps its session files, and the Apps Script that creates them."""

    filename_prefix: str
    folder_id: str = ""
    script_url: str = field(default="", repr=False)
    script_secret: str = field(default="", repr=False)


@dataclass(frozen=True)
class FirelessWarConfig:
    google_client_id: str = ""
    permitted_users: frozenset[str] = frozenset()
    service_account_info: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), repr=False)
    game: SessionFiles = SessionFiles(RECORD_FILENAME_PREFIX)
    demo: SessionFiles = SessionFiles(DEMO_RECORD_FILENAME_PREFIX)
    allowed_origins: tuple[str, ...] = ()

    @classmethod
    def from_settings(cls, s: AppSettings) -> "FirelessWarConfig":
        return cls(
            google_client_id=s.text("GOOGLE_CLIENT_ID"),
            permitted_users=frozenset(
                e.strip().lower() for e in s.text("PERMITTED_USERS").split(",") if e.strip()),
            service_account_info=_service_account_info(s),
            game=SessionFiles(RECORD_FILENAME_PREFIX, s.text("DRIVE_FOLDER_ID"),
                              s.text("APPS_SCRIPT_URL"), s.text("APPS_SCRIPT_SECRET")),
            demo=SessionFiles(DEMO_RECORD_FILENAME_PREFIX, s.text("DEMO_DRIVE_FOLDER_ID"),
                              s.text("DEMO_APPS_SCRIPT_URL"), s.text("DEMO_APPS_SCRIPT_SECRET")),
            allowed_origins=s.origins(),
        )

    def missing(self) -> list[str]:
        """Names of required settings that aren't set (names only, never values)."""
        required = {
            "GOOGLE_CLIENT_ID": self.google_client_id,
            "SERVICE_ACCOUNT_JSON": self.service_account_info,
            "DRIVE_FOLDER_ID": self.game.folder_id,
            "APPS_SCRIPT_URL": self.game.script_url,
            "APPS_SCRIPT_SECRET": self.game.script_secret,
            "ALLOWED_ORIGINS": self.allowed_origins,
        }
        return [f"{env_prefix('fireless-war')}{k}" for k, v in required.items() if not v]

    def demo_missing(self) -> list[str]:
        """Names of the demo's settings that aren't set, or repeat the game's own value.

        ★ The demo is open to any Google account and makes each visitor an editor of a file. Pointed at the
          game's folder or script, those files would sit among the real session files, so a repeated value
          closes the demo just like a missing one.
        """
        pairs = {
            "DEMO_DRIVE_FOLDER_ID": (self.demo.folder_id, self.game.folder_id),
            "DEMO_APPS_SCRIPT_URL": (self.demo.script_url, self.game.script_url),
            "DEMO_APPS_SCRIPT_SECRET": (self.demo.script_secret, self.game.script_secret),
        }
        return [f"{env_prefix('fireless-war')}{k}" + (" (same as the game's)" if value else "")
                for k, (value, game_value) in pairs.items() if not value or value == game_value]


def _service_account_info(s: AppSettings) -> Mapping[str, str]:
    raw = s.text("SERVICE_ACCOUNT_JSON")
    if not raw:
        return MappingProxyType({})
    key = f"{env_prefix(s.app)}SERVICE_ACCOUNT_JSON"
    # `from None` matters: JSONDecodeError keeps the whole input (the private key) on `.doc`, and it
    # must not end up in the exception chain or a traceback. Messages never include the value.
    try:
        info = json.loads(raw)
    except ValueError:
        raise ConfigError(f"{key} is not valid JSON. Paste the whole key file's contents.") from None
    if (not isinstance(info, dict) or info.get("type") != "service_account"
            or not info.get("client_email") or not info.get("private_key")):
        raise ConfigError(f"{key} is not a service account key file.")
    return MappingProxyType(info)


_current = FirelessWarConfig()


def set_current(cfg: FirelessWarConfig) -> None:
    global _current
    _current = cfg


def get() -> FirelessWarConfig:
    return _current
