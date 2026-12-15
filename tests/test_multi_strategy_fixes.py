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

@pytest.mark.parametrize("timeframe, path", [("5m", "RANKED_TEMPLATES"), ("1d", "RANKED_TEMPLATES")])
def test_the_strategy_api_says_which_entry_path_an_option_strategy_runs(client, timeframe, path):
    from apps.strategies.framework import create_instance

    portfolio, underlying = _portfolio(), _underlying()
    instance, _ = create_instance(name="IC", definition_key="IRON_CONDOR", portfolio=portfolio,
                                  instrument_id=underlying.pk, timeframe=timeframe, parameters={"lots": 1},
                                  target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False)
    option = client.get(f"/api/v1/strategy-instances/{instance.pk}/").json()["data"]["option_execution"]
    assert option["engine_path"] == path
    assert option["selector_trading_days"] is None  # the two-sided selector was removed on 17 Nov 2026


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


# ------------------- 7. a blocked run's unsent intent must not hide an open short (17 Nov, runs 239 -> 240)

def _leftover_buy(portfolio, leg, *, run=None, status="PENDING", eligible=False, key="leftover"):
    """An intent that never got an order, like run 239's BUY of the short 25450 CE."""
    return OrderIntent.objects.create(rebalance=run, portfolio=portfolio, instrument=leg, side="BUY", quantity=1,
                                      operation_status=status, eligible=eligible, idempotency_key=key)


def test_an_ended_runs_unsent_buy_no_longer_hides_the_short_from_the_next_flatten():
    from apps.strategies.framework import flatten_instance

    portfolio, instance, legs = _held_condor()
    short_call = legs[(24000, "C")]
    ended = RebalanceRun.objects.create(portfolio=portfolio, trigger="STRATEGY_TARGETS", mode="PAPER",
                                        status="FAILED", phase="BLOCKED", idempotency_key="run-239")
    _leftover_buy(portfolio, short_call, run=ended)  # data written before the fix stays PENDING forever
    flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    assert Decimal(snapshot.current_positions[str(short_call.pk)]["projected_quantity"]) == -1  # before: 0

    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "flatten-240", target_snapshot=snapshot, automatic=True)

    intents = {intent.instrument_id: intent for intent in OrderIntent.objects.filter(rebalance=run)}
    assert len(intents) == 4  # before: 3, the short call was skipped as BELOW_MINIMUM_QUANTITY
    assert intents[short_call.pk].side == "BUY" and intents[short_call.pk].eligible


def test_an_unsent_intent_of_a_run_still_in_progress_keeps_its_reservation():
    portfolio, _instance, legs = _held_condor()
    short_call = legs[(24000, "C")]
    active = RebalanceRun.objects.create(portfolio=portfolio, trigger="STRATEGY_TARGETS", mode="PAPER",
                                         status="EXECUTING", phase="OPTION_SHORTS", idempotency_key="run-active")
    _leftover_buy(portfolio, short_call, run=active, status="QUEUED", eligible=True)
    snapshot = build_portfolio_target_snapshot(portfolio)
    assert Decimal(snapshot.current_positions[str(short_call.pk)]["projected_quantity"]) == 0


def test_a_blocked_option_exit_releases_its_unsent_wing_sells():
    from apps.rebalancing.services import advance_rebalance
    from apps.strategies.framework import flatten_instance

    portfolio, instance, legs = _held_condor()
    flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "flatten-blocked", target_snapshot=snapshot, automatic=True)
    assert run.phase == "OPTION_HEDGES"
    OrderIntent.objects.filter(rebalance=run, side="BUY").update(operation_status="RISK_REJECTED")

    run = advance_rebalance(run)

    assert run.phase == "BLOCKED"
    wings = OrderIntent.objects.filter(rebalance=run, side="SELL")
    assert wings.count() == 2
    assert all(w.operation_status == "FAILED" and not w.eligible for w in wings)
    assert all(w.operation_error.startswith("REBALANCE_ENDED_UNSENT") for w in wings)
    assert all(Decimal(row["reserved_signed_order_intents"]) == 0
               for row in build_portfolio_target_snapshot(portfolio).current_positions.values())


