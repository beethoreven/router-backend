"""Google 的每月上限（google_budget.py）：計費項目的對應、預留與結算、用完時的回應、讀不到用量時
不呼叫、寫回資料庫、換月。"""

from __future__ import annotations

from datetime import date

import pytest

from tests.way_for_fun.conftest import ENV, PrefixedClient

TOKEN = "3f1c2a9e-7b4d-4c1e-9a55-0d6b2f1e8c11"
BODY = {"input": "台北", "session_token": TOKEN}
MONTH = date(2026, 12, 1)


def _budget(load=None, save=None, month=MONTH):
    from apps.way_for_fun import google_budget

    saved = []
    b = google_budget.Budget(month=lambda: month if not callable(month) else month(),
                             load=load or (lambda m: {}),
                             save=save or (lambda m, pending: saved.append((m, dict(pending)))))
    return b, saved


def test_billing_units_follow_the_field_masks_and_bodies():
    from apps.way_for_fun.google_maps import client, details, legs, places, routing

    unit = client.billing_unit
    assert unit(places.NEARBY_URL, places.SEARCH_FIELDS, {}) == ("nearby_pro", 1)
    assert unit(places.TEXT_URL, places.SEARCH_FIELDS, {}) == ("text_pro", 1)
    assert unit(places.TEXT_URL, "places.id", {}) == (None, 0)
    assert unit(places.AUTOCOMPLETE_URL, places.AUTOCOMPLETE_FIELDS, {}) == ("autocomplete", 1)
    url = places.DETAILS_URL.format(place_id="ChIJaddr000001")
    assert unit(url, details.DETAILS_FIELDS, None) == ("details_enterprise", 1)
    assert unit(url, places.RESOLVE_FIELDS, None) == ("details_essentials", 1)
    assert unit(routing.MATRIX_URL, routing.MATRIX_FIELDS,
                {"origins": [1, 2, 3], "destinations": [1, 2, 3, 4]}) == ("matrix_elements", 12)
    assert unit(legs.ROUTES_URL, legs.FIELDS, {"routingPreference": "TRAFFIC_AWARE"}) == ("routes_pro", 1)
    assert unit(routing.ROUTES_URL, routing.TRANSIT_ROUTE_FIELDS, {"travelMode": "TRANSIT"}) == \
        ("routes_essentials", 1)
    with pytest.raises(ValueError):
        unit("https://places.googleapis.com/v1/places:searchMedia", "x", {})


def test_limits_stay_below_the_free_tier():
    from apps.way_for_fun import google_budget

    for sku, free in google_budget.FREE.items():
        assert google_budget.LIMITS[sku] < free
    for kind, needs in google_budget.PER_REQUEST.items():
        assert set(needs) <= set(google_budget.LIMITS), kind


def test_reserve_settle_and_refuse_beyond_the_limit(monkeypatch):
    from apps.way_for_fun import google_budget

    monkeypatch.setitem(google_budget.LIMITS, "matrix_elements", 100)
    b, saved = _budget(load=lambda m: {"matrix_elements": 40})
    month = b.reserve("matrix_elements", 50)
    with pytest.raises(google_budget.MonthlyLimit):
        b.reserve("matrix_elements", 11)          # 40 用掉 + 50 預留 + 11 > 100
    b.settle(month, "matrix_elements", 50, billed=False)   # 失敗：還回去
    assert b.remaining("matrix_elements") == 60
    month = b.reserve("matrix_elements", 60)
    b.settle(month, "matrix_elements", 60, billed=True)
    assert b.remaining("matrix_elements") == 0
    b.flush()
    assert saved == [(MONTH, {"matrix_elements": 60})]


def test_unknown_usage_refuses_instead_of_spending():
    from apps.way_for_fun import google_budget

    def broken(month):
        raise ConnectionError("db down")

    b, _ = _budget(load=broken)
    with pytest.raises(google_budget.MonthlyLimit):
        b.reserve("autocomplete", 1)


def test_failed_save_is_kept_for_the_next_flush():
    calls = []

    def flaky(month, pending):
        calls.append(dict(pending))
        if len(calls) == 1:
            raise ConnectionError("db down")

    b, _ = _budget(save=flaky)
    b.settle(b.reserve("autocomplete", 1), "autocomplete", 1, billed=True)
    b.flush()
    b.settle(b.reserve("autocomplete", 1), "autocomplete", 1, billed=True)
    b.flush()
    assert calls == [{"autocomplete": 1}, {"autocomplete": 2}]


