from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from broker.finflock.executor import CANCELLED, FILLED, INACTIVE, PRE_SUBMITTED, SUBMITTED
from gateway_service.models import LedgerEntry, PaperAccount, PaperFill, PaperOrder, PaperPosition

from .conftest import EXPIRY, INFY, NIFTY_CE, NIFTY_CE_HEDGE, NIFTY_FUT, NIFTY_INDEX, NIFTY_PE, order, row_for

pytestmark = pytest.mark.django_db


def ist(day, hour, minute, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=timezone(timedelta(hours=5, minutes=30))).astimezone(timezone.utc)


def account():
    return PaperAccount.objects.get(account_id="FFP-AB1234")


def tick(executor, market, clock, inst, *args, ms=300, **kwargs):
    clock.advance(milliseconds=ms)
    quote = market.set_quote(inst, *args, **kwargs)
    executor.on_market_update({inst.token: quote})
    return quote


# --------------------------------------------------------------- market orders
def test_equity_market_order_walks_depth_then_sweeps_with_slippage(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499.95, 500)], asks=[(1500, 100), (1500.5, 100), (1501, 50)])
    row = ex.place(order(INFY, "BUY", 300))
    assert row["status"] == SUBMITTED and row["remaining_quantity"] == "300"
    # Not eligible before the latency elapses.
    ex.on_market_update({INFY.token: market.quotes[INFY.token]})
    assert PaperOrder.objects.get(internal_id=row["internal_id"]).filled_quantity == 0
    tick(ex, market, clock, INFY, 1500, bids=[(1499.95, 500)], asks=[(1500, 100), (1500.5, 100), (1501, 50)])
    fills = list(PaperFill.objects.order_by("id").values_list("price", "quantity"))
    # 50 beyond the book at the last level + 5 bps, rounded up to the tick: 1501 x 1.0005 = 1501.7505 -> 1501.80.
    assert fills == [(D("1500"), D("100")), (D("1500.5"), D("100")), (D("1501"), D("50")), (D("1501.80"), D("50"))]
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.status == FILLED and stored.blocked_amount == 0
    position = PaperPosition.objects.get(conid=INFY.conid)
    assert position.quantity == 300 and position.product == "CNC"


def test_option_market_order_protection_band_and_ioc_remainder(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(NIFTY_CE, 100, asks=[(100, 75), (100.5, 75), (106, 300)], bids=[(99.5, 75)])
    row = ex.place(order(NIFTY_CE, "BUY", 225))
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.kite_order_type == "LIMIT" and stored.limit_price == D("105.00") and stored.immediate_or_cancel
    tick(ex, market, clock, NIFTY_CE, 100, asks=[(100, 75), (100.5, 75), (106, 300)], bids=[(99.5, 75)])
    stored.refresh_from_db()
    # 106 is beyond the 5 % band (105): the remaining lot is cancelled, not filled.
    assert stored.status == CANCELLED and stored.filled_quantity == 150 and stored.error_code == "FFP_IOC_REMAINDER"
    assert list(PaperFill.objects.values_list("price", flat=True)) == [D("100"), D("100.5")]
    # One executed order pays the flat Rs 20 brokerage once.
    assert sum(D(f.charges["brokerage"]) for f in PaperFill.objects.all()) == D("20.00")


def test_market_order_without_depth_fills_at_ltp_plus_slippage(make_executor, market, clock):
    ex = make_executor(equity_product="MIS")
    market.set_quote(INFY, 1500)
    ex.place(order(INFY, "SELL", 10))
    tick(ex, market, clock, INFY, 1500)
    assert PaperFill.objects.get().price == D("1499.25")  # 1500 x (1 - 5 bps) rounded down to 0.05


# --------------------------------------------------------------- limit orders
def test_resting_limit_needs_trade_through_not_touch_and_partials_are_capped(make_executor, market, clock):
    ex = make_executor()
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    row = ex.place(order(NIFTY_CE, "SELL", 150, "LMT", limit=110))
    tick(ex, market, clock, NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])  # arrival: not marketable
    tick(ex, market, clock, NIFTY_CE, 110, bids=[(110, 600)], asks=[(110.5, 300)])  # touch only
    assert not PaperFill.objects.exists()
    # Through by depth, but only 115 displayed beyond the limit: one lot (75) fills at the limit.
    tick(ex, market, clock, NIFTY_CE, 110, bids=[(110.1, 75), (110.05, 40), (110, 900)], asks=[(110.5, 10)])
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.filled_quantity == 75 and stored.status == SUBMITTED
    assert PaperFill.objects.get().price == D("110")
    tick(ex, market, clock, NIFTY_CE, 111, bids=[(110.2, 300)], asks=[(111, 10)])
    stored.refresh_from_db()
    assert stored.status == FILLED and stored.average_fill_price == D("110")
    assert PaperPosition.objects.get(conid=NIFTY_CE.conid).quantity == -150


