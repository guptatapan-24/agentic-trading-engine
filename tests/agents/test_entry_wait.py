"""Agents wait while an option entry is being built, for two bars of the strategy's timeframe.

Replays the two paper-trading incidents of 29 and 30 Dec 2026:
- 29 Dec, Call Credit Spread (5 min): the long call filled, the short-call limit reached its slippage cap after one
  re-price and the execution agent cancelled it 1.5 min after it was sent; the strategy then closed the half-built
  spread at its next bar (LEG_MISSING) and the cancel was labelled HELPED.
- 30 Dec, RPS Options Auto Selector #26: 56 s after a new trade's first fill the coordinator paused it on findings that
  included the previous trade's alerts; the pause froze a lone short call with no exits.
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.utils import timezone

from apps.agents import engine
from apps.agents.base import Situation
from apps.agents.models import AgentAction, AgentSituation
from apps.agents.outcomes import check_due
from apps.agents.runtime import run_agent
from apps.agents.tools.actions import CancelOrderSpec, StrategyActionSpec, ToolError
from apps.audit.models import AuditEvent
from apps.intelligence.models import EpisodeLiveSnapshot, LiveAlert, TradeEpisode, TradeEpisodeLeg
from apps.intelligence.services import live
from apps.intelligence.services.entry_window import entry_progress, wait_seconds
from apps.strategies.models import StrategyInstance
from tests.agents.test_agents import SESSION, make_order, ok_result, set_mode
from tests.intelligence.helpers import aapl, condor_setup, portfolio, stock_strategy

pytestmark = pytest.mark.django_db


@pytest.fixture
def on(settings):
    settings.AGENTS_ENABLED = True
    settings.AGENTS_WAKE_ENQUEUE = False
    settings.INTELLIGENCE_MODEL_FAST = "test-model"
    return settings


def spread(now=SESSION, *, timeframe="5m", first_fill_ago=90, filled=("long_call",)):
    """A call credit spread (long 25450 C hedge, short 25400 C) with `filled` legs in its open trade."""
    pf, underlying, instance, legs, _snapshot, expiry = condor_setup()
    chosen = {"long_call": legs["long_call"], "short_call": legs["short_call"]}
    StrategyInstance.objects.filter(pk=instance.pk).update(timeframe=timeframe, state="ENTRY_PENDING", state_data={
        "legs": [{"instrument_id": item.pk, "role": role, "target_quantity": "65" if role == "long_call" else "-65"}
                 for role, item in chosen.items()]})
    instance.refresh_from_db()
    trade = TradeEpisode.objects.create(
        strategy_key=instance.definition.key, instance_id=instance.pk, instance_name=instance.name,
        portfolio_id=pf.pk, instrument_symbol="NIFTY", asset_family="OPTION", execution_mode="PAPER", currency="INR",
        direction="NET_CREDIT", opened_at=now - timedelta(seconds=first_fill_ago))
    for role in filled:
        TradeEpisodeLeg.objects.create(episode=trade, instrument_id=chosen[role].pk, symbol=chosen[role].symbol,
                                       role=role, entry_side="BUY" if role == "long_call" else "SELL",
                                       entry_quantity=Decimal("65"), entry_avg_price=Decimal("150"))
    return pf, instance, chosen, trade


def short_leg_at_its_cap(pf, instance, chosen, now=SESSION):
    """The short call's SELL limit after one re-price to its 50 bps cap: 153.10 -> 152.35, bid 150."""
    order = make_order(side="SELL", limit="153.10", age=90, now=now, pf=pf, instrument=chosen["short_call"],
                       instance=instance, key="sc", quote=("150.00", "150.50"))
    AgentAction.objects.create(agent="execution", tool="modify_order", risk_level="LOW", status="EXECUTED",
                               target_key=f"order:{order.internal_id}", idempotency_key="reprice-1",
                               arguments={"order_id": order.internal_id, "limit_price": "152.35"})
    return order


# ---- the wait itself -------------------------------------------------------------------------------------------------
def test_the_wait_is_two_bars_of_the_strategy_timeframe():
    assert wait_seconds("1m") == 120
    assert wait_seconds("5m") == 600
    assert wait_seconds("15m") == 1800
    assert wait_seconds("1d") == 3600  # capped


def test_wait_bars_are_a_setting(settings):
    settings.INTELLIGENCE_LIVE_THRESHOLDS = {"entry_wait_bars": 3}
    assert wait_seconds("5m") == 900


