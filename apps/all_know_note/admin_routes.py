"""The admin console's API (/all-know-note/api/admin/...).

Every route except /login carries @require_admin — the console's lock is cosmetic, this is the gate.
Writes take only whitelisted fields (each module validates); request bodies never go straight to SQL.
"""

from __future__ import annotations


from flask import Blueprint, g, jsonify, request

from shared import edits, feedback_logs, google_auth, payload
from shared.admin_auth import normalize_email
from shared.quota import DailyCounter

from . import app_config, cache, config, db, fonts, github_release, textutil
from . import feedback as feedback_db
from .auth import admin, audit, rejections

require_admin = admin.require_admin

bp = Blueprint("note_admin", __name__, url_prefix="/api/admin")
audit.attach(bp)  # every write here, and every 403, gets an audit row (shared.audit_log)

ADMIN_MAX_BODY = 256 * 1024
# Signing in needs no session, so anyone can send this: only room for a Google credential (at most 8 KB).
LOGIN_MAX_BODY = 16 * 1024
# Any real Google account can try to sign in. One that isn't an admin is turned away from memory
# (admin.may_sign_in); this caps how often an admin's own account reaches the database.
login_attempts = DailyCounter(lambda: 30)


def _error(status: int, code: str, message: str):
    return jsonify({"error": message, "code": code}), status


def _body(max_bytes: int = ADMIN_MAX_BODY) -> dict:
    data = payload.read_json(request, max_bytes)
    if not isinstance(data, dict):
        raise payload.PayloadError("內容格式不對")
    # Postgres takes neither NUL nor a lone surrogate: refused here, not as a 500 at the write.
    if textutil.contains(data, textutil.UNSTORABLE):
        raise payload.PayloadError("內容有無法處理的字元，請刪掉特殊符號後再送出")
    return data


def _edit(fn, *args):
    with db.connection() as conn:
        with conn.cursor() as cur:
            return fn(cur, *args)


def _reload_cache() -> bool:
    try:
        cache.public.reload()
        return True
    except Exception:  # noqa: BLE001 — the write is done, so this must not look like a failed write
        # The old copy stays until someone presses "reload" or the service restarts: every caller
        # reports it (cache_reloaded) so the console can say so.
        return False


@bp.errorhandler(app_config.ConfigError)
@bp.errorhandler(fonts.FontError)
def _edit_error(exc):
    return _error(400, "invalid", str(exc))


@bp.errorhandler(edits.Conflict)
def _edit_conflict(exc):
    return _error(409, "conflict", str(exc))


@bp.errorhandler(github_release.UploadError)
def _upload_error(exc):
    return _error(exc.status, "upload_failed", str(exc))


# ── Sign-in ───────────────────────────────────────────────────

@bp.post("/login")
def login():
    """Google sign-in → an admin session. A non-admin gets 403 and nothing is stored."""
    cfg = config.get()
    if not admin.enabled() or not cfg.google_client_id:
        return _error(503, "not_configured", "後端還沒設定登入")
    body = _body(LOGIN_MAX_BODY)
    claims = google_auth.verify(body.get("credential"), cfg.google_client_id)
    if claims is None:
        rejections.note("admin login: invalid Google token")
        return _error(401, "invalid_token", "Google 憑證無效")
    if not login_attempts.try_take(claims["sub"]):
        rejections.note("admin login: too many")
        return _error(429, "too_many", "登入嘗試太多次，明天再試")
    # Not recorded when refused: the privacy policy says sign-in credentials aren't kept, and a non-admin's
    # email would be. Only admins get an audit row for signing in.
    refused = _error(403, "forbidden", "這個帳號不是管理員")
    if not admin.may_sign_in(claims["email"]):
        return refused
    with db.connection() as conn:
        with conn.cursor() as cur:
            if not admin.admins.is_admin(cur, claims["email"]):
                return refused
            g.audit_actor = claims["email"]
            admin.sessions.purge_expired(cur)
            token = admin.sessions.create(cur, claims["email"])
    return jsonify({"token": token, "email": claims["email"]})


@bp.post("/logout")
def logout():
    token = google_auth.extract_bearer_token(request)
    if admin.sessions.looks_valid(token):
        with db.connection() as conn:
            with conn.cursor() as cur:
                # Whose session ends, for the audit row. None for one that had already ended: no row.
                g.audit_actor = admin.sessions.resolve(cur, token)
                admin.sessions.delete(cur, token)
    admin.forget(token)
    return jsonify({"ok": True})


