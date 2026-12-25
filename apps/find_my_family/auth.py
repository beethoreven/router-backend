"""登入與權限:通行證證明「是誰」,記憶體裡的家人名單決定「能做什麼」。

- app_pass:登入時用 Google ID Token 換的通行證(shared.app_pass),App 與網頁共用。存在手機與
  瀏覽器的 localStorage,關掉重開仍是登入狀態;180 天,用了 30 天之後 GET /api/v1/me 會換一張新的。
- passes:驗證與發通行證。帳號登出所有裝置之後,在那之前發出的通行證一律拒絕(shared.pass_revocations):
  自己按、管理員替他按(手機掉了),以及被移出或恢復的時候。
- member_required:每一支 API 的門。驗通行證(簽章、有沒有被撤銷)→ 查名單(記憶體)→ 每分鐘次數。
  不碰資料庫,只有啟動後第一次要讀一次撤銷紀錄;讀不到時回 503,不會把人登出。
  ★ 權限不寫在通行證裡,每次請求都重查:移出名單、拿掉管理員,下一個請求就生效。
  ★ 網頁上的按鈕只是畫面;真正擋人的是這道門,每一支管理員 API 都要掛 admin=True。
- 第一位管理員(FIND_MY_FAMILY__FIRST_ADMIN_EMAIL)永遠是管理員,不能被移出:
  沒有它的話,管理員可能把自己鎖在外面,就沒有人能再改名單。

★ prefix、purpose 與 FIND_MY_FAMILY__SESSION_SECRET 都不能改:改了任何一個,已經發出去的通行證都會
  失效,所有人都要重新登入。
"""

from __future__ import annotations

import threading
import time
from functools import wraps

from flask import g, jsonify, request

from shared import google_auth
from shared.app_pass import AppPass
from shared.audit_log import AuditLog
from shared.pass_revocations import PassRevocations
from shared.rejections import RejectionLog

from . import config, db
from .state import family

app_pass = AppPass(prefix="fmf1.", purpose=b"find-my-family:app-token:v1", days=180, renew_days=30)

passes = PassRevocations(
    app_pass,
    database=db.database,
    secret=lambda: config.get().session_secret,
    purpose=b"find-my-family:pass-revocation:v1",
    table="app_pass_revocations",
    enabled=lambda: bool(config.get().database_url),
)

rejections = RejectionLog("find-my-family")

audit = AuditLog(database=db.database, table="admin_audit_log",
                 retention_days=lambda: config.get().audit_retention_days)


def secret() -> str:
    return config.get().session_secret


def error(status: int, code: str, message: str, **extra):
    return jsonify({"error": message, "code": code, **extra}), status


def is_admin(member: dict) -> bool:
    first = config.get().first_admin_email
    return bool(member["is_admin"] or (first and member["email"] == first))


class MinuteLimiter:
    """每個帳號每分鐘的請求次數,只放記憶體。超過就回 429,下一分鐘自動恢復。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._window = 0
        self._counts: dict[int, int] = {}

    def try_take(self, key: int, limit: int) -> bool:
        window = int(time.time() // 60)
        with self._lock:
            if window != self._window:
                self._window = window
                self._counts = {}
            used = self._counts.get(key, 0)
            if used >= limit:
                return False
            self._counts[key] = used + 1
            return True

    def clear(self) -> None:
        with self._lock:
            self._counts = {}


limiter = MinuteLimiter()


def member_required(admin: bool = False):
    def decorate(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            claims = passes.verify(google_auth.extract_bearer_token(request))
            if claims is None:
                rejections.note("無效憑證")
                return error(401, "invalid_token", "登入憑證無效或已過期,請重新登入")
            if not family.ensure_loaded():
                return error(503, "unavailable", "伺服器正在啟動,請稍後再試")
            member = family.member_by_sub(claims["sub"])
            if member is None:
                rejections.note("不在名單")
                return error(403, "not_member", "這個帳號不在家人名單上")
            if member["status"] != "active":
                rejections.note("已移出")
                return error(403, "removed", "這個帳號已經被移出家人名單")
            if admin and not is_admin(member):
                # 認得出是誰的 403 會記進操作紀錄(shared.audit_log 的 hook)。
                g.audit_actor = member["email"]
                return error(403, "not_admin", "只有管理員可以做這件事")
            if not limiter.try_take(member["id"], config.get().requests_per_minute):
                rejections.note("太頻繁")
                return error(429, "too_many_requests", "請求太頻繁,請稍後再試")
            g.member = member
            g.claims = claims
            if admin:
                g.admin_email = member["email"]
            return view(*args, **kwargs)
        return wrapper
    return decorate
