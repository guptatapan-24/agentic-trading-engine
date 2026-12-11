"""errorfixx.md section 4: two iron condors on one NIFTY portfolio, with the overlapping strikes of 8 Dec 2026.

Condor X: long 25850 P, short 25900 P, short 26100 C, long 26150 C.
Condor Y: long 25900 P, short 25950 P, short 26150 C, long 26200 C.
25900 P and 26150 C cancel between them (X short / Y long, X long / Y short): no broker order, an internal cross.
After the whole entry each condor holds its four legs and, per contract, the strategies' books add up to the broker.
"""
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.allocation.models import RebalancePolicy, StrategyInternalCross
from apps.market_streams.models import InstrumentMarketState
from apps.oms.models import Order, OrderIntent
from apps.oms.services import apply_execution
from apps.portfolios.models import PortfolioPosition
from apps.rebalancing.coordinator import build_portfolio_target_snapshot
from apps.rebalancing.services import plan_rebalance
from apps.strategies.framework import create_instance, evaluate_instance
from apps.strategies.models import StrategyAttributedPosition
from tests.test_option_strategy_execution import _option, _portfolio, _underlying

pytestmark = pytest.mark.django_db

PRICES = {(25850, "P"): 117.80, (25900, "P"): 134.40, (25950, "P"): 165.35,
          (26100, "C"): 166.05, (26150, "C"): 150.00, (26200, "C"): 159.70}


def _condor(portfolio, underlying, name, legs, contracts, expiration):
    instance, _ = create_instance(
        name=name, definition_key="IRON_CONDOR", portfolio=portfolio, instrument_id=underlying.pk, timeframe="1d",
        parameters={"lots": 1}, target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False,
    )
    instance.enabled = True; instance.state = "FLAT"; instance.save(update_fields=["enabled", "state", "updated_at"])
    evaluate_instance(instance, bar={
        "bar_id": f"{name}-entry", "window_end": timezone.now().isoformat(), "is_final": True,
        "option_context": {"status": "READY", "selected_strategy": "IRON_CONDOR", "entry_score": "80",
                           "reason": "gate passed", "legs": [
            {"instrument_id": contracts[(strike, right)].pk, "role": role, "side": side, "ratio": 1, "right": right,
             "strike": str(strike), "expiration": expiration.isoformat(), "multiplier": "50"}
            for role, side, strike, right in legs]}},
        indicators={"weekly_atr": "1000", "weekly_close": "26000"}, event_id=f"{name}-entry")
    return instance


def _fill_eligible(run, tag):
    for intent in OrderIntent.objects.filter(rebalance=run, eligible=True, order__isnull=True):
        order = Order.objects.create(intent=intent, internal_id=f"{tag}-{intent.pk}", status="ACKNOWLEDGED",
                                     quantity=intent.quantity)
        apply_execution(order, {"execution_id": f"{tag}-{intent.pk}-fill", "quantity": str(intent.quantity),
                                "price": str(intent.reference_price or 100), "commission": "20", "currency": "INR",
                                "executed_at": timezone.now()})


def test_two_iron_condors_with_overlapping_strikes_enter_whole_and_the_books_add_up():
    portfolio, underlying = _portfolio(), _underlying()
    expiration = date.today() + timedelta(days=4)
    contracts = {key: _option(underlying, expiration, key[0], key[1], index)
                 for index, key in enumerate(PRICES, start=40)}
    for key, item in contracts.items():
        InstrumentMarketState.objects.create(instrument=item, status="FRESH", reference_price=PRICES[key],
                                             latest_event_at=timezone.now(), stale_after_seconds=3600)
    RebalancePolicy.objects.create(portfolio=portfolio, mode="PAPER", instrument_drift_threshold=0,
                                   minimum_trade_notional=1, fee_buffer=0, cash_buffer_percent=0, maximum_turnover=5)
    x = _condor(portfolio, underlying, "condor X", [
        ("long_put", "BUY", 25850, "P"), ("short_put", "SELL", 25900, "P"),
        ("short_call", "SELL", 26100, "C"), ("long_call", "BUY", 26150, "C")], contracts, expiration)
    y = _condor(portfolio, underlying, "condor Y", [
        ("long_put", "BUY", 25900, "P"), ("short_put", "SELL", 25950, "P"),
        ("short_call", "SELL", 26150, "C"), ("long_call", "BUY", 26200, "C")], contracts, expiration)

    snapshot = build_portfolio_target_snapshot(portfolio)
    assert snapshot.status == "READY"
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "two-condors", target_snapshot=snapshot, automatic=True,
                         strict_market_state=False)
    intents = {intent.instrument_id: intent for intent in OrderIntent.objects.filter(rebalance=run)}
    c = contracts
    # The overlapping strikes never reach the broker; each condor is credited by an internal cross.
    assert c[(25900, "P")].pk not in intents and c[(26150, "C")].pk not in intents
    crossed = {(row.instrument_id, row.strategy_instance_id): row.quantity for row in StrategyInternalCross.objects.all()}
    assert crossed == {(c[(25900, "P")].pk, x.pk): D(-1), (c[(25900, "P")].pk, y.pk): D(1),
                       (c[(26150, "C")].pk, x.pk): D(1), (c[(26150, "C")].pk, y.pk): D(-1)}
    # Protection first: the buys go now, the shorts wait for them.
    assert run.phase == "OPTION_HEDGES"
    assert intents[c[(25850, "P")].pk].side == "BUY" and intents[c[(25850, "P")].pk].eligible
    assert intents[c[(26200, "C")].pk].side == "BUY" and intents[c[(26200, "C")].pk].eligible
    assert intents[c[(25950, "P")].pk].side == "SELL" and not intents[c[(25950, "P")].pk].eligible
    assert intents[c[(26100, "C")].pk].side == "SELL" and not intents[c[(26100, "C")].pk].eligible

    _fill_eligible(run, "hedges")
    OrderIntent.objects.filter(rebalance=run, order__isnull=True).update(eligible=True)
    _fill_eligible(run, "shorts")

    legs = {}
    for row in StrategyAttributedPosition.objects.filter(portfolio=portfolio).exclude(quantity=0):
        legs.setdefault(row.strategy_instance_id, {})[row.instrument_id] = row.quantity
    assert legs[x.pk] == {c[(25850, "P")].pk: 1, c[(25900, "P")].pk: -1, c[(26100, "C")].pk: -1, c[(26150, "C")].pk: 1}
    assert legs[y.pk] == {c[(25900, "P")].pk: 1, c[(25950, "P")].pk: -1, c[(26150, "C")].pk: -1, c[(26200, "C")].pk: 1}
    # The invariant: per contract, the strategies' books add up to the broker's position.
    broker = {row.instrument_id: row.quantity for row in PortfolioPosition.objects.filter(portfolio=portfolio)}
    for item in contracts.values():
        books = sum((legs[s].get(item.pk, D(0)) for s in (x.pk, y.pk)), D(0))
        assert books == broker.get(item.pk, D(0)), item.symbol
