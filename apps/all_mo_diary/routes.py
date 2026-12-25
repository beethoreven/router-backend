"""The diary app's API (all under /all-mo-diary): sign-in exchange, daily check, feedback, old-format conversion.

Errors are {"error": message for people, "code": code}. Every call except /api/v1/session carries our
own app pass (auth.app_pass); a missing or bad pass is rejected before any quota is used or the
database is touched.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import json
import logging
import re
import threading
import traceback
from pathlib import Path

from flask import Blueprint, jsonify, request
from psycopg.types.json import Jsonb

from shared import feedback_logs, google_auth, payload, timeutil
from shared.quota import DailyCounter, DailyIds
from shared.textutil import longer_than, too_deep

from . import cache, config, db, export_formats, latest_release
from . import feedback as feedback_db
from . import textutil
from .auth import passes, rejections
from .textutil import parse_version

bp = Blueprint("diary_api", __name__)

CHECK_MAX_BYTES = 16 * 1024
# Feedback: the log attachment is at most 1 MiB compressed (≈1.4 MB as base64) plus text; the server
# refuses anything that decompresses past 4 MiB (zip bombs).
FEEDBACK_MAX_BODY = 1_600_000
ATTACHMENT_MAX_COMPRESSED = 1024 * 1024
ATTACHMENT_MAX_DECOMPRESSED = 4 * 1024 * 1024
SNAPSHOT_MAX_BYTES = 64 * 1024
DESCRIPTION_MAX_CHARS = 1000
# Commas and opening brackets in one report (shared.payload max_items). The snapshot and the texts can hold
# no more than about 67 000 within their own limits, so this refuses nothing they would let through.
FEEDBACK_MAX_ITEMS = 70_000
# Any real Google account can call feedback, and checking a report costs the server work: attempts are capped
# in memory before the body is even read (3 new + 5 resends a day fits easily).
FEEDBACK_ATTEMPTS_PER_DAY = 20
# How often all accounts together may reach the database for feedback in a day. Each time can keep it awake
# for 5 minutes, and a free database has 100 compute hours a month: this many can't use them up.
FEEDBACK_LOOKUPS_PER_DAY = 100
# Signing out of all devices writes the database; a real account signs in again for each one, and this
# caps how often in a day (in memory, before the write).
REVOKE_ATTEMPTS_PER_DAY = 3
# Converting an old export: only data.json (no images or videos), gzipped by the app. A diary a day
# for ten years with long bodies is about 20 MB; most are well under 1 MB.
CONVERT_MAX_COMPRESSED = 8 * 1024 * 1024
CONVERT_MAX_DECOMPRESSED = 32 * 1024 * 1024

check_quota = DailyCounter(lambda: config.get().daily_check_limit)
feedback_attempts = DailyCounter(lambda: FEEDBACK_ATTEMPTS_PER_DAY)
feedback_lookups = DailyCounter(lambda: FEEDBACK_LOOKUPS_PER_DAY)  # one key for everybody
feedback_accepted = DailyIds()  # account → the reports taken from it today
revoke_attempts = DailyCounter(lambda: REVOKE_ATTEMPTS_PER_DAY)
log = logging.getLogger(__name__)
convert_quota = DailyCounter(lambda: config.get().convert_daily_limit)
# A conversion holds the whole diary in memory; Render's free plan has 512 MB, so one at a time.
_convert_slot = threading.BoundedSemaphore(1)

PLATFORMS = ("android", "ios")
# fullmatch, not "^…$": that also accepts a trailing line break.
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def _error(status: int, code: str, message: str):
    return jsonify({"error": message, "code": code}), status


def authenticate():
    """For endpoints that need a signed-in user: (claims, None) or (None, error response).

    Only our own pass is accepted — never a raw Google ID token. No released app version ever sent
    ID tokens, so there is no compatibility path to carry. A pass issued before the account signed out
    of all devices is refused like an expired one (auth.passes; checked in memory).
    """
    claims = passes.verify(google_auth.extract_bearer_token(request))
    if claims is None:
        rejections.note("invalid pass")
        return None, _error(401, "invalid_token", "登入已過期，請重新登入")
    return claims, None


@bp.post("/api/v1/session")
def session():
    """Called once when the user signs in on the phone: verify the Google ID token, issue a pass.

    Nothing is stored: the pass carries the account id, email and expiry, signed against forgery.
    """
    cfg = config.get()
    if not cfg.session_secret or not cfg.google_client_id:
        return _error(503, "not_configured", "後端還沒設定登入")
    claims = google_auth.verify(google_auth.extract_bearer_token(request), cfg.google_client_id)
    if claims is None:
        rejections.note("invalid Google token")
        return _error(401, "invalid_token", "Google 登入憑證無效或已過期，請重新登入")
    # A Google ID token issued before the account signed out of all devices (another phone may still
    # hold one, valid for an hour) gets no pass. Signing in again for real gets a new one from Google.
    issued = passes.issue(claims["sub"], claims["email"], google_iat=claims.get("iat"))
    if issued is None:
        rejections.note("signed out everywhere since the Google token")
        return _error(401, "signed_out_everywhere", "這個帳號已登出所有裝置，請重新登入")
    token, exp = issued
    return jsonify({"token": token, "expires_at": exp})


@bp.post("/api/v1/session/revoke-all")
def revoke_all():
    """Signs this account out of every device: every pass issued to it until now, the one sending this
    included, gets 401 from now on. Signing in again gives a pass that works. Takes no body."""
    claims, err = authenticate()
    if err:
        return err
    if not revoke_attempts.try_take(claims["sub"]):
        rejections.note("revoke-all attempts")
        return _error(429, "daily_limit", "今天的操作次數已達上限，明天會自動恢復")
    passes.revoke(claims["sub"])
    return jsonify({"status": "ok"})


@bp.post("/api/v1/check")
def check():
    """Daily check: minimum app version (forced update), announcement, and the font list when the
    phone's copy is out of date. One request uses one of the day's checks.

    The request (pass, app version, platform, font list version) only decides the response and is
    not stored; only today's count per account is kept in memory.
    """
    try:
        body = payload.read_json(request, CHECK_MAX_BYTES)
    except payload.PayloadError as exc:
        rejections.note("bad body")
        return _error(exc.status, exc.code, str(exc))
    claims, err = authenticate()
    if err:
        return err
    if not isinstance(body, dict):
        return _error(400, "bad_request", "內容格式不對")
    app_version = parse_version(body.get("app_version"))
    # Sent from the first version, so a future iOS build can get its own minimum version without the
    # server having to guess what old Android builds meant: a value baked into a released client can
    # never be changed afterwards.
    platform = body.get("platform")
    fonts_version = body.get("fonts_version")
    if app_version is None or platform not in PLATFORMS or not (
            fonts_version is None or (isinstance(fonts_version, str) and len(fonts_version) <= 20)):
        return _error(400, "bad_request", "內容格式不對")

    snap = cache.public.ensure_loaded()
    if snap is None:
        # Not loaded yet: "try again later", and the day's quota is not used.
        return _error(503, "not_ready", "暫時無法檢查，請稍後再試")
    if not check_quota.try_take(claims["sub"]):
        rejections.note("daily check limit")
        return _error(429, "daily_limit", "今天的檢查次數已經用完，明天會自動恢復")

    cfg_row = snap["app_config"]
    minimum = parse_version(cfg_row["min_app_version"]) or (0, 0, 0)
    force = app_version < minimum
    result = {
        "min_app_version": cfg_row["min_app_version"],
        "force_update": force,
        "force_reason": cfg_row["force_reason"] if force else "",
        "update_url": cfg_row["update_url"],
        # The newest release with an APK, or None when not known (not set up, GitHub unreachable).
        "latest_version": latest_release.current(),
        "announcement": cfg_row["announcement"],
        "checks_left": max(config.get().daily_check_limit - check_quota.used(claims["sub"]), 0),
        "server_time": timeutil.now().isoformat(),
    }
    release = snap["fonts"]
    if release is None:
        result["fonts"] = {"status": "none"}
    elif release["version"] == fonts_version:
        result["fonts"] = {"status": "up_to_date", "version": release["version"]}
    else:
        result["fonts"] = {"status": "updated", "version": release["version"], "content": release["content"]}
    renewed = passes.renew(claims) if claims.get("renew") else None
    if renewed:
        # The pass is over 30 days old: hand out a fresh one, so active users never reach expiry. None when
        # the account signed out of all devices while this request ran.
        result["session_token"], result["session_expires_at"] = renewed
    return jsonify(result)


def _short_text(body: dict, key: str, max_len: int) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise payload.PayloadError(f"{key} 的格式不對")
    return value.strip()


def _parse_feedback(body) -> dict:
    if not isinstance(body, dict):
        raise payload.PayloadError("內容格式不對")
    # Refused here, not as a 500 at the insert.
    if textutil.contains(body, textutil.UNSTORABLE):
        raise payload.PayloadError("內容有無法處理的字元，請刪掉特殊符號後再送出")
    fid = body.get("id")
    if not isinstance(fid, str) or not _UUID4.fullmatch(fid):
        raise payload.PayloadError("意見回饋編號的格式不對")
    kind = body.get("kind")
    if kind not in feedback_db.KINDS:
        raise payload.PayloadError("類型不對")
    description = body.get("description")
    if not isinstance(description, str) or not description.strip():
        raise payload.PayloadError("請填寫描述")
    if longer_than(description, DESCRIPTION_MAX_CHARS):
        raise payload.PayloadError(f"描述最多 {DESCRIPTION_MAX_CHARS} 字")
    install_id = body.get("install_id")
    if not isinstance(install_id, str) or not _UUID4.fullmatch(install_id):
        raise payload.PayloadError("安裝 ID 的格式不對")
    if parse_version(body.get("app_version")) is None:
        raise payload.PayloadError("App 版本的格式不對")
    snapshot = body.get("snapshot")
    # The depth first: json.dumps itself fails on nesting deep enough (shared.textutil.MAX_JSON_DEPTH).
    if (not isinstance(snapshot, dict) or too_deep(snapshot)
            or len(json.dumps(snapshot, ensure_ascii=False).encode()) > SNAPSHOT_MAX_BYTES):
        raise payload.PayloadError("快照的格式不對或太大")

    attachment = None
    raw_attachment = body.get("attachment")
    if raw_attachment is not None:
        if kind != "problem":
            raise payload.PayloadError("只有「遇到問題」才附記錄檔")
        if not isinstance(raw_attachment, str):
            raise payload.PayloadError("記錄檔的格式不對")
        try:
            attachment = base64.b64decode(raw_attachment, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise payload.PayloadError("記錄檔的格式不對") from exc
        if len(attachment) > ATTACHMENT_MAX_COMPRESSED:
            raise payload.PayloadError("記錄檔太大", 413, "too_large")
        # Its content is checked by feedback_logs.check_attachment, after the attempt has been counted.

    return {
        "id": fid,
        "kind": kind,
        "description": description.strip(),
        "device_time": _short_text(body, "device_time", 40),
        "install_id": install_id,
        "app_version": body["app_version"],
        "build_number": _short_text(body, "build_number", 12),
        "device_model": _short_text(body, "device_model", 100),
        "os_version": _short_text(body, "os_version", 100),
        "snapshot": snapshot,
        "attachment": attachment,
    }


@bp.post("/api/v1/feedback")
def submit_feedback():
    """One feedback report. Re-sending the same id answers 200 duplicate without using quota.

    ★ In this order: the pass, the day's attempt, then the body (up to about 1.6 MB). A request without a
      valid pass gets nothing read or parsed. Reading, counting and unpacking a report is the costly part, so
      one that fails any of the checks still uses an attempt: it must stay capped per account.
    """
    claims, err = authenticate()
    if err:
        return err
    sub = claims["sub"]
    if not feedback_attempts.try_take(sub):
        rejections.note("feedback attempts")
        return _error(429, "daily_limit", "今天的意見回饋已達上限，明天會自動恢復")
    try:
        body = payload.read_json(request, FEEDBACK_MAX_BODY, max_items=FEEDBACK_MAX_ITEMS)
    except payload.PayloadError as exc:
        rejections.note("bad body")
        return _error(exc.status, exc.code, str(exc))
    try:
        row = _parse_feedback(body)
    except payload.PayloadError as exc:
        return _error(exc.status, exc.code, str(exc))

    # What was taken today is known without the database. After a restart nothing is, and the queries below
    # give the same answers.
    if feedback_accepted.has(sub, row["id"]):
        return jsonify({"id": row["id"], "status": "duplicate"}), 200
    if feedback_accepted.count(sub) >= config.get().feedback_daily_limit:
        return _error(429, "daily_limit", "今天的意見回饋已達上限，明天會自動恢復")
    try:
        feedback_logs.check_attachment(row["attachment"], ATTACHMENT_MAX_DECOMPRESSED)
    except payload.PayloadError as exc:
        return _error(exc.status, exc.code, str(exc))
    # 503 and not 429: the app keeps the report and sends it again later.
    if not feedback_lookups.try_take("all"):
        rejections.note("feedback, all accounts together")
        return _error(503, "busy", "暫時無法收意見回饋，請稍後再試")
    email = claims["email"]
    dropped = False
    with db.connection() as conn:
        with conn.cursor() as cur:
            # Reports from one account queue up, so the daily limit counts correctly.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"all-mo-diary:feedback:{email}",))
            owner = feedback_db.existing_owner(cur, row["id"])
            if owner is not None:
                if owner == email:
                    return jsonify({"id": row["id"], "status": "duplicate"}), 200
                return _error(409, "id_conflict", "意見回饋編號重複")
            if feedback_db.count_today(cur, email) >= config.get().feedback_daily_limit:
                return _error(429, "daily_limit", "今天的意見回饋已達上限，明天會自動恢復")
            feedback_db.purge_old(cur)
            if feedback_db.full(cur):
                return _error(503, "busy", "暫時無法收意見回饋，請稍後再試")
            if row["attachment"] is not None and feedback_db.over_limit(cur):
                # Over the limit for logs: keep the report, drop the log (the admin console shows a warning).
                row["attachment"] = None
                row["snapshot"] = {**row["snapshot"], "attachment_dropped": True}
                dropped = True
            row["attachment_bytes"] = len(row["attachment"]) if row["attachment"] is not None else 0
            row["email"] = email
            row["snapshot"] = Jsonb(row["snapshot"])
            if not feedback_db.insert(cur, row):
                return jsonify({"id": row["id"], "status": "duplicate"}), 200
    feedback_accepted.add(sub, row["id"])
    return jsonify({"id": row["id"], "status": "received", "attachment_dropped": dropped}), 201


# ── Old-format conversion ─────────────────────────────────────


def _gzip_json(data: dict, status: int = 200):
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    response = jsonify()  # a Response to fill with the (possibly compressed) body
    if "gzip" in request.headers.get("Accept-Encoding", "").lower():
        response.set_data(gzip.compress(raw, compresslevel=6))
        response.headers["Content-Encoding"] = "gzip"
    else:
        response.set_data(raw)
    response.status_code = status
    response.headers["Content-Type"] = "application/json; charset=utf-8"
    return response


@bp.post("/api/v1/convert")
def convert():
    """Converts an old export's data.json to the latest format, one version at a time (importing an old file).

    ★ Stateless: nothing is kept or logged, before or after. The one exception to "diaries never reach
      our server", stated in the terms and the privacy policy. No log line here holds content; a
      failure answers with a code only.
    ★ The pass is checked before the body is read.
    """
    claims, err = authenticate()
    if err:
        return err
    # ★ Read the body (up to 8 MiB) before taking the slot: reading waits on the phone's upload, and the
    #   only slot must not wait on the network. The slot covers decompressing, checking and converting.
    try:
        raw = payload.read_raw(request, CONVERT_MAX_COMPRESSED)
    except payload.PayloadError as exc:
        return _error(exc.status, exc.code, str(exc))
    gzipped = payload.is_gzipped(request)
    if not _convert_slot.acquire(timeout=30):
        return _error(503, "busy", "轉換服務忙碌中，請稍後再試")
    try:
        try:
            data = payload.decode_json(raw, gzipped, CONVERT_MAX_DECOMPRESSED)
        except payload.PayloadError as exc:
            return _error(exc.status, exc.code, str(exc))
        version = data.get("format_version") if isinstance(data, dict) else None
        if isinstance(version, bool) or not isinstance(version, int):
            return _error(400, "bad_request", "內容格式不對")
        if version == export_formats.CURRENT:
            return _error(409, "already_current", "這個檔案已經是最新格式，不需要轉換")
        if version not in export_formats.DEFINITIONS or version > export_formats.CURRENT:
            return _error(400, "unsupported_format", "不支援這個格式版本")
        # A lone surrogate can't be written back as UTF-8: refuse before a conversion is counted.
        if textutil.contains(data, textutil.UNENCODABLE):
            return _invalid_file(["檔案裡有無法處理的字元"])
        errors = export_formats.validate(data, version)
        if errors:
            return _invalid_file(errors[:20])
        if not convert_quota.try_take(claims["sub"]):
            return _error(429, "daily_limit", "今天的轉換次數已經用完，明天會自動恢復")
        try:
            converted, missing = export_formats.convert(data)
            if not missing and export_formats.validate(converted):
                raise ValueError("the converted data fails the latest format")
        except Exception as exc:  # noqa: BLE001 - a converter bug: give the conversion back
            # Only the type and where it happened: the message could quote the diary.
            where = traceback.extract_tb(exc.__traceback__)[-1]
            log.error("format conversion failed from v%s: %s at %s:%s",
                      version, type(exc).__name__, Path(where.filename).name, where.lineno)
            convert_quota.give_back(claims["sub"])
            return _error(500, "convert_failed", "轉換失敗，請把這個問題回報給我們")
        return _gzip_json({"format_version": export_formats.CURRENT, "data": converted, "missing": missing})
    finally:
        _convert_slot.release()


def _invalid_file(errors: list[str]):
    return jsonify({"error": "檔案內容不符合格式", "code": "invalid_file", "errors": errors}), 422

