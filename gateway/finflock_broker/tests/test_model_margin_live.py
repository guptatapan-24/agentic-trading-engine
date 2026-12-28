"""Margin plan phase M4: the margin model on live broker data (quotes, previous close, EWMA sigma)."""

import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from broker.finflock.charges import ChargesCalculator
from broker.finflock.margin_model import Leg, MarketSnapshot, ZerodhaMarginCalculator, ewma_vol
from broker.finflock.model_margin import ModelMargin, ModelUnavailable

from .conftest import EXPIRY, NIFTY_CE, NIFTY_CE_HEDGE, NIFTY_INDEX, NIFTY_PE, row_for


def model(market, clock):
    return ModelMargin(market, ChargesCalculator(), clock=clock)


def leg(inst, qty, price=None):
    return (row_for(inst), inst, D(qty), price)


def priced(market, spot=26000, close=25900):
    market.underlying_prices[NIFTY_INDEX.conid] = spot
    market.set_quote(NIFTY_INDEX, spot, close=close)
    market.set_quote(NIFTY_CE, 100)
    market.set_quote(NIFTY_CE_HEDGE, 20)
    market.set_quote(NIFTY_PE, 90)


def expected(clock, legs, spot, prev_close, sigma=None):
    mkt = MarketSnapshot(now=clock(), spot=spot, prev_close=prev_close, sigma_daily=sigma[0] if sigma else None,
                         sigma_annual=sigma[1] if sigma else None)
    return ZerodhaMarginCalculator().margin(legs, mkt, standalone=False)


def test_short_call_margin_uses_quote_prices_and_the_previous_close(market, clock):
    priced(market)
    result = model(market, clock).basket([leg(NIFTY_CE, -75)])
    want = expected(clock, [Leg("NIFTY", EXPIRY, "CE", 26000, -75, 100.0, lot_size=75)], 26000.0, 25900.0)
    assert result["source"] == "model"
    assert result["exposure"] == D("38850.00")  # 2 % x previous close 25,900 x 75
    assert result["span"] == D(str(round(want.span, 2)))
    assert result["additional"] == D("0.00")
    assert result["total"] == result["span"] + result["exposure"]
    assert result["premium_received"] == D("7500.00") and result["premium_paid"] == D("0.00")
    assert result["market"][0]["prev_close_source"] == "quote"
    assert result["market"][0]["psr_points"] == round(0.093 * 25900, 2)  # no history: the 9.3 % floor


def test_a_hedge_lowers_the_model_margin(market, clock):
    priced(market)
    naked = model(market, clock).basket([leg(NIFTY_CE, -75)])
    spread = model(market, clock).basket([leg(NIFTY_CE, -75), leg(NIFTY_CE_HEDGE, 75)])
    assert spread["total"] < naked["total"]
    assert spread["premium_paid"] == D("1500.00")


def test_previous_close_falls_back_to_daily_closes_then_spot(market, clock):
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_CE, 100)
    market.daily_closes[NIFTY_INDEX.conid] = [25500, 25800]
    result = model(market, clock).basket([leg(NIFTY_CE, -75)])
    assert result["market"][0]["prev_close"] == 25800 and result["market"][0]["prev_close_source"] == "daily_close"
    assert market.daily_close_calls[-1] == (NIFTY_INDEX.conid, date(2026, 11, 30), 260)


def test_no_history_uses_spot_as_the_previous_close(market, clock):
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_CE, 100)
    result = model(market, clock).basket([leg(NIFTY_CE, -75)])
    assert result["market"][0]["prev_close"] == 26000 and result["market"][0]["prev_close_source"] == "spot"
    assert result["exposure"] == D("39000.00")


def test_volatile_history_widens_the_scan_range_past_the_floor(market, clock):
    priced(market)
    closes = [25000 * (1.03 if i % 2 else 0.97) ** (i % 2) for i in range(300)]
    market.daily_closes[NIFTY_INDEX.conid] = closes
    result = model(market, clock).basket([leg(NIFTY_CE, -75)])
    sigma = ewma_vol([float(D(str(c))) for c in closes[-260:]])
    assert result["market"][0]["sigma_daily"] == round(sigma[0], 6)
    assert result["market"][0]["psr_points"] == round(max(0.093, 6 * math.sqrt(2) * sigma[0]) * 25900, 2)
    assert result["market"][0]["psr_points"] > round(0.093 * 25900, 2)
    want = expected(clock, [Leg("NIFTY", EXPIRY, "CE", 26000, -75, 100.0, lot_size=75)], 26000.0, 25900.0,
                    sigma=sigma)
    assert result["span"] == D(str(round(want.span, 2)))


