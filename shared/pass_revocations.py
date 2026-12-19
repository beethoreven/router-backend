"""Signing one account out of every device: after revoke(sub), every pass (shared.app_pass) issued to
that account until then is refused, the one that asked included; passes issued after it work as usual.

    # db.py's schema function:
    cur.execute(pass_revocations.schema_sql("app_pass_revocations"))
    # auth.py:
    passes = PassRevocations(app_pass, database=db.database, secret=lambda: config.get().session_secret,
                             purpose=b"all-mo-diary:pass-revocation:v1", table="app_pass_revocations",
                             enabled=lambda: bool(config.get().database_url))
    claims = passes.verify(token)          # app_pass.verify, then "not signed out everywhere since"
    token, exp = passes.issue(sub, email)  # sign-in: always after the account's last revoke
    renewed = passes.renew(claims)         # (token, exp), or None if the account was signed out meanwhile
    passes.revoke(sub)

What is stored: per account that ever asked, one row (keyed HMAC of the Google account id, the cutoff in
Unix seconds). The id itself is never stored: the key comes from the app's secret, so the table alone
can't be matched to an account. A row older than the pass lifetime is dropped: every pass it could refuse
has expired by then.

★ Checking a pass needs no database lookup. Every row is read into memory once per process (the first
  signed-in request after a start), and revoke() writes the database and then the memory. One worker per
  service (README), so that copy is the only one. Until it has been read, a signed-in request gets 503
  (the apps keep the user signed in and retry), never a 401 and never a pass let through unchecked.
  Without a database configured (tests of other parts), nothing is revoked.

Boundaries:
- A pass is refused when its iat (whole seconds) is at or before the cutoff. A pass issued later in the
  same second as the revoke would then be refused too, so issue() and renew() put iat after the cutoff
  (at most a second in the future). A second revoke in the same second moves the cutoff one second on,
  so a pass issued between the two is refused as well.
- issue(), renew() and revoke() hold one lock, the database write included: a renewal can't hand out a
  pass that slips past a revoke running at the same moment. Checking a pass doesn't take it.
- Deploys overlap for a moment: a revoke the old process takes after the new one has read the table is
  seen by the new one only after its next start. Render moves traffic to the new process first, so this
  is the requests still finishing on the old one.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import threading
import time
from typing import Callable

from shared.app_pass import AppPass
from shared.database import Database

log = logging.getLogger(__name__)

_DAY = 24 * 60 * 60
_TABLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")  # fullmatch: "^…$" also takes a trailing "\n"
# After a failed read, signed-in requests answer 503 at once for this long instead of each dialling the
# database again.
LOAD_RETRY_SECONDS = 5


class RevocationsUnavailable(Exception):
    """The revocations couldn't be read from the database just now (shared.flask_app answers 503)."""


def _table(name: str) -> str:
    if not _TABLE_NAME.fullmatch(name):
        raise ValueError(f"bad table name: {name!r}")
    return name


