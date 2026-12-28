"""fireless-war's endpoints (under /fireless-war). The web page calls them with
`Authorization: Bearer <Google ID token>` on every request.

    GET  /auth/status    is this token valid, and is this email a GM?   (10/min per account)
    GET  /record         find a session file by date-time       (GM, 10/min site-wide)
    POST /record         copy the template into a new one       (GM, 3/min and 20/hour site-wide);
                         a session that already has its file gets that one back, "existing": true
    GET  /round          one round's character table            (GM, 30/min site-wide)
    GET  /demo-record    /record for the caller's own demo copy (any Google sign-in, 30/hour, 10 per account)
    POST /demo-record    copy the demo's template               (any Google sign-in, 10/hour, 3 per account)
    GET  /demo-round     /round, demo session files only        (any Google sign-in, 10/min, 6 per account)
    GET  /ready          which required settings are missing (names only)

Rate limits (rate_limits.py) are site-wide counters, not per IP: what they protect is shared — the
Google quota (60 Sheets reads/min per service account), the Apps Script accounts, and the router's 16
threads, which every app shares (creating a file holds one for up to 45 s: a lookup, then the copy). Each
route has its own counter. They run below the sign-in check, so unsigned requests can't use up the GMs' quota. The demo and
/auth/status answer any Google account, so those are also counted per account: one account can't use up
everyone's share.
The demo's 10 rounds a minute cost up to 20 Sheets reads (opening a sheet for the first time is a read of
its own), which with the GMs' 30 stays inside Google's 60.
CORS preflights never reach these counters: Flask answers OPTIONS itself, without calling the view.

Error bodies: {"error": message for people, "code": ...}. Our own human-written messages (RuntimeError,
e.g. Apps Script's error text or which cell isn't a number) reach the client as they are; for anything
else google_access.explain says what to do, followed by the error's type name, so URLs or ids inside
library errors aren't echoed back.
The demo is open to any Google account, so it gets none of that: its failure messages are fixed text,
and Apps Script's warning stays out of its answers.
"""

from __future__ import annotations

import logging

from flask import Flask, g, jsonify, request

from shared import google_auth

from . import auth, config, google_access, parse_data, record_data
from .rate_limits import HOUR, MINUTE, RateLimits

log = logging.getLogger(__name__)

DEMO_ENDPOINTS = frozenset({"get_demo_record", "create_demo_record", "demo_round_status"})


def _error(status: int, code: str, message: str):
    return jsonify({"error": message, "code": code}), status


def _describe(exc: Exception) -> str:
    log.warning("[fireless-war] outside call failed: %s", type(exc).__name__)
    return str(exc) if isinstance(exc, RuntimeError) else f"{google_access.explain(exc)}({type(exc).__name__})"


def _failure(msgs: dict, key: str, exc: Exception, *, demo: bool):
    # Apps Script's own message can start with the same words as ours.
    detail = _describe(exc).removeprefix(msgs[key])
    return _error(500, "google_error", msgs[key] if demo else msgs[key] + detail)


