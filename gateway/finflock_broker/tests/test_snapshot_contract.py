"""Snapshot rows must carry what Backend/apps/broker_gateway/sync.py reads."""

from datetime import timezone
from decimal import Decimal as D

import pytest
from django.utils.dateparse import parse_datetime

from .conftest import INFY, NIFTY_CE, NIFTY_INDEX, order

pytestmark = pytest.mark.django_db

# Copied from apps/broker_gateway/sync.py (the statuses the engine understands).
STATUS_MAP = {"PendingSubmit", "ApiPending", "PreSubmitted", "Submitted", "PendingCancel", "ApiCancelled",
              "Cancelled", "Inactive", "ValidationError", "Filled", "Expired", "Unknown"}
SUMMARY_TAGS = {"NetLiquidation", "AvailableFunds", "TotalCashValue", "BuyingPower", "DailyPnL", "RealizedPnL",
                "UnrealizedPnL", "InitMarginReq", "MaintMarginReq", "ExcessLiquidity"}


@pytest.fixture
def traded(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(NIFTY_CE, 100, bids=[(99.5, 300)], asks=[(100, 300)])
    market.set_quote(INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    ex.place(order(NIFTY_CE, "BUY", 150, internal_id="leg-1"))
    ex.place(order(INFY, "BUY", 5, "LMT", limit=1400, internal_id="rest-1"))
    clock.advance(milliseconds=300)
    ex.on_market_update({NIFTY_CE.token: market.set_quote(NIFTY_CE, 101, bids=[(100.5, 300)], asks=[(101, 300)])})
    return ex


def test_accounts_and_summary(traded):
    snap = traded.snapshot()
    assert snap["accounts"] == [{"account_id": "FFP-AB1234"}] and snap["reconciled"] is True
    rows = snap["account_summary"]
    assert {row["tag"] for row in rows} == SUMMARY_TAGS
    for row in rows:
        assert row["account"] == "FFP-AB1234" and row["currency"] == "INR"
        D(row["value"])
    values = {row["tag"]: D(row["value"]) for row in rows}
    assert values["NetLiquidation"] == values["TotalCashValue"] + D("101") * 150


def test_execution_rows(traded):
    snap = traded.snapshot()
    (row,) = snap["executions"]
    for key in ("execution_id", "broker_order_id", "permanent_id", "account", "side", "quantity", "price",
                "executed_at", "commission", "currency", "conid", "symbol", "local_symbol", "asset_class", "exchange",
                "expiration", "strike", "right", "multiplier", "trading_class", "charges"):
        assert key in row, key
    assert row["side"] == "BOT" and row["currency"] == "INR" and row["account"] == "FFP-AB1234"
    stamp = parse_datetime(row["executed_at"])
    assert stamp is not None and stamp.utcoffset().total_seconds() == 0
    assert D(row["commission"]) == D(row["charges"]["total"]) > 0
    assert set(row["charges"]) >= {"brokerage", "stt", "exchange", "sebi", "gst", "stamp", "total"}
    # Re-sent unchanged in every snapshot: same execution id, same values.
    assert traded.snapshot()["executions"] == snap["executions"]


def test_position_rows_carry_contract_identity(traded):
    (row,) = traded.snapshot()["positions"]
    assert row["account"] == "FFP-AB1234" and row["conid"] == NIFTY_CE.conid
    assert row["quantity"] == "150" and row["average_cost"] == "101" and row["market_price"] == "101"
    assert row["asset_class"] == "OPT" and row["multiplier"] == "1" and row["right"] == "C"
    assert row["expiration"] == "20261229" and row["underlying_conid"] == NIFTY_INDEX.conid
    assert row["min_size"] == 75.0 and row["size_increment"] == 75.0 and row["currency"] == "INR"


def test_order_rows_and_events(traded):
    snap = traded.snapshot()
    for row in snap["open_orders"] + snap["completed_orders"]:
        assert row["status"] in STATUS_MAP and row["broker_status"] == row["status"]
        for key in ("internal_id", "account", "broker_order_id", "permanent_id", "side", "quantity", "order_type",
                    "limit_price", "stop_price", "time_in_force", "filled_quantity", "remaining_quantity",
                    "average_fill_price", "error_code", "error_message", "why_held", "warning_text",
                    "advanced_reject", "trade_log", "occurred_at", "operator_requested", "conid"):
            assert key in row, key
    assert [r["internal_id"] for r in snap["open_orders"]] == ["rest-1"]
    assert [r["internal_id"] for r in snap["completed_orders"]] == ["leg-1"]
    events = traded.drain_events()
    assert [e["broker_status"] for e in events if e["internal_id"] == "leg-1"] == ["Submitted", "Filled"]
    assert len({e["source_event_id"] for e in events}) == len(events)
    assert traded.drain_events() == []
