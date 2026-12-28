"""看懂使用者打的字：全形、名稱沒有中文字、照著格式說明抄、數量大得離譜。"""

import pytest

from apps.mama_stocker.line_utils import commands


def _parse(text):
    return commands.parse(commands.clean(text))


@pytest.mark.parametrize("text, symbol", [
    ("２３３０", {"code": "2330"}),
    ("００６７９ｂ", {"code": "00679B"}),
    ("　台積電　", {"name": "台積電"}),
    ("元大台灣５０", {"name": "元大台灣50"}),
    ("ＴＰＫ－ＫＹ", {"name": "TPK-KY"}),      # 名稱沒有中文字
    ("m31", {"code": "M31"}),                  # 代號或名稱，handler 兩種都找
])
def test_full_width_and_latin_names(text, symbol):
    assert _parse(text) == (commands.PRICE, {"symbol": symbol})


@pytest.mark.parametrize("text", ["！？", "😀", "。", "　", ""])
def test_nothing_to_look_up(text):
    assert _parse(text) == (commands.UNKNOWN, {})


@pytest.mark.parametrize("holding, expected", [
    ("３張", ("shares", 3000)),
    ("1000（價值1千元的台積電）", ("money", 1000)),
    ("500股（零股）", ("shares", 500)),
    (str(10 ** 12), ("money", 10 ** 12)),
])
def test_holdings(holding, expected):
    kind, payload = _parse(f"台積電 配息 {holding}")
    assert (kind, payload["holding"]) == (commands.DIVIDEND, expected)


@pytest.mark.parametrize("holding", ["0", "-3張", "三張", str(10 ** 12 + 1), "1" + "0" * 400, "9" * 400 + "張"])
def test_bad_holdings_get_the_dividend_usage(holding):
    assert _parse(f"台積電 配息 {holding}")[0] == commands.BAD_DIVIDEND
