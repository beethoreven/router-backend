"""寶寶走走的端點（都在 /way-for-fun 底下）。沒有帳號；除了 /ready 和 /api/meta，都要帶家人通行碼。

    GET  /ready                  缺哪些設定（只有名稱）、地點快取載入了沒。不碰資料庫。
    GET  /api/meta               類別、年齡段、年齡規則版本、交通方式、資料來源與授權、最後匯入時間。
    POST /api/recommend          推薦（recommend.py）
    POST /api/plan               排行程（planner/）；排不出來回 200 + status=infeasible，不是錯誤
    POST /api/geo/autocomplete   輸入地址時的建議（只搜台灣）
    POST /api/geo/resolve        選好的地址 → 座標

錯誤一律回 {"error": 給人看的訊息, "code": 代碼}：bad_request、family_only（沒帶或帶錯通行碼）、not_configured、
quota_exceeded、rate_limited、google_unavailable、data_unavailable、busy（同時在排的行程或在等 Google 的
請求太多）、monthly_limit（這個月的 Google 免費額度用完了，google_budget.py）。

為什麼要通行碼：Google 的免費額度和資料庫的時數一個月只有一份，CPU 是整個服務共用，所以只給家人用。

防濫用（細節見 shared/ip_limit.py）：通行碼對了之後，每支會花 Google 額度的端點依序檢查
  1. 每個 IP 的每分鐘上限（不管輸入對不對都算）。一直超過的封鎖 10 分鐘。
  2. 輸入檢查。不對的回 400，不扣下面任何一種次數。
  3. 這個 IP 今天的份額還有沒有（只看不扣）。用完的不能再占全站的每分鐘名額。
  4. 全站共用的每分鐘上限（保護 router 共用的 16 條執行緒）。
     ★ 每個 IP 的每分鐘上限一定要比全站的低（測試會擋），不然一個人就能占滿全站的名額。
  5. 每個 IP 每天的份額：一個人最多用掉全站每日上限的一部分，不能讓其他人整天都用不了。
  6. 全站共用的每日上限（DailyCounter，台北時間午夜歸零）。
  另外在扣每日次數之前，先確認這個月的 Google 免費額度還夠一個請求（google_budget.py），
  每個 Google 呼叫送出前也會再預留一次，一個月最多用到免費額度。
另外，同時在等 Google 的請求有上限（google_slots、plan_slots），way-for-fun 不會佔滿 router 共用的執行緒。
出錯時，只有這次請求確定沒讓 Google 計費（Deadline.close()）才把每日的次數還回去；已經花了錢的不還，
不然一個會出錯的請求可以無限次花 Google 的錢。扣次數之後過了午夜才出錯的也不還（會還到新的一天）。
★ 後端不保存任何使用者輸入，log 也不記座標、地址和 IP（IP 只當記憶體裡計數的鍵）。
"""

from __future__ import annotations

import hmac
import math
import threading

from flask import Flask, g, jsonify, request

from shared import ip_limit, timeutil
from shared.payload import PayloadError
from shared.quota import DailyCounter
from shared.snapshot_cache import public_status

from . import age, age_rules, cache, categories, config, db, google_budget, inputs, modes, recommend, sources
from .planner import plan as planner, routine as routine_mod, stops as stops_mod
from .google_maps import places as gplaces
from .google_maps.client import Deadline, GoogleError

SITE = "global"   # 全站共用的計數用這個鍵

# 不用帶通行碼的端點。沒列在這裡的都要帶，以後新增的也是。
OPEN_ENDPOINTS = frozenset({"ready", "meta"})

recommend_quota = DailyCounter(lambda: config.get().recommend_daily_limit)
plan_quota = DailyCounter(lambda: config.get().plan_daily_limit)
autocomplete_quota = DailyCounter(lambda: config.get().autocomplete_daily_limit)
resolve_quota = DailyCounter(lambda: config.get().resolve_daily_limit)
QUOTAS = {"recommend": recommend_quota, "plan": plan_quota, "autocomplete": autocomplete_quota,
          "resolve": resolve_quota}