def schema_sql(table: str = "app_pass_revocations") -> str:
    """CREATE statement for the app's own schema function (db.py)."""
    t = _table(table)
    return f"""
CREATE TABLE IF NOT EXISTS {t} (
    account_hash  TEXT PRIMARY KEY,
    cutoff        BIGINT NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _now() -> float:
    """The clock passes are issued by (tests replace it)."""
    return time.time()


class PassRevocations:
    def __init__(self, app_pass: AppPass, *, database: Database, secret: Callable[[], str], purpose: bytes,
                 table: str = "app_pass_revocations", enabled: Callable[[], bool] = lambda: True):
        if not purpose:
            raise ValueError("purpose must be a non-empty byte string unique to this app")
        self.app_pass = app_pass
        self._database = database
        self._secret = secret
        self._purpose = purpose
        self.table = _table(table)
        self._enabled = enabled
        # account hash → cutoff. Replaced whole on every change, never edited in place, so a reader
        # always sees one consistent dict without a lock. None until read from the database.
        self._cutoffs: dict[str, int] | None = None
        self._load_lock = threading.Lock()
        self._failed_at: float | None = None
        self._lock = threading.Lock()

    def _key(self, sub: str) -> str:
        key = hmac.new(self._secret().encode("utf-8"), self._purpose, hashlib.sha256).digest()
        return hmac.new(key, sub.encode("utf-8"), hashlib.sha256).hexdigest()

    def _loaded(self) -> dict[str, int]:
        if not self._enabled():
            return {}
        cutoffs = self._cutoffs
        if cutoffs is not None:
            return cutoffs
        with self._load_lock:
            if self._cutoffs is not None:
                return self._cutoffs
            if self._failed_at is not None and time.monotonic() - self._failed_at < LOAD_RETRY_SECONDS:
                raise RevocationsUnavailable()
            oldest = int(_now()) - self.app_pass.days * _DAY
            try:
                with self._database.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(f"SELECT account_hash, cutoff FROM {self.table} WHERE cutoff > %s", (oldest,))
                        rows = cur.fetchall()
            except Exception:
                self._failed_at = time.monotonic()
                raise
            self._failed_at = None
            self._cutoffs = {key: int(cutoff) for key, cutoff in rows}
            return self._cutoffs

    def _revoked(self, sub: str, iat: int) -> bool:
        cutoff = self._loaded().get(self._key(sub))
        return cutoff is not None and iat <= cutoff

    def verify(self, token: object, now: float | None = None) -> dict | None:
        """{"sub", "email", "iat", "renew"} for a genuine, unexpired pass issued after the account's last
        revoke; otherwise None. The signature is checked first: a forged pass never reaches the database."""
        claims = self.app_pass.verify_with_issue_time(self._secret(), token, now)
        if claims is None or self._revoked(claims["sub"], claims["iat"]):
            return None
        return claims

    def _issue_locked(self, sub: str, email: str, now: float | None) -> tuple[str, int]:
        when = _now() if now is None else now
        cutoff = self._loaded().get(self._key(sub))
        if cutoff is not None:
            when = max(when, cutoff + 1)
        return self.app_pass.issue(self._secret(), sub, email, now=when)

    def issue(self, sub: str, email: str, now: float | None = None) -> tuple[str, int]:
        """A new pass (sign-in): (pass, expiry as Unix seconds)."""
        self._loaded()
        with self._lock:
            return self._issue_locked(sub, email, now)

    def renew(self, claims: dict, now: float | None = None) -> tuple[str, int] | None:
        """A fresh pass for one that verify() accepted; None if the account has been signed out since."""
        self._loaded()
        with self._lock:
            if self._revoked(claims["sub"], claims["iat"]):
                return None
            return self._issue_locked(claims["sub"], claims["email"], now)

    def revoke(self, sub: str, now: float | None = None) -> None:
        """Every pass issued to this account so far stops working. Raises if the database can't be written;
        the passes then still work (the caller answers 503 and the app can try again)."""
        self._loaded()
        key = self._key(sub)
        with self._lock:
            old = self._loaded().get(key)
            cutoff = int(_now() if now is None else now)
            if old is not None:
                cutoff = max(cutoff, old + 1)
            oldest = cutoff - self.app_pass.days * _DAY
            with self._database.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"INSERT INTO {self.table} (account_hash, cutoff) VALUES (%s, %s)"
                        f" ON CONFLICT (account_hash) DO UPDATE SET cutoff = GREATEST({self.table}.cutoff,"
                        " EXCLUDED.cutoff), updated_at = now() RETURNING cutoff", (key, cutoff))
                    cutoff = int(cur.fetchone()[0])
                    cur.execute(f"DELETE FROM {self.table} WHERE cutoff <= %s", (oldest,))
            self._cutoffs = {**self._loaded(), key: cutoff}

    def reset_for_tests(self) -> None:
        self._cutoffs = None
        self._failed_at = None
