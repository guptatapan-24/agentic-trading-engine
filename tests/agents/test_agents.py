"""Agents (apps/agents): framework, guard, approvals, memory, outcomes, the three phase-1 agents and the API.

The model is a scripted stand-in (no network). Engine calls go through the real order view in one test and are
replaced by a stub elsewhere, so each test checks the agents' own decisions.
"""
import json
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client
from django.utils import timezone

from apps.agents import actions, bus, clock, engine, guard, memory, outcomes, supervisor
from apps.agents.base import Situation
from apps.agents.models import (AgentAction, AgentDailyReport, AgentMessage, AgentSituation, AgentState,
                                AgentTaskRun)
from apps.agents.runtime import ensure_state, run_agent
from apps.intelligence.llm.base import ChatResult, LlmUsage
from apps.intelligence.models import LlmRunLog
from apps.instruments.models import Instrument
from apps.market_streams.models import InstrumentMarketState
from apps.oms.models import Order, OrderIntent
from tests.intelligence.helpers import aapl, portfolio, stock_strategy

pytestmark = pytest.mark.django_db
IST = ZoneInfo("Asia/Kolkata")
# Tuesday 22 Dec 2026, IST.
SESSION = datetime(2026, 12, 22, 11, 0, tzinfo=IST)
PRE_OPEN = datetime(2026, 12, 22, 8, 50, tzinfo=IST)
AFTER_REPORT = datetime(2026, 12, 22, 16, 45, tzinfo=IST)
NIGHT = datetime(2026, 12, 22, 23, 0, tzinfo=IST)


@pytest.fixture
def on(settings):
    settings.AGENTS_ENABLED = True
    settings.AGENTS_WAKE_ENQUEUE = False
    return settings


def set_mode(name, mode):
    ensure_state(name)
    AgentState.objects.filter(name=name).update(mode=mode)


def ok_result(*args, **kwargs):
    return engine.EngineCallResult(202, {"ok": True, "data": {"queued": True}, "error": None})


def fail_result(*args, **kwargs):
    return engine.EngineCallResult(400, {"ok": False, "data": None, "error": {"code": "INVALID_ORDER", "message": "x"}})


def make_order(*, origin="STRATEGY", status="ACKNOWLEDGED", order_type="LMT", limit="100", side="BUY", age=90,
               now=SESSION, pf=None, instrument=None, instance=None, key="1", quote=("99.90", "100.40"), fresh=True):
    pf = pf or portfolio()
    instrument = instrument or aapl()
    instrument.min_tick = Decimal("0.05")
    instrument.save(update_fields=["min_tick"])
    InstrumentMarketState.objects.update_or_create(instrument=instrument, defaults={
        "status": "FRESH" if fresh else "STALE", "reference_price": Decimal("100.10"),
        "latest_event_at": now - timedelta(seconds=5 if fresh else 3600), "quote_bid": Decimal(quote[0]),
        "quote_ask": Decimal(quote[1]), "quote_observed_at": now})
    intent = OrderIntent.objects.create(
        portfolio=pf, instrument=instrument, side=side, quantity=Decimal("10"), order_type=order_type,
        limit_price=Decimal(limit) if order_type == "LMT" else None, idempotency_key=f"agent-test-{key}",
        origin=origin, strategy_instance=instance)
    order = Order.objects.create(intent=intent, internal_id=f"ORD-{key}", status=status, quantity=Decimal("10"))
    Order.objects.filter(pk=order.pk).update(created_at=now - timedelta(seconds=age))
    order.refresh_from_db()
    return order


class ScriptedClient:
    """Stands in for REM AI: returns the scripted turns in order."""
    provider = "fake"

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = []

    def chat(self, messages, model, tools=None):
        self.calls.append({"messages": messages, "tools": tools})
        turn = self.turns.pop(0)
        return ChatResult(content=turn.get("content", ""), tool_calls=turn.get("tool_calls", []),
                          usage=LlmUsage(input_tokens=100, output_tokens=20), model=model)


def call(name, **arguments):
    return {"id": f"c-{name}", "name": name, "arguments": arguments}


