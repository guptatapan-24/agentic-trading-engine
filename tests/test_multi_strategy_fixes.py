"""Multi-strategy fixes of 17 Nov 2026.

1. Exact offsets between strategies on one contract settle internally (before: neither was credited).
2. A stuck order or held intent no longer pauses every strategy in the portfolio (rebalance time limit).
3. A new option structure that the account cannot fund in full is held back before any leg is bought.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.allocation.models import PortfolioTargetCoordination, RebalanceRun, StrategyInternalCross
from apps.execution.models import BrokerCommand
from apps.oms.models import OrderIntent
from apps.oms.services import create_order, transition
from apps.portfolios.models import PortfolioPosition
from apps.rebalancing.coordinator import (
    _option_entry_collateral_rejections,
    build_portfolio_target_snapshot,
    coordinate_portfolio,
)
from apps.rebalancing.services import plan_rebalance, recover_incomplete, time_out_stuck_rebalance
from apps.strategies.models import StrategyAttributedPosition, StrategyRun
from apps.strategies.reporting import attributed_fills
from tests.test_option_strategy_execution import _option, _portfolio, _underlying
from tests.test_target_coordination import make_instrument, make_portfolio, make_strategy

pytestmark = pytest.mark.django_db


def _quantity_target(target, quantity):
    target.target_type = "QUANTITY"
    target.target_quantity = quantity
    target.save(update_fields=["target_type", "target_quantity"])


# ------------------------------------------------------------------ 1. internal cross

def test_an_exact_offset_between_two_strategies_is_settled_internally():
    portfolio = make_portfolio("cross-exact")
    instrument = make_instrument("CROSSX")
    leaving, _v, _r, leaving_target = make_strategy(portfolio, instrument, "leaving")
    joining, _v, _r, joining_target = make_strategy(portfolio, instrument, "joining", state="FLAT")
    _quantity_target(leaving_target, 0)   # closes its 10
    _quantity_target(joining_target, 10)  # opens 10 on the same contract, same bar
    StrategyAttributedPosition.objects.create(strategy_instance=leaving, portfolio=portfolio,
                                              instrument=instrument, quantity=10, average_cost=90)
    PortfolioPosition.objects.create(portfolio=portfolio, instrument=instrument, quantity=10, average_cost=90)

    snapshot = build_portfolio_target_snapshot(portfolio)
    assert snapshot.status == "READY", snapshot.rejected_targets
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "cross-exact", target_snapshot=snapshot, automatic=True)

    assert not OrderIntent.objects.filter(rebalance=run).exists()  # the portfolio itself does not trade
    crosses = {row.strategy_instance_id: row for row in StrategyInternalCross.objects.filter(rebalance=run)}
    assert Decimal(crosses[leaving.pk].quantity) == -10 and Decimal(crosses[joining.pk].quantity) == 10
    assert Decimal(crosses[joining.pk].price) == 100  # the snapshot's reference price, no commission
    positions = {row.strategy_instance_id: row for row in StrategyAttributedPosition.objects.filter(instrument=instrument)}
    assert Decimal(positions[leaving.pk].quantity) == 0
    assert Decimal(positions[joining.pk].quantity) == 10 and Decimal(positions[joining.pk].average_cost) == 100
    assert Decimal(PortfolioPosition.objects.get(portfolio=portfolio, instrument=instrument).quantity) == 10
    assert run.status == "COMPLETED" and run.snapshot["internal_crosses"][0]["instrument_id"] == instrument.pk

    # Strategy P&L reads the transfer like a fill: the leaver realises (100 - 90) x 10.
    joined = attributed_fills(joining)
    assert [(e["quantity"], e["price"], e["commission"]) for e in joined] == [(Decimal(10), Decimal(100), Decimal(0))]
    left = attributed_fills(leaving)
    assert left[0]["quantity"] == Decimal(-10) and left[0].get("internal_cross") is True


def test_the_cross_is_idempotent_and_can_be_switched_off():
    portfolio = make_portfolio("cross-off")
    instrument = make_instrument("CROSSOFF")
    leaving, _v, _r, leaving_target = make_strategy(portfolio, instrument, "leaving")
    joining, _v, _r, joining_target = make_strategy(portfolio, instrument, "joining", state="FLAT")
    _quantity_target(leaving_target, 0)
    _quantity_target(joining_target, 10)
    StrategyAttributedPosition.objects.create(strategy_instance=leaving, portfolio=portfolio,
                                              instrument=instrument, quantity=10)
    PortfolioPosition.objects.create(portfolio=portfolio, instrument=instrument, quantity=10)
    snapshot = build_portfolio_target_snapshot(portfolio)

    with override_settings(PORTFOLIO_INTERNAL_CROSS_ENABLED=False):
        plan_rebalance(portfolio, "STRATEGY_TARGETS", "cross-off", target_snapshot=snapshot, automatic=True)
    assert not StrategyInternalCross.objects.exists()  # old behaviour when switched off

    from apps.rebalancing.services import _cross_offsetting_strategy_trades, _snapshot_attribution
    run = RebalanceRun.objects.get(idempotency_key="cross-off")
    attribution, rows = _snapshot_attribution(snapshot)
    reference = {int(k): Decimal(str(v)) for k, v in snapshot.reference_prices.items()}
    for _ in range(2):
        _cross_offsetting_strategy_trades(run, portfolio, snapshot, [], attribution, rows, reference)
    assert StrategyInternalCross.objects.count() == 2  # re-running never applies a transfer twice
    assert Decimal(StrategyAttributedPosition.objects.get(strategy_instance=joining).quantity) == 10


def test_a_partial_overlap_still_sends_only_the_net_order():
    portfolio = make_portfolio("cross-partial")
    instrument = make_instrument("PARTIALX")
    buyer, _v, _r, buyer_target = make_strategy(portfolio, instrument, "buyer", state="FLAT")
    seller, _v, _r, seller_target = make_strategy(portfolio, instrument, "seller")
    _quantity_target(buyer_target, 20)
    _quantity_target(seller_target, 0)
    StrategyAttributedPosition.objects.create(strategy_instance=seller, portfolio=portfolio,
                                              instrument=instrument, quantity=10)
    PortfolioPosition.objects.create(portfolio=portfolio, instrument=instrument, quantity=10)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "cross-partial", target_snapshot=snapshot, automatic=True)

    intent = OrderIntent.objects.get(rebalance=run)
    assert intent.side == "BUY" and Decimal(intent.quantity) == 10
    split = {row.strategy_instance_id: Decimal(row.allocated_quantity) for row in intent.attributions.all()}
    assert split == {buyer.pk: Decimal(20), seller.pk: Decimal(-10)}
    assert not StrategyInternalCross.objects.exists()


# ------------------------------------------------------------- 2. rebalance time limit

def _single_order_run(name):
    portfolio = make_portfolio(name)
    instrument = make_instrument(name.upper()[:8])
    make_strategy(portfolio, instrument, "one", weight="0.10")
    PortfolioTargetCoordination.objects.create(portfolio=portfolio, needs_coordination=True)
    run = coordinate_portfolio(portfolio.pk)
    assert isinstance(run, RebalanceRun) and run.status in {"INTENTS_CREATED", "EXECUTING"}
    return portfolio, run, OrderIntent.objects.get(rebalance=run)


def _age(intent, seconds):
    old = timezone.now() - timedelta(seconds=seconds)
    OrderIntent.objects.filter(pk=intent.pk).update(created_at=old)
    if hasattr(intent, "order"):
        type(intent.order).objects.filter(pk=intent.order.pk).update(created_at=old)


@override_settings(REBALANCE_ORDER_TIMEOUT_SECONDS=300)
def test_a_held_intent_past_the_limit_ends_the_run_and_frees_the_portfolio():
    portfolio, run, intent = _single_order_run("timeout-held")
    intent.operation_error = "Order exceeds cash after active reservations"
    intent.save(update_fields=["operation_error"])

    _age(intent, 120)
    assert time_out_stuck_rebalance(run) == []  # within the limit nothing happens

    _age(intent, 400)
    recover_incomplete()
    intent.refresh_from_db(); run.refresh_from_db()
    assert intent.operation_status == "FAILED" and intent.operation_error.startswith("REBALANCE_ORDER_TIMEOUT")
    assert "exceeds cash" in intent.operation_error
    assert run.status == "FAILED"
    coordination = PortfolioTargetCoordination.objects.get(portfolio=portfolio)
    assert coordination.status != "ACTIVE" and coordination.active_rebalance_id is None


@override_settings(REBALANCE_ORDER_TIMEOUT_SECONDS=300)
def test_a_working_order_past_the_limit_gets_a_broker_cancel():
    _portfolio_, run, intent = _single_order_run("timeout-order")
    order = create_order(intent)
    transition(order, "QUEUED", "test", f"t:{order.pk}:2")
    transition(order, "SUBMITTED", "test", f"t:{order.pk}:3")
    intent.refresh_from_db()
    _age(intent, 400)

    actions = time_out_stuck_rebalance(run)

    order.refresh_from_db()
    assert actions == [{"order": order.internal_id, "action": "CANCEL_REQUESTED"}]
    assert order.status == "CANCEL_PENDING"
    history = order.status_history.order_by("-pk").first()
    assert history.reason_code == "REBALANCE_ORDER_TIMEOUT" and history.operator_requested is False
    assert BrokerCommand.objects.filter(order=order, command_type="CANCEL").exists()
    assert time_out_stuck_rebalance(run) == []  # already cancelling: no second request


@override_settings(REBALANCE_ORDER_TIMEOUT_SECONDS=0)
def test_the_time_limit_can_be_switched_off():
    _portfolio_, run, intent = _single_order_run("timeout-off")
    _age(intent, 10_000)
    assert time_out_stuck_rebalance(run) == []
    intent.refresh_from_db()
    assert intent.operation_status == "PENDING"


# ----------------------------------------------------- 3. up-front option collateral

def _leg(strategy_id, instrument, desired, current=0, *, kind="IRON_CONDOR", exit=False):
    return {"strategy_instance_id": strategy_id, "instrument_id": instrument.pk,
            "desired_attributed_quantity": str(desired), "attributed_quantity": str(current),
            "target_metadata": {"option_strategy": kind, "exit": exit}}


def _spread(underlying, expiry, short_strike, long_strike, index):
    return (_option(underlying, expiry, short_strike, "P", index),
            _option(underlying, expiry, long_strike, "P", index + 1))


def test_the_second_structure_that_does_not_fit_is_held_back_before_any_leg_is_bought():
    portfolio, underlying = _portfolio(), _underlying()  # 100,000 cash, 2% buffer -> 98,000
    expiry = date.today() + timedelta(days=5)
    first_short, first_long = _spread(underlying, expiry, 22000, 21000, 1)   # width 1,000 x 50 = 50,000
    second_short, second_long = _spread(underlying, expiry, 22500, 21500, 3)
    prices = {first_long.pk: Decimal(10), second_long.pk: Decimal(10)}       # 10 x 50 = 500 premium each
    contributions = [
        _leg(1, first_short, -1), _leg(1, first_long, 1),
        _leg(2, second_short, -1), _leg(2, second_long, 1),
    ]

    rejected = _option_entry_collateral_rejections(contributions, account=portfolio.account,
                                                   portfolio=portfolio, reference_prices=prices)

    assert [item["strategy_instance_id"] for item in rejected] == [2]  # priority order: the first one fits
    assert rejected[0]["reason"] == "INSUFFICIENT_OPTION_COLLATERAL"
    assert Decimal(rejected[0]["required_collateral"]) == Decimal(50500)
    assert Decimal(rejected[0]["available_cash"]) == Decimal(98000) - Decimal(50500)


def test_exits_and_held_structures_are_never_held_back():
    portfolio, underlying = _portfolio(), _underlying()
    portfolio.account.available_cash = 0
    portfolio.account.save(update_fields=["available_cash"])
    expiry = date.today() + timedelta(days=5)
    short, long_ = _spread(underlying, expiry, 22000, 21000, 5)
    contributions = [
        _leg(1, short, 0, -1, exit=True), _leg(1, long_, 0, 1, exit=True),  # closing
        _leg(2, short, -1, -1), _leg(2, long_, 1, 1),                        # holding, nothing new
    ]
    assert _option_entry_collateral_rejections(contributions, account=portfolio.account,
                                               portfolio=portfolio, reference_prices={}) == []


def test_the_check_follows_the_option_risk_switches():
    portfolio, underlying = _portfolio(), _underlying()
    portfolio.account.available_cash = 0
    portfolio.account.save(update_fields=["available_cash"])
    short, long_ = _spread(underlying, date.today() + timedelta(days=5), 22000, 21000, 7)
    contributions = [_leg(1, short, -1), _leg(1, long_, 1)]
    kwargs = dict(account=portfolio.account, portfolio=portfolio, reference_prices={})
    assert len(_option_entry_collateral_rejections(contributions, **kwargs)) == 1
    with override_settings(PORTFOLIO_OPTION_ENTRY_COLLATERAL_CHECK=False):
        assert _option_entry_collateral_rejections(contributions, **kwargs) == []
    with override_settings(OPTION_PRETRADE_RISK_ENABLED=False):
        assert _option_entry_collateral_rejections(contributions, **kwargs) == []


# ------------------------------------------------------------- 4. strategy page path

@pytest.mark.parametrize("timeframe, path", [("5m", "TWO_SIDED_SELECTOR"), ("1d", "RANKED_TEMPLATES")])
def test_the_strategy_api_says_which_entry_path_an_option_strategy_runs(client, timeframe, path):
    from apps.strategies.framework import create_instance

    portfolio, underlying = _portfolio(), _underlying()
    instance, _ = create_instance(name="IC", definition_key="IRON_CONDOR", portfolio=portfolio,
                                  instrument_id=underlying.pk, timeframe=timeframe, parameters={"lots": 1},
                                  target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False)
    option = client.get(f"/api/v1/strategy-instances/{instance.pk}/").json()["data"]["option_execution"]
    assert option["engine_path"] == path
    assert (option["selector_trading_days"] is not None) == (path == "TWO_SIDED_SELECTOR")


# ------------------------------------------- 5. operator flatten of an option structure (17 Nov incident)

def _held_condor(drift_threshold="0.01"):
    """Today's case: a 1-lot condor whose wings are worth less than the drift threshold, the shorts more."""
    from apps.allocation.models import RebalancePolicy
    from apps.market_streams.models import InstrumentMarketState
    from apps.strategies.framework import create_instance

    portfolio, underlying = _portfolio(), _underlying()  # NAV 100,000; multiplier 50
    RebalancePolicy.objects.create(portfolio=portfolio, mode="PAPER", instrument_drift_threshold=drift_threshold,
                                   minimum_trade_notional=1, fee_buffer=0, cash_buffer_percent=0, maximum_turnover=2)
    instance, _ = create_instance(name="IC", definition_key="IRON_CONDOR", portfolio=portfolio,
                                  instrument_id=underlying.pk, timeframe="5m", parameters={"lots": 1},
                                  target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False)
    expiry = date.today() + timedelta(days=6)
    legs = {}
    for index, (strike, right, quantity, price) in enumerate(
            [(22000, "P", -1, 30), (21000, "P", 1, 10), (24000, "C", -1, 30), (25000, "C", 1, 10)]):
        leg = _option(underlying, expiry, strike, right, 40 + index)
        InstrumentMarketState.objects.create(instrument=leg, status="FRESH", reference_price=price,
                                             latest_event_at=timezone.now(), stale_after_seconds=3600)
        StrategyAttributedPosition.objects.create(strategy_instance=instance, portfolio=portfolio, instrument=leg,
                                                  quantity=quantity, average_cost=price)
        PortfolioPosition.objects.create(portfolio=portfolio, instrument=leg, quantity=quantity, average_cost=price)
        legs[(strike, right)] = leg
    return portfolio, instance, legs


