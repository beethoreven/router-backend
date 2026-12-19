"""The app's sign-in pieces, built from shared/ with the app's own names and secret.

- app_pass: what the phone keeps after signing in (shared.app_pass). Prefix and purpose are fixed:
  changing either signs every user out.
- passes: checks and issues passes, refusing those of an account that signed out of all devices since
  (shared.pass_revocations). Every request that needs a signed-in user goes through passes.verify.
- admin: the admin console's sessions, admin list and require_admin gate (shared.admin_auth).
- rejections: rejected requests, counted (shared.rejections).
- audit: the admin console's audit log (shared.audit_log), 180 days.
"""

from __future__ import annotations

from shared.admin_auth import AdminAuth
from shared.app_pass import AppPass
from shared.audit_log import AuditLog
from shared.pass_revocations import PassRevocations
from shared.rejections import RejectionLog

from . import config, db

app_pass = AppPass(prefix="akn1.", purpose=b"all-know-note:app-token:v1", days=180, renew_days=30)

passes = PassRevocations(
    app_pass,
    database=db.database,
    secret=lambda: config.get().session_secret,
    purpose=b"all-know-note:pass-revocation:v1",
    table="app_pass_revocations",
    enabled=lambda: bool(config.get().database_url),
)

admin = AdminAuth(
    "all-know-note",
    database=db.database,
    purpose=b"all-know-note:admin-session:v1",
    secret=lambda: config.get().session_secret,
    first_admin=lambda: config.get().first_admin_email,
    idle_days=lambda: config.get().session_idle_days,
    max_days=lambda: config.get().session_max_days,
    cache_ttl=lambda: config.get().auth_cache_ttl_seconds,
    sessions_table="admin_sessions",
    admins_table="admins",
)

rejections = RejectionLog("all-know-note")

audit = AuditLog(database=db.database, table="admin_audit_log")
