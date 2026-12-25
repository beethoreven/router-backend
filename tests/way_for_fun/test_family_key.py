"""家人通行碼：會花共用額度的端點只給帶著通行碼的請求用（routes.require_family_key）。"""

from __future__ import annotations

import pytest

from tests.way_for_fun.conftest import ENV, FAMILY_KEY, ORIGIN, PREFIX

GATED = ("/api/recommend", "/api/plan", "/api/geo/autocomplete", "/api/geo/resolve")
WRONG = ("", "Bearer", "Bearer ", f"Bearer {FAMILY_KEY}x", f"Bearer {FAMILY_KEY[:-1]}", FAMILY_KEY,
         f"Basic {FAMILY_KEY}", "Bearer 通行碼")


@pytest.mark.parametrize("path", GATED)
def test_refused_requests_spend_nothing(client, fake_google, monkeypatch, path):
    from apps.way_for_fun import db, routes

    def no_database():
        raise AssertionError("a refused request must not reach the database")

    monkeypatch.setattr(db, "connection", no_database)
    for value in WRONG:
        resp = client.post(path, json={}, headers={"Authorization": value.encode().decode("latin-1")})
        assert resp.status_code == 401 and resp.get_json()["code"] == "family_only", value
    assert not fake_google.calls
    assert not routes.ip_limiter.hits and not routes.site_limiter.hits and not routes.ip_limiter.daily
    assert all(q.used(routes.SITE) == 0 for q in routes.QUOTAS.values())


def test_every_endpoint_needs_the_key_unless_it_is_listed_as_open(make_service):
    """新增端點時忘了想要不要保護，這裡會擋：沒列在 OPEN_ENDPOINTS 的，沒帶通行碼一律 401。"""
    from apps.way_for_fun import routes

    service = make_service()
    client = service.test_client()
    app = service.extensions["router.mounts"][PREFIX].load()
    checked = 0
    for rule in app.url_map.iter_rules():
        if rule.endpoint in routes.OPEN_ENDPOINTS:
            continue
        path = PREFIX + rule.rule.replace("<path:filename>", "x")
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            assert client.open(path, method=method).status_code == 401, (method, path)
            checked += 1
    assert checked >= len(GATED)


def test_open_endpoints_and_preflights_need_no_key(make_service):
    client = make_service().test_client()
    assert client.get(f"{PREFIX}/api/meta").status_code == 200
    assert client.get(f"{PREFIX}/ready").get_json()["missing"] == []
    preflight = client.options(f"{PREFIX}/api/plan", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type"})
    assert preflight.status_code == 200
    assert "authorization" in preflight.headers["Access-Control-Allow-Headers"].lower()


@pytest.mark.parametrize("key, name", [
    ("", "WAY_FOR_FUN__FAMILY_KEY"),
    ("short-key", "WAY_FOR_FUN__FAMILY_KEY (at least 32 characters)"),
])
def test_a_missing_or_short_key_closes_the_app_instead_of_opening_it(make_service, key, name):
    client = make_service(dict(ENV, WAY_FOR_FUN__FAMILY_KEY=key)).test_client()
    assert client.get(f"{PREFIX}/ready").get_json()["missing"] == [name]
    for value in ("Bearer ", f"Bearer {key}"):
        resp = client.post(f"{PREFIX}/api/plan", json={}, headers={"Authorization": value})
        assert resp.status_code == 503 and resp.get_json()["code"] == "not_configured"
