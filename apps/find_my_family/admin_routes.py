"""管理員用的 API:家人名單、移出成員的資料、操作紀錄與登入紀錄。

每一支都掛 member_required(admin=True);每一次寫入(與認得出是誰的 403)都記進
admin_audit_log(shared.audit_log 的 hook,只記時間、帳號、動作、對象與結果)。

規則:
- 名單用 email 加人;那個人第一次登入時才綁定 Google 帳號。
- 移出(status = removed):立刻不能登入、不能上傳;他的位置點**不再自動刪除**,只有管理員在這裡
  按刪除才會刪。恢復(status = active)之後,超過 24 小時的點又會照常自動刪除。
- 移出與恢復都會撤銷他的通行證:恢復之後要重新登入,以前發出去的通行證不會跟著復活。
- 登出他的所有裝置(手機掉了):只撤銷通行證,他還在名單上,重新登入就能用。
- 只能刪「已移出」成員的位置點:使用中的成員本來就只留 24 小時。
- 第一位管理員(FIND_MY_FAMILY__FIRST_ADMIN_EMAIL)不能被移出、不能拿掉管理員;
  沒有設第一位管理員時,最後一位使用中的管理員也不能被移出或拿掉管理員。
- 改完先寫資料庫,成功後重新載入記憶體裡的名單(state.family.reload()),權限在同一個請求裡就生效。
- App 版本:每個平台的最低可用版本(強制更新)與原因,見 versions.py。
"""

from __future__ import annotations

import re
import unicodedata

from flask import Blueprint, g, jsonify, request

from shared import payload
from shared.textutil import graphemes

from . import config, db, latest_release, versions
from .auth import audit, error, is_admin, member_required, passes
from .routes import DEFAULT_COLOR, ms
from .state import family

bp = Blueprint("find_my_family_admin", __name__)
audit.attach(bp)

ADMIN_MAX_BYTES = 4 * 1024
NAME_MAX = 20
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_COLOR = re.compile(r"^#[0-9a-f]{6}$")


def _clean_name(value) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or graphemes(name) > NAME_MAX:
        return None
    if any(unicodedata.category(ch) in ("Cc", "Cs") for ch in name):
        return None
    return name


def _clean_color(value) -> str | None:
    if not isinstance(value, str):
        return None
    color = value.strip().lower()
    return color if _COLOR.match(color) else None


def _member_out(m: dict, counts: dict[int, int]) -> dict:
    first = config.get().first_admin_email
    return {
        "id": m["id"], "email": m["email"], "display_name": m["display_name"], "color": m["color"],
        "is_admin": is_admin(m), "is_first_admin": bool(first and m["email"] == first),
        "status": m["status"], "signed_in_before": m["google_sub"] is not None,
        "created_at_ms": ms(m["created_at"]), "removed_at_ms": ms(m["removed_at"]),
        "stored_points": counts.get(m["id"], 0),
    }


@bp.get("/api/v1/admin/members")
@member_required(admin=True)
def list_members():
    with db.connection() as conn:
        with conn.cursor() as cur:
            users = db.all_users(cur)
            cur.execute("SELECT user_id, count(*) FROM locations GROUP BY user_id")
            counts = dict(cur.fetchall())
    return jsonify({"members": [_member_out(m, counts) for m in users]})


@bp.post("/api/v1/admin/members")
@member_required(admin=True)
def add_member():
    body = payload.read_json(request, ADMIN_MAX_BYTES)
    if not isinstance(body, dict):
        return error(400, "bad_request", "格式不正確")
    email = body.get("email")
    email = email.strip().lower() if isinstance(email, str) else ""
    if not _EMAIL.match(email) or len(email) > 254:
        return error(400, "bad_email", "Email 格式不正確")
    name = _clean_name(body.get("display_name"))
    if name is None:
        return error(400, "bad_name", f"名字要 1 到 {NAME_MAX} 個字")
    color = _clean_color(body.get("color", DEFAULT_COLOR))
    if color is None:
        return error(400, "bad_color", "顏色格式不正確")
    admin_flag = body.get("is_admin", False)
    if not isinstance(admin_flag, bool):
        return error(400, "bad_request", "格式不正確")
    g.audit_target = email
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (email, display_name, color, is_admin) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (email) DO NOTHING RETURNING id",
                (email, name, color, admin_flag))
            row = cur.fetchone()
    if row is None:
        return error(409, "exists", "這個 email 已經在名單上")
    family.reload()
    return jsonify({"id": row[0]}), 201