def test_a_blocked_sell_stage_releases_its_unsent_buys():
    from apps.rebalancing.services import advance_rebalance

    portfolio = make_portfolio("sells-release")
    held, wanted = make_instrument("HELDR"), make_instrument("WANTEDR")
    seller, _v, _r, seller_target = make_strategy(portfolio, held, "seller")
    make_strategy(portfolio, wanted, "buyer", weight="0.10")
    _quantity_target(seller_target, 0)
    StrategyAttributedPosition.objects.create(strategy_instance=seller, portfolio=portfolio, instrument=held,
                                              quantity=10)
    PortfolioPosition.objects.create(portfolio=portfolio, instrument=held, quantity=10)
    PortfolioTargetCoordination.objects.create(portfolio=portfolio, needs_coordination=True)
    run = coordinate_portfolio(portfolio.pk)
    OrderIntent.objects.filter(rebalance=run, side="SELL").update(operation_status="RISK_REJECTED")

    advance_rebalance(run)

    buy = OrderIntent.objects.get(rebalance=run, side="BUY")
    assert buy.operation_status == "FAILED" and buy.operation_error.startswith("REBALANCE_ENDED_UNSENT")


def test_wings_are_never_sold_while_a_short_being_closed_gets_no_buy_back():
    from apps.strategies.framework import flatten_instance

    portfolio, instance, legs = _held_condor()
    short_call = legs[(24000, "C")]
    # A live reservation (an intent not tied to any run) makes the short look covered: no buy-back is planned.
    _leftover_buy(portfolio, short_call, status="QUEUED", eligible=True, key="manual-cover")
    flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "flatten-guard", target_snapshot=snapshot, automatic=True)

    targets = {row.instrument_id: row for row in run.targets.all()}
    for wing in (legs[(21000, "P")], legs[(25000, "C")]):
        assert targets[wing.pk].suppressed and targets[wing.pk].suppression_reason == "SHORT_LEG_NOT_COVERED"
    intents = OrderIntent.objects.filter(rebalance=run)
    assert not intents.filter(side="SELL").exists()  # no wing is sold
    assert intents.filter(side="BUY", instrument=legs[(22000, "P")]).exists()  # the covered short still closes


def test_the_guard_leaves_a_normal_flatten_alone():
    from apps.strategies.framework import flatten_instance

    portfolio, instance, _legs = _held_condor()
    flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "flatten-normal", target_snapshot=snapshot, automatic=True)
    assert not run.targets.filter(suppression_reason="SHORT_LEG_NOT_COVERED").exists()
    assert OrderIntent.objects.filter(rebalance=run).count() == 4


# ------------------------------------------- errorfixx.md F6: stage of an order netted across option strategies

class _Snapshot:
    def __init__(self, *rows):
        self.target_contributions = [
            {"instrument_id": 7, "target_metadata": {"option_strategy": "IRON_CONDOR", **metadata}} for metadata in rows
        ]


@pytest.mark.parametrize("rows, delta, stage", [
    # One strategy: unchanged (buy protection first, shorts after; exits cover shorts first).
    (({"hedge_first": True},), Decimal(65), 0),
    (({"hedge_first": False},), Decimal(-65), 1),
    (({"exit": True},), Decimal(65), 0),
    (({"exit": True},), Decimal(-65), 1),
    # A's long protection and B's short on the same contract, net SELL: it opens a short, so it waits for hedges.
    (({"hedge_first": True}, {"hedge_first": False}), Decimal(-65), 1),
    # Net BUY on the same pair: protection, first.
    (({"hedge_first": True}, {"hedge_first": False}), Decimal(65), 0),
    # A exits (covers its short) while B enters a short, net SELL: still a sell, after the buys.
    (({"exit": True}, {"hedge_first": False}), Decimal(-65), 1),
])
def test_a_netted_option_order_is_staged_by_its_own_direction(rows, delta, stage):
    from apps.rebalancing.services import _option_execution_stage
    assert _option_execution_stage(_Snapshot(*rows), 7, delta) == stage


def test_a_contract_without_option_strategies_has_no_option_stage():
    from apps.rebalancing.services import _option_execution_stage
    assert _option_execution_stage(None, 7, Decimal(1)) is None
    snapshot = _Snapshot()
    snapshot.target_contributions = [{"instrument_id": 7, "target_metadata": {}}]
    assert _option_execution_stage(snapshot, 7, Decimal(1)) is None


# ------------------------------------------------ errorfixx.md F5: strategy books proven to disagree with the broker