def test_an_entry_with_a_missing_leg_is_in_progress_until_every_leg_fills():
    _pf, instance, _chosen, trade = spread()
    progress = entry_progress(instance, SESSION)
    assert (progress.legs_filled, progress.legs_expected, progress.wait_seconds) == (1, 2, 600)
    assert progress.within_window(SESSION)
    assert not progress.within_window(SESSION + timedelta(minutes=9))
    TradeEpisodeLeg.objects.create(episode=trade, instrument_id=_chosen["short_call"].pk, symbol="sc", role="short_call",
                                   entry_side="SELL", entry_quantity=Decimal("65"), entry_avg_price=Decimal("152"))
    assert entry_progress(instance, SESSION) is None


# ---- 29 Dec: the execution agent cancelled the short leg ---------------------------------------------------------
def test_cap_reached_mid_entry_keeps_the_leg_working(on):
    set_mode("execution", "AUTO")
    pf, instance, chosen, _trade = spread()
    order = short_leg_at_its_cap(pf, instance, chosen)
    with mock.patch.object(engine, "cancel_order", side_effect=ok_result) as cancel:
        run = run_agent("execution", now=SESSION)
    cancel.assert_not_called()
    assert not AgentAction.objects.filter(tool="cancel_order").exists()
    row = AgentSituation.objects.get(agent="execution", key=f"reprice:{order.internal_id}")
    assert row.kind == "reprice_exhausted_entry_wait" and row.facts["entry"]["wait_seconds"] == 600
    assert run.situations[0]["path"] == "RECORDED"


def test_after_the_wait_the_cap_rule_cancels_as_before(on):
    set_mode("execution", "AUTO")
    pf, instance, chosen, _trade = spread(first_fill_ago=11 * 60)
    short_leg_at_its_cap(pf, instance, chosen)
    with mock.patch.object(engine, "cancel_order", side_effect=ok_result) as cancel:
        run_agent("execution", now=SESSION)
    cancel.assert_called_once()


def test_a_stock_order_at_its_cap_is_still_cancelled(on):
    set_mode("execution", "AUTO")
    order = make_order(side="SELL", limit="100.40", quote=("99.00", "99.50"))
    AgentAction.objects.create(agent="execution", tool="modify_order", risk_level="LOW", status="EXECUTED",
                               target_key=f"order:{order.internal_id}", idempotency_key="reprice-stock",
                               arguments={"order_id": order.internal_id, "limit_price": "99.90"})
    with mock.patch.object(engine, "cancel_order", side_effect=ok_result) as cancel:
        run_agent("execution", now=SESSION)
    cancel.assert_called_once()


def test_the_cancel_tool_refuses_a_leg_of_an_entry_being_built():
    pf, instance, chosen, _trade = spread(now=timezone.now())
    order = short_leg_at_its_cap(pf, instance, chosen, now=timezone.now())
    with pytest.raises(ToolError, match="OPTION_ENTRY_STILL_BEING_BUILT"):
        CancelOrderSpec().resolve({"order_id": order.internal_id})


def test_a_cancel_followed_by_a_leg_missing_exit_is_labelled_hurt():
    pf, instance, chosen, _trade = spread(now=timezone.now())
    order = short_leg_at_its_cap(pf, instance, chosen, now=timezone.now())
    order.status = "CANCELLED"
    order.save(update_fields=["status"])
    action = AgentAction.objects.create(
        agent="execution", tool="cancel_order", risk_level="LOW", status="VERIFIED", target_key=f"order:{order.internal_id}",
        idempotency_key="cancel-sc", arguments={"order_id": order.internal_id}, strategy_instance_id=instance.pk,
        executed_at=timezone.now() - timedelta(minutes=25), outcome_due_at=timezone.now() - timedelta(seconds=1))
    AuditEvent.objects.create(event_type="OPTION_EXIT_GATE_ALERT", actor="system:exit-gate",
                              aggregate_type="StrategyInstance", aggregate_id=str(instance.pk),
                              idempotency_key="gate-1", data={"action": "EXIT", "reason": "LEG_MISSING",
                                                              "detail": "leg not filled: short_call 25400 C (CANCELLED)"})
    check_due()
    action.refresh_from_db()
    assert action.outcome == "HURT" and action.outcome_detail["strategy_exit"]["reason"] == "LEG_MISSING"


# ---- 30 Dec: the coordinator paused #26 56 s into a new trade ------------------------------------------------------
def _finding(agent, instance, when, kind="k"):
    AgentSituation.objects.create(agent=agent, key=f"{agent}:{kind}", kind=kind, severity="HIGH", title=f"{agent} {kind}",
                                  facts={}, facts_hash="h", strategy_instance_id=instance.pk, first_seen=when,
                                  last_seen=when)


def _incidents(now):
    from apps.agents.agents.coordinator import CoordinatorAgent
    from apps.agents.base import RunContext

    return CoordinatorAgent()._incidents(RunContext(now=now, phase="SESSION", inbox=[], mode="AUTO"))