def _admin_left_after(changed_id: int, new_is_admin: bool, new_status: str) -> bool:
    """這次修改之後還有沒有人能管理名單。"""
    if config.get().first_admin_email:
        return True
    for m in family.members.values():
        admin_flag, status = (new_is_admin, new_status) if m["id"] == changed_id else (m["is_admin"], m["status"])
        if admin_flag and status == "active":
            return True
    return False


@bp.patch("/api/v1/admin/members/<int:member_id>")
@member_required(admin=True)
def update_member(member_id: int):
    body = payload.read_json(request, ADMIN_MAX_BYTES)
    if not isinstance(body, dict) or not body:
        return error(400, "bad_request", "格式不正確")
    target = family.members.get(member_id)
    if target is None:
        return error(404, "not_found", "找不到這位家人")
    g.audit_target = target["email"]

    changes = {}
    if "display_name" in body:
        name = _clean_name(body["display_name"])
        if name is None:
            return error(400, "bad_name", f"名字要 1 到 {NAME_MAX} 個字")
        changes["display_name"] = name
    if "color" in body:
        color = _clean_color(body["color"])
        if color is None:
            return error(400, "bad_color", "顏色格式不正確")
        changes["color"] = color
    if "is_admin" in body:
        if not isinstance(body["is_admin"], bool):
            return error(400, "bad_request", "格式不正確")
        changes["is_admin"] = body["is_admin"]
    if "status" in body:
        if body["status"] not in ("active", "removed"):
            return error(400, "bad_request", "格式不正確")
        changes["status"] = body["status"]
    if not changes:
        return error(400, "bad_request", "沒有要改的欄位")

    first = config.get().first_admin_email
    if first and target["email"] == first and (changes.get("is_admin") is False or changes.get("status") == "removed"):
        return error(409, "first_admin", "第一位管理員不能被移出,也不能拿掉管理員")
    new_admin = changes.get("is_admin", target["is_admin"])
    new_status = changes.get("status", target["status"])
    if (target["is_admin"] and target["status"] == "active" and (not new_admin or new_status != "active")
            and not _admin_left_after(member_id, new_admin, new_status)):
        return error(409, "last_admin", "至少要留一位管理員")

    status_changes = "status" in changes and changes["status"] != target["status"]
    if status_changes and target["google_sub"]:
        # 先撤銷再改名單:撤銷失敗就整個不做(回 503,可以再按一次),不會留下已移出卻還有有效通行證的人。
        passes.revoke(target["google_sub"])

    sets, values = [], []
    for column, value in changes.items():
        sets.append(f"{column} = %s")
        values.append(value)
    if status_changes:
        sets.append("removed_at = " + ("now()" if changes["status"] == "removed" else "NULL"))
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = %s", (*values, member_id))
    family.reload()
    return jsonify({"ok": True})


@bp.post("/api/v1/admin/members/<int:member_id>/revoke-passes")
@member_required(admin=True)
def revoke_member_passes(member_id: int):
    """登出這個人的所有裝置:到現在為止發給他的通行證全部失效。他重新登入就能用,名單不變。

    他的手機收到 401 會登出並停止回報位置,所以在他重新登入之前,地圖上的位置不會更新。
    """
    target = family.members.get(member_id)
    if target is None:
        return error(404, "not_found", "找不到這位家人")
    g.audit_target = target["email"]
    if target["google_sub"]:  # 還沒登入過的人沒有通行證
        passes.revoke(target["google_sub"])
    return jsonify({"ok": True})