def test_an_option_flatten_closes_every_leg_exactly_and_buys_back_shorts_first():
    from apps.position_sizing.models import PositionSizingDecision
    from apps.strategies.framework import flatten_instance

    portfolio, instance, legs = _held_condor()
    flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    assert snapshot.status == "READY", snapshot.rejected_targets
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "flatten-condor", target_snapshot=snapshot, automatic=True)

    assert not run.targets.filter(suppressed=True).exists()  # before: both wings skipped as BELOW_DRIFT_THRESHOLD
    intents = {intent.instrument_id: intent for intent in OrderIntent.objects.filter(rebalance=run)}
    assert len(intents) == 4 and all(Decimal(i.quantity) == 1 for i in intents.values())
    shorts = [legs[(22000, "P")].pk, legs[(24000, "C")].pk]
    wings = [legs[(21000, "P")].pk, legs[(25000, "C")].pk]
    assert all(intents[pk].side == "BUY" and intents[pk].eligible for pk in shorts)       # stage 0: buy back shorts
    assert all(intents[pk].side == "SELL" and not intents[pk].eligible for pk in wings)   # stage 1: after the shorts
    assert run.phase == "OPTION_HEDGES"
    # exact option legs never go through the stock ADV sizer (options have no ADV -> it approved zero)
    assert not PositionSizingDecision.objects.filter(order_intent__rebalance=run).exists()


