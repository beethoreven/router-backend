"""寶寶走走的端點（都在 /way-for-fun 底下）。這個網站不登入，每支 API 都是公開的。

    GET  /ready      缺哪些設定（只有名稱）、地點快取載入了沒。不碰資料庫。
    GET  /api/meta   資料來源與授權、最後匯入時間。

錯誤一律回 {"error": 給人看的訊息, "code": 代碼}。
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import Flask, jsonify
from flask_limiter import Limiter

from . import cache, config, db, sources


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
        })