def register(app: Flask) -> None:
    limits = RateLimits()
    records = record_data.Records()

    @app.get("/ready")
    def ready():
        missing = config.get().missing() + config.get().demo_missing()
        return jsonify({"ok": not missing, "missing": missing}), 200 if not missing else 503

    @app.get("/auth/status")
    def auth_status():
        """200 + authorized true/false is a normal answer; 401 only when the token itself is invalid."""
        try:
            email = auth.verified_email()
        except google_auth.VerificationUnavailable:
            return jsonify({"authorized": False, "error": "目前無法驗證登入狀態,請稍後再試",
                            "code": "auth_unavailable"}), 503
        if email is None:
            return jsonify({"authorized": False, "error": "登入憑證無效或已過期", "code": "invalid_token"}), 401
        limits.count("auth_status", email, account=((10, MINUTE),))
        return jsonify({"authorized": auth.is_gm(email), "email": email}), 200

    def _find(demo: bool):
        msgs = DEMO_MESSAGES if demo else GM_MESSAGES
        datetime_str = request.args.get("datetime")
        if not datetime_str:
            return _error(400, "missing_param", msgs["missing_datetime"])
        try:
            record_data.validate_datetime_param(datetime_str)
        except ValueError as e:
            return _error(400, "invalid_param", str(e))
        try:
            spreadsheet_id = records.find(datetime_str, g.email, demo=demo)
        except Exception as e:  # noqa: BLE001 — Drive unreachable, credentials rejected…
            return _failure(msgs, "find_failed", e, demo=demo)
        if spreadsheet_id is None:
            return _error(404, "not_found", msgs["not_found"])
        return jsonify({"spreadsheet_id": spreadsheet_id}), 200

    def _create(demo: bool):
        msgs = DEMO_MESSAGES if demo else GM_MESSAGES
        datetime_str = request.args.get("datetime")
        if not datetime_str:
            return _error(400, "missing_param", msgs["missing_datetime"])
        try:
            record_data.validate_datetime_param(datetime_str)
        except ValueError as e:
            return _error(400, "invalid_param", str(e))
        try:
            # g.email is the verified Google email, not anything the caller typed.
            spreadsheet_id, warning, existing = records.create(datetime_str, g.email, demo=demo)
        except Exception as e:  # noqa: BLE001 — Apps Script unreachable, wrong secret, Drive error…
            return _failure(msgs, "create_failed", e, demo=demo)
        result = {"spreadsheet_id": spreadsheet_id}
        if existing:
            # Still a 201: pages loaded before this field existed take anything else for a failure.
            result["existing"] = True
        if warning:
            # The file exists; only adding the editor failed. Still a success. The warning is Apps
            # Script's own text, so only GMs get it.
            log.warning("[fireless-war] file created, but adding the editor failed")
            if not demo:
                result["warning"] = warning
        return jsonify(result), 201

    def _round(demo: bool):
        msgs = DEMO_MESSAGES if demo else GM_MESSAGES
        day, type_ = request.args.get("day"), request.args.get("type")
        if not day or not type_:
            return _error(400, "missing_param", msgs["missing_round"])
        # The demo reads only a session file /demo-record gave it: the file's name must mark it as a demo
        # copy (checked below).
        spreadsheet_id = request.args.get("spreadsheet_id")
        if not spreadsheet_id:
            return _error(400, "missing_param", msgs["missing_sheet"])
        if not google_access.is_valid_spreadsheet_id(spreadsheet_id):
            return _error(400, "invalid_param", msgs["invalid_sheet"])
        try:
            # The validation messages are shared with the demo on purpose: the page only sends valid
            # day/type pairs, so no demo user sees them.
            day, type_ = parse_data.validate_round_params(day, type_)
        except ValueError as e:
            return _error(400, "invalid_param", str(e))
        slugs = parse_data.DEMO_CHARACTER_SLUGS if demo else None
        try:
            if demo and not record_data.is_demo_record(spreadsheet_id):
                return _error(403, "not_demo_file", msgs["not_demo_file"])
            result = parse_data.build_round_response(day, type_, spreadsheet_id, character_slugs=slugs)
        except Exception as e:  # noqa: BLE001 — sheet unreachable, tab missing, bad cell value…
            return _failure(msgs, "round_failed", e, demo=demo)
        return jsonify(result), 200

    @app.get("/record", endpoint="get_record")
    @auth.require_gm
    @limits.limited("get_record", site=((10, MINUTE),))
    def get_record():
        return _find(demo=False)

    @app.post("/record", endpoint="create_record")
    @auth.require_gm
    @limits.limited("create_record", site=((3, MINUTE), (20, HOUR)))
    def create_record():
        return _create(demo=False)

    @app.get("/round", endpoint="round_status")
    @auth.require_gm
    @limits.limited("round_status", site=((30, MINUTE),))
    def round_status():
        return _round(demo=False)

    @app.get("/demo-record", endpoint="get_demo_record")
    @auth.require_login
    @limits.limited("get_demo_record", site=((30, HOUR),), account=((10, HOUR),), demo=True)
    def get_demo_record():
        return _find(demo=True)

    @app.post("/demo-record", endpoint="create_demo_record")
    @auth.require_login
    @limits.limited("create_demo_record", site=((10, HOUR),), account=((3, HOUR),), demo=True)
    def create_demo_record():
        return _create(demo=True)

    @app.get("/demo-round", endpoint="demo_round_status")
    @auth.require_login
    @limits.limited("demo_round_status", site=((10, MINUTE),), account=((6, MINUTE),), demo=True)
    def demo_round_status():
        return _round(demo=True)


GM_MESSAGES = {
    "missing_datetime": "缺少必要參數 datetime",
    "missing_round": "缺少必要參數 day 或 type",
    "missing_sheet": "缺少必要參數 spreadsheet_id",
    "invalid_sheet": "spreadsheet_id 格式不正確",
    "not_found": "查無此場次檔案",
    "find_failed": "查詢場次檔案時發生錯誤:",
    "create_failed": "建立場次檔案時發生錯誤:",
    "round_failed": "讀取資料時發生錯誤:",
}

DEMO_MESSAGES = {
    "missing_datetime": "Missing required parameter: datetime",
    "missing_round": "Missing required parameter: day or type",
    "missing_sheet": "Missing required parameter: spreadsheet_id",
    "invalid_sheet": "Invalid spreadsheet_id",
    "not_demo_file": "That spreadsheet is not a demo session file",
    "not_found": "No demo session file found for that date/time",
    "find_failed": "Could not look up the demo session file, please try again later",
    "create_failed": "Could not create the demo session file, please try again later",
    "round_failed": "Could not load the data, please try again later",
}
