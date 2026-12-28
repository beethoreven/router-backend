"""資料來源快取的小狀態，以及「今天」一律用台北時間。"""

from datetime import date
import traceback

import pytest

from apps.mama_stocker import app as backend
from apps.mama_stocker.stock_utils import sources

clock_today = date(2026, 11, 12)


def test_refresh_ahead_restores_outer_state_when_nested():
    with sources.refresh_ahead():
        with sources.refresh_ahead():
            pass
        assert sources._ahead.on is True
    assert sources._ahead.on is False


def test_cooldown_reraise_does_not_grow_traceback(monkeypatch):
    key = ("test", "cooldown")
    monkeypatch.setattr(sources, "_failed", {})

    def load():
        raise ValueError("掛了")

    depths = []
    for _ in range(4):
        with pytest.raises(ValueError) as info:
            sources._cached(key, 3600, load)
        depths.append(len(traceback.extract_tb(info.value.__traceback__)))
    sources._locks.pop(key, None)
    sources._last.pop(key, None)
    # 第一次是真的去抓（堆疊比較深），之後三次都是冷卻期間直接拋，深度要一樣。
    assert len(set(depths[1:])) == 1


class _EmptyPage:
    content = b"<table></table>"

    def raise_for_status(self):
        pass


def test_new_year_in_taipei_while_server_is_still_in_last_year(at, monkeypatch):
    """台北元旦 03:00 = UTC 12/31 19:00。今年的表是空的是正常，去年的空表才是壞了。"""
    at(2027, 1, 1, 3, 0)
    monkeypatch.setattr(sources.requests, "post", lambda *a, **k: _EmptyPage())
    monkeypatch.setattr(sources, "_cache", {})
    monkeypatch.setattr(sources, "_failed", {})
    assert sources.mops_dividends("tse", 2027) == {}
    with pytest.raises(ValueError):
        sources.mops_dividends("tse", 2026)


def _mis(z="2400.0"):
    return {"msgArray": [{"d": "20261112", "z": z, "y": "2395.0"}]}


def test_realtime_is_fetched_once_per_quote_ttl(monkeypatch):
    """同一支股票被好幾個人同時問，只打一次證交所；過了 _QUOTE_TTL 才再打。"""
    asked = []
    monkeypatch.setattr(sources, "_get_json", lambda url, **p: asked.append(p["ex_ch"]) or _mis())
    now = [1_800_000_000.0]
    monkeypatch.setattr(sources.time, "time", lambda: now[0])
    first = sources.realtime("tse", "2330")
    assert first["last"] == 2400.0
    assert sources.realtime("tse", "2330") == first
    sources.realtime("tse", "2317")          # 別支股票各算各的
    assert asked == ["tse_2330.tw", "tse_2317.tw"]
    now[0] += sources._QUOTE_TTL
    sources.realtime("tse", "2330")
    assert asked == ["tse_2330.tw", "tse_2317.tw", "tse_2330.tw"]


def test_realtime_failure_is_not_retried_within_retry_after(monkeypatch):
    """證交所不回的時候，不要每一則訊息都再打一次（打太兇會被擋 IP）。"""
    tries = []

    def down(url, **params):
        tries.append(1)
        raise ConnectionError("Remote end closed connection without response")
    monkeypatch.setattr(sources, "_get_json", down)
    for _ in range(3):
        with pytest.raises(ConnectionError):
            sources.realtime("tse", "2330")
    # 第一次問：打一次、重試一次。之後 _RETRY_AFTER 之內直接回失敗。
    assert len(tries) == 2


def test_warm_up_uses_taipei_year(at, monkeypatch):
    at(2027, 1, 1, 3, 0)
    asked = []
    for name in ("twse_quotes", "tpex_quotes", "twse_yields", "tpex_yields",
                 "tpex_upcoming_dividends"):
        monkeypatch.setattr(sources, name, lambda: {})
    monkeypatch.setattr(sources, "mops_dividends", lambda m, y: asked.append(y) or {})
    monkeypatch.setattr(sources, "tpex_past_dividends", lambda today: asked.append(today) or {})
    backend._warm_up()
    years = sorted(y for y in asked if isinstance(y, int))
    assert years == [2026, 2026, 2027, 2027]
    assert [str(d) for d in asked if not isinstance(d, int)] == ["2027-01-01"]


# ── 官方回的不是資料：當作失敗，不當成「沒有」────────────────────────

