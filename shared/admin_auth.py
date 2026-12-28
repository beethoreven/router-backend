"""The admin console's sign-in: sessions, the admin list, and the require_admin gate.

    admin = AdminAuth(
        "all-mo-diary", database=db.database, purpose=b"all-mo-diary:admin-session:v1",
        secret=lambda: config.get().session_secret,
        first_admin=lambda: config.get().first_admin_email,
        idle_days=lambda: config.get().session_idle_days,
        max_days=lambda: config.get().session_max_days,     # optional
        cache_ttl=lambda: config.get().auth_cache_ttl_seconds,
    )

    @bp.get("/api/admin/things")
    @admin.require_admin                 # g.admin_email is set inside
    def things(): ...

Sessions (`admin.sessions`) — decoupled from Google's ID token:
- The token is opaque: 40 random hex characters plus a 24-character HMAC tag. A token whose tag doesn't
  match was never issued by us, and is rejected without touching the database.
- The table holds only the token's SHA-256 (column token_hash), so a copy of the database (a backup, a
  leaked dump, a read-only role) can't be used to sign in. Create the table with
  sessions_schema_sql(); upgrade_sessions_sql() moves a table that still stores plain tokens over to
  hashes, signing everyone out once.
- Sliding expiry: it expires only after `idle_days` days without any request, so nobody is signed out
  mid-task. last_seen_at is written at most once an hour.
- Optional absolute expiry (`max_days`, counted from created_at): without it a session that is used at
  least once every `idle_days` days never ends, so a stolen token works for good. An app that passes it
  signs its admins out once that many days after they signed in, however active they are.
- The tag key comes from the app's secret and `purpose`. Keep the purpose (and the sessions table name)
  the app used before moving here, and existing admin sessions survive the move.

The admin list (`admin.admins`) — a table of emails plus one fixed first admin from settings.

The gate (`admin.require_admin`) checks two things separately: the session is valid, and the email is an
admin *now*. The second isn't stored in the session; it is re-checked with a short cache, so removing an
admin takes effect within `cache_ttl` seconds (at once when done in the console, which calls forget_all).

Signing in: anyone with a Google account can try, so a login route asks `admin.may_sign_in(email)` first. It
answers from a copy of the list in memory, and a no costs no database connection. A yes is still checked
against the table (`admin.admins.is_admin`) before a session is made.

★ The console's own lock is cosmetic; this is the gate. Every admin route must carry require_admin.
★ Each app has its own AdminAuth, so its cache can only answer for its own tokens.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from functools import wraps
from typing import Callable

from flask import g, has_request_context, jsonify, request

from shared.database import Database
from shared.google_auth import extract_bearer_token

_RANDOM_HEX = 40
_TAG_HEX = 24
# Every shape below is used with fullmatch: "^…$" also accepts a trailing line break.
_TOKEN_SHAPE = re.compile(r"[0-9a-f]{%d}" % (_RANDOM_HEX + _TAG_HEX))
_TABLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

NO_TOKEN = ({"error": "未提供登入憑證", "code": "no_token"}, 401)
BAD_TOKEN = ({"error": "登入憑證無效或已過期", "code": "bad_token"}, 401)
FORBIDDEN = ({"error": "這個帳號沒有權限", "code": "forbidden"}, 403)

# How long may_sign_in goes by its copy of the admin list. Changes made in the console drop the copy at once;
# this is for a row added to the table by hand.
LIST_MAX_AGE_SECONDS = 24 * 60 * 60


def normalize_email(email: object) -> str | None:
    """Lower-cased, trimmed email, or None when it isn't one."""
    if not isinstance(email, str):
        return None
    email = email.strip().lower()
    return email if _EMAIL.fullmatch(email) and len(email) <= 254 else None


def _table(name: str) -> str:
    # Table names go into SQL text (they can't be parameters), so only fixed, plain names are allowed.
    if not _TABLE_NAME.fullmatch(name):
        raise ValueError(f"bad table name: {name!r}")
    return name


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def sessions_schema_sql(table: str = "admin_sessions") -> str:
    """CREATE statement for the app's own schema function (db.py)."""
    t = _table(table)
    return f"""
CREATE TABLE IF NOT EXISTS {t} (
    token_hash    TEXT PRIMARY KEY,
    email         TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def upgrade_sessions_sql(table: str = "admin_sessions") -> str:
    """For a table created before token_hash: its rows hold plain tokens, which can't be turned into the
    hashes of themselves usefully (that would keep them working from a leaked copy), so they are deleted
    and every admin signs in once. Runs inside the app's schema function, under its advisory lock, and
    does nothing once the column has been renamed."""
    t = _table(table)
    return f"""
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = '{t}' AND column_name = 'token') THEN
        DELETE FROM {t};
        ALTER TABLE {t} RENAME COLUMN token TO token_hash;
    END IF;