def _books(name, *, claim, broker, snapshots=2, books_moved_after_snapshot=False, target=None):
    from apps.broker_gateway.models import BrokerPositionSnapshot
    portfolio = make_portfolio(name)
    instrument = make_instrument(name.upper()[:8])
    strategy, _v, _r, target_row = make_strategy(portfolio, instrument, "s", state="FLAT")
    _quantity_target(target_row, claim if target is None else target)
    PortfolioPosition.objects.create(portfolio=portfolio, instrument=instrument, quantity=broker)
    position = StrategyAttributedPosition.objects.create(strategy_instance=strategy, portfolio=portfolio,
                                                         instrument=instrument, quantity=claim)
    later = timezone.now() + timedelta(seconds=5)
    StrategyAttributedPosition.objects.filter(pk=position.pk).update(updated_at=timezone.now() - timedelta(hours=1))
    rows = [{"conid": instrument.broker_contract.conid, "quantity": str(broker)}] if broker else []
    for index in range(snapshots):
        BrokerPositionSnapshot.objects.create(
            broker_account=portfolio.account, snapshot_key=f"{name}-{index}", complete=True, status="COMPLETED",
            positions=rows, completed_at=timezone.now() - timedelta(minutes=10 - index),
        )
    if books_moved_after_snapshot:
        StrategyAttributedPosition.objects.filter(pk=position.pk).update(updated_at=later)
    return portfolio, instrument


def test_a_claim_the_broker_does_not_hold_is_found():
    from apps.rebalancing.services import strategy_claims_without_broker_position
    portfolio, instrument = _books("phantom", claim=65, broker=0)
    assert strategy_claims_without_broker_position(portfolio, [instrument.pk]) == {
        instrument.pk: {"strategies": "65", "broker": "0"}}


@pytest.mark.parametrize("kwargs", [
    {"claim": 65, "broker": 65},                                     # books and broker agree
    {"claim": 65, "broker": 130},                                    # the rest is a manual holding
    {"claim": -65, "broker": -65},
    {"claim": 65, "broker": 0, "snapshots": 1},                      # not proven by two broker reports
    {"claim": 65, "broker": 0, "books_moved_after_snapshot": True},  # a fill may still be on its way
])
def test_the_seatbelt_never_fires_without_a_proven_mismatch(kwargs):
    from apps.rebalancing.services import strategy_claims_without_broker_position
    portfolio, instrument = _books(f"ok-{abs(hash(str(kwargs))) % 10**6}", **kwargs)
    assert strategy_claims_without_broker_position(portfolio, [instrument.pk]) == {}


def test_the_planner_holds_only_the_order_on_the_mismatched_contract():
    """11 Dec: the put credit spread's stop-loss exit bought back a short the broker no longer held; the order
    opened a new long instead of closing anything. Orders are planned as broker quantity plus each strategy's
    change, so an exit of a claim the broker has not got always opens a position."""
    portfolio, instrument = _books("phantom-plan", claim=-5, broker=0, target=0)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "phantom-plan", target_snapshot=snapshot, automatic=True)
    assert not OrderIntent.objects.filter(rebalance=run, eligible=True).exists()
    from apps.allocation.models import TargetPortfolioPosition
    row = TargetPortfolioPosition.objects.get(rebalance=run, instrument=instrument)
    assert row.suppression_reason == "STRATEGY_BOOKS_DO_NOT_MATCH_BROKER"
    from apps.audit.models import AuditEvent
    assert AuditEvent.objects.filter(event_type="rebalance.books_mismatch", aggregate_id=str(run.pk)).exists()


# ------------------------------- errorfixx.md F10: Zerodha logged out (06:00 IST token expiry) => prices go stale

@pytest.mark.parametrize("stale", [True, False])
def test_no_order_is_planned_on_a_stale_price_entry_or_exit(stale):
    from apps.market_streams.models import InstrumentMarketState
    for name, claim, target in ((f"st-en-{stale}", 0, 5), (f"st-ex-{stale}", 5, 0)):
        portfolio = make_portfolio(name)
        instrument = make_instrument(name.upper()[:8])
        strategy, _v, _r, target_row = make_strategy(portfolio, instrument, "s", state="FLAT")
        _quantity_target(target_row, target)
        if claim:
            StrategyAttributedPosition.objects.create(strategy_instance=strategy, portfolio=portfolio,
                                                      instrument=instrument, quantity=claim)
            PortfolioPosition.objects.create(portfolio=portfolio, instrument=instrument, quantity=claim)
        if stale:
            InstrumentMarketState.objects.filter(instrument=instrument).update(
                latest_event_at=timezone.now() - timedelta(hours=8))   # last tick before the token expired
        PortfolioTargetCoordination.objects.create(portfolio=portfolio, needs_coordination=True)
        coordinate_portfolio(portfolio.pk)
        assert OrderIntent.objects.filter(portfolio=portfolio).exists() is not stale, name