# ---- off by default ----------------------------------------------------------------------------------------------
def test_agents_do_nothing_when_disabled(settings):
    settings.AGENTS_ENABLED = False
    assert supervisor.tick() == {}
    assert run_agent("execution", now=SESSION) is None
    assert AgentTaskRun.objects.count() == 0


def test_new_agents_start_in_observe(on):
    assert ensure_state("operations").mode == "OBSERVE"


# ---- clock ----------------------------------------------------------------------------------------------------------
def test_market_phases(settings):
    settings.NSE_TRADING_HOLIDAYS = ["2026-12-25"]
    assert clock.phase(PRE_OPEN) == "PRE_OPEN"
    assert clock.phase(SESSION) == "SESSION"
    assert clock.phase(AFTER_REPORT) == "POST_CLOSE"
    assert clock.phase(NIGHT) == "NIGHT"
    assert clock.phase(datetime(2026, 12, 25, 11, 0, tzinfo=IST)) == "NIGHT"   # holiday
    assert clock.phase(datetime(2026, 12, 26, 11, 0, tzinfo=IST)) == "NIGHT"   # Saturday


def test_execution_has_no_timer_outside_the_session(on):
    from apps.agents import conf

    assert conf.interval_seconds("execution", "NIGHT") is None
    assert conf.interval_seconds("execution", "SESSION") == 20
    from apps.agents.registry import get_agent

    assert get_agent("execution").has_work(NIGHT, "NIGHT") is False


# ---- execution: re-pricing -----------------------------------------------------------------------------------------
def test_reprice_moves_to_the_touch_inside_the_cap(on):
    set_mode("execution", "AUTO")
    order = make_order()
    with mock.patch.object(engine, "modify_order", side_effect=ok_result) as modify:
        run = run_agent("execution", now=SESSION)
    action = AgentAction.objects.get(tool="modify_order")
    assert run.situations[0]["path"] == "PLAYBOOK"
    assert action.status in {"EXECUTED", "VERIFIED"}
    assert action.arguments["limit_price"] == "100.40"            # the ask, on the 0.05 grid
    assert action.target_key == f"order:{order.internal_id}"
    modify.assert_called_once()
    assert modify.call_args.args[2] == {"limit_price": "100.40"}


def test_reprice_never_passes_the_slippage_cap(on, settings):
    settings.AGENTS_EXECUTION_THRESHOLDS = json.dumps({"max_slippage_bps": 20})
    set_mode("execution", "AUTO")
    make_order(quote=("99.9", "101.00"))
    with mock.patch.object(engine, "modify_order", side_effect=ok_result):
        run_agent("execution", now=SESSION)
    assert AgentAction.objects.get(tool="modify_order").arguments["limit_price"] == "100.20"  # 100 + 20 bps


def test_sell_reprices_down_to_the_bid(on):
    set_mode("execution", "AUTO")
    make_order(side="SELL", limit="100.50", quote=("100.10", "100.60"))
    with mock.patch.object(engine, "modify_order", side_effect=ok_result):
        run_agent("execution", now=SESSION)
    assert AgentAction.objects.get(tool="modify_order").arguments["limit_price"] == "100.10"


def test_observe_mode_records_but_never_calls_the_engine(on):
    make_order()
    with mock.patch.object(engine, "modify_order", side_effect=ok_result) as modify:
        run_agent("execution", now=SESSION)
    assert AgentAction.objects.get().status == "SIMULATED"
    modify.assert_not_called()


def test_same_facts_are_not_decided_twice(on):
    set_mode("execution", "AUTO")
    make_order(quote=("99.9", "100.40"))
    with mock.patch.object(engine, "modify_order", side_effect=ok_result):
        run_agent("execution", now=SESSION)
        run_agent("execution", now=SESSION + timedelta(seconds=5))
    assert AgentAction.objects.filter(tool="modify_order").count() == 1


