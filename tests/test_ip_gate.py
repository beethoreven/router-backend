"""The daily per-IP limit in front of every app (router/ip_gate.py)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from router.root import build
from router.settings import REQUESTS_PER_IP_PER_DAY, ConfigError, requests_per_ip_per_day
from shared import ip_limit, timeutil

LIMIT = 3


def _from(ip: str, forged: str = "") -> dict:
    """What arrives through Cloudflare and Render: whatever the caller wrote, the real source, two proxies."""
    return {"X-Forwarded-For": f"{forged}{ip}, 172.71.81.179, 10.29.8.12"}


@pytest.fixture
def client():
    return build(environ={"ROUTER_REQUESTS_PER_IP_PER_DAY": str(LIMIT)}).test_client()


def _use_up(client, ip: str) -> None:
    for i in range(LIMIT):
        assert client.get(f"/no-such-page-{i}", headers=_from(ip)).status_code == 404


def test_over_the_limit_every_url_gets_a_bare_429_and_other_ips_are_not_affected(client):
    _use_up(client, "5.5.5.1")
    for url in ("/no-such-page", "/ready", "/way-for-fun/api/meta", "/find-my-family/api/v1/config"):
        resp = client.get(url, headers=_from("5.5.5.1"))
        assert resp.status_code == 429 and resp.data == b"", url
        assert list(resp.headers) == [("Content-Length", "0")], url
    assert client.get("/no-such-page", headers=_from("5.5.5.2")).status_code == 404


def test_a_forged_header_does_not_change_the_counted_ip(client):
    codes = [client.get("/nope", headers=_from("5.5.5.1", forged=f"9.9.9.{i}, ")).status_code for i in range(LIMIT + 1)]
    assert codes == [404] * LIMIT + [429]


def test_the_health_check_is_never_refused_or_counted(client):
    for _ in range(LIMIT + 2):
        assert client.get("/health", headers=_from("5.5.5.1")).status_code == 200
    _use_up(client, "5.5.5.1")
    assert client.get("/health", headers=_from("5.5.5.1")).status_code == 200
    assert client.post("/health", headers=_from("5.5.5.1")).status_code == 429


def test_the_next_taipei_day_starts_from_zero(client, monkeypatch):
    _use_up(client, "5.5.5.1")
    assert client.get("/nope", headers=_from("5.5.5.1")).status_code == 429
    tomorrow = timeutil.now() + timedelta(days=1)
    monkeypatch.setattr(timeutil, "now", lambda: tomorrow)
    assert client.get("/nope", headers=_from("5.5.5.1")).status_code == 404


def test_only_a_webhook_with_a_good_signature_passes_over_the_limit():
    from apps.mama_stocker.line_utils import signature

    client = build(environ={
        "ROUTER_REQUESTS_PER_IP_PER_DAY": str(LIMIT), "MAMA_STOCKER__LINE_CHANNEL_SECRET": "test-secret",
        "MAMA_STOCKER__LINE_CHANNEL_ACCESS_TOKEN": "test-token", "MAMA_STOCKER__START_WARM_UP": "0"}).test_client()
    raw = json.dumps({"events": []}).encode()

    def webhook(secret, **headers):
        return client.post("/mama-stocker/line/webhook", data=raw, headers={
            "X-Line-Signature": signature.sign(raw, secret), **_from("5.5.5.1"), **headers})

    # Verified ones aren't counted, however many there are.
    assert [webhook("test-secret").status_code for _ in range(LIMIT + 2)] == [200] * (LIMIT + 2)
    # Bad signatures are, and past the limit they get the bare 429 instead of the app's 401.
    assert [webhook("wrong").status_code for _ in range(LIMIT)] == [401] * LIMIT
    refused = webhook("wrong")
    assert refused.status_code == 429 and refused.data == b""
    good = webhook("test-secret")
    assert good.status_code == 200 and good.get_json() == {"ok": True}
    # Another path of the same app isn't exempt.
    assert client.get("/mama-stocker/warm", headers=_from("5.5.5.1")).status_code == 429


def test_many_new_ips_do_not_reset_the_heaviest_one(monkeypatch):
    monkeypatch.setattr(ip_limit, "MAX_TRACKED_KEYS", 4)
    state = ip_limit.Limiter()
    for _ in range(3):
        ip_limit.take_daily(state, "5.5.5.1", "requests", 3)
    for i in range(20):
        assert ip_limit.take_daily(state, f"6.6.6.{i}", "requests", 3)
    assert ip_limit.take_daily(state, "5.5.5.1", "requests", 3) is False
    assert len(state.daily) <= 5


def test_the_limit_setting():
    assert requests_per_ip_per_day({}) == REQUESTS_PER_IP_PER_DAY == 10_000
    assert requests_per_ip_per_day({"ROUTER_REQUESTS_PER_IP_PER_DAY": " 500 "}) == 500
    for bad in ("0", "-1", "many", '"500"'):
        with pytest.raises(ConfigError, match="ROUTER_REQUESTS_PER_IP_PER_DAY"):
            build(environ={"ROUTER_REQUESTS_PER_IP_PER_DAY": bad})