# ------------------------------ 15 Dec 2026: four strategies sharing contracts exit on the same bar

def _books_of(portfolio, underlying, expiry, books):
    """Hold each strategy's legs ({name: {(strike, right): quantity}}) and the broker's net of them."""
    from apps.market_streams.models import InstrumentMarketState
    from apps.strategies.framework import create_instance

    instruments, net, instances = {}, {}, {}
    for name, legs in books.items():
        instances[name], _ = create_instance(
            name=name, definition_key="IRON_CONDOR", portfolio=portfolio, instrument_id=underlying.pk, timeframe="5m",
            parameters={"lots": 1}, target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False)
        for key, quantity in legs.items():
            if key not in instruments:
                leg = instruments[key] = _option(underlying, expiry, *key, 60 + len(instruments))
                InstrumentMarketState.objects.create(instrument=leg, status="FRESH", reference_price=10,
                                                     latest_event_at=timezone.now(), stale_after_seconds=3600)
            StrategyAttributedPosition.objects.create(strategy_instance=instances[name], portfolio=portfolio,
                                                      instrument=instruments[key], quantity=quantity, average_cost=10)
            net[key] = net.get(key, 0) + quantity
    for key, quantity in net.items():
        PortfolioPosition.objects.create(portfolio=portfolio, instrument=instruments[key], quantity=quantity,
                                         average_cost=10)
    return instances, instruments


def _flatten_all(books, key):
    from apps.allocation.models import RebalancePolicy
    from apps.strategies.framework import flatten_instance

    portfolio, underlying = _portfolio(), _underlying()
    RebalancePolicy.objects.create(portfolio=portfolio, mode="PAPER", minimum_trade_notional=1, fee_buffer=0,
                                   cash_buffer_percent=0, maximum_turnover=2)
    instances, instruments = _books_of(portfolio, underlying, date.today() + timedelta(days=6), books)
    for instance in instances.values():
        flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", key, target_snapshot=snapshot, automatic=True)
    orders = {key: (i.side, int(i.quantity)) for key, leg in instruments.items()
              for i in OrderIntent.objects.filter(rebalance=run, instrument=leg)}
    return run, instances, instruments, orders


def test_every_hedge_is_sold_when_another_strategys_sells_absorb_a_buy_back():
    run, instances, instruments, orders = _flatten_all({
        "condor": {(25800, "P"): 1, (25850, "P"): -1, (26050, "C"): -1, (26100, "C"): 1},
        "spread": {(25950, "C"): -1, (26000, "C"): 1},
        "butterfly": {(25800, "P"): 1, (25900, "P"): -1, (25900, "C"): -1, (26000, "C"): 1},
        "auto": {(25750, "P"): 1, (25800, "P"): -1, (26000, "C"): -1, (26050, "C"): 1},
    }, "exit-15-dec")
    assert not run.targets.filter(suppression_reason="SHORT_LEG_NOT_COVERED").exists()  # before: 4 hedges held back
    assert orders == {
        (25850, "P"): ("BUY", 1), (25950, "C"): ("BUY", 1), (25900, "P"): ("BUY", 1), (25900, "C"): ("BUY", 1),
        (25800, "P"): ("SELL", 1), (26000, "C"): ("SELL", 1), (25750, "P"): ("SELL", 1), (26100, "C"): ("SELL", 1),
    }
    # The shorts are still bought back before any hedge is sold.
    assert not OrderIntent.objects.filter(rebalance=run, side="SELL", eligible=True).exists()
    # The net sell credits each strategy its own trade: the auto selector its buy-back, the others their sells.
    intent = OrderIntent.objects.get(rebalance=run, instrument=instruments[(26000, "C")])
    split = {row.strategy_instance_id: int(row.allocated_quantity) for row in intent.attributions.all()}
    assert {name: split[item.pk] for name, item in instances.items() if split.get(item.pk)} == {
        "spread": -1, "butterfly": -1, "auto": 1}


def test_two_identical_condors_exit_together_in_full():
    legs = {(25800, "P"): 1, (25850, "P"): -1, (26050, "C"): -1, (26100, "C"): 1}
    run, _instances, _instruments, orders = _flatten_all({"one": legs, "two": dict(legs)}, "exit-two-condors")
    assert not run.targets.filter(suppressed=True).exists()
    assert orders == {(25800, "P"): ("SELL", 2), (25850, "P"): ("BUY", 2),
                      (26050, "C"): ("BUY", 2), (26100, "C"): ("SELL", 2)}


# ------------------ 15 Dec 2026: the butterfly's put hedge was offset at the broker by a condor's short put