def test_after_the_last_step_the_order_is_cancelled(on):
    set_mode("execution", "AUTO")
    order = make_order()
    for step in range(3):
        AgentAction.objects.create(agent="execution", tool="modify_order", risk_level="LOW", status="EXECUTED",
                                   target_key=f"order:{order.internal_id}", idempotency_key=f"done-{step}",
                                   arguments={"order_id": order.internal_id, "limit_price": "100.40"})
    with mock.patch.object(engine, "cancel_order", side_effect=ok_result) as cancel:
        run_agent("execution", now=SESSION)
    assert AgentAction.objects.filter(tool="cancel_order").count() == 1
    cancel.assert_called_once()


def test_stale_quote_means_no_reprice(on):
    set_mode("execution", "AUTO")
    make_order(fresh=False)
    run_agent("execution", now=SESSION)
    assert not AgentAction.objects.exists()
    assert AgentSituation.objects.get(agent="execution").kind == "reprice_waiting_quote"


def test_a_persons_order_is_never_touched(on):
    set_mode("execution", "AUTO")
    order = make_order(origin="MANUAL", age=400)
    with mock.patch.object(engine, "modify_order", side_effect=ok_result) as modify, \
            mock.patch.object(engine, "cancel_order", side_effect=ok_result) as cancel:
        run_agent("execution", now=SESSION)
    modify.assert_not_called()
    cancel.assert_not_called()
    situation = AgentSituation.objects.get(agent="execution")
    assert situation.kind == "manual_order_stuck" and situation.needs_person
    assert AgentMessage.objects.get(recipient="coordinator").topic == "manual_order_stuck"
    assert actions.submit("execution", "cancel_order", {"order_id": order.internal_id})["error"] == "MANUAL_ORDER_IS_A_PERSONS"


def test_repeated_rejections_are_escalated(on):
    pf, instrument = portfolio(), aapl()
    instance = stock_strategy(pf, instrument)
    for n in range(3):
        order = make_order(status="REJECTED", pf=pf, instrument=instrument, instance=instance, key=f"r{n}")
        Order.objects.filter(pk=order.pk).update(updated_at=SESSION - timedelta(minutes=2))
    run_agent("execution", now=SESSION)
    run_agent("execution", now=SESSION + timedelta(seconds=1))  # more than 3 situations: the rest on the next run
    topics = set(AgentMessage.objects.values_list("topic", flat=True))
    assert "repeated_rejects" in topics
    assert AgentMessage.objects.get(topic="repeated_rejects").priority == "HIGH"


def test_real_order_view_is_used_for_a_cancel(on):
    """No stub: the cancel goes through apps.core.views.orders, like the Orders page button."""
    set_mode("execution", "AUTO")
    order = make_order()
    result = actions.submit("execution", "cancel_order", {"order_id": order.internal_id, "reason": "test"})
    action = AgentAction.objects.get(pk=result["action_id"])
    assert action.engine_status in {200, 202}, action.result
    order.refresh_from_db()
    assert order.status == "CANCEL_PENDING"
    assert action.status == "VERIFIED"


# ---- guard ---------------------------------------------------------------------------------------------------------
def test_live_portfolio_needs_both_gates(on, settings):
    from tests.managed_gateway import bind_gateway_mode

    set_mode("execution", "AUTO")
    pf = portfolio(account="DU-LIVE")
    bind_gateway_mode(pf, mode="live")
    order = make_order(pf=pf)
    settings.ALLOW_LIVE_TRADING = False
    assert actions.submit("execution", "modify_order", {"order_id": order.internal_id})["blocked_reason"] == "LIVE_TRADING_DISABLED"
    settings.ALLOW_LIVE_TRADING = True
    blocked = actions.submit("execution", "modify_order", {"order_id": order.internal_id})
    assert blocked["blocked_reason"] == "LIVE_NOT_ALLOWED_FOR_THIS_AGENT"
    settings.AGENTS_LIVE_AGENTS = "execution"
    with mock.patch.object(engine, "modify_order", side_effect=ok_result):
        assert actions.submit("execution", "modify_order", {"order_id": order.internal_id})["status"] in {"EXECUTED", "VERIFIED"}