@bp.post("/logout-all")
@require_admin
def logout_all():
    """Signs this admin out of the console in every browser, this one included (a lost device, a
    session that may have leaked)."""
    email = g.admin_email

    def _logout_all(cur):
        admin.sessions.delete_for_email(cur, email)
        return cur.rowcount

    count = _edit(_logout_all)
    # After the transaction: cleared any earlier, another request could put a session that is about
    # to be deleted back into the cache.
    admin.forget_all()
    return jsonify({"ok": True, "sessions": count})


@bp.get("/me")
@require_admin
def me():
    return jsonify({"email": g.admin_email})


# ── Overview ──────────────────────────────────────────────────

@bp.get("/overview")
@require_admin
def overview():
    with db.connection() as conn:
        with conn.cursor() as cur:
            release = fonts.latest_release(cur)
            config_row = app_config.get(cur)
            fb_bytes = feedback_db.data_bytes(cur)
            cur.execute("SELECT count(*) FROM feedback WHERE status = 'new'")
            new_feedback = int(cur.fetchone()[0])
    status = cache.status()
    fonts_version = release["version"] if release else None
    return jsonify({
        "fonts_version": fonts_version,
        "app_config_updated_at": config_row["updated_at"],
        "cache": status,
        # Both halves of the copy: a font list publish and an app config save each reload it, and
        # either reload can fail on its own.
        "cache_consistent": (status["loaded"] and status["fonts_version"] == fonts_version
                             and status["app_config_updated_at"] == config_row["updated_at"]),
        "feedback_table_mb": round(fb_bytes / 1024 / 1024, 2),
        "feedback_table_limit_mb": config.get().feedback_table_limit_mb,
        "new_feedback": new_feedback,
        "fonts_upload_configured": bool(config.get().fonts_repo and config.get().github_token),
    })


@bp.post("/cache/reload")
@require_admin
def reload_cache():
    admin.forget_all()  # with the admin list: one added to the table by hand can sign in at once
    cache.public.reload()
    return jsonify(cache.status())


# ── Fonts ─────────────────────────────────────────────────────

@bp.get("/fonts")
@require_admin
def list_fonts():
    with db.connection() as conn:
        with conn.cursor() as cur:
            return jsonify({"fonts": fonts.list_drafts(cur), "release": fonts.latest_release(cur)})


@bp.post("/fonts")
@require_admin
def create_font():
    font_id = _edit(fonts.create, _body())
    return jsonify({"id": font_id}), 201


@bp.patch("/fonts/<int:font_id>")
@require_admin
def update_font(font_id: int):
    ok = _edit(fonts.update, font_id, _body())
    return jsonify({"ok": True}) if ok else _error(404, "not_found", "找不到這個字體")


@bp.delete("/fonts/<int:font_id>")
@require_admin
def delete_font(font_id: int):
    _edit(fonts.delete, font_id)
    return jsonify({"ok": True})


@bp.post("/fonts/<int:font_id>/file")
@require_admin
def upload_font_file(font_id: int):
    """Body: the raw .otf.gz made by the font-reducing tool (Content-Type: application/gzip). Streamed to the
    fonts repository's GitHub Release without being kept in memory (github_release.py)."""
    if _edit(fonts.get, font_id) is None:
        return _error(404, "not_found", "找不到這個字體")
    length = request.content_length or 0
    cfg = config.get()
    info = github_release.upload(request.stream, length, font_id, cfg.fonts_repo, cfg.github_token)
    asset_id = info.pop("asset_id", None)
    if not _edit(fonts.set_file, font_id, info):
        # The font was deleted while its file was on the way: nothing will ever list this file.
        github_release.delete_asset(asset_id, cfg.fonts_repo, cfg.github_token)
        return _error(404, "not_found", "上傳期間這個字體被刪除了，檔案沒有保留")
    return jsonify(info)


@bp.post("/fonts/publish")
@require_admin
def publish_fonts():
    result = _edit(fonts.publish, g.admin_email)
    result["cache_reloaded"] = _reload_cache()
    return jsonify(result)


# ── App version and forced update ─────────────────────────────

@bp.get("/app-config")
@require_admin
def get_app_config():
    return jsonify(_edit(app_config.get))


@bp.put("/app-config")
@require_admin
def put_app_config():
    _edit(app_config.update, _body(), g.admin_email)
    reloaded = _reload_cache()
    return jsonify({**_edit(app_config.get), "cache_reloaded": reloaded})