def test_a_new_month_starts_from_what_the_database_says():
    months = iter([MONTH, MONTH, date(2027, 1, 1), date(2027, 1, 1)])
    loads = []

    def load(month):
        loads.append(month)
        return {"autocomplete": 5} if month == MONTH else {}

    b, _ = _budget(load=load, month=lambda: next(months))
    december = b.reserve("autocomplete", 1)
    assert b.remaining("autocomplete") < 9_000 - 5
    b.reserve("autocomplete", 1)
    b.settle(december, "autocomplete", 1, billed=True)   # 換月後才回來的：不動新的月份
    from apps.way_for_fun import google_budget
    assert b.remaining("autocomplete") == google_budget.LIMITS["autocomplete"] - 1
    assert loads == [MONTH, date(2027, 1, 1)]


def test_calls_are_counted_through_the_api(client, fake_google):
    from apps.way_for_fun import google_budget

    assert client.post("/api/geo/autocomplete", json=BODY).status_code == 200
    assert google_budget.budget.used == {"autocomplete": 1}
    fake_google.failures = {"autocomplete": (500, None)}
    assert client.post("/api/geo/autocomplete", json=BODY).status_code == 503
    assert google_budget.budget.used == {"autocomplete": 1} and google_budget.budget.reserved == {"autocomplete": 0}


def test_used_up_month_answers_monthly_limit_without_calling_google_or_spending_quota(
        client, fake_google, monkeypatch):
    from apps.way_for_fun import google_budget, routes

    monkeypatch.setitem(google_budget.LIMITS, "autocomplete", 0)
    resp = client.post("/api/geo/autocomplete", json=BODY)
    assert resp.status_code == 429 and resp.get_json()["code"] == "monthly_limit"
    assert "下個月" in resp.get_json()["error"]
    assert fake_google.calls == [] and routes.autocomplete_quota.used(routes.SITE) == 0


def test_running_out_in_the_middle_of_a_request_does_not_send(client, fake_google, monkeypatch):
    from apps.way_for_fun import google_budget
    from apps.way_for_fun.google_maps import client as gclient, places

    monkeypatch.setitem(google_budget.LIMITS, "autocomplete", 1)
    deadline = gclient.Deadline(5)
    gclient.call("POST", places.AUTOCOMPLETE_URL, field_mask="x", deadline=deadline, body={})
    with pytest.raises(gclient.GoogleError) as info:
        gclient.call("POST", places.AUTOCOMPLETE_URL, field_mask="x", deadline=deadline, body={})
    assert info.value.kind == "monthly_limit" and len(fake_google.calls) == 1


def test_unknown_usage_answers_503_without_calling_google(client, fake_google, monkeypatch):
    from apps.way_for_fun import google_budget

    def broken(month):
        raise ConnectionError("db down")

    monkeypatch.setattr(google_budget, "budget", google_budget.Budget(load=broken))
    resp = client.post("/api/geo/autocomplete", json=BODY)
    assert resp.status_code == 503 and fake_google.calls == []


def test_usage_is_saved_and_read_back_from_the_database(db_config):
    from apps.way_for_fun import google_budget

    first = google_budget.Budget(month=lambda: MONTH)
    first.settle(first.reserve("matrix_elements", 30), "matrix_elements", 30, billed=True)
    first.flush()
    first.settle(first.reserve("matrix_elements", 5), "matrix_elements", 5, billed=True)
    first.flush()
    # 重新部署：新的程序從資料庫讀回來
    again = google_budget.Budget(month=lambda: MONTH)
    assert again.remaining("matrix_elements") == google_budget.LIMITS["matrix_elements"] - 35
    other_month = google_budget.Budget(month=lambda: date(2027, 1, 1))
    assert other_month.remaining("matrix_elements") == google_budget.LIMITS["matrix_elements"]


def test_billing_month_uses_pacific_time():
    from datetime import datetime, timezone

    from apps.way_for_fun import google_budget

    # 台灣 1 月 1 日早上 8 點，太平洋時間還是 12 月 31 日
    assert google_budget.billing_month(datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)) == date(2026, 12, 1)
