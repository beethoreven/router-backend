"""家人用的 API:登入、回報位置與心跳、全家地圖、軌跡。

全部都在 /api/v1 底下,與平台無關:Android、之後的 iOS 與網頁用同一套。時間一律是 Unix 毫秒
(`*_ms`),座標是 WGS84 的十進位經緯度。

登入時用 Google ID Token 換一張通行證(auth.passes),之後每一支都帶通行證
(Authorization: Bearer ...)。沒帶或無效的請求直接拒絕:不碰資料庫。
連不上 Google 時回 503(shared.flask_app),App 保持登入、晚點再試。

★ 只有「有新的位置點」與登入會碰資料庫;心跳、讀地圖、讀軌跡只讀寫記憶體(state.py)。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import Blueprint, g, jsonify, request

from shared import google_auth, payload, timeutil
from shared.quota import DailyCounter

from . import config, db, geo, versions
from .auth import error, is_admin, member_required, passes, rejections, secret
from .state import family

bp = Blueprint("find_my_family", __name__)

# 一個點約 100 bytes;500 個點加上外層,64 KB 足夠。
LOCATIONS_MAX_BYTES = 64 * 1024
SMALL_MAX_BYTES = 4 * 1024
# 裝置時間比伺服器快一點是正常的(時鐘誤差),超過這麼多就當作時間錯了。
FUTURE_TOLERANCE = timedelta(minutes=5)
MAX_ACCURACY_M = 5000
# 速度檢查只看這麼短的間隔:間隔很長時,中間可能是沒網路、關機,算出來的速度沒有意義。
SPEED_CHECK_WINDOW = timedelta(minutes=10)
DEFAULT_COLOR = "#e4572e"

# 登出所有裝置要寫資料庫;正常使用每按一次就得重新登入一次,一天不會按很多次。
REVOKE_ATTEMPTS_PER_DAY = 10

login_attempts = DailyCounter(lambda: config.get().login_attempts_per_day)
# 不在名單上的帳號共用一個計數(UNKNOWN)。
unknown_logins = DailyCounter(lambda: config.get().unknown_logins_per_day)
UNKNOWN = "unknown"
revoke_attempts = DailyCounter(lambda: REVOKE_ATTEMPTS_PER_DAY)


def ms(dt: datetime | None) -> int | None:
    return int(dt.timestamp() * 1000) if dt else None


def from_ms(value) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def public_member(m: dict) -> dict:
    return {"id": m["id"], "display_name": m["display_name"], "color": m["color"]}


# ── 登入:Google ID Token 換通行證 ──────────────────────────────

def _not_member():
    return error(403, "not_member", "這個帳號不在家人名單上,請管理員把你加進來")


@bp.post("/api/v1/session")
def session():
    """App 或網頁登入時呼叫一次。驗證 Google ID Token,是名單上的家人才發通行證。

    第一次登入時把 Google 帳號編號綁到這個 email 上,之後只認這個編號:email 換了主人,
    新主人也登不進來。登入結果記在 login_attempts(只記時間、email 與結果,不記 IP)。

    不在名單上的帳號:全部加起來每天只有前 unknown_logins_per_day 次會查資料庫、留下紀錄,之後看記憶體裡的
    名單就直接拒絕,陌生人不能一直叫醒資料庫。
    """
    if not secret():
        return error(503, "not_configured", "後端還沒設定 SESSION_SECRET")
    claims = google_auth.verify(google_auth.extract_bearer_token(request), config.get().google_client_id)
    if claims is None:
        # 沒有可信的身分就不寫資料庫:否則任何人都能一直叫醒資料庫、塞滿紀錄。
        rejections.note("無效憑證")
        return error(401, "invalid_token", "Google 登入憑證無效或已過期")
    email, sub = claims["email"], claims["sub"]
    if not login_attempts.try_take(sub):
        rejections.note("登入太頻繁")
        return error(429, "too_many_requests", "今天嘗試登入太多次,請明天再試")

    first_admin = config.get().first_admin_email
    # 名單還沒載入(剛啟動)時沒辦法先判斷,照常往下查資料庫。
    if family.ensure_loaded() and email != first_admin and not family.knows_email(email):
        if not unknown_logins.try_take(UNKNOWN):
            rejections.note("不在名單")
            return _not_member()

    # 登出所有裝置之前拿到的 Google 憑證(別的手機可能還留著,一小時內有效)不能再換通行證。
    # 先發再查名單:查的時候剛好被移出的話,這張通行證也在那次撤銷的範圍裡。不是家人就不會送出去。
    issued = passes.issue(sub, email, google_iat=claims.get("iat"))
    if issued is None:
        rejections.note("登出所有裝置之前的憑證")
        return error(401, "signed_out_everywhere", "這個帳號已登出所有裝置,請重新登入")

    with db.connection() as conn:
        with conn.cursor() as cur:
            member = db.user_by_email(cur, email)
            if member is None and first_admin and email == first_admin:
                cur.execute(
                    "INSERT INTO users (email, display_name, color, is_admin) VALUES (%s, %s, %s, true)"
                    " ON CONFLICT (email) DO NOTHING",
                    (email, email.split("@")[0][:20], DEFAULT_COLOR))
                member = db.user_by_email(cur, email)
            if member is None:
                result = "not_member"
            elif member["status"] != "active":
                result = "removed"
            elif member["google_sub"] is None:
                cur.execute("SELECT 1 FROM users WHERE google_sub = %s", (sub,))
                if cur.fetchone():
                    result = "account_mismatch"
                else:
                    cur.execute("UPDATE users SET google_sub = %s WHERE id = %s", (sub, member["id"]))
                    result = "ok"
            elif member["google_sub"] != sub:
                result = "account_mismatch"
            else:
                result = "ok"
            db.record_login(cur, email, result)

    if result == "not_member":
        return _not_member()
    if result == "removed":
        return error(403, "removed", "這個帳號已經被移出家人名單")
    if result == "account_mismatch":
        return error(403, "account_mismatch", "這個 email 已經綁定另一個 Google 帳號")
    family.reload()
    member = family.member_by_sub(sub)
    token, exp = issued
    return jsonify({"token": token, "expires_at_ms": exp * 1000,
                    "member": {**public_member(member), "email": member["email"], "is_admin": is_admin(member)}})


@bp.post("/api/v1/session/revoke-all")
@member_required()
def revoke_all():
    """登出自己的所有裝置:到現在為止發給這個帳號的通行證全部失效,包含送出這個請求的這一張。

    他的手機收到 401 會登出並停止回報位置,重新登入後才恢復。
    """
    sub = g.claims["sub"]
    if not revoke_attempts.try_take(sub):
        rejections.note("登出所有裝置太頻繁")
        return error(429, "too_many_requests", "今天的操作次數已達上限,請明天再試")
    try:
        passes.revoke(sub)
    except Exception:
        # 沒有登出任何裝置,不算一次:手機掉了的人不能因為資料庫剛好連不上,就要等到明天。
        revoke_attempts.give_back(sub)
        raise
    return jsonify({"ok": True})


@bp.get("/api/v1/me")
@member_required()
def me():
    """開 App、開網頁時呼叫:確認還在名單上,順便拿到是不是管理員。通行證用了 30 天以上就換一張新的。

    App 另外帶 ?platform=android&app_version=x.y.z,回應的 "app" 說要不要強制更新、有沒有新版本
    (versions.py)。只讀記憶體。
    """
    m = g.member
    body = {"member": {**public_member(m), "email": m["email"], "is_admin": is_admin(m)},
            "config": config.get().public()}
    platform, app_version = request.args.get("platform"), request.args.get("app_version")
    if platform and app_version:
        app_status = versions.status(family.app_versions, platform, app_version)
        if app_status is not None:
            body["app"] = app_status
    if g.claims["renew"]:
        renewed = passes.renew(g.claims)
        if renewed is None:  # 處理這個請求的時候,這個帳號剛好登出了所有裝置
            return error(401, "invalid_token", "登入憑證無效或已過期,請重新登入")
        token, exp = renewed
        body["renewed"] = {"token": token, "expires_at_ms": exp * 1000}
    return jsonify(body)


@bp.get("/api/v1/config")
def public_config():
    """回報規則。不需要登入、不碰資料庫。"""
    return jsonify(config.get().public())


# ── 回報 ─────────────────────────────────────────────────────

def _source(body) -> str | None:
    source = body.get("source") if isinstance(body, dict) else None
    return source if source in db.SOURCES else None


def _within(value, low: int, high: int) -> bool:
    """是不是這個範圍裡的數字。直接比大小,不先轉成 float:JSON 的整數可以有幾千位數,轉換會丟例外。
    無限大與 NaN 比出來都不成立。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high


