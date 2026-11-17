"""Multi-strategy scheduling: claim order, abandoned quotes, shared quote rows."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from django.test import override_settings
from django.utils import timezone as dj_timezone

from broker.option_quotes import DELAYED_TICK_TYPE, OptionQuotesMixin, contract_identity
from gateway_service.models import GatewayCommand
from gateway_service.services import (
    claim_next_command, command_timing, enqueue, expire_abandoned_commands,
)


def _queue(command_type, key, payload=None):
    return enqueue(command_type, payload or {"n": key}, key)


@pytest.mark.django_db
def test_orders_are_claimed_before_earlier_quotes_and_subscriptions():
    _queue("SUBSCRIBE_MARKET_DATA", "sub")
    _queue("OPTION_QUOTES", "chain-1")
    _queue("OPTION_QUOTES", "chain-2")
    _queue("PLACE_OPTION_ORDER", "exit-a", {"internal_id": "A"})
    _queue("PLACE_OPTION_ORDER", "exit-b", {"internal_id": "B"})
    _queue("REQUEST_HISTORICAL_DATA", "history")
    order = []
    while True:
        command = claim_next_command("test")
        if command is None:
            break
        order.append(command.idempotency_key)
    # Orders first, oldest first among them; then decision data; then the rest.
    assert order == ["exit-a", "exit-b", "chain-1", "chain-2", "sub", "history"]


@pytest.mark.django_db
def test_three_exits_at_once_keep_arrival_order_and_legs_order():
    for key in ("s1-short-call", "s1-short-put", "s2-short", "s3-long", "s3-short"):
        _queue("PLACE_OPTION_ORDER", key, {"internal_id": key})
    claimed = [claim_next_command("test").idempotency_key for _ in range(5)]
    assert claimed == ["s1-short-call", "s1-short-put", "s2-short", "s3-long", "s3-short"]


@pytest.mark.django_db
def test_kill_switch_command_is_not_delayed_by_data():
    _queue("OPTION_QUOTES", "chain")
    _queue("KILL_SWITCH", "kill", {"enabled": True})
    assert claim_next_command("test").command_type == "KILL_SWITCH"


@pytest.mark.django_db
def test_only_abandoned_quote_commands_expire_and_stay_retryable():
    old = dj_timezone.now() - timedelta(seconds=120)
    quote = _queue("OPTION_QUOTES", "old-quote")
    chain = _queue("OPTION_CHAIN", "old-chain")
    order = _queue("PLACE_ORDER", "old-order", {"internal_id": "X"})
    fresh = _queue("OPTION_QUOTES", "fresh-quote")
    GatewayCommand.objects.filter(pk__in=[quote.pk, chain.pk, order.pk]).update(updated_at=old)
    assert expire_abandoned_commands(max_age_seconds=50) == 1
    quote.refresh_from_db(); chain.refresh_from_db(); order.refresh_from_db(); fresh.refresh_from_db()
    assert quote.status == "FAILED" and quote.retryable and "stopped waiting" in quote.last_error
    # Orders and idempotent data commands are never expired unrun.
    assert chain.status == order.status == fresh.status == "PENDING"
    # A caller still waiting may re-post the same key and run it.
    retried = enqueue("OPTION_QUOTES", quote.payload, "old-quote", retry_failed=True)
    assert retried.status == "PENDING"
    assert expire_abandoned_commands(max_age_seconds=50) == 0


@pytest.mark.django_db
def test_expiry_sweep_can_be_disabled():
    quote = _queue("OPTION_QUOTES", "q")
    GatewayCommand.objects.filter(pk=quote.pk).update(updated_at=dj_timezone.now() - timedelta(hours=1))
    assert expire_abandoned_commands(max_age_seconds=0) == 0


@pytest.mark.django_db
def test_command_timing_reports_queue_wait_and_run_time():
    command = _queue("OPTION_QUOTES", "t", {"contracts": [{"conid": 1}, {"conid": 2}]})
    created = command.created_at
    GatewayCommand.objects.filter(pk=command.pk).update(
        status="COMPLETED", claimed_at=created + timedelta(seconds=2), completed_at=created + timedelta(seconds=5))
    command.refresh_from_db()
    timing = command_timing(command)
    assert timing["queue_wait_ms"] == 2000 and timing["run_ms"] == 3000 and timing["contracts"] == 2


# --------------------------------------------------------------- shared quotes

class FakeIB:
    def __init__(self, listed):
        self.listed = listed  # identity -> conid
        self.details_calls = 0
        self.market_requests = []

    def run(self, awaitable):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(awaitable)
        finally:
            loop.close()

    async def reqContractDetailsAsync(self, contract):
        self.details_calls += 1
        conid = self.listed.get(contract.identity)
        if conid is None:
            return []
        right = contract.identity[5] if contract.identity[0] == "contract" else "C"
        listed = SimpleNamespace(conId=conid, secType="OPT", right=right)
        return [SimpleNamespace(contract=listed)]

    def reqMarketDataType(self, value):
        pass

    def reqMktData(self, contract, *_args):
        self.market_requests.append(contract.conId)
        return SimpleNamespace(
            contract=contract, time=datetime.now(timezone.utc) + timedelta(milliseconds=5),
            marketDataType=DELAYED_TICK_TYPE, bid=10.0, ask=11.0, last=10.5, volume=5.0,
            callOpenInterest=100.0, putOpenInterest=100.0,
            modelGreeks=SimpleNamespace(impliedVol=0.15, delta=0.3),
        )

    def cancelMktData(self, contract):
        pass


class FakeAdapter(OptionQuotesMixin):
    def __init__(self, listed):
        self.ib = FakeIB(listed)
        self.recent_errors = []

    def _contract(self, row):
        return SimpleNamespace(identity=contract_identity(row))

    @staticmethod
    def _contract_data(contract, details=None):
        return {"conid": contract.conId, "right": contract.right}


def _leg(strike, right="C"):
    return {"symbol": "NIFTY", "asset_class": "OPT", "expiration": "2026-11-24", "strike": str(strike),
            "right": right, "trading_class": "NIFTY", "exchange": "NSE", "multiplier": "1", "currency": "INR"}


def _adapter():
    legs = [_leg(25000), _leg(25050), _leg(25100, "P")]
    listed = {contract_identity(leg): 1000 + index for index, leg in enumerate(legs)}
    return FakeAdapter(listed), legs


PAPER = dict(IBC_TRADING_MODE="paper", IBKR_MARKET_DATA_TYPE="DELAYED",
             GATEWAY_QUOTE_REUSE_SECONDS=10, GATEWAY_CONTRACT_DETAILS_CACHE_SECONDS=3600)


@override_settings(**PAPER)
def test_second_strategy_reuses_the_first_chain_with_its_real_timestamp():
    adapter, legs = _adapter()
    first = adapter.option_quotes({"mode": "paper", "contracts": legs})
    second = adapter.option_quotes({"mode": "paper", "contracts": legs})
    assert [row["conid"] for row in first["rows"]] == [1000, 1001, 1002]
    assert second["rows"] == first["rows"]  # same observed_at: freshness still judged by the Backend
    assert first["reused_rows"] == 0 and second["reused_rows"] == 3
    assert adapter.ib.market_requests == [1000, 1001, 1002]  # IBKR asked once
    assert adapter.ib.details_calls == 3


@override_settings(**PAPER)
def test_overlapping_request_fetches_only_the_missing_contracts():
    adapter, legs = _adapter()
    adapter.option_quotes({"mode": "paper", "contracts": legs[:2]})
    result = adapter.option_quotes({"mode": "paper", "contracts": [legs[1], legs[2]]})
    assert [row["conid"] for row in result["rows"]] == [1001, 1002]
    assert adapter.ib.market_requests == [1000, 1001, 1002]


@override_settings(**{**PAPER, "GATEWAY_QUOTE_REUSE_SECONDS": 0})
def test_reuse_can_be_switched_off():
    adapter, legs = _adapter()
    adapter.option_quotes({"mode": "paper", "contracts": legs})
    adapter.option_quotes({"mode": "paper", "contracts": legs})
    assert adapter.ib.market_requests == [1000, 1001, 1002] * 2
    assert adapter.ib.details_calls == 3  # contract lookups are still cached


@override_settings(**PAPER)
def test_incomplete_rows_are_never_shared():
    adapter, legs = _adapter()
    original = adapter.ib.reqMktData

    def without_greeks(contract, *args):
        ticker = original(contract, *args)
        ticker.modelGreeks = None
        return ticker

    adapter.ib.reqMktData = without_greeks
    adapter.option_quotes({"mode": "paper", "contracts": legs[:1]})
    adapter.ib.reqMktData = original
    adapter.option_quotes({"mode": "paper", "contracts": legs[:1]})
    assert adapter.ib.market_requests == [1000, 1000]


@override_settings(**PAPER)
def test_unlisted_strikes_are_dropped_and_remembered():
    adapter, legs = _adapter()
    unlisted = _leg(99999)
    result = adapter.option_quotes({"mode": "paper", "contracts": [legs[0], unlisted]})
    assert [row["conid"] for row in result["rows"]] == [1000]
    adapter.option_quotes({"mode": "paper", "contracts": [unlisted, legs[0]]})
    assert adapter.ib.details_calls == 2


@override_settings(**PAPER)
def test_nothing_listed_is_still_an_error():
    adapter, _ = _adapter()
    with pytest.raises(ValueError, match="No requested option contract qualified"):
        adapter.option_quotes({"mode": "paper", "contracts": [_leg(1)]})


def test_identity_normalizes_strike_and_right_spelling():
    assert contract_identity(_leg("25000")) == contract_identity({**_leg("25000.0"), "right": "CALL"})
    assert contract_identity({"conid": "5"}) == contract_identity({"conid": 5, "symbol": "x"})
