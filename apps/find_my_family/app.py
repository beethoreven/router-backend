"""你在哪兒的後端,掛在 /find-my-family 底下。

- routes.py:登入(Google ID Token 換通行證)、回報位置與心跳、全家地圖、軌跡。
- admin_routes.py:家人名單、移出成員的資料、操作紀錄與登入紀錄。
- state.py:家人名單、24 小時軌跡與最後連線時間的記憶體副本(熱路徑不碰資料庫)。

設定:FIND_MY_FAMILY__* 環境變數(config.py)。

★ 建 app 時不開執行緒、不對外連線:記憶體副本的背景載入,等第一個請求進來才開始。
★ 沒有自己的 /health:保活打的是 router 的 /health。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from flask import jsonify

from router.settings import AppSettings
from shared.flask_app import allow_cors, new_app

from . import admin_routes, config, db, routes
from .state import family

log = logging.getLogger(__name__)

# 最大的請求是補送離線時累積的點(routes.LOCATIONS_MAX_BYTES)。
MAX_CONTENT_LENGTH = 128 * 1024


def create_app(settings: AppSettings):
    cfg = config.FindMyFamilyConfig.from_settings(settings)
    config.set_current(cfg)
    if not cfg.database_url:
        log.warning("FIND_MY_FAMILY__DATABASE_URL is not set: /find-my-family/ready stays 503")

    app = new_app(__name__, max_content_length=MAX_CONTENT_LENGTH)
    # 網頁在 GitHub Pages,呼叫每一支 API 都是跨來源;App 的請求不是瀏覽器發的,不受 CORS 影響。
    allow_cors(app, cfg.allowed_origins, paths=r"/api/*")

    app.register_blueprint(routes.bp)
    app.register_blueprint(admin_routes.bp)

    @app.get("/ready")
    def ready():
        """記憶體副本載入了沒(部署後確認用)。

        ★ 不需要登入,所以**不碰資料庫**:否則任何人一直打,就能讓 Neon 一直醒著。
        """
        last = db.database.last_ok
        return jsonify({
            "ok": family.loaded,
            "members_loaded": family.loaded,
            "database_configured": bool(config.get().database_url),
            "database_last_ok": datetime.fromtimestamp(last, timezone.utc).isoformat() if last else None,
        }), 200 if family.loaded else 503

    if cfg.start_cache_loader:
        app.before_request(family.start_background_loader)

    return app