# 全站共用的每分鐘上限（輸入檢查通過才算）。
SITE_PER_MINUTE = {"recommend": 6, "plan": 6, "autocomplete": 60, "resolve": 20}
# 每個 IP 的每分鐘上限（每個請求都算），10 分鐘內超過 3 次就封鎖 10 分鐘。
# 正常使用：推薦、排行程一分鐘按幾次；輸入地址時前端每停頓一下送一次建議（約一秒一次）。
IP_PER_MINUTE = {"recommend": 4, "plan": 4, "autocomplete": 40, "resolve": 10}
# 每個 IP 每天最多用掉全站每日上限的幾分之幾。全站的上限預設 40、40、300、100（config.py），
# 一個 IP 最多用一半：一個人沒辦法把整天的額度用完；正常一家人一天也用不到這麼多。
IP_DAILY_SHARE = 0.5

# 同時最多排幾個行程。每個最多佔 8 秒 CPU（planner），router 是 5 個 App 共用一個程序，
# 同時排太多會拖慢其他 App。滿了就請使用者過幾秒再試，不扣任何次數。
PLAN_AT_ONCE = 2
plan_slots = threading.BoundedSemaphore(PLAN_AT_ONCE)

# 推薦、地址建議、地址轉座標同時最多幾個在等 Google。Google 變慢時，這些請求會一直佔著 router
# 共用的 16 條執行緒；加上排行程的 2 個，way-for-fun 最多佔 6 條。滿了等一下，還是滿的就回 busy。
GOOGLE_AT_ONCE = 4
GOOGLE_SLOT_WAIT_SECONDS = 2.0
google_slots = threading.BoundedSemaphore(GOOGLE_AT_ONCE)

site_limiter = ip_limit.Limiter()
ip_limiter = ip_limit.Limiter()


def _error(message: str, code: str, status: int):
    return jsonify({"error": message, "code": code}), status


def _quota_exceeded():
    return _error("今天的使用次數已經用完，明天再試", "quota_exceeded", 429)


def _google_unavailable():
    return _error("Google 地圖暫時連不上，請稍後再試", "google_unavailable", 503)


def _rate_limited(retry_after: int):
    """★ 要寫出等多久：一直按會被封鎖 10 分鐘，只說「稍後」的話，會以為等一下就好而繼續按。"""
    minutes = max(1, math.ceil((retry_after - 1) / 60))    # retry_after 是無條件進位再加一秒的
    resp = jsonify({"error": f"請求太頻繁了，請等 {minutes} 分鐘再試", "code": "rate_limited"})
    resp.headers["Retry-After"] = str(retry_after)
    return resp, 429


def require_family_key():
    """before_request：沒帶或帶錯通行碼就擋下，不扣任何次數、不呼叫 Google、不碰資料庫。

    瀏覽器的 CORS 預檢（OPTIONS）不會帶通行碼；找不到的網址照樣回 404。"""
    if request.method == "OPTIONS" or request.endpoint is None or request.endpoint in OPEN_ENDPOINTS:
        return None
    scheme, _, key = (request.headers.get("Authorization") or "").partition(" ")
    key = key.strip()
    # ★ key 是空的一定擋下：就算通行碼沒設好，也不會變成每個人都能用。
    if scheme.lower() == "bearer" and key and hmac.compare_digest(key.encode(), config.get().family_key.encode()):
        return None
    return _error("這個網站只給家人使用", "family_only", 401)


def _ip_key() -> str:
    return ip_limit.limit_key(ip_limit.client_ip(request))


def _check_ip(kind: str):
    """第 1 步：每個 IP 的每分鐘上限。通過回 None。"""
    retry = ip_limit.check(ip_limiter, _ip_key(), kind, IP_PER_MINUTE[kind])
    return None if retry is None else _rate_limited(retry)


def _check_ip_daily(kind: str):
    """第 3 步：這個 IP 今天的份額用完了就先擋下（只看不扣），不讓它再占全站的每分鐘名額。"""
    if ip_limit.used_daily(ip_limiter, _ip_key(), kind) >= _ip_daily_limit(kind):
        return _error("你今天的使用次數已經用完，明天再試", "quota_exceeded", 429)
    return None


def _monthly_limit():
    """★ 寫出台灣時間：Google 照太平洋時間換月，台灣時間 1 日早上還是上個月。"""
    at = google_budget.budget.resets_at()
    return _error(f"這個月的免費額度已經用完，{at.month} 月 {at.day} 日 {at:%H:%M} 恢復", "monthly_limit", 429)