# ── Feedback ──────────────────────────────────────────────────

@bp.get("/feedback")
@require_admin
def list_feedback():
    filters = {k: request.args.get(k, "").strip() for k in ("kind", "status", "app_version", "device_model")}
    if textutil.contains(filters, textutil.UNSTORABLE):
        return _error(400, "invalid", "篩選條件有無法處理的字元")
    try:
        page = max(int(request.args.get("page", "1")), 1)
    except ValueError:
        page = 1
    # Recorded like opening a report: it shows the beginning of what people wrote.
    g.audit_read = True
    g.audit_target = f"page={page}"

    def _list(cur):
        feedback_db.purge_old(cur)
        return feedback_db.list_page(cur, filters, page)

    return jsonify(_edit(_list))


@bp.get("/feedback/<uuid:feedback_id>")
@require_admin
def get_feedback(feedback_id):
    # Opening a report shows its email and logs: recorded (only the report's id, never the email).
    g.audit_read = True
    item = _edit(feedback_db.get, str(feedback_id))
    if item is None:
        return _error(404, "not_found", "找不到這則意見回饋")
    # A report stored before submit checked the bundle is shown as text when it can't be shown as JSON,
    # so it can still be opened and deleted (shared.feedback_logs).
    item["logs"] = feedback_logs.for_console(item.pop("attachment"), 4 * 1024 * 1024)
    return jsonify(item)


@bp.patch("/feedback/<uuid:feedback_id>")
@require_admin
def update_feedback(feedback_id):
    body = _body()
    try:
        ok = _edit(feedback_db.update, str(feedback_id), body)
    except ValueError as exc:
        return _error(400, "invalid", str(exc))
    return jsonify({"ok": True}) if ok else _error(404, "not_found", "找不到這則意見回饋")


@bp.delete("/feedback/<uuid:feedback_id>")
@require_admin
def delete_feedback(feedback_id):
    ok = _edit(feedback_db.delete, str(feedback_id))
    return jsonify({"ok": True}) if ok else _error(404, "not_found", "找不到這則意見回饋")


@bp.post("/feedback/delete-by-email")
@require_admin
def delete_feedback_by_email():
    """A personal-data deletion request: delete every report from one e-mail address."""
    email = normalize_email(_body().get("email"))
    if email is None:
        return _error(400, "invalid", "Email 格式不對")
    g.audit_target = ""  # a deletion request: the audit row must not keep the address
    return jsonify({"deleted": _edit(feedback_db.delete_by_email, email)})


# ── Admins ────────────────────────────────────────────────────

@bp.get("/admins")
@require_admin
def list_admins():
    return jsonify({"admins": _edit(admin.admins.list_all)})


@bp.post("/admins")
@require_admin
def add_admin():
    body = _body()
    email = normalize_email(body.get("email"))
    g.audit_target = email or ""
    note = body.get("note", "")
    if email is None:
        return _error(400, "invalid", "Email 格式不對")
    if not isinstance(note, str) or len(note) > 100:
        return _error(400, "invalid", "備註要是 100 字以內的文字")
    if email == config.get().first_admin_email:
        return _error(400, "invalid", "這個帳號已經是第一位管理員（由環境變數設定），不用新增")
    _edit(admin.admins.add, email, note.strip(), g.admin_email)
    admin.forget_all()
    return jsonify({"ok": True}), 201


@bp.delete("/admins/<path:email>")
@require_admin
def remove_admin(email: str):
    email = normalize_email(email)
    if email is None or textutil.UNSTORABLE.search(email):
        return _error(400, "invalid", "Email 格式不對")
    if email == config.get().first_admin_email:
        return _error(400, "invalid", "第一位管理員由環境變數設定，不能在這裡移除")
    if email == g.admin_email:
        return _error(400, "invalid", "不能移除自己")

    def _remove(cur):
        removed = admin.admins.remove(cur, email)
        admin.sessions.delete_for_email(cur, email)
        return removed

    removed = _edit(_remove)
    admin.forget_all()
    return jsonify({"ok": True}) if removed else _error(404, "not_found", "這個 Email 不在名單裡")


# ── Audit log ─────────────────────────────────────────────────

@bp.get("/audit")
@require_admin
def list_audit():
    """Newest first, 50 per page; ?before=<id> for the next page. Read-only: nothing here deletes rows."""
    before = request.args.get("before", type=int)
    return jsonify({"items": _edit(lambda cur: audit.page(cur, before_id=before, limit=50))})

