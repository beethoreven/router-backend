"""寶寶走走的端點（都在 /way-for-fun 底下）。這個網站不登入，每支 API 都是公開的。

    GET  /ready                  缺哪些設定（只有名稱）、地點快取載入了沒。不碰資料庫。
    GET  /api/meta               類別、年齡段、年齡規則版本、交通方式、資料來源與授權、最後匯入時間。
    POST /api/recommend          推薦（recommend.py）
    POST /api/plan               排行程（planner/）；排不出來回 200 + status=infeasible，不是錯誤
    POST /api/geo/autocomplete   輸入地址時的建議（只搜台灣）
    POST /api/geo/resolve        選好的地址 → 座標

錯誤一律回 {"error": 給人看的訊息, "code": 代碼}：bad_request、not_configured、quota_exceeded、
rate_limited、google_unavailable、data_unavailable。

防濫用（沒有登入）：每支會花 Google 額度的端點都有全站共用的每日上限（DailyCounter，台北時間午夜歸零）
和每分鐘上限（Flask-Limiter，app.py）。輸入不對的請求不扣每日額度；Google 出錯時把額度還回去。
★ 後端不保存任何使用者輸入，log 也不記座標和地址。
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import Flask, jsonify, request
from flask_limiter import Limiter

from shared.payload import PayloadError
from shared.quota import DailyCounter

from . import age, age_rules, cache, categories, config, db, inputs, modes, recommend, sources
from .planner import plan as planner, routine as routine_mod, stops as stops_mod
from .google_maps import places as gplaces
from .google_maps.client import Deadline, GoogleError

SITE = "global"   # 每日上限是全站共用一個計數（不記 IP）

recommend_quota = DailyCounter(lambda: config.get().recommend_daily_limit)
plan_quota = DailyCounter(lambda: config.get().plan_daily_limit)
autocomplete_quota = DailyCounter(lambda: config.get().autocomplete_daily_limit)
resolve_quota = DailyCounter(lambda: config.get().resolve_daily_limit)

RECOMMEND_PER_MINUTE = "6 per minute"
PLAN_PER_MINUTE = "6 per minute"
AUTOCOMPLETE_PER_MINUTE = "60 per minute"
RESOLVE_PER_MINUTE = "20 per minute"


def _error(message: str, code: str, status: int):
    return jsonify({"error": message, "code": code}), status


def _quota_exceeded():
    return _error("今天的使用次數已經用完，明天再試", "quota_exceeded", 429)


def _google_unavailable():
    return _error("Google 地圖暫時連不上，請稍後再試", "google_unavailable", 503)


def register(app: Flask, limiter: Limiter) -> None:
    @app.get("/ready")
    def ready():
        """部署後確認用。★ 不碰資料庫：這支誰都能打，不能變成讓 Neon 一直醒著的方法。"""
        missing = config.get().missing()
        status = cache.status()
        last = db.database.last_ok
        ok = not missing and status["loaded"]
        return jsonify({
            "ok": ok,
            "missing": missing,
            "cache": status,
            "database_last_ok": datetime.fromtimestamp(last, timezone.utc).isoformat() if last else None,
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
    @limiter.limit(RECOMMEND_PER_MINUTE)
    def recommend_places():
        data = inputs.body(request)
        lat, lng = inputs.point(data)
        req = recommend.Request(months=inputs.months(data), lat=lat, lng=lng, modes=inputs.travel_modes(data),
                                day=inputs.trip_day(data))
        snap = cache.public.ensure_loaded()
        if snap is None:
            return _error("地點資料還在載入，請過一分鐘再試", "data_unavailable", 503)
        if not recommend_quota.try_take(SITE):
            return _quota_exceeded()
        try:
            return jsonify(recommend.recommend(snap, req))
        except GoogleError:
            recommend_quota.give_back(SITE)
            return _google_unavailable()

    @app.post("/api/plan")
    @limiter.limit(PLAN_PER_MINUTE)
    def plan_day():
        data = inputs.body(request, max_bytes=8192)
        lat, lng = inputs.point(data)
        months = inputs.months(data)
        stop_requests = stops_mod.parse(data.get("stops"))
        req = planner.PlanRequest(
            months=months, lat=lat, lng=lng, modes=inputs.travel_modes(data), day=inputs.trip_day(data),
            stops=stop_requests, routine=routine_mod.parse(data.get("routine"), months),
            pin=planner.parse_pin(data.get("pin"), [r.key for r in stop_requests]))
        snap = cache.public.ensure_loaded()
        if snap is None:
            return _error("地點資料還在載入，請過一分鐘再試", "data_unavailable", 503)
        if not plan_quota.try_take(SITE):
            return _quota_exceeded()
        try:
            return jsonify(planner.plan(snap, req))
        except GoogleError:
            plan_quota.give_back(SITE)
            return _google_unavailable()
        except Exception:
            # 輸入錯誤或程式錯誤都不算用掉今天的次數（不然壞掉的請求會把全站的次數吃光）
            plan_quota.give_back(SITE)
            raise

    @app.post("/api/geo/autocomplete")
    @limiter.limit(AUTOCOMPLETE_PER_MINUTE)
    def autocomplete():
        data = inputs.body(request, max_bytes=1024)
        text = inputs.search_text(data)
        token = inputs.session_token(data, required=True)
        if not autocomplete_quota.try_take(SITE):
            return _quota_exceeded()
        try:
            suggestions = gplaces.autocomplete(text, token, deadline=Deadline(config.get().google_timeout_seconds))
        except GoogleError:
            autocomplete_quota.give_back(SITE)
            return _google_unavailable()
        return jsonify({"suggestions": suggestions, "attribution": sources.GOOGLE})

    @app.post("/api/geo/resolve")
    @limiter.limit(RESOLVE_PER_MINUTE)
    def resolve():
        data = inputs.body(request, max_bytes=1024)
        place_id = inputs.place_id(data)
        token = inputs.session_token(data, required=False)
        if not resolve_quota.try_take(SITE):
            return _quota_exceeded()
        try:
            found = gplaces.resolve(place_id, token, deadline=Deadline(config.get().google_timeout_seconds))
        except GoogleError as exc:
            resolve_quota.give_back(SITE)
            if exc.kind == "http" and exc.status in (400, 404):
                raise PayloadError("找不到這個地點") from None
            return _google_unavailable()
        if found is None:
            raise PayloadError("這個地點不在台灣")
        return jsonify(found)


def reset_for_tests() -> None:
    for quota in (recommend_quota, plan_quota, autocomplete_quota, resolve_quota):
        quota.clear()
