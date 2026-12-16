"""Phase 2 regression tests: funds, margin, settlement, charges (audit B2, B3, B5, B8, B10, S1)."""
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from broker.finflock.charges import ChargesCalculator
from gateway_service.models import PaperFill

from .conftest import EXPIRY, NIFTY_CE, NIFTY_CE_HEDGE, NIFTY_FUT, NIFTY_INDEX, order, row_for

pytestmark = pytest.mark.django_db


def summary(ex):
    rows, _ = ex._summary(ex._account(lock=False))
    return {r["tag"]: r["value"] for r in rows}


def fill(ex, market, clock, inst, side, qty, ltp):
    book = dict(bids=[(D(ltp) - D("0.05"), 100000)], asks=[(D(ltp) + D("0.05"), 100000)])
    market.set_quote(inst, ltp, **book)
    ex.place(order(inst, side, qty))
    clock.advance(seconds=1)
    market.set_quote(inst, ltp, **book)
    ex.on_market_update({inst.token: market.quotes[inst.token]})


def test_b10_deposit_is_not_daily_pnl(make_executor):
    ex = make_executor()
    ex.periodic()
    assert summary(ex)["DailyPnL"] == "0.00"
    ex.add_capital(D("500000"))
    assert summary(ex)["DailyPnL"] == "0.00"


def test_b10_withdrawal_is_not_daily_pnl(make_executor):
    ex = make_executor()
    ex.periodic()
    ex.add_capital(D("-200000"))
    assert summary(ex)["DailyPnL"] == "0.00"


def test_b2_future_loss_reduces_available_funds_and_buying_power(make_executor, market, clock):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "100000", "exposure": "20000", "additional": "0"}}
    fill(ex, market, clock, NIFTY_FUT, "BUY", 750, "26000")
    before = summary(ex)
    market.set_quote(NIFTY_FUT, "25000", bids=[("24999.9", 750)], asks=[("25000.1", 750)])
    ex.update_marks()
    after = summary(ex)
    loss = D("750000")  # 1000 points x 750
    assert D(before["AvailableFunds"]) - D(after["AvailableFunds"]) == loss
    assert D(before["BuyingPower"]) - D(after["BuyingPower"]) == loss


def test_b2_future_gain_does_not_raise_available_funds(make_executor, market, clock):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "100000", "exposure": "20000", "additional": "0"}}
    fill(ex, market, clock, NIFTY_FUT, "BUY", 750, "26000")
    market.set_quote(NIFTY_FUT, "26500", bids=[("26499.9", 750)], asks=[("26500.1", 750)])
    ex.update_marks()
    account = ex._account(lock=False)
    assert D(summary(ex)["AvailableFunds"]) == account.cash - account.position_margin  # the gain adds nothing


def test_b2_short_option_loss_reduces_available_funds(make_executor, market, clock):
    ex = make_executor()
    market.basket = None
    market.underlying_prices[NIFTY_INDEX.conid] = "26000"
    fill(ex, market, clock, NIFTY_CE, "SELL", 75, "100")
    ex.refresh_position_margin(force=True)
    before = summary(ex)
    market.set_quote(NIFTY_CE, "400", bids=[("399.95", 750)], asks=[("400.05", 750)])
    ex.update_marks()
    assert D(before["AvailableFunds"]) - D(summary(ex)["AvailableFunds"]) == D("22500")  # 300 x 75


def test_b2_long_option_loss_is_not_charged_twice(make_executor, market, clock):
    """The premium already left cash when the option was bought."""
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "0", "exposure": "0", "additional": "0"}}
    fill(ex, market, clock, NIFTY_CE, "BUY", 75, "100")
    before = summary(ex)
    market.set_quote(NIFTY_CE, "40", bids=[("39.95", 750)], asks=[("40.05", 750)])
    ex.update_marks()
    assert summary(ex)["AvailableFunds"] == before["AvailableFunds"]


def test_b5_what_if_without_a_quote_says_margin_unknown(make_executor, market):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "0", "exposure": "0", "additional": "0"}}
    result = ex.what_if([(NIFTY_CE, row_for(NIFTY_CE), "BUY", 75, None)])
    assert result["init_margin_change"] is None
    assert "unknown" in result["warning"].lower()


def test_b5_what_if_with_a_price_still_returns_a_number(make_executor, market):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "0", "exposure": "0", "additional": "0"}}
    result = ex.what_if([(NIFTY_CE, row_for(NIFTY_CE), "BUY", 75, D("100"))])
    assert result["init_margin_change"] == 7500.0


