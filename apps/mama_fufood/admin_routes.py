"""管理後台的 API。

除了 /api/admin/login 與 /api/admin/logout,每一支都掛 require_admin。寫入一律只取白名單欄位
(datasets.py、app_config.py、feedback.py),不把請求內容直接交給資料庫。
登入、session 與管理員名單是 shared.admin_auth(auth.admin)。
操作紀錄是 shared.audit_log(auth.audit):這個 blueprint 的每一次寫入(不論成功與否),以及認得出帳號的
403,都會自動記一筆,只記時間、帳號、動作、對象與結果。對象不在網址裡的寫入,在路由裡設 g.audit_target。
"""

from __future__ import annotations

from flask import Blueprint, g, jsonify, request
from psycopg import errors as pg_errors

from shared import edits, feedback_logs, google_auth, payload
from shared.admin_auth import normalize_email
from shared.quota import DailyCounter

from . import app_config, cache, config, datasets, db, textutil
from . import feedback as feedback_db
from .auth import admin, audit, rejections

require_admin = admin.require_admin

bp = Blueprint("admin", __name__, url_prefix="/api/admin")
audit.attach(bp)  # 這裡的每一次寫入與認得出帳號的 403 都會留下操作紀錄

ADMIN_MAX_BODY = 256 * 1024
# 登入不需要任何憑證就能送,只留 Google 登入憑證(最多 8 KB)需要的大小。
LOGIN_MAX_BODY = 16 * 1024
# 任何真的 Google 帳號都能來試後台登入。不是管理員的由記憶體裡的名單擋下(admin.may_sign_in);
# 這裡限制管理員自己的帳號每天能連幾次資料庫。
login_attempts = DailyCounter(lambda: 30)


def _error(status: int, code: str, message: str):
    return jsonify({"error": message, "code": code}), status


def _body(max_bytes: int = ADMIN_MAX_BODY) -> dict:
    data = payload.read_json(request, max_bytes)
    if not isinstance(data, dict):
        raise payload.PayloadError("內容格式不對")
    # 存不進資料庫的字(NUL、落單的代理字元)先擋掉,不然寫入時會變成 500。
    if textutil.contains(data, textutil.UNSTORABLE):
        raise payload.PayloadError("內容有無法處理的字元，請刪掉特殊符號後再送出")
    return data


@bp.errorhandler(payload.PayloadError)
def _payload_error(exc):
    return _error(exc.status, exc.code, str(exc))


@bp.errorhandler(pg_errors.ForeignKeyViolation)
def _group_changed_meanwhile(_exc):
    # 唯一的外鍵是「食材屬於哪個分組」。兩位管理員同時操作時才會走到這裡:一位刪分組(那時分組裡
    # 還沒有食材),另一位同時把食材新增或移到這個分組。兩邊各自檢查都沒問題,資料庫最後擋下其中一個。
    # 回 409 加說明(不是 500):重新整理就會看到現在的樣子。
    return _error(409, "conflict", "這個分組剛被刪除，或同時有人在這個分組加了食材；請重新整理後再試")


@bp.errorhandler(datasets.EditError)
@bp.errorhandler(app_config.ConfigError)
def _edit_error(exc):
    return _error(400, "invalid", str(exc))


@bp.errorhandler(edits.Conflict)
def _edit_conflict(exc):
    return _error(409, "conflict", str(exc))


# ── 登入 ──────────────────────────────────────────────────────

@bp.post("/login")
def login():
    """用 Google 登入換一張後台 session。不是管理員回 403,而且什麼都不存
    (一般使用者在網站登入沒有作用)。

    操作紀錄也一樣:確認是管理員之後才設 g.audit_actor。隱私權政策寫明網站登入的憑證用完即丟、
    不寫進資料庫,所以非管理員被拒的那一次不能留下 Email(沒有帳號的 403 不會記)。"""
    if not admin.enabled() or not config.get().google_client_id:
        return _error(503, "not_configured", "後端還沒設定登入")
    body = _body(LOGIN_MAX_BODY)
    claims = google_auth.verify(body.get("credential"), config.get().google_client_id)
    if claims is None:
        rejections.note("後台登入憑證無效")
        return _error(401, "invalid_token", "Google 憑證無效")
    if not login_attempts.try_take(claims["sub"]):
        rejections.note("後台登入嘗試過多")
        return _error(429, "too_many", "登入嘗試太多次，明天再試")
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
                # 操作紀錄要寫是誰登出的。已經失效的 session 查不到帳號(None),就不記。
                g.audit_actor = admin.sessions.resolve(cur, token)
                admin.sessions.delete(cur, token)
    admin.forget(token)
    return jsonify({"ok": True})