def _parse_point(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    lat, lng, acc = raw.get("lat"), raw.get("lng"), raw.get("accuracy_m")
    if not _within(lat, -90, 90) or not _within(lng, -180, 180):
        return None
    if acc is not None and not _within(acc, 0, MAX_ACCURACY_M):
        return None
    recorded_at = from_ms(raw.get("recorded_at_ms"))
    if recorded_at is None:
        return None
    return {"lat": float(lat), "lng": float(lng), "accuracy_m": None if acc is None else float(acc),
            "recorded_at": recorded_at}


def _phone_is_reporting(member_id: int, now: datetime) -> bool:
    """這個人的手機最近有回報(位置或心跳):網頁送來的位置就不採用。"""
    last_app = family.last_app_at(member_id)
    return last_app is not None and now - last_app < timedelta(minutes=config.get().web_ignore_minutes)


@bp.post("/api/v1/locations")
@member_required()
def upload_locations():
    """送一個或多個位置點(離線時累積的點一起補送)。

    請求:{"source": "android"|"ios"|"web", "points": [{"lat", "lng", "accuracy_m"?, "recorded_at_ms"}]}
    回應:stored(新寫入幾個)、duplicate(重送的)、ignored(網頁的點因手機最近有回報而不採用)、
    rejected(格式錯、時間錯、速度不合理、超過 24 小時)。

    同一個點重送不會重複(資料表的唯一鍵),所以 App 沒收到回應時可以放心再送一次。

    每個人 trail_hours 小時內最多存 max_stored_points 個點:全部都放在記憶體,而且所有 App 共用一個行程。
    超過就整批回 429,App 會把點留著,等舊的點過期之後再送。數的是記憶體裡的點,重啟後會從資料庫
    載回來,所以重啟不會重新計算。

    送到一半時被移出的,整批不存:移出之後不會再多出新的位置,管理員刪掉他的資料之後也不會。
    """
    cfg = config.get()
    body = payload.read_json(request, LOCATIONS_MAX_BYTES)
    source = _source(body)
    raw_points = body.get("points") if isinstance(body, dict) else None
    if source is None or not isinstance(raw_points, list) or not raw_points:
        return error(400, "bad_request", "格式不正確")
    if len(raw_points) > cfg.max_points_per_upload:
        return error(413, "too_many_points", f"一次最多送 {cfg.max_points_per_upload} 個點")

    m = g.member
    now = timeutil.now()
    if source == "web" and _phone_is_reporting(m["id"], now):
        family.seen(m["id"], source, now)
        return jsonify({"stored": 0, "duplicate": 0, "ignored": len(raw_points), "rejected": 0})

    cutoff = now - timedelta(hours=cfg.trail_hours)
    rejected = 0
    parsed = []
    for raw in raw_points:
        p = _parse_point(raw)
        if p is None or p["recorded_at"] > now + FUTURE_TOLERANCE or p["recorded_at"] < cutoff:
            rejected += 1
            continue
        p["source"] = source
        parsed.append(p)
    parsed.sort(key=lambda p: p["recorded_at"])

    accepted = []
    previous = family.last_point(m["id"])
    for p in parsed:
        if previous is not None and p["recorded_at"] > previous["recorded_at"]:
            gap = p["recorded_at"] - previous["recorded_at"]
            if gap <= SPEED_CHECK_WINDOW:
                speed = geo.distance_m(previous["lat"], previous["lng"], p["lat"], p["lng"]) / gap.total_seconds()
                if speed > cfg.max_speed_mps:
                    rejected += 1
                    continue
        accepted.append(p)
        if previous is None or p["recorded_at"] > previous["recorded_at"]:
            previous = p

    if accepted and len(family.points(m["id"])) + len(accepted) > cfg.max_stored_points:
        family.seen(m["id"], source, now)
        rejections.note("位置點太多")
        return error(429, "stored_points_limit", "這段時間的位置點已達上限,請稍後再送")

    stored = []
    if accepted:
        with db.connection() as conn:
            with conn.cursor() as cur:
                if not db.hold_active(cur, m["id"]):
                    return error(403, "removed", "這個帳號已經被移出家人名單")
                stored = db.insert_points(cur, m["id"], accepted)
                db.prune_active_points(cur, cutoff)
        family.add_points(m["id"], stored)
    family.seen(m["id"], source, now)
    return jsonify({"stored": len(stored), "duplicate": len(accepted) - len(stored), "ignored": 0,
                    "rejected": rejected})


@bp.post("/api/v1/heartbeat")
@member_required()
def heartbeat():
    """靜止時每 heartbeat_minutes 分鐘一次:只更新記憶體裡的最後連線時間,不碰資料庫。

    網頁的心跳另外回 send_location:手機已經一陣子沒有回報,而地圖上最後的位置不是網頁送的,請網頁把
    現在的位置再送一次。停在原地的電腦自己不會再送,之前送的又因為手機在回報而沒有採用。
    """
    body = payload.read_json(request, SMALL_MAX_BYTES)
    source = _source(body)
    if source is None:
        return error(400, "bad_request", "格式不正確")
    member_id, now = g.member["id"], timeutil.now()
    family.seen(member_id, source, now)
    if source != "web":
        return jsonify({"ok": True})
    last = family.last_point(member_id)
    return jsonify({"ok": True, "send_location": not _phone_is_reporting(member_id, now)
                    and (last is None or last["source"] != "web")})


# ── 地圖與軌跡 ────────────────────────────────────────────────

def _point_out(p: dict) -> dict:
    return {"lat": p["lat"], "lng": p["lng"], "accuracy_m": p["accuracy_m"],
            "recorded_at_ms": ms(p["recorded_at"]), "source": p["source"]}


def _online(last_seen: datetime | None, now: datetime) -> bool:
    return last_seen is not None and now - last_seen <= timedelta(minutes=config.get().offline_after_minutes)


@bp.get("/api/v1/family")
@member_required()
def family_map():
    """全家目前的狀態:最後位置、最後連線、在這裡待了多久、24 小時移動距離、是否失去聯絡。只讀記憶體。

    最後位置不管多久以前都回:App 靜止時不送點,待在同一個地方超過 24 小時的人還是在那裡。
    """
    cfg = config.get()
    now = timeutil.now()
    out = []
    for m in sorted(family.active_members(), key=lambda x: x["id"]):
        pts = family.points(m["id"])
        last = family.last_point(m["id"])
        last_seen = family.last_seen(m["id"])
        out.append({
            **public_member(m),
            "is_me": m["id"] == g.member["id"],
            "status": "online" if _online(last_seen, now) else "lost",
            "last_seen_ms": ms(last_seen),
            "location": _point_out(last) if last else None,
            "stay_since_ms": ms(geo.stay_since(pts or [last], cfg.stay_radius_m)) if last else None,
            "distance_24h_m": round(geo.total_distance_m(pts)),
        })
    return jsonify({"now_ms": ms(now), "members": out})


@bp.get("/api/v1/trail/<int:member_id>")
@member_required()
def trail(member_id: int):
    """一位家人 24 小時內的點與停留點。只讀記憶體。

    still_at:24 小時內沒有點、但手機還連得上的人,一直待著的地方;其他人是 null。
    """
    cfg = config.get()
    target = family.members.get(member_id)
    if target is None or target["status"] != "active":
        return error(404, "not_found", "找不到這位家人")
    now = timeutil.now()
    pts = family.points(member_id)
    online = _online(family.last_seen(member_id), now)
    last = family.last_point(member_id)
    stays = geo.stays(pts, radius_m=cfg.stay_radius_m, min_minutes=cfg.stay_minutes, now=now, ongoing=online)
    return jsonify({
        "member": public_member(target),
        "now_ms": ms(now),
        "from_ms": ms(now - timedelta(hours=cfg.trail_hours)),
        "points": [_point_out(p) for p in pts],
        "still_at": _point_out(last) if last and online and not pts else None,
        "stays": [{"lat": s["lat"], "lng": s["lng"], "start_ms": ms(s["start"]), "end_ms": ms(s["end"]),
                   "minutes": s["minutes"], "ongoing": s["ongoing"]} for s in stays],
        "distance_m": round(geo.total_distance_m(pts)),
    })