def test_no_incident_while_the_entry_is_being_built():
    now = timezone.now()
    _pf, instance, _chosen, _trade = spread(now=now, first_fill_ago=56)
    _finding("risk", instance, now, "live_alert:HEDGE_LEG_UNFILLED")
    _finding("strategy_manager", instance, now, "edge_decay")
    assert _incidents(now) == []
    assert len(_incidents(now + timedelta(minutes=11))) == 1  # still missing a leg after the wait


def test_findings_from_the_previous_trade_do_not_count():
    now = timezone.now()
    _pf, instance, _chosen, _trade = spread(now=now, first_fill_ago=60, filled=("long_call", "short_call"))
    _finding("risk", instance, now - timedelta(minutes=5), "live_alert:ADVERSE_EXCURSION")  # trade 41's alert
    _finding("strategy_manager", instance, now, "edge_decay")
    assert _incidents(now) == []
    _finding("risk", instance, now, "live_alert:SHORT_STRIKE_PROXIMITY")                   # trade 43's own
    assert len(_incidents(now)) == 1


def test_pause_is_refused_for_a_strategy_holding_an_option_trade():
    _pf, instance, _chosen, _trade = spread(now=timezone.now(), first_fill_ago=3600, filled=("long_call", "short_call"))
    with pytest.raises(ToolError, match="PAUSE_WOULD_STOP_THE_EXITS"):
        StrategyActionSpec("pause", refuse_states={"PAUSED"}).resolve({"strategy_instance_id": instance.pk})


def test_pause_is_refused_mid_entry():
    _pf, instance, _chosen, _trade = spread(now=timezone.now(), first_fill_ago=56)
    with pytest.raises(ToolError, match="OPTION_ENTRY_STILL_BEING_BUILT"):
        StrategyActionSpec("pause").resolve({"strategy_instance_id": instance.pk})


def test_a_stock_strategy_can_still_be_paused():
    instance = stock_strategy(portfolio(), aapl())
    target = StrategyActionSpec("pause").resolve({"strategy_instance_id": instance.pk})
    assert target.strategy_instance_id == instance.pk


# ---- risk agent and live alerts ------------------------------------------------------------------------------------
def test_risk_leaves_an_entry_being_built_alone(on):
    set_mode("risk", "AUTO")
    now = timezone.now()
    _pf, _instance, _chosen, trade = spread(now=now, first_fill_ago=56)
    EpisodeLiveSnapshot.objects.create(episode=trade, observed_at=now, quote_freshness="FRESH",
                                       pct_of_max_loss=Decimal("-95"), mark_pnl=Decimal("-900"))
    LiveAlert.objects.create(episode=trade, rule_id="SHORT_STRIKE_PROXIMITY", severity="HIGH", dedupe_key="strike:x",
                             text="The underlying is 0.23% from the short C strike 25500.", first_seen=now, last_seen=now)
    with mock.patch.object(engine, "strategy_action", side_effect=ok_result):
        run_agent("risk", now=now)
    assert not AgentAction.objects.filter(tool__in=["flatten_strategy", "pause_strategy"]).exists()
    assert not AgentSituation.objects.filter(agent="risk", key__startswith=("alert:")).exists()


def test_hedge_leg_alert_waits_for_the_timeframe(settings):
    now = timezone.now()
    _pf, instance, _chosen, trade = spread(now=now, first_fill_ago=90)
    t = live.thresholds()
    legs = list(trade.legs.all())
    live._structural_alerts(trade, instance, legs, now, t, entry_progress(instance, now, trade))
    assert not LiveAlert.objects.filter(rule_id="HEDGE_LEG_UNFILLED").exists()   # 90 s on a 5 min strategy
    later = now + timedelta(minutes=11)
    live._structural_alerts(trade, instance, legs, later, t, entry_progress(instance, later, trade))
    alert = LiveAlert.objects.get(rule_id="HEDGE_LEG_UNFILLED")
    assert alert.text.startswith("Only 1 of 2 legs") and alert.details["wait_seconds"] == 600


# ---- fewer repeat decisions ----------------------------------------------------------------------------------------
def test_a_moving_pnl_does_not_reopen_a_decided_alert():
    first = Situation(key="alert:1", kind="k", title="t", facts={"trade": {"mark_pnl": -900.0}},
                      decision_facts={"alert": 1, "loss_bucket_pct": 50})
    tick = Situation(key="alert:1", kind="k", title="t", facts={"trade": {"mark_pnl": -912.5}},
                     decision_facts={"alert": 1, "loss_bucket_pct": 50})
    worse = Situation(key="alert:1", kind="k", title="t", facts={"trade": {"mark_pnl": -1100.0}},
                      decision_facts={"alert": 1, "loss_bucket_pct": 60})
    assert first.facts_hash() == tick.facts_hash() != worse.facts_hash()
