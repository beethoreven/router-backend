"""Signing one account out everywhere (shared.pass_revocations), against a real Postgres."""

from __future__ import annotations

import threading
import time

import psycopg
import pytest

from shared import pass_revocations
from shared.app_pass import AppPass
from shared.database import Database
from shared.pass_revocations import PassRevocations, RevocationsUnavailable

APP_PASS = AppPass(prefix="tst1.", purpose=b"test:app-token:v1")
T = 1_800_000_000.25  # a fixed "now", a quarter into a second


def _passes(url: str, enabled=lambda: True) -> PassRevocations:
    database = Database("test", url=lambda: url,
                        schema=lambda cur: cur.execute(pass_revocations.schema_sql("app_pass_revocations")))
    return PassRevocations(APP_PASS, database=database, secret=lambda: "s3cret", purpose=b"test:revoke:v1",
                           table="app_pass_revocations", enabled=enabled)


@pytest.fixture
def clock(monkeypatch):
    now = {"t": T}
    monkeypatch.setattr(pass_revocations, "_now", lambda: now["t"])
    return now


def test_revoke_refuses_every_earlier_pass_and_only_this_account(empty_database, clock):
    passes = _passes(empty_database)
    old, _ = passes.issue("sub-1", "a@example.com", now=T - 3600)
    asking, _ = passes.issue("sub-1", "a@example.com")
    other, _ = passes.issue("sub-2", "b@example.com", now=T - 3600)
    assert passes.verify(old, now=T) and passes.verify(asking, now=T)
    passes.revoke("sub-1")
    assert passes.verify(old, now=T + 1) is None
    assert passes.verify(asking, now=T + 1) is None, "the pass that asked is refused too"
    assert passes.verify(other, now=T + 1)["sub"] == "sub-2"


def test_a_sign_in_in_the_same_second_as_the_revoke_still_works(empty_database, clock):
    passes = _passes(empty_database)
    before, _ = passes.issue("sub-1", "a@example.com")          # T
    passes.revoke("sub-1")                                       # also T
    after, exp = passes.issue("sub-1", "a@example.com")          # still T
    assert passes.verify(before, now=T) is None
    claims = passes.verify(after, now=T)
    assert claims is not None and claims["iat"] > int(T)
    assert exp == pytest.approx(T + APP_PASS.days * 86400, abs=2)
    # A second revoke in that same second refuses the pass issued in between.
    passes.revoke("sub-1")
    assert passes.verify(after, now=T) is None
    newest, _ = passes.issue("sub-1", "a@example.com")
    assert passes.verify(newest, now=T) is not None


def test_renew_hands_out_a_pass_after_the_cutoff_or_none_once_revoked(empty_database, clock):
    passes = _passes(empty_database)
    claims = passes.verify(passes.issue("sub-1", "a@example.com", now=T - 40 * 86400)[0], now=T)
    assert claims["renew"] is True
    token, _ = passes.renew(claims)
    assert passes.verify(token, now=T) is not None
    passes.revoke("sub-1")
    assert passes.renew(claims) is None, "a request that was checked before the revoke gets no new pass"


def test_the_cutoff_survives_a_restart_and_only_a_keyed_hash_is_stored(empty_database, clock):
    passes = _passes(empty_database)
    token, _ = passes.issue("sub-secret-id", "a@example.com")
    passes.revoke("sub-secret-id")
    with psycopg.connect(empty_database) as conn:
        rows = conn.execute("SELECT account_hash, cutoff FROM app_pass_revocations").fetchall()
    assert len(rows) == 1 and "sub-secret-id" not in rows[0][0] and rows[0][1] == int(T)
    restarted = _passes(empty_database)
    assert restarted.verify(token, now=T) is None
    assert restarted.verify(restarted.issue("sub-secret-id", "a@example.com")[0], now=T) is not None


def test_rows_past_the_pass_lifetime_are_dropped(empty_database, clock):
    passes = _passes(empty_database)
    passes.revoke("old")
    clock["t"] = T + (APP_PASS.days + 1) * 86400
    passes.revoke("new")
    with psycopg.connect(empty_database) as conn:
        assert conn.execute("SELECT count(*) FROM app_pass_revocations").fetchone()[0] == 1


def test_checking_a_pass_reads_the_database_once_per_process(empty_database, clock, monkeypatch):
    passes = _passes(empty_database)
    token, _ = passes.issue("sub-1", "a@example.com")          # reads the table
    passes.revoke("sub-2")

    def boom(*_a, **_k):
        raise AssertionError("must not touch the database")

    monkeypatch.setattr(passes._database, "connection", boom)
    for _ in range(3):
        assert passes.verify(token, now=T) is not None


def test_a_forged_pass_never_reads_the_table(empty_database, monkeypatch):
    passes = _passes(empty_database)
    monkeypatch.setattr(passes._database, "connection", lambda: pytest.fail("touched the database"))
    assert passes.verify("tst1.eyJ2IjoxfQ.forged") is None
    assert passes.verify(None) is None