CONDOR_BOOK = {(25800, "P"): 1, (25850, "P"): -1, (26050, "C"): -1, (26100, "C"): 1}
BUTTERFLY_BOOK = {(25850, "P"): 1, (25950, "C"): -1, (26050, "C"): 1}          # three of its four legs
GATEWAY = {"connected": True, "reconciled": True, "mode": "paper"}


def _rich_portfolio():
    from apps.allocation.models import RebalancePolicy
    portfolio, underlying = _portfolio(), _underlying()
    account = portfolio.account
    account.net_liquidation = account.available_cash = account.buying_power = 1_000_000
    account.save()
    RebalancePolicy.objects.create(portfolio=portfolio, mode="PAPER", minimum_trade_notional=1, fee_buffer=0,
                                   cash_buffer_percent=0, maximum_turnover=2)
    return portfolio, underlying


@pytest.mark.parametrize("condor_wing, decision", [(True, "APPROVED"), (False, "REJECTED")])
def test_a_short_whose_hedge_is_netted_at_the_broker_is_approved_only_when_the_account_is_covered(condor_wing, decision):
    from apps.market_streams.models import InstrumentMarketState
    from apps.risk.services import evaluate_intent

    portfolio, underlying = _rich_portfolio()
    expiry = date.today() + timedelta(days=6)
    condor = {key: quantity for key, quantity in CONDOR_BOOK.items() if condor_wing or key != (25800, "P")}
    instances, instruments = _books_of(portfolio, underlying, expiry, {"condor": condor, "butterfly": BUTTERFLY_BOOK})
    assert PortfolioPosition.objects.get(instrument=instruments[(25850, "P")]).quantity == 0
    short = _option(underlying, expiry, 25950, "P", 90)
    InstrumentMarketState.objects.create(instrument=short, status="FRESH", reference_price=10,
                                         latest_event_at=timezone.now(), stale_after_seconds=3600)
    from apps.strategies.framework import evaluate_instance
    butterfly = instances["butterfly"]
    StrategyAttributedPosition.objects.filter(strategy_instance=butterfly).delete()  # select all four legs
    butterfly.enabled, butterfly.state = True, "FLAT"
    butterfly.save(update_fields=["enabled", "state"])
    legs = [{"instrument_id": item.pk, "role": f"{side}-{right}", "side": side, "ratio": 1, "right": right,
             "strike": str(strike), "expiration": expiry.isoformat(), "multiplier": "50"}
            for (strike, right), side, item in (
                ((25850, "P"), "BUY", instruments[(25850, "P")]), ((25950, "P"), "SELL", short),
                ((25950, "C"), "SELL", instruments[(25950, "C")]), ((26050, "C"), "BUY", instruments[(26050, "C")]))]
    evaluate_instance(butterfly, bar={
        "bar_id": "fly", "window_end": timezone.now().isoformat(), "is_final": True,
        "option_context": {"status": "READY", "selected_strategy": "IRON_CONDOR", "entry_score": "80",
                           "reason": "ok", "legs": legs}}, indicators={}, event_id="fly")
    for key, quantity in BUTTERFLY_BOOK.items():
        StrategyAttributedPosition.objects.create(strategy_instance=butterfly, portfolio=portfolio,
                                                  instrument=instruments[key], quantity=quantity, average_cost=10)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "fly", target_snapshot=snapshot, automatic=True)
    intent = OrderIntent.objects.get(rebalance=run, instrument=short)
    assert intent.side == "SELL"
    assert evaluate_intent(intent, GATEWAY)[0] == decision


def test_closing_a_hedge_that_is_netted_at_the_broker_is_approved_while_the_account_stays_covered():
    """Flattening the butterfly alone sells a 25850 put the broker shows as 0; the condor's 25800 put covers it."""
    from apps.risk.services import evaluate_intent
    from apps.strategies.framework import flatten_instance

    portfolio, underlying = _rich_portfolio()
    instances, instruments = _books_of(portfolio, underlying, date.today() + timedelta(days=6),
                                       {"condor": CONDOR_BOOK, "butterfly": BUTTERFLY_BOOK})
    flatten_instance(instances["butterfly"])
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "fly-flat", target_snapshot=snapshot, automatic=True)
    intent = OrderIntent.objects.get(rebalance=run, instrument=instruments[(25850, "P")])
    OrderIntent.objects.filter(pk=intent.pk).update(eligible=True)  # the buy-back has filled
    assert intent.side == "SELL" and evaluate_intent(intent, GATEWAY)[0] == "APPROVED"
