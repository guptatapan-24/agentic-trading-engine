"""Agents phases 3-4: Risk, Strategy Manager, Research and Trader, the AGENT order origin and backtest overrides."""
import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents import actions, bus, engine
from apps.agents.agents.research import compare, study_tag, verdict
from apps.agents.models import AgentAction, AgentMessage, AgentSituation
from apps.agents.runtime import run_agent
from apps.backtest.models import BacktestRun
from apps.intelligence.models import ChangePointState, EpisodeLiveSnapshot, LiveAlert, TradeEpisode
from apps.market_streams.models import InstrumentMarketState
from apps.oms.models import OrderIntent
from apps.portfolios.models import PortfolioPosition
from apps.risk.models import KillSwitch
from tests.agents.test_agents import SESSION, ScriptedClient, call, ok_result, set_mode
from tests.intelligence.helpers import aapl, condor_setup, portfolio, stock_strategy

pytestmark = pytest.mark.django_db


@pytest.fixture
def on(settings):
    settings.AGENTS_ENABLED = True
    settings.AGENTS_WAKE_ENQUEUE = False
    settings.INTELLIGENCE_MODEL_FAST = "test-model"
    return settings


def episode(instance, *, family="STOCK", loss_pct=None, quote="FRESH", mark=None):
    item = TradeEpisode.objects.create(
        strategy_key=instance.definition.key, instance_id=instance.pk, instance_name=instance.name,
        portfolio_id=instance.portfolio_id, instrument_symbol=instance.instrument.symbol, asset_family=family,
        execution_mode="PAPER", currency="USD", direction="LONG", opened_at=timezone.now() - timedelta(hours=1))
    if loss_pct is not None or mark is not None:
        EpisodeLiveSnapshot.objects.create(
            episode=item, observed_at=timezone.now(), quote_freshness=quote,
            pct_of_max_loss=Decimal(str(-loss_pct)) if loss_pct is not None else None,
            mark_pnl=Decimal(str(mark if mark is not None else -loss_pct)))
    return item


def fresh_quote(instrument, bid="99.90", ask="100.10"):
    instrument.min_tick = Decimal("0.05")
    instrument.save(update_fields=["min_tick"])
    InstrumentMarketState.objects.update_or_create(instrument=instrument, defaults={
        "status": "FRESH", "reference_price": Decimal("100"), "latest_event_at": timezone.now(),
        "quote_bid": Decimal(bid), "quote_ask": Decimal(ask), "quote_observed_at": timezone.now()})


# ---- Risk ------------------------------------------------------------------------------------------------------------
def test_max_loss_flatten_waits_for_a_person_even_in_auto(on):
    set_mode("risk", "AUTO")
    instance = stock_strategy(portfolio(), aapl())
    episode(instance, loss_pct=92)
    with mock.patch.object(engine, "strategy_action", side_effect=ok_result) as flatten:
        run = run_agent("risk", now=SESSION)
    action = AgentAction.objects.get(tool="flatten_strategy")
    assert run.situations[0]["path"] == "PLAYBOOK" and action.status == "PROPOSED"
    flatten.assert_not_called()


def test_max_loss_flatten_runs_alone_when_allowed(on, settings):
    settings.AGENTS_AUTO_HIGH_RISK = json.dumps({"risk": ["flatten_strategy"]})
    set_mode("risk", "AUTO")
    instance = stock_strategy(portfolio(), aapl())
    episode(instance, loss_pct=95)
    with mock.patch.object(engine, "strategy_action", side_effect=ok_result) as flatten:
        run_agent("risk", now=SESSION)
    assert AgentAction.objects.get(tool="flatten_strategy").status in {"EXECUTED", "VERIFIED"}
    assert flatten.call_args.args[2] == "flatten"


def test_no_flatten_on_a_stale_quote(on):
    instance = stock_strategy(portfolio(), aapl())
    episode(instance, loss_pct=95, quote="STALE")
    run_agent("risk", now=SESSION)
    assert not AgentAction.objects.filter(tool="flatten_strategy").exists()


