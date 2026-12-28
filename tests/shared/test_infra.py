"""shared.database caps, shared.payload, shared.textutil, shared.quota, shared.admin_auth's copy of the admin
list, shared.rejections, shared.snapshot_cache, shared.flask_app — the parts that need no real database."""

from __future__ import annotations

import contextlib
import gzip
import threading
import time
from datetime import datetime, timezone

import pytest
from flask import abort, request

from shared import database as database_module
from shared import admin_auth, payload, textutil, timeutil
from shared.database import Database, DatabaseBusy, DatabaseNotConfigured
from shared.flask_app import allow_cors, new_app
from shared.google_auth import VerificationUnavailable
from shared.quota import DailyCounter, DailyIds
from shared.rejections import RejectionLog
from shared.snapshot_cache import SnapshotCache


# ── database caps (no connection is ever made: slots are checked first) ──

def test_no_url_is_not_configured():
    db = Database("x", url=lambda: "")
    assert not db.configured()
    with pytest.raises(DatabaseNotConfigured):
        with db.connection():
            pass


def test_app_cap_and_process_cap(monkeypatch):
    connected = []

    class FakeConn:
        def execute(self, *a, **k): pass
        def close(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(database_module.psycopg, "connect", lambda *a, **k: connected.append(1) or FakeConn())
    monkeypatch.setattr(database_module, "_process_slots", threading.BoundedSemaphore(2))

    a = Database("a", url=lambda: "postgresql://a", max_connections=1, slot_wait=0.05)
    b = Database("b", url=lambda: "postgresql://b", max_connections=2, slot_wait=0.05)

    with a.connection():
        with pytest.raises(DatabaseBusy, match="this app's limit"):  # a's own single slot is taken
            with a.connection():
                pass
        with b.connection():  # the second process slot
            with pytest.raises(DatabaseBusy, match="process limit"):  # b has room, the process doesn't
                with b.connection():
                    pass
    # Everything was given back: both apps can connect again.
    with a.connection(), b.connection():
        pass
    assert len(connected) == 4 and a.last_ok is not None


def test_per_app_cap_cannot_exceed_process_cap():
    with pytest.raises(ValueError):
        Database("x", url=lambda: "u", max_connections=database_module.PROCESS_MAX_CONNECTIONS + 1)


# ── payload ──

def test_gzip_bomb_is_stopped_at_the_limit():
    bomb = gzip.compress(b"\0" * (5 * 1024 * 1024))
    with pytest.raises(payload.PayloadError) as err:
        payload.gunzip_limited(bomb, 1024 * 1024)
    assert err.value.status == 413
    assert payload.gunzip_limited(gzip.compress(b"hello"), 10) == b"hello"
    with pytest.raises(payload.PayloadError):
        payload.gunzip_limited(b"not gzip", 10)


def test_json_body_limits():
    app = new_app("t", max_content_length=1024 * 1024)

    @app.post("/echo")
    def echo():
        return {"got": payload.read_json(request, 64, max_decompressed=256)}

    client = app.test_client()
    assert client.post("/echo", json={"a": 1}).get_json() == {"got": {"a": 1}}
    big = client.post("/echo", json={"a": "x" * 100})
    assert big.status_code == 413 and big.get_json()["code"] == "too_large"
    zipped = client.post("/echo", data=gzip.compress(b'{"a": 2}'), headers={"Content-Encoding": "gzip"})
    assert zipped.get_json() == {"got": {"a": 2}}
    assert client.post("/echo", data=b"{nope", content_type="application/json").status_code == 400



def test_deeply_nested_json_is_a_400_not_a_500():
    # Deep enough to exhaust the parser's stack on any thread (800,000 levels already does on the
    # main thread with Python 3.15; request threads have smaller stacks).
    depth = 3_000_000
    with pytest.raises(payload.PayloadError) as info:
        payload.decode_json(b"[" * depth + b"]" * depth, gzipped=False)
    assert info.value.status == 400


def test_values_are_counted_before_a_body_is_parsed(monkeypatch):
    raw = b"[" + b"{}," * 100 + b"0]"  # 201 commas and opening brackets
    assert len(payload.decode_json(raw, gzipped=False, max_items=201)) == 101
    monkeypatch.setattr(payload.json, "loads", lambda *_a, **_k: pytest.fail("parsed"))
    with pytest.raises(payload.PayloadError) as info:
        payload.decode_json(raw, gzipped=False, max_items=200)
    assert info.value.status == 413


# ── textutil ──

@pytest.mark.parametrize("text, count", [
    ("", 0), ("a", 1), ("全知筆記", 4), ("\r\n", 1), ("e\u0301", 1), ("\U0001F44D\U0001F3FD", 1),
    ("\U0001F468\u200d\U0001F469\u200d\U0001F467", 1),
    # Flags are pairs of regional indicators, taken from the start of their run.
    ("\U0001F1F9\U0001F1FC" * 3, 3), ("\U0001F1F9\U0001F1FC\U0001F1F9", 2), ("\U0001F1F9\U0001F1FC\u0301x", 2),
    ("\U0001F1F9\U0001F1FC\u200d\U0001F469", 2), ("\u0600\U0001F1F9\U0001F1FC", 1),
])
def test_characters_as_people_count_them(text, count):
    assert textutil.graphemes(text) == count


def test_counting_takes_time_only_by_the_length():
    start = time.monotonic()
    assert textutil.graphemes("\U0001F1F9" * 397_501) == 198_751
    assert time.monotonic() - start < 3


def test_longer_than_also_limits_the_size():
    assert not textutil.longer_than("字" * 10, 10) and textutil.longer_than("字" * 11, 10)
    assert not textutil.longer_than("a" + "\u0301" * 199, 10)
    assert textutil.longer_than("a" + "\u0301" * 200, 10), "one character, but more than ten ever need"


# ── quota ──

def test_daily_counter_resets_at_taipei_midnight(monkeypatch):
    from datetime import datetime, timezone

    clock = {"now": datetime(2026, 11, 11, 15, 59, tzinfo=timezone.utc)}  # 23:59 Taipei
    monkeypatch.setattr(timeutil, "now", lambda: clock["now"])
    counter = DailyCounter(lambda: 2)
    assert counter.try_take("u") and counter.try_take("u") and not counter.try_take("u")
    counter.give_back("u")
    assert counter.try_take("u") and counter.used("u") == 2
    clock["now"] = datetime(2026, 11, 11, 16, 0, tzinfo=timezone.utc)  # 00:00 Taipei, next day
    assert counter.used("u") == 0 and counter.try_take("u")


def test_daily_ids_are_kept_per_person_until_taipei_midnight(monkeypatch):
    from datetime import date

    day = {"now": date(2026, 12, 25)}
    monkeypatch.setattr(timeutil, "taipei_today", lambda: day["now"])
    ids = DailyIds()
    ids.add("u", "a")
    ids.add("u", "a")
    assert ids.has("u", "a") and ids.count("u") == 1
    assert not ids.has("other", "a") and ids.count("other") == 0
    day["now"] = date(2026, 12, 26)
    assert not ids.has("u", "a") and ids.count("u") == 0


# ── the copy of the admin list ──

def test_the_admin_list_is_read_once_and_again_after_a_change(monkeypatch):
    listed, reads, during = ["a@example.com"], [], []

    class Db:
        @contextlib.contextmanager
        def connection(self):
            yield self

        cursor = connection

    auth = admin_auth.AdminAuth("x", database=Db(), purpose=b"x", secret=lambda: "s", first_admin=lambda: "",
                                idle_days=lambda: 1, cache_ttl=lambda: 1)

    def list_all(_cur):
        reads.append(1)
        rows = [{"email": e} for e in listed]
        for change in during:
            change()
        return rows

    monkeypatch.setattr(auth.admins, "list_all", list_all)
    assert auth.may_sign_in("a@example.com") and not auth.may_sign_in("b@example.com")
    assert len(reads) == 1

    # Changed while it was being read: that answer isn't kept for the next one.
    auth.forget_all()
    during.append(auth.forget_all)
    assert not auth.may_sign_in("b@example.com")
    during.clear()
    listed.append("b@example.com")
    assert auth.may_sign_in("b@example.com") and len(reads) == 3

    # A row added by hand is seen a day later at the latest.
    listed.append("c@example.com")
    assert not auth.may_sign_in("c@example.com")
    later = time.monotonic() + admin_auth.LIST_MAX_AGE_SECONDS + 1
    monkeypatch.setattr(admin_auth.time, "monotonic", lambda: later)
    assert auth.may_sign_in("c@example.com")


@pytest.mark.parametrize("end", [lambda auth: auth.forget("token"), lambda auth: auth.forget_all()])
def test_a_session_that_ends_while_it_is_being_checked_is_not_remembered(monkeypatch, end):
    """Signing out, or removing an admin, while a request of theirs is reading the database."""
    ended = []

    class Db:
        @contextlib.contextmanager
        def connection(self):
            yield self

        cursor = connection

    auth = admin_auth.AdminAuth("x", database=Db(), purpose=b"x", secret=lambda: "s", first_admin=lambda: "",
                                idle_days=lambda: 1, cache_ttl=lambda: 30)

    def resolve(_cur, _token):
        if ended:
            return None
        ended.append(1)
        end(auth)
        return "a@example.com"

    monkeypatch.setattr(auth.sessions, "looks_valid", lambda _token: True)
    monkeypatch.setattr(auth.sessions, "resolve", resolve)
    monkeypatch.setattr(auth.admins, "is_admin", lambda _cur, _email: True)
    assert auth.identify("token")[0] == "a@example.com", "read before it ended"
    assert auth.identify("token")[0] is None


def test_the_first_admin_is_never_offered_for_removal():
    class Rows(list):
        execute = lambda self, *_: None
        fetchall = lambda self: list(self)

    def listed(first, *emails):
        added = datetime(2026, 12, 28, tzinfo=timezone.utc)
        rows = Rows((email, "", added, "") for email in emails)
        return [(a["email"], a["fixed"]) for a in admin_auth.AdminList(first_admin=lambda: first).list_all(rows)]

    assert listed("a@example.com", "b@example.com") == [("a@example.com", True), ("b@example.com", False)]
    # Already in the table when the settings came to name them: one row, and it can't be removed either.
    assert listed("a@example.com", "b@example.com", "a@example.com") == [("b@example.com", False), ("a@example.com", True)]
    assert listed("", "b@example.com") == [("b@example.com", False)]


# ── rejections ──

def test_rejections_are_summarised_per_app(caplog):
    all_mo_diary, other = RejectionLog("all-mo-diary", window_seconds=0), RejectionLog("other", window_seconds=1000)
    all_mo_diary.note("bad body")
    other.note("bad body")
    with caplog.at_level("WARNING", logger="shared.rejections"):
        all_mo_diary.note("bad body")  # the window (0 s) has passed: summary of the first one
        other.note("bad body")  # still inside its window: nothing logged
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1 and "[all-mo-diary]" in lines[0] and "bad body 1 次" in lines[0]


# ── snapshot cache ──

def test_snapshot_cache_never_waits_behind_a_load():
    started, release = threading.Event(), threading.Event()

    def slow_load():
        started.set()
        release.wait(5)
        return {"v": 1}

    cache = SnapshotCache("t", load=slow_load, retry_seconds=lambda: 1)
    t = threading.Thread(target=cache.reload)
    t.start()
    started.wait(5)
    assert cache.ensure_loaded() is None  # loading elsewhere: answer at once, don't queue
    release.set()
    t.join(5)
    assert cache.ensure_loaded() == {"v": 1}


def test_snapshot_cache_failure_keeps_old_copy_and_waits_between_attempts():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db asleep")
        return {"v": calls["n"]}

    cache = SnapshotCache("t", load=flaky, retry_seconds=lambda: 1)
    assert cache.ensure_loaded() is None
    assert cache.ensure_loaded() is None and calls["n"] == 1  # within REQUEST_RETRY_MIN_SECONDS: no retry
    assert cache.reload() == {"v": 2}
    cache.reset_for_tests()
    assert cache.snapshot() is None


def test_snapshot_background_retry_backs_off_up_to_the_cap(monkeypatch):
    """A database that stays down is retried less and less often, never more than every 30 min."""
    from shared import snapshot_cache
    calls = {"n": 0}

    def down_then_up():
        calls["n"] += 1
        if calls["n"] <= 9:
            raise RuntimeError("db unreachable")
        return {"v": 1}

    waits = []
    monkeypatch.setattr(snapshot_cache.time, "sleep", waits.append)
    cache = SnapshotCache("t", load=down_then_up, retry_seconds=lambda: 30)
    cache._retry_until_loaded()
    assert waits == [30, 60, 120, 240, 480, 960, 1800, 1800, 1800]
    assert cache.snapshot() == {"v": 1}


def test_snapshot_background_retry_stops_once_a_request_loaded_it(monkeypatch):
    from shared import snapshot_cache
    cache = SnapshotCache("t", load=lambda: (_ for _ in ()).throw(RuntimeError("down")), retry_seconds=lambda: 30)
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        cache._snapshot = {"v": "from a request"}  # e.g. ensure_loaded() succeeded meanwhile

    monkeypatch.setattr(snapshot_cache.time, "sleep", sleep)
    cache._retry_until_loaded()
    assert waits == [30]


def test_snapshot_loader_starts_once_and_only_when_enabled(monkeypatch):
    starts = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: starts.append(self.name))
    off = SnapshotCache("off", load=dict, retry_seconds=lambda: 1, enabled=lambda: False)
    off.start_background_loader()
    on = SnapshotCache("on", load=dict, retry_seconds=lambda: 1)
    on.start_background_loader()
    on.start_background_loader()
    assert starts == ["on-cache-loader"]


