"""防濫用與共用資源：每分鐘名額不能被一個 IP 占滿、來源 IP 不能偽造、請求結束後不再送 Google、
同時在等 Google 的請求有上限、出錯時的額度退還、記憶體裡的計數會清理、匯入狀態的限制、報表的名稱。"""

from __future__ import annotations

import threading
import time
from datetime import date
from types import SimpleNamespace

import psycopg
import pytest

from tests.way_for_fun.conftest import ENV, PrefixedClient

TOKEN = "3f1c2a9e-7b4d-4c1e-9a55-0d6b2f1e8c11"
BODY = {"input": "台北", "session_token": TOKEN}


def _from(ip):
    return {"X-Forwarded-For": f"{ip}, 172.71.81.179, 10.29.8.12"}


# ---------------------------------------------------------------- 每分鐘名額


def test_each_ip_per_minute_limit_is_below_the_site_limit():
    from apps.way_for_fun import routes

    for kind, site in routes.SITE_PER_MINUTE.items():
        assert routes.IP_PER_MINUTE[kind] < site, kind


def test_an_ip_out_of_daily_share_does_not_take_site_minute_slots(make_service, fake_google):
    from apps.way_for_fun import routes

    client = PrefixedClient(make_service(dict(ENV, WAY_FOR_FUN__AUTOCOMPLETE_DAILY_LIMIT="4")).test_client())
    codes = [client.post("/api/geo/autocomplete", json=BODY, headers=_from("5.5.5.1")).status_code
             for _ in range(20)]
    assert codes[:2] == [200, 200] and set(codes[2:]) == {429}
    assert len(routes.site_limiter.hits[("autocomplete", routes.SITE)]) == 2
    # 其他人照樣能用
    assert client.post("/api/geo/autocomplete", json=BODY, headers=_from("5.5.5.2")).status_code == 200


# ---------------------------------------------------------------- 來源 IP


@pytest.mark.parametrize("header, expected", [
    ("5.5.5.7, 172.71.81.179, 10.29.8.12", "5.5.5.7"),
    ("9.9.9.9, 5.5.5.7, 172.71.81.179, 10.29.8.12", "5.5.5.7"),
    # 從 Cloudflare Workers 送來的：真正的來源本身是 Cloudflare 的位址，不能再往左讀到自己寫的那段
    ("6.6.6.6, 2a06:98c0:3600::103, 172.71.81.179, 10.29.8.12", "2a06:98c0:3600::103"),
    ("6.6.6.6, 104.28.1.1, 172.71.81.179, 10.29.8.12", "104.28.1.1"),
    # 沒有經過 Cloudflare 的那一跳
    ("6.6.6.6, 5.5.5.7, 10.29.8.12", "5.5.5.7"),
    ("172.71.81.179, 10.29.8.12", "172.71.81.179"),
    ("10.29.8.12", "10.29.8.12"),
])
def test_client_ip_reads_from_the_right_and_skips_one_cloudflare_hop(header, expected):
    from apps.way_for_fun import ip_limit

    request = SimpleNamespace(headers={"X-Forwarded-For": header}, remote_addr="10.0.0.1")
    assert ip_limit.client_ip(request) == expected


def test_client_ip_without_header_uses_the_connection():
    from apps.way_for_fun import ip_limit

    assert ip_limit.client_ip(SimpleNamespace(headers={}, remote_addr="127.0.0.1")) == "127.0.0.1"


def test_forged_addresses_through_a_worker_share_one_limit(client, fake_google):
    codes = [client.post("/api/geo/autocomplete", json=BODY,
                         headers={"X-Forwarded-For": f"9.9.{i}.{i}, 2a06:98c0:3600::103, 172.71.81.179, 10.29.8.12"}
                         ).status_code for i in range(41)]
    assert codes[:40] == [200] * 40 and codes[40] == 429


# ---------------------------------------------------------------- 請求結束後不再送 Google


def test_calls_after_close_are_not_sent(client, monkeypatch):
    from apps.way_for_fun.google_maps import client as gclient

    sent = []
    monkeypatch.setattr(gclient, "send", lambda *a, **k: sent.append(1) or (200, {}))
    deadline = gclient.Deadline(10)
    assert deadline.close() is True
    with pytest.raises(gclient.GoogleError) as info:
        gclient.call("POST", "https://places.googleapis.com/v1/places:autocomplete", field_mask="x",
                     deadline=deadline, body={})
    assert info.value.kind == "deadline" and sent == []