def test_daily_loss_pauses_losers_and_sets_the_kill_switch(on, settings):
    settings.AGENTS_AUTO_HIGH_RISK = json.dumps({"risk": ["set_kill_switch"]})
    set_mode("risk", "AUTO")
    pf = portfolio()                      # net liquidation 100,000
    instance = stock_strategy(pf, aapl())
    episode(instance, mark=-3000)         # 3% down today, limit 2%
    with mock.patch.object(engine, "strategy_action", side_effect=ok_result):
        run_agent("risk", now=timezone.now())
    tools = set(AgentAction.objects.values_list("tool", flat=True))
    assert {"pause_strategy", "set_kill_switch"} <= tools
    # The kill switch went through the Risk page's own view.
    assert KillSwitch.objects.get(scope="PORTFOLIO", scope_id=str(pf.pk)).enabled
    assert AgentAction.objects.get(tool="set_kill_switch").status == "VERIFIED"


def test_high_alert_goes_to_the_model_which_acknowledges_it(on):
    set_mode("risk", "AUTO")
    instance = stock_strategy(portfolio(), aapl())
    trade = episode(instance, loss_pct=40)
    alert = LiveAlert.objects.create(episode=trade, rule_id="SOFT_EXIT_PROXIMITY", severity="HIGH",
                                     text="30% of the peak profit has been given back", dedupe_key="soft:high",
                                     first_seen=timezone.now(), last_seen=timezone.now())
    client = ScriptedClient([
        {"tool_calls": [call("acknowledge_alert", alert_id=alert.pk, reason="strategy exits handle it; waiting")]},
        {"tool_calls": [call("finish", summary="Waited; the soft exit will act.")]},
    ])
    run = run_agent("risk", now=SESSION, client=client)
    assert any(s["path"] == "AI" for s in run.situations)
    alert.refresh_from_db()
    assert alert.acknowledged_by == "agent-risk"


def test_risk_has_no_work_without_open_trades(on):
    from apps.agents.registry import get_agent

    assert get_agent("risk").has_work(SESSION, "SESSION") is False


# ---- Strategy Manager -----------------------------------------------------------------------------------------------
def _decay(instance, n=40, status="EDGE_DECAY"):
    return ChangePointState.objects.update_or_create(
        strategy_key=instance.definition.key, currency="", metric="RETURN",
        defaults={"n": n, "status": status, "statistic": 5.2, "threshold": 4.0, "as_of": timezone.now(),
                  "change_at": timezone.now() - timedelta(days=10)})[0]


def test_edge_decay_pauses_by_playbook(on):
    set_mode("strategy_manager", "AUTO")
    instance = stock_strategy(portfolio(), aapl())
    _decay(instance)
    with mock.patch.object(engine, "strategy_action", side_effect=ok_result) as pause:
        run_agent("strategy_manager", now=SESSION)
    action = AgentAction.objects.get(tool="pause_strategy")
    assert action.strategy_instance_id == instance.pk and "n=40" in action.reason
    assert pause.call_args.args[2] == "pause"


def test_too_few_trades_means_no_pause(on):
    instance = stock_strategy(portfolio(), aapl())
    _decay(instance, n=10)
    run_agent("strategy_manager", now=SESSION)
    assert not AgentAction.objects.exists()


def test_edge_back_proposes_enable(on):
    set_mode("strategy_manager", "AUTO")
    instance = stock_strategy(portfolio(), aapl())
    instance.enabled, instance.state = False, "PAUSED"
    instance.save(update_fields=["enabled", "state", "updated_at"])
    AgentAction.objects.create(agent="strategy_manager", tool="pause_strategy", risk_level="MEDIUM", status="VERIFIED",
                               strategy_instance_id=instance.pk, idempotency_key="p1")
    _decay(instance, status="STABLE")
    run_agent("strategy_manager", now=SESSION)
    assert AgentAction.objects.get(tool="enable_strategy").status == "PROPOSED"  # HIGH: a person decides