def test_marketable_limit_fills_capped_at_limit_and_rests_remainder(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(INFY, 1500, asks=[(1500, 10), (1500.5, 10), (1502, 100)], bids=[(1499, 10)])
    row = ex.place(order(INFY, "BUY", 30, "LMT", limit=1500.5))
    tick(ex, market, clock, INFY, 1500, asks=[(1500, 10), (1500.5, 10), (1502, 100)], bids=[(1499, 10)])
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.filled_quantity == 20 and stored.status == SUBMITTED


def test_last_trade_through_needs_a_new_trade(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(INFY, 1500, asks=[(1500, 10)], bids=[(1499, 10)], volume=1000)
    row = ex.place(order(INFY, "BUY", 20, "LMT", limit=1495))
    tick(ex, market, clock, INFY, 1500, asks=[(1500, 10)], bids=[(1499, 10)], volume=1000)
    tick(ex, market, clock, INFY, 1494, asks=[(1496, 10)], bids=[(1493, 10)], last_quantity=5, volume=1005)
    tick(ex, market, clock, INFY, 1494, asks=[(1496, 10)], bids=[(1493, 10)], last_quantity=5, volume=1005)
    tick(ex, market, clock, INFY, 1494, asks=[(1496, 10)], bids=[(1493, 10)], last_quantity=7, volume=1012)
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    # The first look only learns the volume; the repeat without new volume adds nothing.
    assert stored.filled_quantity == 7 and PaperFill.objects.get().price == D("1495")


# --------------------------------------------------------------------- stops
def test_sl_m_triggers_into_market(make_executor, market, clock):
    ex = make_executor(equity_product="MIS")
    market.set_quote(INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    row = ex.place(order(INFY, "SELL", 10, "STP", stop=1490))
    assert row["status"] == PRE_SUBMITTED
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.kite_order_type == "SL-M"
    tick(ex, market, clock, INFY, 1495, bids=[(1494.5, 100)], asks=[(1495, 100)])
    assert not PaperFill.objects.exists()
    tick(ex, market, clock, INFY, 1489, bids=[(1488.5, 100)], asks=[(1489, 100)])
    stored.refresh_from_db()
    assert stored.status == FILLED and PaperFill.objects.get().price == D("1488.5")


def test_fno_stop_becomes_sl_with_buffer(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(NIFTY_CE, 100, bids=[(99.5, 75)], asks=[(100, 75)])
    row = ex.place(order(NIFTY_CE, "BUY", 75, "STP", stop=110))
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.kite_order_type == "SL" and stored.limit_price == D("115.50")
    tick(ex, market, clock, NIFTY_CE, 111, bids=[(110.5, 75)], asks=[(111, 75)])
    stored.refresh_from_db()
    assert stored.status == FILLED and PaperFill.objects.get().price == D("111")


# ---------------------------------------------------------------- rejections
@pytest.mark.parametrize("case,code", [
    ("closed", "FFP_MARKET_CLOSED"), ("holiday", "FFP_MARKET_CLOSED"), ("circuit", "FFP_CIRCUIT_LIMIT"),
    ("tick", "FFP_TICK_SIZE"), ("lot", "FFP_LOT_SIZE"), ("freeze", "FFP_FREEZE_QUANTITY"),
    ("funds", "FFP_INSUFFICIENT_FUNDS"), ("stale", "FFP_STALE_QUOTE"), ("gtc", "FFP_TIF_UNSUPPORTED"),
    ("holdings", "FFP_NO_HOLDINGS"), ("index", "FFP_NOT_TRADABLE"), ("trigger", "FFP_TRIGGER_CROSSED"),
])
def test_rejections(case, code, make_executor, market, clock):
    overrides = {"holidays": frozenset({date(2026, 12, 1)})} if case == "holiday" else {}
    if case == "funds":
        overrides["initial_capital"] = D("1000")
    ex = make_executor(**overrides)
    if case == "closed":
        clock.now = ist(date(2026, 12, 1), 15, 45)
    market.set_quote(NIFTY_CE, 100, bids=[(99.5, 75)], asks=[(100, 75)], lower=5, upper=150,
                     age=60 if case == "stale" else 0)
    market.set_quote(INFY, 1500, bids=[(1499.5, 75)], asks=[(1500, 75)])
    market.set_quote(NIFTY_INDEX, 26000)
    request = {
        "closed": order(NIFTY_CE, "BUY", 75), "holiday": order(NIFTY_CE, "BUY", 75),
        "circuit": order(NIFTY_CE, "BUY", 75, "LMT", limit=200), "tick": order(NIFTY_CE, "BUY", 75, "LMT", limit=100.03),
        "lot": order(NIFTY_CE, "BUY", 50), "freeze": order(NIFTY_CE, "BUY", 1875),
        "funds": order(INFY, "BUY", 10), "stale": order(NIFTY_CE, "BUY", 75), "gtc": order(NIFTY_CE, "BUY", 75, tif="GTC"),
        "holdings": order(INFY, "SELL", 5), "index": order(NIFTY_INDEX, "BUY", 1),
        "trigger": order(NIFTY_CE, "BUY", 75, "STP", stop=95),
    }[case]
    row = ex.place(request)
    assert row["status"] == INACTIVE and row["error_code"] == code, row["error_message"]
    assert PaperOrder.objects.get(internal_id=request.internal_id).blocked_amount == 0
    event = ex.drain_events()[-1]
    assert event["broker_status"] == "Inactive" and event["error_code"] == code


# ----------------------------------------------------------------------- margin
def short_call_basket(legs):
    shorts = sum(q for _inst, side, q, _p in legs if side == "SELL")
    return {"final": {"span": str(shorts * 800), "exposure": str(shorts * 200), "additional": "0",
                      "option_premium": "0", "total": str(shorts * 1000)}}


def test_margin_blocked_at_entry_released_on_cancel_and_held_by_position(make_executor, market, clock):
    market.basket = short_call_basket
    ex = make_executor()
    market.set_quote(NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    start = ex.available_funds(account())
    row = ex.place(order(NIFTY_CE, "SELL", 75, "LMT", limit=120))
    blocked = PaperOrder.objects.get(internal_id=row["internal_id"]).blocked_amount
    charges = ex.charges.compute("OPT", "SELL", D("120"), 75)["total"]
    assert blocked == D("75000") + charges
    assert ex.available_funds(account()) == start - blocked
    ex.cancel({"internal_id": row["internal_id"]})
    assert ex.available_funds(account()) == start
    # A filled short holds the basket margin as position margin; the premium is credited.
    ex.place(order(NIFTY_CE, "SELL", 75, "LMT", limit=100))
    tick(ex, market, clock, NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    acct = account()
    fill = PaperFill.objects.get()
    assert acct.position_margin == D("75000") and acct.margin_source == "kite"
    assert acct.cash == D("1000000") + D("7500") - fill.commission
    assert ex.available_funds(acct) == acct.cash - D("75000")
    kinds = list(LedgerEntry.objects.order_by("id").values_list("kind", flat=True))
    assert kinds == ["DEPOSIT", "PREMIUM", "CHARGES"]


def test_short_option_margin_without_kite_comes_from_the_margin_model(make_executor, market, clock):
    from broker.finflock.model_margin import ModelMargin
    ex = make_executor()
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    row = ex.place(order(NIFTY_CE, "SELL", 75, "LMT", limit=130))
    # Kite unreachable: the margin model (margin plan D4), not 15 % of notional.
    model = ModelMargin(market, ex.charges, clock=clock).basket([(row_for(NIFTY_CE), NIFTY_CE, D(-75), None)])
    expected = model["total"] + ex.charges.compute("OPT", "SELL", D("130"), 75)["total"]
    assert PaperOrder.objects.get(internal_id=row["internal_id"]).blocked_amount == expected


def test_hedge_first_spread_gets_basket_benefit(make_executor, market, clock):
    def spread_basket(legs):
        shorts = sum(q for _i, side, q, _p in legs if side == "SELL")
        longs = sum(q for _i, side, q, _p in legs if side == "BUY")
        return {"final": {"span": str(max(0, shorts - longs) * 1000), "exposure": "0"}}
    market.basket = spread_basket
    ex = make_executor()
    market.set_quote(NIFTY_CE_HEDGE, 20, bids=[(19.5, 300)], asks=[(20, 300)])
    market.set_quote(NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    ex.place(order(NIFTY_CE_HEDGE, "BUY", 75))
    tick(ex, market, clock, NIFTY_CE_HEDGE, 20, bids=[(19.5, 300)], asks=[(20, 300)])
    row = ex.place(order(NIFTY_CE, "SELL", 75, "LMT", limit=130))
    # The long hedge offsets the short in the basket: only the charges estimate is blocked.
    assert PaperOrder.objects.get(internal_id=row["internal_id"]).blocked_amount == ex.charges.compute("OPT", "SELL", D("130"), 75)["total"]
    legs = market.basket_calls[-1]
    assert {(inst.tradingsymbol, side, q) for inst, side, q, _p in legs} == {
        ("NIFTY26DEC26500CE", "BUY", 75), ("NIFTY26DEC26000CE", "SELL", 75)}


def test_futures_realised_pnl_flows_to_cash(make_executor, market, clock):
    market.basket = lambda legs: {"final": {"span": "100000", "exposure": "30000"}}
    ex = make_executor()
    market.set_quote(NIFTY_FUT, 26000, bids=[(25999, 300)], asks=[(26000, 300)])
    ex.place(order(NIFTY_FUT, "BUY", 75))
    tick(ex, market, clock, NIFTY_FUT, 26000, bids=[(25999, 300)], asks=[(26000, 300)])
    cash_after_buy = account().cash
    ex.place(order(NIFTY_FUT, "SELL", 75))
    tick(ex, market, clock, NIFTY_FUT, 26050, bids=[(26050, 300)], asks=[(26051, 300)])
    sell = PaperFill.objects.order_by("-id").first()
    assert sell.realised_pnl == D("3750")  # 50 x 75
    assert account().cash == cash_after_buy + D("3750") - sell.commission
    assert account().realised_pnl == D("3750")


def losing_short_call(make_executor, market, clock):
    """Short 75 calls sold at 100, now at 500 on ₹1,00,000: ₹45,000 margin and a ₹30,000 running loss."""
    market.basket = lambda legs: {"final": {"span": str(sum(q for _i, side, q, _p in legs if side == "SELL") * 600),
                                            "exposure": "0"}}
    ex = make_executor(initial_capital=D("100000"))
    market.set_quote(NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    ex.place(order(NIFTY_CE, "SELL", 75, "LMT", limit=100))
    tick(ex, market, clock, NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    tick(ex, market, clock, NIFTY_CE, 500, bids=[(499.5, 300)], asks=[(500, 300)])
    acct = account()
    assert acct.position_margin == D("45000") and ex.mtm_loss(acct) == D("30000")
    return ex


def test_buying_back_a_losing_short_counts_its_loss_once(make_executor, market, clock):
    ex = losing_short_call(make_executor, market, clock)
    cash = account().cash
    assert ex.available_funds(account()) < D("37500")  # less than the buy-back premium
    # The premium above the sale price is the loss already held back from available funds: the exit goes through.
    row = ex.place(order(NIFTY_CE, "BUY", 75, "LMT", limit=500))
    assert row["status"] != INACTIVE, row.get("error_message")
    tick(ex, market, clock, NIFTY_CE, 500, bids=[(499.5, 300)], asks=[(500, 300)])
    fill = PaperFill.objects.order_by("-id").first()
    assert PaperOrder.objects.get(internal_id=row["internal_id"]).status == FILLED
    assert account().cash == cash - D("37500") - fill.commission
    assert PaperPosition.objects.get(conid=NIFTY_CE.conid).quantity == 0


def test_a_second_exit_for_the_same_short_gets_no_second_credit(make_executor, market, clock):
    ex = losing_short_call(make_executor, market, clock)
    first = ex.place(order(NIFTY_CE, "BUY", 75, "LMT", limit=450))  # rests below the ask
    assert PaperOrder.objects.get(internal_id=first["internal_id"]).status == SUBMITTED
    # The first exit already covers the whole short: a second one would open a new long and pays in full.
    second = ex.place(order(NIFTY_CE, "BUY", 75, "LMT", limit=450))
    assert second["status"] == INACTIVE and second["error_code"] == "FFP_INSUFFICIENT_FUNDS"


# --------------------------------------------------------------- day rules
def test_mis_square_off_at_1520(make_executor, market, clock):
    ex = make_executor(equity_product="MIS")
    market.set_quote(INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    ex.place(order(INFY, "BUY", 10))
    tick(ex, market, clock, INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    resting = ex.place(order(INFY, "BUY", 5, "LMT", limit=1400))
    clock.now = ist(date(2026, 12, 1), 15, 20, 1)
    market.set_quote(INFY, 1510, bids=[(1509.5, 100)], asks=[(1510, 100)])
    ex.periodic(clock.now)
    assert PaperPosition.objects.get(conid=INFY.conid).quantity == 0
    square = PaperOrder.objects.get(origin="SQUARE_OFF")
    assert square.status == FILLED and square.side == "SELL" and square.fills.get().price == D("1509.5")
    assert PaperOrder.objects.get(internal_id=resting["internal_id"]).status == CANCELLED
    assert account().last_square_off_day == date(2026, 12, 1)
    ex.periodic(clock.now)  # idempotent
    assert PaperOrder.objects.filter(origin="SQUARE_OFF").count() == 1


def test_day_orders_cancelled_at_close(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    row = ex.place(order(INFY, "BUY", 5, "LMT", limit=1400))
    clock.now = ist(date(2026, 12, 1), 15, 30, 5)
    ex.periodic(clock.now)
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.status == CANCELLED and stored.error_code == "FFP_DAY_EXPIRED" and stored.blocked_amount == 0


def test_expiry_settlement_at_intrinsic(make_executor, market, clock):
    ex = make_executor()
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_CE, 100, bids=[(99.5, 300)], asks=[(100, 300)])
    market.set_quote(NIFTY_PE, 50, bids=[(50, 300)], asks=[(50.5, 300)])
    ex.place(order(NIFTY_CE, "BUY", 75))
    ex.place(order(NIFTY_PE, "SELL", 75))
    clock.advance(milliseconds=300)
    ex.on_market_update({NIFTY_CE.token: market.set_quote(NIFTY_CE, 100, bids=[(99.5, 300)], asks=[(100, 300)]),
                         NIFTY_PE.token: market.set_quote(NIFTY_PE, 50, bids=[(50, 300)], asks=[(50.5, 300)])})
    assert PaperPosition.objects.get(conid=NIFTY_CE.conid).quantity == 75
    cash_before = account().cash
    clock.now = ist(EXPIRY, 15, 31)
    market.underlying_prices[NIFTY_INDEX.conid] = 26100
    ex.periodic(clock.now)
    call_fill = PaperFill.objects.get(kind="EXPIRY", conid=NIFTY_CE.conid)
    put_fill = PaperFill.objects.get(kind="EXPIRY", conid=NIFTY_PE.conid)
    # Long 26000 call settles at intrinsic 100 with 0.15 % STT on 7,500; the short OTM put expires at zero, free.
    assert (call_fill.side, call_fill.price, call_fill.commission) == ("SLD", D("100.00"), D("11.25"))
    assert (put_fill.side, put_fill.price, put_fill.commission) == ("BOT", D("0.00"), D("0.00"))
    assert account().cash == cash_before + D("7500") - D("11.25")
    assert not PaperPosition.objects.exclude(quantity=0).exists()
    assert account().last_close_day == EXPIRY


def test_expiry_waits_for_underlying_price(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(NIFTY_CE, 100, bids=[(99.5, 300)], asks=[(100, 300)])
    ex.place(order(NIFTY_CE, "BUY", 75))
    tick(ex, market, clock, NIFTY_CE, 100, bids=[(99.5, 300)], asks=[(100, 300)])
    clock.now = ist(EXPIRY, 15, 31)
    ex.periodic(clock.now)
    assert PaperPosition.objects.get(conid=NIFTY_CE.conid).quantity == 75
    assert account().last_close_day is None


# ------------------------------------------------------- idempotency, restart
def test_place_is_idempotent_on_internal_id_and_survives_restart(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    first = ex.place(order(INFY, "BUY", 5, "LMT", limit=1400, internal_id="same"))
    second = ex.place(order(INFY, "BUY", 5, "LMT", limit=1400, internal_id="same"))
    assert first["broker_order_id"] == second["broker_order_id"] and PaperOrder.objects.count() == 1
    restarted = make_executor()
    assert restarted.snapshot()["open_orders"][0]["internal_id"] == "same"
    assert PaperAccount.objects.count() == 1


def test_modify_and_cancel(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    row = ex.place(order(INFY, "BUY", 5, "LMT", limit=1400))
    modified = ex.modify({"internal_id": row["internal_id"], "limit_price": "1500", "quantity": "8"})
    assert modified["limit_price"] == "1500" and modified["quantity"] == "8"
    tick(ex, market, clock, INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    assert PaperOrder.objects.get(internal_id=row["internal_id"]).status == FILLED
    cancelled = ex.cancel({"internal_id": row["internal_id"]})
    assert cancelled["status"] == FILLED  # terminal orders are returned unchanged


def test_reset_refused_with_open_orders_and_capital(make_executor, market, clock):
    from broker.finflock.executor import ExecutorError
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    row = ex.place(order(INFY, "BUY", 5, "LMT", limit=1400))
    with pytest.raises(ExecutorError, match="FFP_ORDERS_OPEN"):
        ex.reset(500000)
    ex.cancel({"internal_id": row["internal_id"]})
    view = ex.reset(500000)
    assert view["cash"] == "500000.00" and view["initial_capital"] == "500000.00"
    view = ex.add_capital(-100000)
    assert view["cash"] == "400000.00"
    with pytest.raises(ExecutorError):
        ex.add_capital(-10_000_000)
    assert [e["kind"] for e in view["ledger"]][:2] == ["WITHDRAWAL", "RESET"]


def test_kill_switch_blocks_new_orders(make_executor, market):
    ex = make_executor()
    ex.killed = True
    with pytest.raises(RuntimeError):
        ex.place(order(INFY, "BUY", 1))
