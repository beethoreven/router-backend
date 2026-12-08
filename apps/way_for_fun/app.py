"""寶寶走走（way-for-fun）的後端，掛在 /way-for-fun 底下。

依寶寶的年齡和出發地推薦交通來回 4 小時內的地點，並只用使用者勾選的交通方式排一天的行程。
網站不登入；使用者輸入的東西（年齡、家的位置、存下來的行程）都只在瀏覽器，後端不保存。
資料庫只放政府開放資料整理出來的地點（db.py），使用者操作時只讀記憶體快取（cache.py）。

設定：WAY_FOR_FUN__* 環境變數（config.py）。端點：routes.py。

★ 缺必要設定時照樣載入（不然整個 router 會被標成沒準備好），每個請求回 503 not_configured，
  /way-for-fun/ready 列出缺哪些。
★ create_app 不對外連線、不開執行緒：地點快取的背景載入等第一個請求進來才在 worker 裡開始。
★ 沒有自己的 /health：保活打的是 router 的 /health。
"""

from __future__ import annotations

import logging

from flask import jsonify, request
from flask_limiter import Limiter

from router.settings import AppSettings
from shared.flask_app import allow_cors, new_app

from . import cache, config, routes

log = logging.getLogger(__name__)

# 最大的請求是排行程（6 個地點加作息設定），遠小於這個上限。
MAX_CONTENT_LENGTH = 16 * 1024


def create_app(settings: AppSettings):
    cfg = config.WayForFunConfig.from_settings(settings)
    config.set_current(cfg)
    missing = cfg.missing()
    if missing:
        log.warning("way-for-fun is missing settings, every request will answer 503: %s", ", ".join(missing))

    app = new_app(__name__, max_content_length=MAX_CONTENT_LENGTH)
    allow_cors(app, cfg.allowed_origins, paths=r"/api/*", methods=("GET", "POST"))

    # ★ 要排在 Limiter 之前：設定不完整時直接回 503，不扣任何次數。
    @app.before_request
    def _require_settings():
        if missing and request.endpoint != "ready" and request.method != "OPTIONS":
            return jsonify({"error": "後端設定不完整，請聯絡管理員", "code": "not_configured"}), 503

    # 每分鐘上限是全站共用的計數（"global"）：要保護的是共用的 Google 額度和 router 的 16 條執行緒，
    # 而且這個後端不留 IP。只存在記憶體，router 只有一個 worker。
    # ★ create_app 不開執行緒的例外：limits 的 MemoryStorage 只開一個 0.01 秒的 threading.Timer 清過期
    #   計數，不連網路；create_app 也是在 worker 裡延遲執行。綁在這個 app 上，不放在模組層級。
    limiter = Limiter(key_func=lambda: "global", app=app, storage_uri="memory://")

    @limiter.request_filter
    def _preflight_is_free():
        # 瀏覽器的 CORS 預檢（OPTIONS）不算次數：Flask-Limiter 預設會把它也算進同一個路由的上限，
        # 一個 POST 就會被算兩次。
        return request.method == "OPTIONS"

    @app.errorhandler(429)
    def _rate_limited(_exc):
        return jsonify({"error": "這一分鐘的請求太多了，請稍後再試", "code": "rate_limited"}), 429

    if cfg.start_cache_loader:
        app.before_request(cache.warm_up)

    routes.register(app, limiter)
    return app