def test_research_pass_leads_to_a_proposed_apply(on):
    set_mode("strategy_manager", "AUTO")
    instance = stock_strategy(portfolio(), aapl())
    with mock.patch("apps.agents.tools.strategy_tools.ApplySuggestionSpec.resolve") as resolve:
        from apps.agents.tools.actions import Target

        resolve.return_value = Target(key=f"strategy:{instance.pk}", label="set x", strategy_instance_id=instance.pk,
                                      portfolio_id=instance.portfolio_id, arguments={"suggestion_id": 5})
        bus.send("research", "strategy_manager", "research_result", text="passed both windows",
                 body={"suggestion_id": 5, "strategy_instance_id": instance.pk, "verdict": "PASSED"})
        run_agent("strategy_manager", now=SESSION)
    assert AgentAction.objects.get(tool="apply_suggestion").status == "PROPOSED"


# ---- Research --------------------------------------------------------------------------------------------------------
@pytest.fixture
def backtests(monkeypatch):
    from apps.backtest import services

    monkeypatch.setattr(services, "remote_features_enabled", lambda: True)
    monkeypatch.setattr(services, "lot_size_for", lambda symbol, day: 65)
    monkeypatch.setattr(services, "remote_symbol", lambda instrument: "NIFTY")


def test_a_request_starts_four_backtests_then_reports_a_verdict(on, backtests):
    set_mode("research", "AUTO")
    _, _, instance, _, _, _ = condor_setup()
    bus.send("strategy_manager", "research", "backtest_request", text="test it",
             body={"suggestion_id": 9, "strategy_instance_id": instance.pk, "parameter_overrides": {"rps_threshold": 65}})
    run_agent("research", now=SESSION)
    runs = list(BacktestRun.objects.order_by("pk"))
    assert len(runs) == 4 and {r.requested_by for r in runs} == {"agent-research"}
    assert sorted(r.parameters["rps_threshold"] for r in runs) == [60, 60, 65, 65]
    tags = {a.arguments["tag"]: a for a in AgentAction.objects.filter(tool="run_backtest")}
    good = {"trades": 20, "net_pnl": "9000", "max_drawdown_pct": -4.0}
    base = {"trades": 20, "net_pnl": "5000", "max_drawdown_pct": -4.0}
    for variant in ("BASE", "CHANGED"):
        for window in ("IN_SAMPLE", "OUT_OF_SAMPLE"):
            run_id = tags[study_tag(9, variant, window)].result["data"]["backtest_run_id"]
            BacktestRun.objects.filter(pk=run_id).update(status="DONE", summary=good if variant == "CHANGED" else base)
    run_agent("research", now=SESSION + timedelta(minutes=10))
    message = AgentMessage.objects.get(topic="research_result")
    assert message.recipient == "strategy_manager" and message.body["verdict"] == "PASSED"


def test_verdict_needs_out_of_sample_too():
    good = {"trades": 20, "net_pnl": 9000, "max_drawdown_pct": -4}
    base = {"trades": 20, "net_pnl": 5000, "max_drawdown_pct": -4}
    assert compare(base, good, 15)[0] is True
    assert compare(base, {**good, "trades": 5}, 15)[0] is False
    assert compare(base, {**good, "max_drawdown_pct": -9}, 15)[0] is False
    runs = {(v, w): mock.Mock(status="DONE", summary=good if v == "CHANGED" and w == "IN_SAMPLE" else base, error="")
            for v in ("BASE", "CHANGED") for w in ("IN_SAMPLE", "OUT_OF_SAMPLE")}
    assert verdict(runs, 15)[0] == "REJECTED"


def test_backtest_overrides_are_validated(on, backtests):
    from apps.backtest.services import BacktestError, create_run

    _, _, instance, _, _, _ = condor_setup()
    payload = {"date_from": "2026-06-01", "date_to": "2026-09-01"}
    run = create_run(instance, {**payload, "parameter_overrides": {"rps_threshold": 65}})
    assert run.parameters["rps_threshold"] == 65
    with pytest.raises(BacktestError):
        create_run(instance, {**payload, "parameter_overrides": ["not", "a", "dict"]})