def test_cooldown_blocks_a_second_action_on_the_same_target(on):
    set_mode("execution", "AUTO")
    order = make_order()
    with mock.patch.object(engine, "cancel_order", side_effect=fail_result):
        actions.submit("execution", "cancel_order", {"order_id": order.internal_id})
    AgentAction.objects.update(status="EXECUTED")
    second = actions.submit("execution", "cancel_order", {"order_id": order.internal_id})
    assert second["status"] == "BLOCKED" and second["blocked_reason"].startswith("COOLDOWN")


def test_failing_agent_is_braked(on, settings):
    settings.AGENTS_BRAKE_FAILURES_PER_HOUR = 2
    set_mode("execution", "AUTO")
    with mock.patch.object(engine, "cancel_order", side_effect=fail_result):
        for n in range(2):
            order = make_order(key=f"b{n}", pf=portfolio(account=f"DU-B{n}"), instrument=Instrument.objects.create(
                symbol=f"B{n}", asset_class="STK", exchange="SMART", currency="USD"))
            actions.submit("execution", "cancel_order", {"order_id": order.internal_id})
    assert AgentState.objects.get(name="execution").status == "BRAKED"
    order = make_order(key="b9", pf=portfolio(account="DU-B9"), instrument=Instrument.objects.create(
        symbol="B9", asset_class="STK", exchange="SMART", currency="USD"))
    assert actions.submit("execution", "cancel_order", {"order_id": order.internal_id})["blocked_reason"] == "AGENT_BRAKED"
    assert AgentMessage.objects.filter(topic="agent_braked").exists()


# ---- approvals -----------------------------------------------------------------------------------------------------
def test_propose_waits_for_a_person_then_runs(on):
    set_mode("execution", "PROPOSE")
    order = make_order()
    result = actions.submit("execution", "modify_order", {"order_id": order.internal_id, "reason": "r"})
    assert result["status"] == "PROPOSED"
    with mock.patch.object(engine, "modify_order", side_effect=ok_result):
        action = actions.decide(result["action_id"], True, by="alice")
    assert action.status in {"EXECUTED", "VERIFIED"} and action.decided_by == "alice"


def test_high_risk_waits_for_a_person_even_in_auto(on):
    from apps.agents.tools import get

    set_mode("coordinator", "AUTO")
    instance = stock_strategy(portfolio(), aapl())
    assert get("pause_strategy").risk_level == "MEDIUM"
    with mock.patch.object(engine, "strategy_action", side_effect=ok_result):
        assert actions.submit("coordinator", "pause_strategy", {"strategy_instance_id": instance.pk})["status"] != "PROPOSED"
    tool = get("pause_strategy")
    from apps.agents import actions as actions_module

    with mock.patch.object(actions_module, "get_tool",
                           return_value=type(tool)(**{**tool.__dict__, "risk_level": "HIGH"})):
        other = stock_strategy(portfolio(account="DU-OTHER"), Instrument.objects.create(
            symbol="MSFT", asset_class="STK", exchange="SMART", currency="USD"), name="other")
        assert actions_module.submit("coordinator", "pause_strategy", {"strategy_instance_id": other.pk})["status"] == "PROPOSED"


def test_expired_proposal_cannot_be_approved(on):
    set_mode("execution", "PROPOSE")
    order = make_order()
    result = actions.submit("execution", "modify_order", {"order_id": order.internal_id})
    AgentAction.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    with pytest.raises(actions.DecisionError) as exc:
        actions.decide(result["action_id"], True, by="alice")
    assert exc.value.code == "ACTION_EXPIRED"


# ---- outcomes and memory -------------------------------------------------------------------------------------------
def test_outcome_is_measured_by_code(on):
    set_mode("execution", "AUTO")
    order = make_order()
    with mock.patch.object(engine, "modify_order", side_effect=ok_result):
        result = actions.submit("execution", "modify_order", {"order_id": order.internal_id})
    Order.objects.filter(pk=order.pk).update(status="FILLED", filled_quantity=10, average_fill_price=Decimal("100.30"))
    assert outcomes.check_due(timezone.now()) == 0                      # not due yet
    assert outcomes.check_due(timezone.now() + timedelta(minutes=6)) == 1
    action = AgentAction.objects.get(pk=result["action_id"])
    assert action.outcome == "HELPED"
    assert action.outcome_detail["slippage_vs_first_limit_bps"] == 30.0
    outcomes.relabel(action.pk, "HURT", by="alice", note="filled at a bad time")
    action.refresh_from_db()
    assert action.outcome == "HURT" and action.outcome_set_by == "alice"