def _check_month(kind: str):
    """這個月的 Google 額度還夠一個這種請求。不夠（或讀不到用了多少）就擋下，不扣任何次數。"""
    try:
        google_budget.budget.check(kind)
    except google_budget.MonthlyLimit as exc:
        if str(exc) == "unknown":
            return _error("暫時無法確認本月用量，請稍後再試", "google_unavailable", 503)
        return _monthly_limit()
    return None


def _after_google() -> None:
    google_budget.budget.flush_in_background()


def _busy():
    return _error("現在使用的人比較多，請過幾秒再試", "busy", 503)


def _check_site(kind: str):
    """第 3 步：全站共用的每分鐘上限。通過回 None。"""
    retry = ip_limit.check(site_limiter, SITE, kind, SITE_PER_MINUTE[kind], block=False)
    return None if retry is None else _rate_limited(retry)


def _ip_daily_limit(kind: str) -> int:
    return max(1, int(getattr(config.get(), f"{kind}_daily_limit") * IP_DAILY_SHARE))


def _take_daily(kind: str):
    """第 5、6 步：扣每個 IP 的份額和全站的每日次數。通過回 None。"""
    key = _ip_key()
    g.way_for_fun_quota_day = timeutil.taipei_today()
    if not ip_limit.take_daily(ip_limiter, key, kind, _ip_daily_limit(kind)):
        return _error("你今天的使用次數已經用完，明天再試", "quota_exceeded", 429)
    if not QUOTAS[kind].try_take(SITE):
        ip_limit.give_back_daily(ip_limiter, key, kind)
        return _quota_exceeded()
    return None


def _give_back(kind: str, deadline: Deadline) -> None:
    """出錯時：Google 確定沒計費，而且還是扣次數的同一天，才把每日的次數還回去。"""
    unbilled = deadline.close()
    if unbilled and getattr(g, "way_for_fun_quota_day", None) == timeutil.taipei_today():
        QUOTAS[kind].give_back(SITE)
        ip_limit.give_back_daily(ip_limiter, _ip_key(), kind)