# ---- Trader ----------------------------------------------------------------------------------------------------------
def test_own_book_order_goes_through_the_manual_order_view_as_agent(on, settings):
    settings.INTELLIGENCE_ENABLED = True
    pf = portfolio()
    instrument = aapl()
    fresh_quote(instrument)
    settings.AGENTS_TRADER_PORTFOLIO_IDS = str(pf.pk)
    set_mode("trader", "AUTO")
    result = actions.submit("trader", "place_order", {"portfolio_id": pf.pk, "symbol": "AAPL", "side": "BUY",
                                                      "reason": "test"})
    action = AgentAction.objects.get(pk=result["action_id"])
    assert action.status == "VERIFIED", action.result
    intent = OrderIntent.objects.get(pk=action.verification["intent_id"])
    assert intent.origin == "AGENT" and intent.source == "AGENT:trader"
    assert intent.order_type == "LMT" and intent.limit_price == Decimal("100.10")       # the ask, on the grid
    assert intent.quantity == Decimal("499")                                           # 50,000 / 100.10
    from apps.intelligence.models import OperatorEvent
    from apps.intelligence.services import engine_events

    engine_events._sync_manual_orders()   # the intelligence journal sees agent orders like a person's
    event = OperatorEvent.objects.get(idempotency_key=f"manual_order:{intent.pk}")
    assert event.payload["origin"] == "AGENT" and event.payload["source"] == "AGENT:trader"


def test_trader_refuses_other_portfolios_strategy_instruments_and_shorts(on, settings):
    pf = portfolio()
    instrument = aapl()
    fresh_quote(instrument)
    assert actions.submit("trader", "place_order", {"portfolio_id": pf.pk, "symbol": "AAPL", "side": "BUY"})["error"] \
        == "NOT_A_TRADER_PORTFOLIO"
    settings.AGENTS_TRADER_PORTFOLIO_IDS = str(pf.pk)
    assert actions.submit("trader", "place_order", {"portfolio_id": pf.pk, "symbol": "AAPL", "side": "SELL"})["error"] \
        == "NOTHING_TO_SELL_NO_SHORTING"
    from apps.strategies.models import StrategyAttributedPosition

    instance = stock_strategy(pf, instrument)
    StrategyAttributedPosition.objects.create(strategy_instance=instance, instrument=instrument, portfolio=pf,
                                              quantity=5)
    assert actions.submit("trader", "place_order", {"portfolio_id": pf.pk, "symbol": "AAPL", "side": "BUY"})["error"] \
        == "A_STRATEGY_HOLDS_THIS_INSTRUMENT"


def test_own_book_stop_loss_sells_by_playbook(on, settings):
    pf = portfolio()
    instrument = aapl()
    fresh_quote(instrument, bid="95.90", ask="96.10")
    InstrumentMarketState.objects.filter(instrument=instrument).update(reference_price=Decimal("96"))
    PortfolioPosition.objects.create(portfolio=pf, instrument=instrument, quantity=10, average_cost=Decimal("100"))
    settings.AGENTS_TRADER_PORTFOLIO_IDS = str(pf.pk)
    run_agent("trader", now=SESSION)
    action = AgentAction.objects.get(tool="place_order")
    assert action.arguments["side"] == "SELL" and Decimal(action.arguments["quantity"]) == 10
    assert action.status == "SIMULATED"   # OBSERVE by default


def test_close_request_is_proposed(on):
    pf = portfolio()
    instrument = aapl()
    fresh_quote(instrument)
    PortfolioPosition.objects.create(portfolio=pf, instrument=instrument, quantity=-3, average_cost=Decimal("100"))
    set_mode("trader", "AUTO")
    bus.send("coordinator", "trader", "close_position_request", text="stray leg from reconciliation",
             body={"portfolio_id": pf.pk, "instrument_id": instrument.pk})
    run_agent("trader", now=SESSION)
    action = AgentAction.objects.get(tool="close_position")
    assert action.status == "PROPOSED" and action.arguments["side"] == "BUY" and Decimal(action.arguments["quantity"]) == 3


