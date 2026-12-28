"""Margin plan phase M4: the paper broker keeps the margin breakdown, not only its sum."""

from decimal import Decimal as D

import pytest

from broker.finflock.model_margin import ModelMargin
from gateway_service.models import PaperAccount, PaperPosition

from .conftest import NIFTY_CE, NIFTY_CE_HEDGE, NIFTY_INDEX, order, row_for

pytestmark = pytest.mark.django_db


def account():
    return PaperAccount.objects.get(account_id="FFP-AB1234")


def tick(executor, market, clock, inst, *args, ms=300, **kwargs):
    clock.advance(milliseconds=ms)
    quote = market.set_quote(inst, *args, **kwargs)
    executor.on_market_update({inst.token: quote})
    return quote


def kite_basket(legs):
    shorts = sum(q for _inst, side, q, _p in legs if side == "SELL")
    return {"final": {"span": str(shorts * 700), "exposure": str(shorts * 250), "additional": str(shorts * 50),
                      "option_premium": "0", "total": str(shorts * 1000)}}


def sell_one_lot(ex, market, clock):
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    ex.place(order(NIFTY_CE, "SELL", 75, "LMT", limit=100))
    tick(ex, market, clock, NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])


# --------------------------------------------------------------------- breakdown
def test_kite_breakdown_is_kept_and_served_and_the_sum_is_unchanged(make_executor, market, clock):
    market.basket = kite_basket
    ex = make_executor()
    sell_one_lot(ex, market, clock)
    acct = account()
    assert acct.position_margin == D("75000")  # span + exposure + additional, as before
    assert acct.margin_breakdown == {"source": "kite", "span": "52500.00", "exposure": "18750.00",
                                     "additional": "3750.00", "mis": "0.00", "total": "75000.00",
                                     "at": clock().isoformat()}
    view = ex.account_view()
    assert view["margin_source"] == "kite"
    assert view["margin_breakdown"] == acct.margin_breakdown
    assert D(view["margin_used"]) == D("75000")


def test_no_fno_position_gives_a_zero_breakdown(make_executor, market, clock):
    ex = make_executor()
    ex.refresh_position_margin(force=True)
    breakdown = account().margin_breakdown
    assert breakdown["source"] == "none" and breakdown["total"] == "0.00"
    assert (breakdown["span"], breakdown["exposure"], breakdown["additional"]) == ("0.00", "0.00", "0.00")


def test_breakdown_is_empty_before_the_first_refresh(make_executor):
    ex = make_executor()
    assert ex.account_view()["margin_breakdown"] == {}


# ----------------------------------------------- model instead of the 15 % fallback (D4)
def model_total(ex, market, clock, legs):
    return ModelMargin(market, ex.charges, clock=clock).basket(legs)


def test_without_kite_the_position_margin_comes_from_the_model_with_its_parts(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(NIFTY_INDEX, 26000, close=25900)
    sell_one_lot(ex, market, clock)
    want = model_total(ex, market, clock, [(row_for(NIFTY_CE), NIFTY_CE, D(-75), None)])
    acct = account()
    assert acct.margin_source == "model"
    assert acct.position_margin == want["total"]
    breakdown = acct.margin_breakdown
    assert (breakdown["span"], breakdown["exposure"], breakdown["additional"]) == (
        f"{want['span']:.2f}", f"{want['exposure']:.2f}", f"{want['additional']:.2f}")
    assert breakdown["exposure"] == "38850.00"  # 2 % x previous close 25,900 x 75


def test_model_prices_a_position_from_its_stored_mark_when_no_quote_is_held(make_executor, market, clock):
    ex = make_executor()
    sell_one_lot(ex, market, clock)
    PaperPosition.objects.filter(conid=NIFTY_CE.conid).update(last_price=D("90"))
    market.quotes.pop(NIFTY_CE.token)  # a restart: the quote book is empty, Kite is down
    ex._margin_cache.clear()
    ex.refresh_position_margin(force=True)
    want = model_total(ex, market, clock, [(row_for(NIFTY_CE), NIFTY_CE, D(-75), D("90"))])
    assert account().margin_source == "model" and account().position_margin == want["total"]


def test_hedged_spread_without_kite_is_margined_by_the_model_not_the_strike_gap(make_executor, market, clock):
    ex = make_executor()
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_CE, 100)
    market.set_quote(NIFTY_CE_HEDGE, 20)
    legs = {NIFTY_CE.conid: (row_for(NIFTY_CE), NIFTY_CE, D(-75)),
            NIFTY_CE_HEDGE.conid: (row_for(NIFTY_CE_HEDGE), NIFTY_CE_HEDGE, D(75))}
    total, source = ex._risk_margin(legs)
    want = model_total(ex, market, clock, [(row_for(NIFTY_CE), NIFTY_CE, D(-75), None),
                                           (row_for(NIFTY_CE_HEDGE), NIFTY_CE_HEDGE, D(75), None)])
    assert source == "model" and total == want["total"]


def test_when_the_model_cannot_price_a_leg_the_old_rule_is_the_last_resort(make_executor, market, clock):
    ex = make_executor()
    market.underlying_prices[NIFTY_INDEX.conid] = 26000  # no option quote, no stored mark
    total, source = ex._risk_margin({NIFTY_CE.conid: (row_for(NIFTY_CE), NIFTY_CE, D(-75))})
    assert source == "fallback" and total == D("0.15") * 26000 * 75
    parts = ex._risk_margin_parts({NIFTY_CE.conid: (row_for(NIFTY_CE), NIFTY_CE, D(-75))})
    assert parts["span"] is None and parts["exposure"] is None


def test_kite_answer_still_wins_over_the_model(make_executor, market, clock):
    market.basket = kite_basket
    ex = make_executor()
    market.set_quote(NIFTY_INDEX, 26000, close=25900)
    sell_one_lot(ex, market, clock)
    assert account().margin_source == "kite" and account().position_margin == D("75000")


def test_what_if_without_kite_says_the_margin_is_a_model_estimate(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(NIFTY_INDEX, 26000, close=25900)
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_CE, 100)
    result = ex.what_if([(NIFTY_CE, row_for(NIFTY_CE), "SELL", 75, D("100"))])
    assert result["margin_source"] == "model"
    assert "model estimate" in result["warning"]
