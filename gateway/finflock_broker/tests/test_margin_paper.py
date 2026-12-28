"""Margin plan phase M4: the paper broker keeps the margin breakdown, not only its sum."""

from decimal import Decimal as D

import pytest

from gateway_service.models import PaperAccount

from .conftest import NIFTY_CE, NIFTY_INDEX, order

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