def test_an_http_client_cannot_claim_the_agent_origin(on):
    from django.contrib.auth import get_user_model

    pf = portfolio()
    instrument = aapl()
    fresh_quote(instrument)
    client = Client()
    client.force_login(get_user_model().objects.create_user(username="person", password="pw12345678!"))
    response = client.post("/api/v1/orders/", data=json.dumps({
        "portfolio_id": pf.pk, "instrument_id": instrument.pk, "side": "BUY", "quantity": "1", "order_type": "LMT",
        "limit_price": "100.10"}), content_type="application/json", HTTP_IDEMPOTENCY_KEY="h1",
        HTTP_X_AGENT_ACTOR="trader")
    assert response.status_code in {200, 202}, response.content
    assert OrderIntent.objects.get().origin == "MANUAL"


def test_situations_are_recorded_for_every_new_agent(on):
    for name in ("risk", "strategy_manager", "trader", "research"):
        assert run_agent(name, now=SESSION) is not None
    assert not AgentSituation.objects.filter(status="OPEN", needs_person=True).exists()


# ---- Assistant ------------------------------------------------------------------------------------------------------
def test_assistant_lookups_show_agents_and_approvals(on):
    from apps.intelligence.assistant import tools
    from apps.intelligence.assistant.agent import keyword_plan

    AgentAction.objects.create(agent="risk", tool="flatten_strategy", risk_level="HIGH", status="PROPOSED",
                               target_label="NIFTY condor", reason="loss 92% of max loss", idempotency_key="a1")
    found, problem = tools.run("agent_approvals", {})
    assert problem is None and found[0]["data"]["pending"][0]["tool"] == "flatten_strategy"
    found, problem = tools.run("agents", {"agent": "risk"})
    assert problem is None and found[0]["data"]["agents"][0]["waiting_for_approval"] == 1
    assert "agent_approvals" in [p["name"] for p in keyword_plan("anything waiting for my approval?", [], {})]
    assert "agents" in [p["name"] for p in keyword_plan("what are the agents doing", [], {})]


def test_a_known_alert_is_reported_once_although_its_time_moves(on):
    def alerts(minute):
        return [{"code": "BROKER_HOLIDAYS_OUT_OF_DATE", "severity": "WARNING", "title": "Broker holiday list is out of date",
                 "detail": "Recreate this broker session.", "since": (SESSION + timedelta(minutes=minute + k)).isoformat(),
                 "links": []} for k in (0, 1)]   # two broker sessions with the same warning
    for minute in range(3):  # the sessions' updated_at moves with every heartbeat
        with mock.patch("apps.core.operator_alerts.compute_alerts", return_value=alerts(minute)):
            run_agent("operations", now=SESSION + timedelta(minutes=minute * 5))
    assert AgentMessage.objects.filter(sender="operations", topic="needs_person").count() == 1
    assert AgentSituation.objects.filter(agent="operations", kind="alert:BROKER_HOLIDAYS_OUT_OF_DATE").count() == 1


def test_execution_works_agent_orders():
    from apps.agents.agents.execution import AGENT_ORIGINS

    assert "AGENT" in AGENT_ORIGINS and "MANUAL" not in AGENT_ORIGINS


def test_approver_usernames_from_settings(settings):
    from django.contrib.auth import get_user_model

    from apps.agents.views import can_approve

    User = get_user_model()
    tapan = User.objects.create_user(username="Tapan", password="pw12345678!")
    other = User.objects.create_user(username="someone", password="pw12345678!")
    agent = User.objects.create_user(username="agent-risk", password="pw12345678!")
    settings.AGENTS_APPROVER_USERNAMES = "tapan, agent-risk"
    assert can_approve(tapan) is True          # case-insensitive
    assert can_approve(other) is False
    assert can_approve(agent) is False         # the agents' own users never approve
    tapan.is_active = False
    assert can_approve(tapan) is False
    settings.AGENTS_APPROVER_USERNAMES = ""
    tapan.is_active = True
    assert can_approve(tapan) is False