def register(app: Flask) -> None:
    @app.get("/ready")
    def ready():
        """部署後確認用。★ 不碰資料庫：這支誰都能打，不能變成讓 Neon 一直醒著的方法。
        ★ 也不回任何時間（public_status 會拿掉）：時間會讓外人知道什麼時候有人在用。
        """
        missing = config.get().missing()
        status = cache.status()
        ok = not missing and status["loaded"]
        return jsonify({
            "ok": ok,
            "missing": missing,
            "cache": public_status(status),
        }), 200 if ok else 503

    @app.get("/api/meta")
    def meta():
        snap = cache.public.ensure_loaded()
        imports = dict(snap["imports"]) if snap is not None else {}
        return jsonify({
            "data_loaded": snap is not None,
            "sources": sources.public_list(imports),
            "categories": categories.public_list(),
            "age_bands": age.public_list(),
            "max_months": age.MAX_MONTHS,
            "rules": age_rules.public_info(),
            "modes": [{"key": m, "label": modes.LABELS[m]} for m in modes.MODES],
            "limits": {"round_trip_minutes": recommend.LIMIT_MINUTES, "max_days_ahead": inputs.MAX_DAYS_AHEAD,
                       "walk_without_mode_meters": modes.WALK_WITHOUT_MODE_METERS,
                       "max_stops": stops_mod.MAX_STOPS},
        })

    @app.post("/api/recommend")
    def recommend_places():
        if limited := _check_ip("recommend"):
            return limited
        data = inputs.body(request)
        lat, lng = inputs.point(data)
        req = recommend.Request(months=inputs.months(data), lat=lat, lng=lng, modes=inputs.travel_modes(data),
                                day=inputs.trip_day(data))
        if refused := _check_ip_daily("recommend"):
            return refused
        if limited := _check_site("recommend"):
            return limited
        snap = cache.public.ensure_loaded()
        if snap is None:
            return _error("地點資料還在載入，請過一分鐘再試", "data_unavailable", 503)
        if not google_slots.acquire(timeout=GOOGLE_SLOT_WAIT_SECONDS):
            return _busy()
        try:
            if refused := _check_month("recommend") or _take_daily("recommend"):
                return refused
            deadline = Deadline(config.get().request_deadline_seconds)
            try:
                return jsonify(recommend.recommend(snap, req, deadline=deadline))
            except GoogleError as exc:
                _give_back("recommend", deadline)
                return _monthly_limit() if exc.kind == "monthly_limit" else _google_unavailable()
            except Exception:
                _give_back("recommend", deadline)
                raise
            finally:
                deadline.close()
                _after_google()
        finally:
            google_slots.release()

    @app.post("/api/plan")
    def plan_day():
        if limited := _check_ip("plan"):
            return limited
        data = inputs.body(request, max_bytes=8192)
        lat, lng = inputs.point(data)
        months = inputs.months(data)
        stop_requests = stops_mod.parse(data.get("stops"))
        req = planner.PlanRequest(
            months=months, lat=lat, lng=lng, modes=inputs.travel_modes(data), day=inputs.trip_day(data),
            stops=stop_requests, routine=routine_mod.parse(data.get("routine"), months),
            pin=planner.parse_pin(data.get("pin"), [r.key for r in stop_requests]))
        if refused := _check_ip_daily("plan"):
            return refused
        if limited := _check_site("plan"):
            return limited
        snap = cache.public.ensure_loaded()
        if snap is None:
            return _error("地點資料還在載入，請過一分鐘再試", "data_unavailable", 503)
        if not plan_slots.acquire(blocking=False):
            return _error("現在排行程的人比較多，請過幾秒再試", "busy", 503)
        try:
            if refused := _check_month("plan") or _take_daily("plan"):
                return refused
            deadline = Deadline(config.get().request_deadline_seconds)
            try:
                return jsonify(planner.plan(snap, req, deadline=deadline))
            except GoogleError as exc:
                _give_back("plan", deadline)
                return _monthly_limit() if exc.kind == "monthly_limit" else _google_unavailable()
            except Exception:
                _give_back("plan", deadline)
                raise
            finally:
                deadline.close()
                _after_google()
        finally:
            plan_slots.release()

    @app.post("/api/geo/autocomplete")
    def autocomplete():
        if limited := _check_ip("autocomplete"):
            return limited
        data = inputs.body(request, max_bytes=1024)
        text = inputs.search_text(data)
        token = inputs.session_token(data, required=True)
        if refused := _check_ip_daily("autocomplete"):
            return refused
        if limited := _check_site("autocomplete"):
            return limited
        if not google_slots.acquire(timeout=GOOGLE_SLOT_WAIT_SECONDS):
            return _busy()
        try:
            if refused := _check_month("autocomplete") or _take_daily("autocomplete"):
                return refused
            deadline = Deadline(config.get().google_timeout_seconds)
            try:
                suggestions = gplaces.autocomplete(text, token, deadline=deadline)
            except GoogleError as exc:
                _give_back("autocomplete", deadline)
                return _monthly_limit() if exc.kind == "monthly_limit" else _google_unavailable()
            except Exception:
                _give_back("autocomplete", deadline)
                raise
            finally:
                deadline.close()
                _after_google()
        finally:
            google_slots.release()
        return jsonify({"suggestions": suggestions, "attribution": sources.GOOGLE})

    @app.post("/api/geo/resolve")
    def resolve():
        if limited := _check_ip("resolve"):
            return limited
        data = inputs.body(request, max_bytes=1024)
        place_id = inputs.place_id(data)
        token = inputs.session_token(data, required=False)
        if refused := _check_ip_daily("resolve"):
            return refused
        if limited := _check_site("resolve"):
            return limited
        if not google_slots.acquire(timeout=GOOGLE_SLOT_WAIT_SECONDS):
            return _busy()
        try:
            if refused := _check_month("resolve") or _take_daily("resolve"):
                return refused
            deadline = Deadline(config.get().google_timeout_seconds)
            try:
                found = gplaces.resolve(place_id, token, deadline=deadline)
            except GoogleError as exc:
                _give_back("resolve", deadline)
                if exc.kind == "http" and exc.status in (400, 404):
                    raise PayloadError("找不到這個地點") from None
                return _monthly_limit() if exc.kind == "monthly_limit" else _google_unavailable()
            except Exception:
                _give_back("resolve", deadline)
                raise
            finally:
                deadline.close()
                _after_google()
        finally:
            google_slots.release()
        if found is None:
            raise PayloadError("這個地點不在台灣")
        return jsonify(found)


def reset_for_tests() -> None:
    for quota in QUOTAS.values():
        quota.clear()
    site_limiter.reset()
    ip_limiter.reset()
    google_budget.reset_for_tests()
