"""本 app 的登入相關元件,用 shared/ 組起來,名稱與金鑰是本 app 自己的。

- app_pass:App 登入後存在手機上的通行證(shared.app_pass)。
- passes:驗證與發通行證;帳號按過「登出所有裝置」,在那之前發出的通行證一律拒絕
  (shared.pass_revocations)。需要登入的請求都經過 passes.verify。
- admin:管理後台的 session、管理員名單與 require_admin 這道門(shared.admin_auth)。
- rejections:被拒絕的請求只計數(shared.rejections)。
- audit:管理後台的操作紀錄(shared.audit_log),保留 180 天。

★ prefix、purpose、sessions 表名與 MAMA_FUFOOD__SESSION_SECRET 都不能改:通行證與後台 session 的
  簽章由它們決定,改了任何一個,已經發出去的通行證與後台登入都會失效,所有人都要重新登入。
"""

from __future__ import annotations

from shared.admin_auth import AdminAuth
from shared.app_pass import AppPass
from shared.audit_log import AuditLog
from shared.pass_revocations import PassRevocations
from shared.rejections import RejectionLog

from . import config, db

app_pass = AppPass(prefix="mff1.", purpose=b"mama-fufood:app-token:v1", days=180, renew_days=30)

passes = PassRevocations(
    app_pass,
    database=db.database,
    secret=lambda: config.get().session_secret,
    purpose=b"mama-fufood:pass-revocation:v1",
    table="app_pass_revocations",
    enabled=lambda: bool(config.get().database_url),
)

admin = AdminAuth(
    "mama-fufood",
    database=db.database,
    purpose=b"mama-fufood:admin-session:v1",
    secret=lambda: config.get().session_secret,
    first_admin=lambda: config.get().first_admin_email,
    idle_days=lambda: config.get().session_idle_days,
    max_days=lambda: config.get().session_max_days,
    cache_ttl=lambda: config.get().auth_cache_ttl_seconds,
    sessions_table="sessions",
    admins_table="admins",
)

rejections = RejectionLog("mama-fufood")

audit = AuditLog(database=db.database, table="admin_audit_log")


def secret() -> str:
    return config.get().session_secret