@bp.post("/logout-all")
@require_admin
def logout_all():
    """登出這個管理員在所有瀏覽器上的後台(包含這一台)。懷疑登入狀態外流時用。"""
    email = g.admin_email

    def _logout_all(cur):
        admin.sessions.delete_for_email(cur, email)
        return cur.rowcount

    count = _edit(_logout_all)
    # 交易完成之後才清快取:清早了,別的請求可能在刪除生效前又把舊的 session 放回快取。
    admin.forget_all()
    return jsonify({"ok": True, "sessions": count})


@bp.get("/me")
@require_admin
def me():
    return jsonify({"email": g.admin_email})


# ── 公用資料 ──────────────────────────────────────────────────

@bp.get("/overview")
@require_admin
def overview():
    with db.connection() as conn:
        with conn.cursor() as cur:
            draft = datasets.draft(cur)
            releases = {}
            for name in datasets.DATASETS:
                latest = datasets.latest(cur, name)
                releases[name] = {
                    "version": latest["version"] if latest else None,
                    "published_at": latest["published_at"] if latest else None,
                    "published_by": latest["published_by"] if latest else None,
                    "has_changes": datasets.has_changes(cur, name),
                    "history": datasets.history(cur, name),
                }
            config_row = app_config.get(cur)
            fb_bytes = feedback_db.data_bytes(cur)
    cache_status = cache.status()
    db_versions = {name: info["version"] for name, info in releases.items()}
    return jsonify({
        "draft": draft,
        "releases": releases,
        "app_config_updated_at": config_row["updated_at"],
        "cache": cache_status,
        # 快取的兩半都要比:發布資料集與儲存 App 版本設定各自會重新載入快取,任何一次都可能失敗。
        "cache_consistent": (cache_status["loaded"]
                             and cache_status["datasets"] == {k: v for k, v in db_versions.items() if v}
                             and cache_status["app_config_updated_at"] == config_row["updated_at"]),
        "feedback_table_mb": round(fb_bytes / 1024 / 1024, 2),
        "feedback_table_limit_mb": config.get().feedback_table_limit_mb,
    })


def _edit(fn, *args):
    with db.connection() as conn:
        with conn.cursor() as cur:
            result = fn(cur, *args)
    return result


@bp.post("/groups")
@require_admin
def create_group():
    body = _body()
    new_id = _edit(datasets.create_group, body)
    g.audit_target = f"item_id={new_id}"
    return jsonify({"id": new_id}), 201


@bp.patch("/groups/<int:item_id>")
@require_admin
def update_group(item_id: int):
    body = _body()
    _edit(datasets.update_group, item_id, body)
    return jsonify({"ok": True})


@bp.delete("/groups/<int:item_id>")
@require_admin
def delete_group(item_id: int):
    _edit(datasets.delete_group, item_id)
    return jsonify({"ok": True})


@bp.post("/foods")
@require_admin
def create_food():
    body = _body()
    new_id = _edit(datasets.create_food, body)
    g.audit_target = f"item_id={new_id}"
    return jsonify({"id": new_id}), 201


@bp.patch("/foods/<int:item_id>")
@require_admin
def update_food(item_id: int):
    body = _body()
    _edit(datasets.update_food, item_id, body)
    return jsonify({"ok": True})


@bp.delete("/foods/<int:item_id>")
@require_admin
def delete_food(item_id: int):
    _edit(datasets.delete_food, item_id)
    return jsonify({"ok": True})


@bp.post("/units")
@require_admin
def create_unit():
    body = _body()
    new_id = _edit(datasets.create_unit, body)
    g.audit_target = f"item_id={new_id}"
    return jsonify({"id": new_id}), 201


@bp.patch("/units/<int:item_id>")
@require_admin
def update_unit(item_id: int):
    body = _body()
    _edit(datasets.update_unit, item_id, body)
    return jsonify({"ok": True})