def test_unreadable_table_is_unavailable_not_a_sign_out(monkeypatch):
    """A database that can't be reached must not read as "signed out" (401), nor let the pass through."""
    passes = _passes("postgresql://nobody@127.0.0.1:1/none")
    token, _ = APP_PASS.issue("s3cret", "sub-1", "a@example.com")
    with pytest.raises(psycopg.OperationalError):
        passes.verify(token)
    # Right after a failure, the next request answers at once instead of dialling again.
    with pytest.raises(RevocationsUnavailable):
        passes.verify(token)


def test_without_a_database_nothing_is_revoked():
    passes = _passes("", enabled=lambda: False)
    token, _ = passes.issue("sub-1", "a@example.com")
    assert passes.verify(token) is not None


def test_a_renewal_running_during_a_revoke_waits_for_it(empty_database, clock, monkeypatch):
    """The revoke holds the lock through its database write, so a renewal can't slip a new pass past it."""
    passes = _passes(empty_database)
    claims = passes.verify(passes.issue("sub-1", "a@example.com", now=T - 40 * 86400)[0], now=T)
    connection = passes._database.connection
    writing = threading.Event()

    def slow_connection():
        writing.set()
        time.sleep(0.3)
        return connection()

    monkeypatch.setattr(passes._database, "connection", slow_connection)
    revoker = threading.Thread(target=passes.revoke, args=("sub-1",))
    revoker.start()
    writing.wait(5)
    renewed = passes.renew(claims)
    revoker.join(5)
    assert renewed is None


def test_an_empty_purpose_or_a_bad_table_name_is_refused():
    with pytest.raises(ValueError):
        PassRevocations(APP_PASS, database=Database("t", url=lambda: ""), secret=lambda: "s", purpose=b"")
    with pytest.raises(ValueError):
        pass_revocations.schema_sql("bad name; DROP")


# ── Expired rows go at start-up too; nobody queues behind the database; old Google tokens ──

def test_expired_rows_are_deleted_at_start_even_if_nobody_signs_out_again(empty_database, clock):
    passes = _passes(empty_database)
    passes.revoke("old")
    clock["t"] = T + (APP_PASS.days + 1) * 86400          # past the pass lifetime, and no new revoke
    restarted = _passes(empty_database)
    token, _ = restarted.issue("someone", "a@example.com")  # the first signed-in request reads the table
    assert restarted.verify(token, now=clock["t"]) is not None
    with psycopg.connect(empty_database) as conn:
        assert conn.execute("SELECT count(*) FROM app_pass_revocations").fetchone()[0] == 0


def test_a_request_arriving_while_the_table_loads_gets_503_at_once(empty_database, monkeypatch):
    """One request loads; the others don't queue behind it (all apps share 16 threads)."""
    passes = _passes(empty_database)
    connection = passes._database.connection
    loading, go_on = threading.Event(), threading.Event()

    def slow_connection():
        loading.set()
        go_on.wait(5)
        return connection()

    monkeypatch.setattr(passes._database, "connection", slow_connection)
    token, _ = APP_PASS.issue("s3cret", "sub-1", "a@example.com")
    first = threading.Thread(target=passes.verify, args=(token,))
    first.start()
    assert loading.wait(5)
    started = time.monotonic()
    with pytest.raises(RevocationsUnavailable):
        passes.verify(token)
    assert time.monotonic() - started < 0.5, "answered at once, not after the load"
    go_on.set()
    first.join(5)
    assert passes.verify(token) is not None


def test_sign_in_and_revoke_wait_for_the_lock_only_so_long(empty_database, clock, monkeypatch):
    passes = _passes(empty_database)
    passes.issue("sub-1", "a@example.com")                  # loaded
    monkeypatch.setattr(pass_revocations, "LOCK_WAIT_SECONDS", 0.1)
    assert passes._lock.acquire()                            # another sign-in stuck on the database
    try:
        for call in (lambda: passes.issue("sub-1", "a@example.com"), lambda: passes.revoke("sub-1"),
                     lambda: passes.renew({"sub": "sub-1", "email": "a@example.com", "iat": int(T)})):
            started = time.monotonic()
            with pytest.raises(RevocationsUnavailable):
                call()
            assert time.monotonic() - started < 1
    finally:
        passes._lock.release()


def test_a_google_token_from_before_the_revoke_gets_no_pass(empty_database, clock):
    passes = _passes(empty_database)
    passes.revoke("sub-1")                                   # cutoff = int(T)
    assert passes.issue("sub-1", "a@example.com", google_iat=int(T) - 600) is None
    assert passes.issue("sub-1", "a@example.com", google_iat=int(T)) is None
    assert passes.issue("sub-1", "a@example.com", google_iat=int(T) + 5) is not None, "signed in again"
    assert passes.issue("sub-2", "b@example.com", google_iat=int(T) - 600) is not None, "another account"
    assert passes.issue("sub-1", "a@example.com") is not None, "no iat known: the pass is still after the cutoff"