# ── flask app ──

def test_error_shapes():
    app = new_app("t", max_content_length=10)

    @app.get("/boom")
    def boom():
        raise RuntimeError("secret user text")

    @app.get("/busy")
    def busy():
        raise DatabaseBusy("x")

    @app.get("/google")
    def google():
        raise VerificationUnavailable()

    @app.get("/forbidden")
    def forbidden():
        abort(403)

    client = app.test_client()
    assert client.get("/boom").get_json() == {"error": "伺服器發生錯誤", "code": "server_error"}
    assert client.get("/busy").status_code == 503 and client.get("/busy").get_json()["code"] == "db_busy"
    assert client.get("/google").status_code == 503
    assert client.get("/google").get_json()["code"] == "auth_unavailable"
    assert client.get("/forbidden").get_json()["code"] == "http_403"
    assert client.get("/nope").get_json()["code"] == "http_404"
    assert client.post("/boom", data=b"x" * 100).status_code in (405, 413)


def test_cors_takes_exact_origins_only():
    app = new_app("t", max_content_length=10)
    with pytest.raises(ValueError):
        allow_cors(app, ["*"])
    with pytest.raises(ValueError):
        allow_cors(app, [r"http://localhost:\d+"])
    allow_cors(app, [], paths=r"/api/*")  # nothing configured: no CORS at all

    @app.get("/api/x")
    def x():
        return {}

    resp = app.test_client().get("/api/x", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in resp.headers
