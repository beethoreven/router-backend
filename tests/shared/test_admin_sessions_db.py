"""Admin sessions against a real Postgres: only the token's hash is stored, and an old table that still
holds plain tokens is emptied and moved over once."""

from __future__ import annotations

import hashlib

import psycopg

from shared.admin_auth import AdminSessions, sessions_schema_sql, upgrade_sessions_sql


def _sessions() -> AdminSessions:
    return AdminSessions(purpose=b"test:admin-session:v1", secret=lambda: "s", idle_days=lambda: 90,
                         table="admin_sessions")


def _schema(cur) -> None:
    cur.execute(upgrade_sessions_sql("admin_sessions"))
    cur.execute(sessions_schema_sql("admin_sessions"))


def test_the_table_never_holds_the_token(empty_database):
    sessions = _sessions()
    with psycopg.connect(empty_database) as conn, conn.cursor() as cur:
        _schema(cur)
        token = sessions.create(cur, "Admin@Example.com")
        cur.execute("SELECT token_hash, email FROM admin_sessions")
        assert cur.fetchall() == [(hashlib.sha256(token.encode()).hexdigest(), "admin@example.com")]
        assert sessions.resolve(cur, token) == "admin@example.com"
        # A copy of the table is not a way in: the stored value itself is not a token we accept.
        cur.execute("SELECT token_hash FROM admin_sessions")
        assert sessions.resolve(cur, cur.fetchone()[0]) is None
        sessions.delete(cur, token)
        assert sessions.resolve(cur, token) is None


def test_an_old_table_with_plain_tokens_is_emptied_and_renamed_once(empty_database):
    sessions = _sessions()
    with psycopg.connect(empty_database) as conn, conn.cursor() as cur:
        cur.execute("""CREATE TABLE admin_sessions (
            token TEXT PRIMARY KEY, email TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(), last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        old = "0123456789abcdef0123456789abcdef01234567" + sessions._tag("0123456789abcdef0123456789abcdef01234567")
        cur.execute("INSERT INTO admin_sessions (token, email) VALUES (%s, 'a@b.c')", (old,))
        _schema(cur)
        cur.execute("SELECT count(*) FROM admin_sessions")
        assert cur.fetchone()[0] == 0, "plain tokens don't survive the upgrade"
        assert sessions.resolve(cur, old) is None
        new = sessions.create(cur, "a@b.c")
        _schema(cur)  # every later start: nothing happens
        assert sessions.resolve(cur, new) == "a@b.c"


def test_max_days_ends_a_session_that_is_still_in_use(empty_database):
    """An active session (last_seen_at fresh) still ends max_days after sign-in; without max_days it
    doesn't (the other apps, which don't pass it, are unchanged)."""
    capped = AdminSessions(purpose=b"test:admin-session:v1", secret=lambda: "s", idle_days=lambda: 90,
                           max_days=lambda: 180, table="admin_sessions")
    uncapped = _sessions()
    with psycopg.connect(empty_database) as conn, conn.cursor() as cur:
        _schema(cur)
        old, young = capped.create(cur, "old@example.com"), capped.create(cur, "young@example.com")
        cur.execute("UPDATE admin_sessions SET created_at = now() - interval '181 days', last_seen_at = now()"
                    " WHERE email = 'old@example.com'")
        cur.execute("UPDATE admin_sessions SET created_at = now() - interval '179 days', last_seen_at = now()"
                    " WHERE email = 'young@example.com'")
        assert uncapped.resolve(cur, old) == "old@example.com"
        assert capped.resolve(cur, young) == "young@example.com"
        assert capped.resolve(cur, old) is None
        cur.execute("SELECT email FROM admin_sessions ORDER BY email")
        assert cur.fetchall() == [("young@example.com",)], "the expired row is deleted"

        past = capped.create(cur, "past@example.com")
        cur.execute("UPDATE admin_sessions SET created_at = now() - interval '200 days', last_seen_at = now()"
                    " WHERE email = 'past@example.com'")
        assert uncapped.purge_expired(cur) == 0
        assert capped.purge_expired(cur) == 1
        assert capped.resolve(cur, past) is None and capped.resolve(cur, young) == "young@example.com"
