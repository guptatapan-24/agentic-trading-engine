from decimal import Decimal as D

import pytest

from broker.finflock.charges import ChargesCalculator, charge_segment, load_rates


@pytest.fixture
def calc():
    return ChargesCalculator(load_rates(""))


def test_nifty_option_sell_one_lot(calc):
    # 75 x 100 = 7,500 premium. Brokerage 20 flat; STT 0.15% = 11.25; NSE 0.03503% = 2.62725;
    # SEBI 10/crore = 0.0075; GST 18% x (20 + 2.62725 + 0.0075) = 4.074255; stamp 0 (sell).
    c = calc.compute("OPT", "SELL", D("100"), 75)
    assert c["brokerage"] == D("20.00")
    assert c["stt"] == D("11.25")
    assert c["exchange"] == D("2.63")
    assert c["sebi"] == D("0.01")
    assert c["gst"] == D("4.07")
    assert c["stamp"] == D("0.00")
    assert c["total"] == D("37.96")


def test_nifty_option_buy_one_lot_pays_stamp_not_stt(calc):
    c = calc.compute("OPT", "BUY", D("100"), 75)
    # stamp 0.003% of 7,500 = 0.225 -> 0.23 (half-up)
    assert (c["stt"], c["stamp"], c["brokerage"]) == (D("0.00"), D("0.23"), D("20.00"))
    assert c["total"] == D("20.00") + D("2.63") + D("0.01") + D("4.07") + D("0.23")


def test_equity_intraday_one_lakh_turnover(calc):
    buy = calc.compute("EQ_INTRADAY", "BUY", D("1000"), 100)
    # Brokerage min(20, 30) = 20; NSE 2.97; SEBI 0.10; GST 18% x 23.07 = 4.1526; stamp 0.003% = 3.00.
    assert (buy["brokerage"], buy["stt"], buy["exchange"], buy["sebi"], buy["gst"], buy["stamp"]) == (
        D("20.00"), D("0.00"), D("2.97"), D("0.10"), D("4.15"), D("3.00"))
    assert buy["total"] == D("30.22")
    sell = calc.compute("EQ_INTRADAY", "SELL", D("1000"), 100)
    # STT 0.025% on the sell side = 25.00; no stamp.
    assert (sell["stt"], sell["stamp"], sell["total"]) == (D("25.00"), D("0.00"), D("52.22"))


def test_small_intraday_order_brokerage_is_percentage(calc):
    c = calc.compute("EQ_INTRADAY", "BUY", D("100"), 10)  # 1,000 turnover -> 0.03% = 0.30
    assert c["brokerage"] == D("0.30")


def test_nifty_futures_buy(calc):
    # 75 x 25,000 = 18,75,000. Brokerage capped at 20; NSE 0.00173% = 32.4375; SEBI 1.875;
    # GST 18% x 54.3125 = 9.77625; stamp 0.002% = 37.50; STT none on buy.
    c = calc.compute("FUT", "BUY", D("25000"), 75)
    assert (c["brokerage"], c["exchange"], c["sebi"], c["gst"], c["stamp"], c["stt"]) == (
        D("20.00"), D("32.44"), D("1.88"), D("9.78"), D("37.50"), D("0.00"))
    assert c["total"] == D("101.60")
    sell = calc.compute("FUT", "SELL", D("25000"), 75)
    assert sell["stt"] == D("375.00")  # 0.02% of 18,75,000


def test_equity_delivery_no_brokerage_stt_both_sides(calc):
    c = calc.compute("EQ_DELIVERY", "BUY", D("1500"), 10)  # 15,000
    assert c["brokerage"] == D("0.00") and c["stt"] == D("15.00") and c["stamp"] == D("2.25")


def test_option_brokerage_once_per_order_across_partials(calc):
    first = calc.compute("OPT", "SELL", D("100"), 75)
    second = calc.compute("OPT", "SELL", D("100"), 75, brokerage_already_charged=first["brokerage"])
    assert second["brokerage"] == D("0.00")
    capped = calc.compute("FUT", "BUY", D("25000"), 75, brokerage_already_charged=D("15"))
    assert capped["brokerage"] == D("5.00")


def test_exercise_stt_on_long_itm(calc):
    c = calc.compute("OPT", "SELL", D("40"), 75, exercise=True)  # intrinsic 3,000 -> 0.125% = 3.75
    assert c["stt"] == D("3.75") and c["brokerage"] == 0 and c["total"] == D("3.75")
    short_close = calc.compute("OPT", "BUY", D("40"), 75, exercise=True)
    assert short_close["total"] == 0


def test_charges_json_override():
    calc = ChargesCalculator(load_rates('{"OPT": {"brokerage_flat": 0}, "gst_pct": 0}'))
    c = calc.compute("OPT", "SELL", D("100"), 75)
    assert c["brokerage"] == 0 and c["gst"] == 0 and c["stt"] == D("11.25")


def test_segment_mapping():
    assert charge_segment("EQ", "CNC") == "EQ_DELIVERY"
    assert charge_segment("EQ", "MIS") == "EQ_INTRADAY"
    assert charge_segment("OPT", "NRML") == "OPT"
    assert charge_segment("FUT", "NRML") == "FUT"