def test_memory_block_shows_past_decisions_with_outcomes(on):
    for n in range(20):
        AgentAction.objects.create(agent="execution", tool="cancel_order", risk_level="LOW", status="EXECUTED",
                                   target_key="order:X", target_label="BUY 10 AAPL (X)", idempotency_key=f"m{n}",
                                   reason=f"attempt {n}", outcome="HELPED" if n % 2 else "NO_EFFECT")
    situation = Situation(key="k", kind="reprice", title="AAPL order", facts={}, target_key="order:X")
    block = memory.build("execution", situation)
    assert len(block["your_last_decisions_in_full"]) == 3
    assert "[" in block["your_earlier_decisions"][0] and "cancel_order" in block["your_earlier_decisions"][0]
    assert block["older_summary"].startswith("5 earlier decisions")
    empty = memory.build("execution", Situation(key="z", kind="x", title="t", facts={}, target_key="order:none"))
    assert empty["your_earlier_decisions"] == ["none: you have not acted on this target before"]


def test_memory_respects_its_token_budget(on, settings):
    settings.AGENTS_MEMORY_TOKENS = 300
    for n in range(20):
        AgentAction.objects.create(agent="execution", tool="cancel_order", risk_level="LOW", status="EXECUTED",
                                   target_key="order:Y", target_label="x" * 100, idempotency_key=f"t{n}", reason="y" * 300)
    block = memory.build("execution", Situation(key="k", kind="k", title="t", facts={}, target_key="order:Y"))
    assert len(block["your_earlier_decisions"]) == 1


# ---- operations ----------------------------------------------------------------------------------------------------
def _zerodha_session(status="DISCONNECTED", token=True, pf=None):
    from apps.broker_gateway.models import BrokerGatewaySession

    session = BrokerGatewaySession.objects.create(
        display_name="Zerodha main", broker="ZERODHA", username_hint="z", mode="paper", status=status,
        child_container_name="z-test", encrypted_gateway_token="x",
        encrypted_kite_access_token="cipher" if token else "",
        zerodha_token_expires_at=timezone.now() + timedelta(hours=10) if token else None)
    if pf is not None:
        pf.gateway_session = session
        pf.save(update_fields=["gateway_session"])
    return session


def test_operations_resends_a_lost_token(on):
    set_mode("operations", "AUTO")
    session = _zerodha_session()
    with mock.patch("apps.broker_gateway.zerodha.try_push_kite_token", return_value=True) as push:
        run_agent("operations", now=SESSION)
    push.assert_called_once()
    action = AgentAction.objects.get(tool="push_kite_token")
    assert action.target_key == f"session:{session.pk}" and action.status in {"EXECUTED", "VERIFIED"}


def test_login_reminder_then_page(on):
    pf = portfolio()
    stock_strategy(pf, aapl())
    _zerodha_session(status="WAITING_FOR_LOGIN", token=False, pf=pf)
    run_agent("operations", now=datetime(2026, 12, 22, 8, 40, tzinfo=IST))
    first = AgentSituation.objects.get(kind="zerodha_login_needed")
    assert first.severity == "HIGH" and first.needs_person
    run_agent("operations", now=datetime(2026, 12, 22, 9, 10, tzinfo=IST))
    assert AgentSituation.objects.get(kind="zerodha_login_needed").severity == "CRITICAL"
    stages = [m.body["stage"] for m in AgentMessage.objects.filter(topic="login_required").order_by("pk")]
    assert stages == ["reminder", "page"]