class _Page:
    def __init__(self, text):
        self.content = text.encode()

    def raise_for_status(self):
        pass


def _mops(*rows):
    cells = "".join("<tr>" + "".join(f"<td>&nbsp;{c}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table>{cells}</table>"


def _mops_row(code, common, preferred, ex="115/12/09", pay="116/01/07"):
    return [code, "某公司", "", "", "0", "0", "", common, "0.0", preferred, ex, pay]


def test_mops_counts_only_the_common_shares_cash(at, monkeypatch):
    """普通股與特別股寫在同一列：普通股不能把特別股的現金加進去，特別股自己的那一列才算。"""
    at(2026, 11, 12)
    monkeypatch.setattr(sources.requests, "post", lambda *a, **k: _Page(_mops(
        _mops_row("9971", "1.25", "1.40"), _mops_row("9971", "0.0", "2.00", ex="115/11/20"),
        _mops_row("9971A", "0.0", "1.40"), _mops_row("9971Z1", "0.0", "0.65"))))
    got = sources.mops_dividends("tse", 2026)
    assert {code: [p["cash"] for p in payouts] for code, payouts in got.items()} == {
        "9971": [1.25], "9971A": [1.4], "9971Z1": [0.65]}


@pytest.mark.parametrize("page, ok", [
    ("<html><center><h3>查詢無資料！</h3></center></html>", True),
    ("<html><center><h3>查詢過於頻繁，請稍後再試！</h3></center></html>", False),
    ("<html><table><tr><td>查詢過於頻繁</td></tr></table></html>", False),
    ("THE PAGE CANNOT BE ACCESSED!", False),
    (_mops(_mops_row("9971", "1.25", "0", ex="2026-12-09")), False),        # 日期換了寫法
    (_mops(_mops_row("9971", "0", "0", ex="", pay="")), True),              # 只有配股，沒有配現金
])
def test_this_years_mops_page_without_any_payout(at, monkeypatch, page, ok):
    at(2026, 1, 5)
    monkeypatch.setattr(sources.requests, "post", lambda *a, **k: _Page(page))
    if ok:
        assert sources.mops_dividends("tse", 2026) == {}
    else:
        with pytest.raises(ValueError):
            sources.mops_dividends("tse", 2026)


GOOD_ROW = {"Date": "1151112", "Code": "2330", "Name": "台積電", "ClosingPrice": "2,390.00", "DividendYield": "0.9"}


def test_one_broken_row_does_not_lose_the_table(monkeypatch):
    rows = [{}, {**GOOD_ROW, "Code": None, "Name": None}, {"Code": "1102"}, GOOD_ROW]
    monkeypatch.setattr(sources, "_get_json", lambda url, **p: rows)
    assert list(sources.twse_quotes()) == ["2330"]
    assert sources.twse_yields() == {"2330": 0.9}


@pytest.mark.parametrize("load, answer", [
    (sources.twse_quotes, []),
    (sources.tpex_quotes, [{"代號": "9982"}]),
    (sources.twse_yields, []),
    (sources.tpex_upcoming_dividends, [{"ExRrightsExDividendDate": "2026/12/09"}]),
    (lambda: sources.twse_etf_dividends("0056", clock_today), {"stat": "查詢過於頻繁"}),
    (lambda: sources.twse_etf_dividends("0056", clock_today),
     {"stat": "OK", "data": [["0056", "高股息", "2026-12-09", "", "", "0.4"]]}),
    (lambda: sources.monthly_prices("tse", "2330", 2022), {"stat": "查詢過於頻繁"}),
    (lambda: sources.monthly_prices("tse", "2330", 2022), {"stat": "OK", "data": [["2022/01", "20.5"]]}),
])
def test_answers_that_are_not_data_are_failures(monkeypatch, load, answer):
    monkeypatch.setattr(sources, "_get_json", lambda url, **p: answer)
    with pytest.raises((IndexError, ValueError)):
        load()


def test_no_data_from_the_exchange_is_not_a_failure(monkeypatch):
    monkeypatch.setattr(sources, "_get_json", lambda url, **p: {"stat": "很抱歉，沒有符合條件的資料!"})
    assert sources.monthly_prices("tse", "2330", 2022) == {}
    assert sources.twse_etf_dividends("00631L", clock_today) == []
    monkeypatch.setattr(sources, "_get_json", lambda url, **p: [])
    assert sources.tpex_upcoming_dividends() == {}