@bp.delete("/units/<int:item_id>")
@require_admin
def delete_unit(item_id: int):
    _edit(datasets.delete_unit, item_id)
    return jsonify({"ok": True})


@bp.post("/publish/<dataset>")
@require_admin
def publish(dataset: str):
    """發布草稿。先寫資料庫(交易成功),再從資料庫重新載入快取。"""
    version = _edit(datasets.publish, dataset, g.admin_email)
    try:
        cache.public.reload()
        cache_ok = True
    except Exception:  # noqa: BLE001 - 資料已經發布;舊的快取會一直留著,直到按「重新載入快取」或重啟
        cache_ok = False
    return jsonify({"version": version, "cache_reloaded": cache_ok})


@bp.post("/cache/reload")
@require_admin
def reload_cache():
    admin.forget_all()  # 連同管理員名單:用 SQL 直接加進資料表的人馬上就能登入
    cache.public.reload()
    return jsonify(cache.status())


# ── App 版本與強制更新 ────────────────────────────────────────

@bp.get("/app-config")
@require_admin
def get_app_config():
    with db.connection() as conn:
        with conn.cursor() as cur:
            return jsonify(app_config.get(cur))


@bp.put("/app-config")
@require_admin
def put_app_config():
    body = _body()
    _edit(app_config.update, body, g.admin_email)
    try:
        cache.public.reload()
        cache_ok = True
    except Exception:  # noqa: BLE001 - 已寫入資料庫,不能當成儲存失敗;回報出去,後台會提醒去「重新載入快取」
        cache_ok = False
    with db.connection() as conn:
        with conn.cursor() as cur:
            return jsonify({**app_config.get(cur), "cache_reloaded": cache_ok})


@bp.get("/formats")
@require_admin
def list_formats():
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT format_version, definition, status, min_app_version, updated_at FROM formats"
                        " ORDER BY format_version")
            rows = [{"format_version": v, "definition": d, "status": s, "min_app_version": m,
                     "updated_at": u.isoformat()} for v, d, s, m, u in cur.fetchall()]
    return jsonify({"formats": rows})


# ── 意見回饋 ──────────────────────────────────────────────────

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
    # 跟打開單則一樣要留紀錄:清單看得到每則意見回饋的開頭。
    g.audit_read = True
    g.audit_target = f"page={page}"
    with db.connection() as conn:
        with conn.cursor() as cur:
            feedback_db.purge_old(cur)
            return jsonify(feedback_db.list_page(cur, filters, page))


@bp.get("/feedback/<uuid:feedback_id>")
@require_admin
def get_feedback(feedback_id):
    # 打開一則意見回饋會看到 Email 與記錄檔:留下操作紀錄(只記這則的編號,不記 Email)。
    g.audit_read = True
    with db.connection() as conn:
        with conn.cursor() as cur:
            item = feedback_db.get(cur, str(feedback_id))
    if item is None:
        return _error(404, "not_found", "找不到這則意見回饋")
    # 後端開始檢查記錄檔之前存下的意見回饋,不能當 JSON 顯示的就改顯示純文字,
    # 才打得開、刪得掉(shared.feedback_logs)。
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
    """個資刪除請求:刪掉某個 Email 的所有意見回饋。"""
    # 操作紀錄不留下被刪的 Email:留下它,就違背了刪除請求。
    g.audit_target = ""
    email = normalize_email(_body().get("email"))
    if email is None:
        return _error(400, "invalid", "Email 格式不對")
    return jsonify({"deleted": _edit(feedback_db.delete_by_email, email)})


# ── 管理員 ────────────────────────────────────────────────────

@bp.get("/admins")
@require_admin
def list_admins():
    with db.connection() as conn:
        with conn.cursor() as cur:
            return jsonify({"admins": admin.admins.list_all(cur)})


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


# ── 操作紀錄 ──────────────────────────────────────────────────

@bp.get("/audit")
@require_admin
def list_audit():
    """最新的在前面,一頁 50 筆;?before=<id> 看更早的。只能看:沒有任何一支 API 能改或刪紀錄。"""
    before = request.args.get("before", type=int)
    with db.connection() as conn:
        with conn.cursor() as cur:
            items = audit.page(cur, before_id=before, limit=50)
    return jsonify({"items": items})