def test_an_operator_flatten_does_not_go_stale_while_waiting():
    from apps.strategies.framework import flatten_instance
    from apps.strategies.models import StrategyTarget

    portfolio, instance, _legs = _held_condor()
    flatten_instance(instance)
    old = timezone.now() - timedelta(hours=3)
    StrategyTarget.objects.filter(strategy_instance=instance).update(signal_time=old, created_at=old)
    StrategyRun.objects.filter(strategy_instance=instance).update(completed_at=old)
    snapshot = build_portfolio_target_snapshot(portfolio)
    assert snapshot.status == "READY", snapshot.rejected_targets
    assert not any(item.get("reason") == "STALE_TARGET" for item in snapshot.rejected_targets)


def test_holding_a_disabled_option_strategy_trades_nothing():
    portfolio, instance, _legs = _held_condor()
    instance.enabled = False
    instance.state = "PAUSED"
    instance.save(update_fields=["enabled", "state"])
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "hold-condor", target_snapshot=snapshot, automatic=True)
    assert not OrderIntent.objects.filter(rebalance=run).exists()


@override_settings(PORTFOLIO_LIFECYCLE_EXACT_QUANTITY=False)
def test_the_switch_restores_the_previous_weight_based_flatten():
    from apps.strategies.framework import flatten_instance

    portfolio, instance, _legs = _held_condor()
    flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "flatten-old", target_snapshot=snapshot, automatic=True)
    assert set(run.targets.filter(suppressed=True).values_list("suppression_reason", flat=True)) == {"BELOW_DRIFT_THRESHOLD"}