def test_data_stall_freezes_then_resumes(on):
    stalled = [{"code": "MARKET_DATA_STALLED", "severity": "CRITICAL", "title": "Market data has stopped",
                "detail": "No data for 4 min.", "since": SESSION.isoformat(), "links": []}]
    with mock.patch("apps.core.operator_alerts.compute_alerts", return_value=stalled):
        run_agent("operations", now=SESSION)
    assert AgentMessage.objects.get(topic="data_stalled").recipient == "*"
    with mock.patch("apps.core.operator_alerts.compute_alerts", return_value=[]):
        run_agent("operations", now=SESSION + timedelta(minutes=5))
    assert AgentMessage.objects.filter(topic="data_resumed").count() == 1


def test_unknown_alert_goes_to_the_model(on, settings):
    settings.INTELLIGENCE_MODEL_FAST = "test-model"
    alert = [{"code": "SOMETHING_NEW", "severity": "WARNING", "title": "New thing", "detail": "d", "since": None}]
    client = ScriptedClient([
        {"tool_calls": [call("send_message", to="coordinator", topic="needs_person", text="A person should look")]},
        {"tool_calls": [call("finish", summary="Escalated to the coordinator.")]},
    ])
    with mock.patch("apps.core.operator_alerts.compute_alerts", return_value=alert):
        run = run_agent("operations", now=SESSION, client=client)
    assert run.situations[0]["path"] == "AI"
    assert run.llm_calls == 2
    assert LlmRunLog.objects.filter(scope="AGENT:operations").count() == 2
    assert "your_memory" in client.calls[0]["messages"][1]["content"]


def test_without_a_model_judgment_waits(on, settings):
    settings.INTELLIGENCE_MODEL_FAST = ""
    settings.INTELLIGENCE_MODEL_REVIEW = ""
    alert = [{"code": "SOMETHING_NEW", "severity": "WARNING", "title": "New", "detail": "d", "since": None}]
    with mock.patch("apps.core.operator_alerts.compute_alerts", return_value=alert):
        run = run_agent("operations", now=SESSION)
    assert run.situations[0]["path"] == "SKIPPED"
    assert AgentSituation.objects.get(kind="alert_unknown").status == "OPEN"


# ---- coordinator ---------------------------------------------------------------------------------------------------
def test_scheduled_jobs_run_once_per_day(on):
    run_agent("coordinator", now=AFTER_REPORT)
    run_agent("coordinator", now=AFTER_REPORT + timedelta(minutes=1))
    assert AgentMessage.objects.filter(topic="day_plan").count() == 1
    assert AgentMessage.objects.filter(topic="close_check").count() == 1
    report = AgentDailyReport.objects.get()
    assert report.report_date.isoformat() == "2026-12-22" and report.text.startswith("Agents report")


def test_incident_from_two_agents_goes_to_the_model(on, settings):
    settings.INTELLIGENCE_MODEL_FAST = "test-model"
    instance = stock_strategy(portfolio(), aapl())
    for agent in ("execution", "operations"):
        AgentSituation.objects.create(agent=agent, key=f"{agent}:x", kind="k", severity="HIGH", title=f"{agent} problem",
                                      facts={}, facts_hash="h", strategy_instance_id=instance.pk,
                                      first_seen=timezone.now(), last_seen=timezone.now())
    client = ScriptedClient([
        {"tool_calls": [call("pause_strategy", strategy_instance_id=instance.pk, reason="two agents report problems")]},
        {"tool_calls": [call("finish", summary="Paused the strategy.")]},
    ])
    with mock.patch("apps.agents.agents.coordinator.CoordinatorAgent._jobs", return_value=[]):
        run_agent("coordinator", now=timezone.now(), client=client)
    action = AgentAction.objects.get(tool="pause_strategy")
    assert action.status == "SIMULATED"                      # coordinator is in OBSERVE
    assert action.strategy_instance_id == instance.pk


def test_messages_wake_and_are_read_once(on):
    bus.send("execution", "coordinator", "action_done", text="done")
    assert AgentState.objects.get(name="coordinator").wake_requested
    with mock.patch("apps.agents.agents.coordinator.CoordinatorAgent._jobs", return_value=[]):
        run_agent("coordinator", now=timezone.now())
    assert AgentMessage.objects.get().status == "READ"
    assert bus.inbox("coordinator") == []