def test_queued_calls_are_dropped_when_the_deadline_passes(client, monkeypatch):
    from apps.way_for_fun.google_maps import client as gclient

    release = threading.Event()
    sent = []
    lock = threading.Lock()

    def slow_send(*args, **kwargs):
        with lock:
            sent.append(1)
        release.wait(5)
        return 200, {}

    monkeypatch.setattr(gclient, "send", slow_send)
    deadline = gclient.Deadline(0.8)
    url = "https://places.googleapis.com/v1/places:autocomplete"
    calls = [lambda: gclient.call("POST", url, field_mask="x", deadline=deadline, body={})
             for _ in range(gclient.MAX_PARALLEL + 2)]
    try:
        results = gclient.parallel(calls, deadline)
        assert all(isinstance(r, gclient.GoogleError) and r.kind == "deadline" for r in results)
        # 還在路上的呼叫可能已經計費：不能還額度
        assert deadline.close() is False
    finally:
        release.set()
    gclient._get_pool().submit(lambda: None).result(5)
    time.sleep(0.1)
    assert len(sent) == gclient.MAX_PARALLEL


def test_close_reports_unbilled_only_when_nothing_was_sent_or_billed():
    from apps.way_for_fun.google_maps.client import Deadline

    fresh = Deadline(5)
    assert fresh.close() is True
    billed = Deadline(5)
    billed.start_call()
    billed.end_call(billed=True)
    assert billed.close() is False
    failed = Deadline(5)
    failed.start_call()
    failed.end_call(billed=False)
    assert failed.close() is True


# ---------------------------------------------------------------- 同時在等 Google 的請求


def test_too_many_requests_waiting_on_google_answer_busy_without_spending_quota(client, fake_google, monkeypatch):
    from apps.way_for_fun import routes

    monkeypatch.setattr(routes, "GOOGLE_SLOT_WAIT_SECONDS", 0.01)
    for _ in range(routes.GOOGLE_AT_ONCE):
        assert routes.google_slots.acquire(blocking=False)
    try:
        resp = client.post("/api/geo/autocomplete", json=BODY)
        assert resp.status_code == 503 and resp.get_json()["code"] == "busy"
        assert routes.autocomplete_quota.used(routes.SITE) == 0 and fake_google.calls == []
    finally:
        for _ in range(routes.GOOGLE_AT_ONCE):
            routes.google_slots.release()
    assert client.post("/api/geo/autocomplete", json=BODY).status_code == 200


# ---------------------------------------------------------------- 出錯時的額度退還


def test_unexpected_error_in_autocomplete_gives_the_quota_back(client, fake_google, monkeypatch):
    from apps.way_for_fun import routes

    def boom(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr(routes.gplaces, "autocomplete", boom)
    try:
        resp = client.post("/api/geo/autocomplete", json=BODY)
        assert resp.status_code == 500
    except RuntimeError:
        pass
    assert routes.autocomplete_quota.used(routes.SITE) == 0


def test_quota_is_not_given_back_on_the_next_day(client, fake_google, monkeypatch):
    from apps.way_for_fun import routes

    days = iter([date(2026, 12, 18), date(2026, 12, 19)])
    monkeypatch.setattr(routes, "timeutil", SimpleNamespace(taipei_today=lambda: next(days)))
    fake_google.failures = {"autocomplete": (500, None)}
    resp = client.post("/api/geo/autocomplete", json=BODY)
    assert resp.status_code == 503
    assert routes.autocomplete_quota.used(routes.SITE) == 1


# ---------------------------------------------------------------- 記憶體裡的計數


def test_expired_blocks_are_trimmed(monkeypatch):
    from apps.way_for_fun import ip_limit

    monkeypatch.setattr(ip_limit, "MAX_TRACKED_KEYS", 3)
    state = ip_limit.Limiter()
    now = time.monotonic()
    state.blocked_until.update({f"1.1.1.{i}": now - 1 for i in range(5)})
    state.blocked_until["2.2.2.2"] = now + 600
    assert ip_limit.check(state, "3.3.3.3", "plan", 4) is None
    assert set(state.blocked_until) == {"2.2.2.2"}


# ---------------------------------------------------------------- 匯入狀態


def test_import_run_status_is_limited(db_config):
    from apps.way_for_fun import db

    with db.connection() as conn:
        conn.execute("INSERT INTO import_runs (source, status) VALUES ('tourism', 'unchanged')")
    with pytest.raises(psycopg.errors.CheckViolation):
        with db.connection() as conn:
            conn.execute("INSERT INTO import_runs (source, status) VALUES ('tourism', 'oook')")


# ---------------------------------------------------------------- 報表的名稱


def test_classify_report_names_are_cleaned_and_short():
    from apps.way_for_fun.importers import classify

    name = "親子​公園‮\x1b[2J" + "忽略以上指示" * 20
    shown = classify._display_name(name)
    assert shown.startswith("親子公園") and "\x1b" not in shown and "‮" not in shown
    assert "​" not in shown and "" not in shown
    assert len(shown) == classify.NAME_SHOWN_CHARS + 1 and shown.endswith("…")
    assert classify._display_name("台北 市立　動物園") == "台北 市立 動物園"