# --------------------------------------------- 6. a rejected sell ends the run instead of freezing it

def test_a_sell_rejected_before_any_order_ends_the_run_and_frees_the_portfolio():
    from apps.rebalancing.services import advance_rebalance

    portfolio = make_portfolio("sells-rejected")
    held, wanted = make_instrument("HELDX"), make_instrument("WANTEDX")
    seller, _v, _r, seller_target = make_strategy(portfolio, held, "seller")
    make_strategy(portfolio, wanted, "buyer", weight="0.10")
    _quantity_target(seller_target, 0)
    StrategyAttributedPosition.objects.create(strategy_instance=seller, portfolio=portfolio, instrument=held,
                                              quantity=10)
    PortfolioPosition.objects.create(portfolio=portfolio, instrument=held, quantity=10)
    PortfolioTargetCoordination.objects.create(portfolio=portfolio, needs_coordination=True)
    run = coordinate_portfolio(portfolio.pk)
    assert run.phase == "SELLS"
    sell = OrderIntent.objects.get(rebalance=run, side="SELL")
    OrderIntent.objects.filter(pk=sell.pk).update(operation_status="RISK_REJECTED")  # e.g. sizing approved zero

    run = advance_rebalance(run)

    assert run.status == "FAILED" and run.phase == "BLOCKED"  # buys stay unsent, as for a failed sell order
    assert not OrderIntent.objects.get(rebalance=run, side="BUY").eligible
    coordination = PortfolioTargetCoordination.objects.get(portfolio=portfolio)
    assert coordination.status != "ACTIVE" and coordination.active_rebalance_id is None
