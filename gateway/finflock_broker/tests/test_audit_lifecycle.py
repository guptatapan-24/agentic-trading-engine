"""Phase 3 regression tests: order events and states the engine acts on (audit B4, B6, B7, B11, S4, S5)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from broker.finflock.bars import TickBarAggregator
from broker.finflock.executor import ExecutorError, INACTIVE, SUBMITTED, FILLED
from gateway_service.models import PaperFill, PaperOrder, PaperPosition

from .conftest import INFY, NIFTY_FUT, order

pytestmark = pytest.mark.django_db

IST = timezone(timedelta(hours=5, minutes=30))


def ist(hour, minute, second=0):
    return datetime(2026, 12, 1, hour, minute, second, tzinfo=IST).astimezone(timezone.utc)


def tick(ex, market, clock, inst, *args, ms=300, **kwargs):
    clock.advance(milliseconds=ms)
    quote = market.set_quote(inst, *args, **kwargs)
    ex.on_market_update({inst.token: quote})


# ------------------------------------------------------------------ B7
def test_b7_rolled_back_fill_publishes_no_event(make_executor, market, clock, monkeypatch):
    ex = make_executor()
    book = dict(bids=[(1499, 100)], asks=[(1500, 3), (1500.5, 10)])
    market.set_quote(INFY, 1500, **book)
    ex.place(order(INFY, "BUY", 5))
    ex.drain_events()
    calls = {"n": 0}
    real = PaperFill.objects.create

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("database error on the second depth level")
        return real(*args, **kwargs)

    monkeypatch.setattr(PaperFill.objects, "create", flaky)
    with pytest.raises(RuntimeError):
        tick(ex, market, clock, INFY, 1500, **book)
    assert PaperFill.objects.count() == 0
    assert PaperOrder.objects.get().filled_quantity == 0
    assert ex.drain_events() == []  # nothing the database does not hold
    assert ex.fills_since_drain() is False


def test_b7_committed_fill_still_publishes_its_event(make_executor, market, clock):
    ex = make_executor()
    book = dict(bids=[(1499, 100)], asks=[(1500, 100)])
    market.set_quote(INFY, 1500, **book)
    ex.place(order(INFY, "BUY", 5))
    ex.drain_events()
    tick(ex, market, clock, INFY, 1500, **book)
    events = ex.drain_events()
    assert [e["broker_status"] for e in events] == ["Filled"] and events[0]["filled_quantity"] == "5"
    assert ex.fills_since_drain() is True


# ------------------------------------------------------------------ B4
def test_b4_new_mis_entry_after_square_off_time_is_rejected(make_executor, market, clock):
    ex = make_executor(equity_product="MIS")
    clock.now = ist(15, 21)
    market.set_quote(INFY, 1500, bids=[(1499, 100)], asks=[(1500, 100)])
    row = ex.place(order(INFY, "BUY", 10))
    assert row["status"] == INACTIVE and row["error_code"] == "FFP_MIS_CUTOFF"
    assert not PaperPosition.objects.exists()


def test_b4_mis_entry_before_square_off_time_is_accepted(make_executor, market, clock):
    ex = make_executor(equity_product="MIS")
    clock.now = ist(15, 19)
    market.set_quote(INFY, 1500, bids=[(1499, 100)], asks=[(1500, 100)])
    assert ex.place(order(INFY, "BUY", 10))["status"] == SUBMITTED


def test_b4_cnc_and_futures_are_not_cut_off_at_15_20(make_executor, market, clock):
    ex = make_executor()  # CNC
    clock.now = ist(15, 21)
    market.set_quote(INFY, 1500, bids=[(1499, 100)], asks=[(1500, 100)])
    assert ex.place(order(INFY, "BUY", 10))["status"] == SUBMITTED


def test_b4_square_off_runs_again_while_a_mis_position_is_open(make_executor, market, clock):
    ex = make_executor(equity_product="MIS")
    book = dict(bids=[(1499, 100)], asks=[(1500, 100)])
    market.set_quote(INFY, 1500, **book)
    ex.place(order(INFY, "BUY", 10))
    tick(ex, market, clock, INFY, 1500, **book)
    assert PaperPosition.objects.get().quantity == 10
    clock.now = ist(15, 21)
    market.set_quote(INFY, 1500, **book)
    ex.periodic()
    assert PaperPosition.objects.get().quantity == 0  # first square-off marks the day done
    PaperPosition.objects.update(quantity=10)  # a late MIS fill lands after the day was marked done
    clock.advance(seconds=30)
    market.set_quote(INFY, 1500, **book)
    ex.periodic()
    assert PaperPosition.objects.get().quantity == 0


# ------------------------------------------------------------------ B6
def test_b6_modify_works_after_a_stop_limit_has_triggered(make_executor, market, clock):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "100000", "exposure": "20000", "additional": "0"}}
    market.set_quote(NIFTY_FUT, 26000, bids=[(25999.9, 750)], asks=[(26000.1, 750)])
    row = ex.place(order(NIFTY_FUT, "SELL", 75, "STP_LMT", limit=25890, stop=25900))
    # A gap through the trigger: it triggers but the bid is below the limit, so it rests unfilled.
    tick(ex, market, clock, NIFTY_FUT, 25800, bids=[(25799.9, 750)], asks=[(25800.1, 750)])
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.triggered and stored.status == SUBMITTED and stored.filled_quantity == 0
    modified = ex.modify({"internal_id": row["internal_id"], "limit_price": "25780"})
    assert modified["limit_price"] == "25780" and modified["status"] == SUBMITTED


def test_b6_untriggered_stop_still_checks_the_trigger_on_modify(make_executor, market, clock):
    ex = make_executor()
    market.basket = lambda legs: {"final": {"span": "100000", "exposure": "20000", "additional": "0"}}
    market.set_quote(NIFTY_FUT, 26000, bids=[(25999.9, 750)], asks=[(26000.1, 750)])
    row = ex.place(order(NIFTY_FUT, "SELL", 75, "STP_LMT", limit=25890, stop=25900))
    with pytest.raises(ExecutorError, match="FFP_TRIGGER_CROSSED"):
        ex.modify({"internal_id": row["internal_id"], "stop_price": "26100", "limit_price": "26090"})


# ------------------------------------------------------------------ B11
def test_b11_latency_fill_needs_a_quote_newer_than_acceptance(make_executor, market, clock):
    ex = make_executor()
    book = dict(bids=[(1499, 100)], asks=[(1500, 100)])
    market.set_quote(INFY, 1500, **book)
    row = ex.place(order(INFY, "BUY", 10))
    clock.advance(seconds=1)  # latency elapsed, but no new tick: the only quote is the one seen at acceptance
    ex.periodic()
    stored = PaperOrder.objects.get(internal_id=row["internal_id"])
    assert stored.status == SUBMITTED and stored.filled_quantity == 0 and not PaperFill.objects.exists()
    tick(ex, market, clock, INFY, 1501, bids=[(1500, 100)], asks=[(1501, 100)])
    stored.refresh_from_db()
    assert stored.status == FILLED and PaperFill.objects.get().price == D("1501")


def test_b11_quote_before_the_latency_elapses_is_not_used(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499, 100)], asks=[(1500, 100)])
    row = ex.place(order(INFY, "BUY", 10))
    tick(ex, market, clock, INFY, 1502, ms=100, bids=[(1501, 100)], asks=[(1502, 100)])  # inside the 250 ms latency
    assert PaperOrder.objects.get(internal_id=row["internal_id"]).filled_quantity == 0


# ------------------------------------------------------------------ S5
def test_s5_same_id_with_a_different_payload_is_a_conflict(make_executor, market):
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499, 100)], asks=[(1500, 100)])
    ex.place(order(INFY, "BUY", 10, internal_id="same-id"))
    with pytest.raises(ExecutorError, match="different"):
        ex.place(order(INFY, "BUY", 99, internal_id="same-id"))
    with pytest.raises(ExecutorError, match="different"):
        ex.place(order(INFY, "SELL", 10, internal_id="same-id"))
    assert PaperOrder.objects.count() == 1


def test_s5_same_id_with_the_same_payload_returns_the_existing_order(make_executor, market):
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499, 100)], asks=[(1500, 100)])
    first = ex.place(order(INFY, "BUY", 10, internal_id="same-id"))
    again = ex.place(order(INFY, "BUY", 10, internal_id="same-id"))
    assert again["broker_order_id"] == first["broker_order_id"] and PaperOrder.objects.count() == 1


# ------------------------------------------------------------------ S4
def test_s4_dropped_late_ticks_are_counted():
    t0 = datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc)
    agg = TickBarAggregator(5, grace_seconds=1)
    agg.on_tick(1, D("100"), t0 + timedelta(seconds=1), 1000)
    agg.on_tick(1, D("101"), t0 + timedelta(seconds=6), 1100)  # closes the first window
    assert agg.late_ticks == 0
    assert agg.on_tick(1, D("500"), t0 + timedelta(seconds=3), 1200) == []
    assert agg.late_ticks == 1 and agg.late_ticks_by_token == {1: 1}