def test_b8_fallback_margin_caps_a_spread_at_its_max_loss(make_executor, market):
    ex = make_executor()
    market.basket = None
    market.underlying_prices[NIFTY_INDEX.conid] = "26000"
    short = {NIFTY_CE.conid: (row_for(NIFTY_CE), NIFTY_CE, D(-75))}
    naked, _ = ex._risk_margin(short)
    spread, source = ex._risk_margin({**short, NIFTY_CE_HEDGE.conid: (row_for(NIFTY_CE_HEDGE), NIFTY_CE_HEDGE, D(75))})
    assert source == "fallback"
    assert naked == D("292500")
    assert spread == D("37500")  # (26500 - 26000) x 75


def test_b8_fallback_margin_long_only_and_partial_hedge(make_executor, market):
    ex = make_executor()
    market.basket = None
    market.underlying_prices[NIFTY_INDEX.conid] = "26000"
    long_only, _ = ex._risk_margin({NIFTY_CE_HEDGE.conid: (row_for(NIFTY_CE_HEDGE), NIFTY_CE_HEDGE, D(75))})
    assert long_only == D("0")
    # short 150, hedge 75: 75 capped at 37,500, the other 75 stays naked at 292,500 (15% x 26000 x 75)
    partial, _ = ex._risk_margin({NIFTY_CE.conid: (row_for(NIFTY_CE), NIFTY_CE, D(-150)),
                                  NIFTY_CE_HEDGE.conid: (row_for(NIFTY_CE_HEDGE), NIFTY_CE_HEDGE, D(75))})
    assert partial == D("37500") + D("292500")


def test_b3_missed_expiry_settles_at_the_expiry_day_close(make_executor, market, clock):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "50000", "exposure": "10000", "additional": "0"}}
    fill(ex, market, clock, NIFTY_CE, "BUY", 75, "100")
    clock.now = datetime(2026, 12, 31, 5, 0, tzinfo=timezone.utc)  # worker back two days late
    market.underlying_prices[NIFTY_INDEX.conid] = "26400"
    market.closes[(NIFTY_INDEX.conid, EXPIRY)] = "26100"
    ex.periodic()
    settled = PaperFill.objects.get(kind="EXPIRY")
    assert settled.price == D("100")
    assert settled.executed_at == datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)  # 15:30 IST on expiry day


def test_b3_missed_expiry_waits_when_the_official_close_is_missing(make_executor, market, clock):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "50000", "exposure": "10000", "additional": "0"}}
    fill(ex, market, clock, NIFTY_CE, "BUY", 75, "100")
    clock.now = datetime(2026, 12, 31, 5, 0, tzinfo=timezone.utc)
    market.underlying_prices[NIFTY_INDEX.conid] = "26400"   # a later price must not be used
    ex.periodic()
    assert not PaperFill.objects.filter(kind="EXPIRY").exists()


def test_s2_expiry_day_prefers_the_official_close_over_the_last_tick(make_executor, market, clock):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "50000", "exposure": "10000", "additional": "0"}}
    fill(ex, market, clock, NIFTY_CE, "BUY", 75, "100")
    clock.now = datetime(2026, 12, 29, 10, 1, tzinfo=timezone.utc)  # 15:31 IST
    market.underlying_prices[NIFTY_INDEX.conid] = "26100"
    market.closes[(NIFTY_INDEX.conid, EXPIRY)] = "26150"
    ex.periodic()
    assert PaperFill.objects.get(kind="EXPIRY").price == D("150")


def test_s1_futures_sell_stt_is_0_05_percent():
    c = ChargesCalculator().compute("FUT", "SELL", D("26000"), D("65"))
    assert c["stt"] == D("845.00")  # 0.05% of 16,90,000


def test_s1_option_exercise_stt_is_0_15_percent():
    c = ChargesCalculator().compute("OPT", "SELL", D("100"), D("65"), exercise=True)
    assert c["stt"] == D("9.75")  # 0.15% of 6,500


def test_b2_closing_a_losing_position_is_still_accepted(make_executor, market, clock):
    """Available funds can go negative after a big loss; exits must not be rejected for it."""
    from gateway_service.models import PaperPosition
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "100000", "exposure": "20000", "additional": "0"}}
    fill(ex, market, clock, NIFTY_FUT, "BUY", 750, "26000")
    market.set_quote(NIFTY_FUT, "20000", bids=[("19999.9", 750)], asks=[("20000.1", 750)])  # loss beyond all cash
    ex.update_marks()
    assert D(summary(ex)["AvailableFunds"]) < 0
    row = ex.place(order(NIFTY_FUT, "SELL", 750))
    assert row["status"] != "Rejected" and not row["error_code"]
    clock.advance(seconds=1)
    market.set_quote(NIFTY_FUT, "20000", bids=[("19999.9", 750)], asks=[("20000.1", 750)])
    ex.on_market_update({NIFTY_FUT.token: market.quotes[NIFTY_FUT.token]})
    assert not PaperPosition.objects.filter(conid=NIFTY_FUT.conid).exclude(quantity=0).exists()
