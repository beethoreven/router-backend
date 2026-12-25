"""全心日記's Flask app, mounted at /all-mo-diary.

The phone keeps diaries on the phone and in the user's own Google Drive; this backend never stores
diary content. It serves:
- routes.py: sign-in exchange, daily check (minimum version, announcement, font list), feedback.
- admin_routes.py: the admin console (fonts, app config, feedback, admins).

Settings: ALL_MO_DIARY__* environment variables (config.py). Sign-in, database, error handling and limits come
from shared/ (auth.py and db.py say which pieces).

★ Nothing here starts a thread or connects anywhere when the app is built: the cache loader starts on
  the first request, inside the worker (work started at import has been seen never to run on Render).
"""

from __future__ import annotations

import logging

from flask import jsonify

from router.settings import AppSettings
from shared.flask_app import allow_cors, new_app
from shared.snapshot_cache import public_status

from . import admin_routes, cache, config, routes

log = logging.getLogger(__name__)

# The largest request is a font upload (≤ 120 MB decompressed, sent gzip-compressed, so smaller).
# Every JSON endpoint enforces its own much smaller limit (shared.payload.read_json).
MAX_CONTENT_LENGTH = 130 * 1024 * 1024


def create_app(settings: AppSettings):
    cfg = config.DiaryConfig.from_settings(settings)
    config.set_current(cfg)
    if not cfg.database_url:
        log.warning("ALL_MO_DIARY__DATABASE_URL is not set: the daily check, feedback and admin console won't work")

    app = new_app(__name__, max_content_length=MAX_CONTENT_LENGTH)
    # Only the admin console (GitHub Pages) is cross-origin; the phone's requests aren't from a browser.
    allow_cors(app, cfg.allowed_origins, paths=r"/api/admin/*")

    app.register_blueprint(routes.bp)
    app.register_blueprint(admin_routes.bp)

    @app.get("/ready")
    def ready():
        """Whether the cache has loaded. It loads from the database, so a loaded cache means the
        database answered (for checking a deployment).

        ★ No sign-in needed here, so it never touches the database itself: otherwise anyone calling
          it repeatedly could keep the database awake and use up its free hours. The first request
          after a start may answer 503: it is the one that starts the background load.
        ★ No times either (public_status drops them): a time tells an outsider when someone used the app.
        ★ "old_exports" says whether an old export can be converted here ("ok"): a sample is, once per start.
        """
        status = cache.status()
        return jsonify({
            "ok": status["loaded"],
            "cache": public_status(status),
            "database_configured": bool(config.get().database_url),
            "old_exports": routes.converter.check(),
        }), 200 if status["loaded"] else 503

    if cfg.start_cache_loader:
        app.before_request(cache.public.start_background_loader)

    return app