@bp.get("/api/v1/admin/members/<int:member_id>/locations")
@member_required(admin=True)
def export_locations(member_id: int):
    """這個人存在資料庫裡的所有位置點(移出的成員可能超過 24 小時),給管理員下載保存。"""
    target = family.members.get(member_id)
    if target is None:
        return error(404, "not_found", "找不到這位家人")
    # 讀取預設不記;這裡讀的是一個人的全部位置,要留下操作紀錄。
    g.audit_read = True
    g.audit_target = target["email"]
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT lat, lng, accuracy_m, recorded_at, received_at, source FROM locations"
                " WHERE user_id = %s ORDER BY recorded_at", (member_id,))
            rows = cur.fetchall()
    return jsonify({
        "member": {"id": target["id"], "email": target["email"], "display_name": target["display_name"],
                   "status": target["status"], "removed_at_ms": ms(target["removed_at"])},
        "points": [{"lat": r[0], "lng": r[1], "accuracy_m": r[2], "recorded_at_ms": ms(r[3]),
                    "received_at_ms": ms(r[4]), "source": r[5]} for r in rows],
    })


@bp.delete("/api/v1/admin/members/<int:member_id>/locations")
@member_required(admin=True)
def delete_locations(member_id: int):
    target = family.members.get(member_id)
    if target is None:
        return error(404, "not_found", "找不到這位家人")
    g.audit_target = target["email"]
    if target["status"] != "removed":
        return error(409, "still_active", "只能刪除已移出成員的資料;使用中的成員只保留 24 小時")
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM locations WHERE user_id = %s", (member_id,))
            deleted = cur.rowcount
    family.drop_points(member_id)
    return jsonify({"deleted": deleted})


@bp.get("/api/v1/admin/audit")
@member_required(admin=True)
def audit_page():
    before = request.args.get("before", type=int)
    with db.connection() as conn:
        with conn.cursor() as cur:
            rows = audit.page(cur, before_id=before, limit=50)
    return jsonify({"rows": rows})


@bp.get("/api/v1/admin/logins")
@member_required(admin=True)
def login_page():
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT at, email, result FROM login_attempts ORDER BY id DESC LIMIT 100")
            rows = cur.fetchall()
    return jsonify({"rows": [{"at_ms": ms(r[0]), "email": r[1], "result": r[2]} for r in rows]})


# ── App 版本(強制更新) ─────────────────────────────────────

def _version_out(row: dict) -> dict:
    return {"platform": row["platform"], "min_version": row["min_version"], "force_reason": row["force_reason"],
            "update_url": row["update_url"], "default_update_url": versions.default_update_url(row["platform"]),
            "updated_at_ms": ms(row["updated_at"]), "updated_by": row["updated_by"]}


@bp.get("/api/v1/admin/app-versions")
@member_required(admin=True)
def list_app_versions():
    with db.connection() as conn:
        with conn.cursor() as cur:
            rows = versions.all_rows(cur)
    return jsonify({"platforms": [_version_out(rows[p]) for p in versions.PLATFORMS if p in rows],
                    "latest_android": latest_release.current()})


@bp.put("/api/v1/admin/app-versions/<platform>")
@member_required(admin=True)
def update_app_version(platform: str):
    """設定最低可用版本與原因。比這個版本舊的 App 會被擋住畫面,寫明原因;背景回報照常。"""
    if platform not in versions.PLATFORMS:
        return error(404, "not_found", "沒有這個平台")
    g.audit_target = platform
    body = payload.read_json(request, ADMIN_MAX_BYTES)
    if not isinstance(body, dict):
        return error(400, "bad_request", "格式不正確")
    min_version = body.get("min_version")
    if versions.parse_version(min_version) is None:
        return error(400, "bad_version", "最低可用版本要寫成 x.y.z,例如 0.2.0")
    reason = body.get("force_reason", "")
    url = body.get("update_url", "")
    if not isinstance(reason, str) or len(reason.strip()) > versions.MAX_REASON:
        return error(400, "bad_reason", f"原因要在 {versions.MAX_REASON} 字以內")
    url = url.strip() if isinstance(url, str) else None
    if url is None or (url and not versions.is_release_url(url)):
        return error(400, "bad_url", "更新連結只能是這個 App 的 GitHub Release 頁面(…/releases/latest 或"
                                     " …/releases/tag/vX.Y.Z);留空就用最新版的頁面")
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE app_versions SET min_version = %s, force_reason = %s, update_url = %s,"
                " updated_at = now(), updated_by = %s WHERE platform = %s",
                (min_version.strip(), reason.strip(), url, g.member["email"], platform))
    family.reload()
    return jsonify({"ok": True})