def test_broadcast_reaches_every_agent_once(on):
    bus.send("operations", "*", "data_stalled", text="stall")
    assert len(bus.inbox("execution")) == 1
    bus.mark_read("execution", bus.inbox("execution"))
    assert bus.inbox("execution") == []
    assert len(bus.inbox("coordinator")) == 1


# ---- supervisor ----------------------------------------------------------------------------------------------------
def test_tick_runs_due_agents_and_restarts_stalled(on):
    with mock.patch.object(supervisor, "_enqueue", return_value=True) as enqueue:
        started = supervisor.tick(now=SESSION)
    # execution: no working orders; risk: no open trades; trader: no own book; research: no backtests
    assert set(started) == {"coordinator", "operations", "strategy_manager"}
    assert enqueue.call_count == 3
    AgentState.objects.filter(name="operations").update(status="RUNNING", lease_until=timezone.now() - timedelta(seconds=1))
    with mock.patch.object(supervisor, "_enqueue", return_value=True):
        assert supervisor.tick()["operations"] == "RESTART"     # lease clocks are wall-clock


def test_off_agents_never_run(on):
    set_mode("operations", "OFF")
    assert run_agent("operations", now=SESSION) is None


# ---- API -----------------------------------------------------------------------------------------------------------
def _client(approver=False):
    user = get_user_model().objects.create_user(username="approver" if approver else "viewer", password="pw12345678!")
    if approver:
        user.groups.add(Group.objects.get_or_create(name="agent-approvers")[0])
    client = Client()
    client.force_login(user)
    return client


def test_api_lists_agents_and_attention(on):
    client = _client()
    body = client.get("/api/v1/agents/").json()
    assert [row["name"] for row in body["data"]] == ["coordinator", "operations", "execution", "risk",
                                                     "strategy_manager", "trader", "research"]
    assert body["meta"]["can_approve"] is False
    assert client.get("/api/v1/agents/attention/").json()["ok"]


def test_only_approvers_change_things(on):
    viewer = _client()
    response = viewer.post("/api/v1/agents/execution/control/", data=json.dumps({"mode": "AUTO"}),
                           content_type="application/json", HTTP_IDEMPOTENCY_KEY="k1")
    assert response.status_code == 403
    approver = _client(approver=True)
    response = approver.post("/api/v1/agents/execution/control/", data=json.dumps({"mode": "AUTO"}),
                             content_type="application/json", HTTP_IDEMPOTENCY_KEY="k2")
    assert response.status_code == 200 and AgentState.objects.get(name="execution").mode == "AUTO"


def test_approve_through_the_api(on):
    set_mode("execution", "PROPOSE")
    order = make_order()
    result = actions.submit("execution", "modify_order", {"order_id": order.internal_id})
    approver = _client(approver=True)
    with mock.patch.object(engine, "modify_order", side_effect=ok_result):
        response = approver.post(f"/api/v1/agents/actions/{result['action_id']}/approve/", data="{}",
                                 content_type="application/json", HTTP_IDEMPOTENCY_KEY="a1")
    assert response.status_code == 200
    assert response.json()["data"]["decided_by"] == "approver"


def test_stop_all_switches_every_agent_off(on):
    approver = _client(approver=True)
    response = approver.post("/api/v1/agents/stop-all/", data="{}", content_type="application/json",
                             HTTP_IDEMPOTENCY_KEY="s1")
    assert response.status_code == 200
    assert set(AgentState.objects.values_list("mode", flat=True)) == {"OFF"}


def test_memory_endpoint(on):
    AgentAction.objects.create(agent="coordinator", tool="pause_strategy", risk_level="MEDIUM", status="EXECUTED",
                               strategy_instance_id=12, idempotency_key="mm", outcome="HELPED")
    body = _client().get("/api/v1/agents/memory/?strategy_instance_id=12").json()
    assert body["data"]["outcomes"] == {"HELPED": 1}


def test_hooks_are_silent_when_disabled(settings):
    settings.AGENTS_ENABLED = False
    with mock.patch("apps.agents.apps._enqueue_wake") as enqueue:
        make_order(status="REJECTED")
    enqueue.assert_not_called()