def test_failed_history_is_not_fetched_again_for_ten_minutes(market, clock):
    priced(market)
    market.daily_closes[NIFTY_INDEX.conid] = RuntimeError("kite down")
    engine = model(market, clock)
    engine.basket([leg(NIFTY_CE, -75)])
    engine.basket([leg(NIFTY_CE, -75)])
    assert len(market.daily_close_calls) == 1
    clock.advance(seconds=601)
    engine.basket([leg(NIFTY_CE, -75)])
    assert len(market.daily_close_calls) == 2


def test_a_leg_without_a_price_or_spot_is_refused(market, clock):
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    with pytest.raises(ModelUnavailable):
        model(market, clock).basket([leg(NIFTY_CE, -75)])
    market.underlying_prices.clear()
    market.set_quote(NIFTY_CE, 100)
    with pytest.raises(ModelUnavailable):
        model(market, clock).basket([leg(NIFTY_CE, -75)])


def test_given_leg_prices_win_over_quotes(market, clock):
    priced(market)
    result = model(market, clock).basket([leg(NIFTY_CE, -75, D("120"))])
    assert result["premium_received"] == D("9000.00")


# -------------------------------------------------------------------- plan
def test_plan_adds_the_expiry_day_elm_and_matches_the_notebook_formula(market, clock):
    priced(market)
    plan = model(market, clock).plan([leg(NIFTY_CE, -75), leg(NIFTY_CE_HEDGE, 75)])
    assert plan["anchor"] == "model"
    assert plan["expiry_day_addon"] == D("38850.00")  # 2 % x 25,900 x 75 short units
    assert plan["margin_expiry_day"] == plan["margin_now"] + plan["expiry_day_addon"]
    assert plan["stress_peak"] >= plan["margin_now"]
    calculator = ChargesCalculator()
    opening = (calculator.compute("OPT", "SELL", D("100"), D("75"))["total"]
               + calculator.compute("OPT", "BUY", D("20"), D("75"))["total"])
    hold = plan["stress_peak"] + plan["expiry_day_addon"] + D("1500") - D("7500") + plan["charges_round_trip"]
    entry = plan["entry_cash_hedge_first"] + opening
    assert abs(plan["required_deposit"] - max(entry, hold)) <= D("0.03")
    assert abs(plan["recommended_deposit"] - plan["required_deposit"] * D("1.10")) <= D("0.02")


def test_plan_anchored_to_kite_scales_the_margin_and_the_stress(market, clock):
    priced(market)
    engine = model(market, clock)
    alone = engine.plan([leg(NIFTY_CE, -75)])
    model_blocked = alone["margin_now"]
    anchored = engine.plan([leg(NIFTY_CE, -75)], kite_blocked=model_blocked * 2)
    assert anchored["anchor"] == "kite" and abs(anchored["scale"] - 2.0) < 1e-4
    assert abs(anchored["margin_now"] - model_blocked * 2) <= D("0.02")
    assert abs(anchored["stress_peak"] - alone["stress_peak"] * 2) <= D("0.05")
    assert anchored["expiry_day_addon"] == alone["expiry_day_addon"]  # a fixed NSE rate, not scaled


def test_plan_on_expiry_day_does_not_add_the_elm_twice(market, clock):
    clock.now = datetime(2026, 12, 29, 4, 30, tzinfo=timezone.utc)  # 10:00 IST on the expiry day
    priced(market)
    plan = model(market, clock).plan([leg(NIFTY_CE, -75)])
    margin = model(market, clock).basket([leg(NIFTY_CE, -75)])
    assert margin["additional"] == D("38850.00")  # already in today's margin
    assert plan["expiry_day_addon"] == D("0.00")
    assert plan["margin_expiry_day"] == plan["margin_now"]