END $$;
"""


class AdminSessions:
    """Rows: (token_hash TEXT PRIMARY KEY, email TEXT, created_at, last_seen_at TIMESTAMPTZ)."""

    def __init__(self, *, purpose: bytes, secret: Callable[[], str], idle_days: Callable[[], int],
                 max_days: Callable[[], int] | None = None, table: str = "admin_sessions"):
        if not purpose:
            raise ValueError("purpose must be a non-empty byte string unique to this app")
        self._purpose = purpose
        self._secret = secret
        self._idle_days = idle_days
        self._max_days = max_days
        self.table = _table(table)

    def _alive_sql(self) -> tuple[str, tuple]:
        """SQL condition (and its parameters) for a session that hasn't expired."""
        sql, args = "last_seen_at > now() - make_interval(days => %s)", (self._idle_days(),)
        if self._max_days is not None:
            sql += " AND created_at > now() - make_interval(days => %s)"
            args += (self._max_days(),)
        return sql, args

    def enabled(self) -> bool:
        return bool(self._secret())

    def _tag(self, random_part: str) -> str:
        key = hmac.new(self._secret().encode("utf-8"), self._purpose, hashlib.sha256).digest()
        return hmac.new(key, random_part.encode("ascii"), hashlib.sha256).hexdigest()[:_TAG_HEX]

    def looks_valid(self, token: object) -> bool:
        """Right shape and right tag. **Touches no database.**"""
        if not self.enabled() or not isinstance(token, str) or not _TOKEN_SHAPE.fullmatch(token):
            return False
        return hmac.compare_digest(self._tag(token[:_RANDOM_HEX]), token[_RANDOM_HEX:])

    def create(self, cur, email: str) -> str:
        random_part = secrets.token_hex(_RANDOM_HEX // 2)
        token = random_part + self._tag(random_part)
        cur.execute(f"INSERT INTO {self.table} (token_hash, email) VALUES (%s, %s)",
                    (_hash(token), email.lower().strip()))
        return token

    def resolve(self, cur, token: object) -> str | None:
        """The email for a valid token; None if invalid, idle too long or past max_days (an expired row is
        deleted)."""
        if not self.looks_valid(token):
            return None
        key = _hash(token)
        alive, args = self._alive_sql()
        cur.execute(f"SELECT email, {alive} FROM {self.table} WHERE token_hash = %s", (*args, key))
        row = cur.fetchone()
        if row is None:
            return None
        email, fresh = row
        if not fresh:
            cur.execute(f"DELETE FROM {self.table} WHERE token_hash = %s", (key,))
            return None
        cur.execute(
            f"UPDATE {self.table} SET last_seen_at = now()"
            f" WHERE token_hash = %s AND last_seen_at < now() - interval '1 hour'", (key,))
        return email

    def delete(self, cur, token: object) -> None:
        if self.looks_valid(token):
            cur.execute(f"DELETE FROM {self.table} WHERE token_hash = %s", (_hash(token),))

    def delete_for_email(self, cur, email: str) -> None:
        cur.execute(f"DELETE FROM {self.table} WHERE email = %s", (email.lower().strip(),))

    def purge_expired(self, cur) -> int:
        alive, args = self._alive_sql()
        cur.execute(f"DELETE FROM {self.table} WHERE NOT ({alive})", args)
        return cur.rowcount


class AdminList:
    """Rows: (email TEXT PRIMARY KEY, note TEXT, created_at TIMESTAMPTZ, created_by TEXT)."""

    def __init__(self, *, first_admin: Callable[[], str], table: str = "admins"):
        self._first_admin = first_admin
        self.table = _table(table)

    def is_admin(self, cur, email: str | None) -> bool:
        if not email:
            return False
        first = self._first_admin()
        if first and email == first:
            return True
        cur.execute(f"SELECT 1 FROM {self.table} WHERE email = %s", (email,))
        return cur.fetchone() is not None

    def list_all(self, cur) -> list[dict]:
        """fixed: set by the environment, so it can't be removed here and must not be offered for removal. The
        first admin can have a row too, added before the settings came to name them."""
        first = self._first_admin()
        cur.execute(f"SELECT email, note, created_at, created_by FROM {self.table} ORDER BY created_at")
        rows = [{"email": e, "note": n, "created_at": c.isoformat(), "created_by": b, "fixed": e == first}
                for e, n, c, b in cur.fetchall()]
        if first and all(r["email"] != first for r in rows):
            rows.insert(0, {"email": first, "note": "第一位管理員（環境變數）",
                            "created_at": None, "created_by": "", "fixed": True})
        return rows

    def add(self, cur, email: str, note: str, by: str) -> None:
        cur.execute(
            f"INSERT INTO {self.table} (email, note, created_by) VALUES (%s, %s, %s)"
            " ON CONFLICT (email) DO UPDATE SET note = EXCLUDED.note",
            (email, note, by))

    def remove(self, cur, email: str) -> bool:
        cur.execute(f"DELETE FROM {self.table} WHERE email = %s", (email,))
        return cur.rowcount > 0


class AdminAuth:
    def __init__(self, app: str, *, database: Database, purpose: bytes, secret: Callable[[], str],
                 first_admin: Callable[[], str], idle_days: Callable[[], int], cache_ttl: Callable[[], int],
                 max_days: Callable[[], int] | None = None,
                 sessions_table: str = "admin_sessions", admins_table: str = "admins"):
        self.app = app
        self._database = database
        self._cache_ttl = cache_ttl
        self.sessions = AdminSessions(purpose=purpose, secret=secret, idle_days=idle_days, max_days=max_days,
                                      table=sessions_table)
        self.admins = AdminList(first_admin=first_admin, table=admins_table)
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, str]] = {}
        # (good until, emails), and how often it was dropped: a copy read before a change isn't kept after it.
        self._listed: tuple[float, frozenset[str]] | None = None
        self._drops = 0

    def enabled(self) -> bool:
        return self.sessions.enabled()

    # ── who may try to sign in ──

    def may_sign_in(self, email: str) -> bool:
        """Whether `email` is on the admin list, going by a copy in memory (read when there is none, or an old
        one). For login routes, before they touch the database."""
        now = time.monotonic()
        with self._lock:
            listed, drops = self._listed, self._drops
        if listed is None or listed[0] <= now:
            with self._database.connection() as conn:
                with conn.cursor() as cur:
                    listed = (now + LIST_MAX_AGE_SECONDS, frozenset(a["email"] for a in self.admins.list_all(cur)))
            with self._lock:
                if drops == self._drops:
                    self._listed = listed
        return email in listed[1]

    # ── the short "is still an admin" cache ──

    def forget(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._cache.pop(token, None)
                self._drops += 1

    def forget_all(self) -> None:
        """Drops every remembered session and the copy of the admin list."""
        with self._lock:
            self._cache.clear()
            self._listed = None
            self._drops += 1

    def _peek(self, token: str) -> str | None:
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(token)
            return hit[1] if hit is not None and hit[0] > now else None

    def _remember(self, token: str, email: str, drops: int) -> None:
        """drops: self._drops from before the database was read. If something has been dropped since, this
        session may be one that just ended: remembering it would keep it working until the copy expires."""
        ttl = self._cache_ttl()
        if ttl <= 0:
            return
        now = time.monotonic()
        with self._lock:
            if drops != self._drops:
                return
            for stale in [t for t, (expires, _e) in self._cache.items() if expires <= now]:
                del self._cache[stale]
            self._cache[token] = (now + ttl, email)

    # ── the gate ──

    def identify(self, token: str | None) -> tuple[str | None, tuple | None]:
        """(admin email, error): exactly one of them is None.

        ★ The connection is taken and given back here, so the route itself doesn't run while this
          request still holds a second connection (that could use up the app's slots).
        """
        if not token:
            return None, NO_TOKEN
        if not self.sessions.looks_valid(token):
            return None, BAD_TOKEN
        email = self._peek(token)
        if email is not None:
            return email, None
        with self._lock:
            drops = self._drops
        with self._database.connection() as conn:
            with conn.cursor() as cur:
                email = self.sessions.resolve(cur, token)
                ok = self.admins.is_admin(cur, email) if email else False
        if email is None:
            return None, BAD_TOKEN
        if not ok:
            # Signed in but not an admin: the audit log (shared.audit_log) names who was turned away.
            if has_request_context():
                g.audit_actor = email
            return None, FORBIDDEN
        self._remember(token, email, drops)
        return email, None

    def require_admin(self, fn):
        """Signed in and an admin now. Inside the route, g.admin_email is that admin's email."""

        @wraps(fn)
        def wrapper(*args, **kwargs):
            email, error = self.identify(extract_bearer_token(request))
            if error:
                body, status = error
                return jsonify(body), status
            g.admin_email = email
            return fn(*args, **kwargs)

        return wrapper
