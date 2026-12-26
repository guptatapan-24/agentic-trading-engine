"""Guard rules every action passes in code, whatever the model said. A failed check BLOCKS the action.

Order: agent not braked, paper/live gate, hourly action cap, cooldown per tool and target.
"""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from . import conf

COOLDOWN_SECONDS = {
    "cancel_order": 120, "modify_order": 30, "pause_strategy": 900, "flatten_strategy": 1800,
    "enable_strategy": 3600, "push_kite_token": 300, "set_kill_switch": 900, "acknowledge_alert": 0,
    "apply_suggestion": 86400, "place_order": 300, "close_position": 900, "run_backtest": 0,
}
LIVE_VALUES = {"LIVE"}
DONE = ["APPROVED", "EXECUTING", "EXECUTED", "VERIFIED"]
OPEN = ["PROPOSED", "APPROVED", "EXECUTING", "EXECUTED", "VERIFIED"]


class Blocked(Exception):
    pass


def _portfolio_is_live(portfolio_id):
    from apps.execution.modes import execution_mode_for_portfolio
    from apps.portfolios.models import TradingPortfolio

    portfolio = TradingPortfolio.objects.select_related("gateway_session").filter(pk=portfolio_id).first()
    if portfolio is None:
        raise Blocked("PORTFOLIO_NOT_FOUND")
    try:
        return str(execution_mode_for_portfolio(portfolio, require_session=False)) in LIVE_VALUES
    except Exception as exc:  # an unbound or broken portfolio is never acted on by an agent
        raise Blocked(f"PORTFOLIO_MODE_UNKNOWN: {exc}"[:200]) from exc


def _session_is_live(session_id):
    from apps.broker_gateway.models import BrokerGatewaySession
    from apps.execution.modes import execution_mode_for_session

    session = BrokerGatewaySession.objects.filter(pk=session_id).first()
    if session is None:
        raise Blocked("SESSION_NOT_FOUND")
    try:
        return str(execution_mode_for_session(session)) in LIVE_VALUES
    except Exception as exc:
        raise Blocked(f"SESSION_MODE_UNKNOWN: {exc}"[:200]) from exc


def target_is_live(target):
    if target.portfolio_id is not None and _portfolio_is_live(target.portfolio_id):
        return True
    if target.strategy_instance_id is not None:
        from apps.strategies.models import StrategyInstance

        mode = StrategyInstance.objects.filter(pk=target.strategy_instance_id).values_list("execution_mode", flat=True).first()
        if mode is not None and str(mode) in LIVE_VALUES:
            return True
    return False


def check_live(agent, tool, target):
    """Paper by default. Acting on LIVE needs ALLOW_LIVE_TRADING and the agent named in AGENTS_LIVE_AGENTS. Sending
    the stored token to a live session moves no money and is allowed; it is still logged."""
    if tool == "push_kite_token":
        return
    if not target_is_live(target):
        return
    if not getattr(settings, "ALLOW_LIVE_TRADING", False):
        raise Blocked("LIVE_TRADING_DISABLED")
    if agent not in conf.live_agents():
        raise Blocked("LIVE_NOT_ALLOWED_FOR_THIS_AGENT")


def check_brake(agent):
    from .models import AgentState

    if AgentState.objects.filter(name=agent, status=AgentState.Status.BRAKED).exists():
        raise Blocked("AGENT_BRAKED")


def check_rate(agent, exclude_id=None):
    from .models import AgentAction

    hour = timezone.now() - timedelta(hours=1)
    done = AgentAction.objects.filter(agent=agent, status__in=DONE, created_at__gte=hour).exclude(pk=exclude_id)
    if done.count() >= conf.max_actions_per_hour(agent):
        raise Blocked("AGENT_HOURLY_ACTION_LIMIT")


def check_cooldown(tool, target, exclude_id=None):
    from .models import AgentAction

    seconds = COOLDOWN_SECONDS.get(tool, 600)
    if not seconds or not target.key:
        return
    since = timezone.now() - timedelta(seconds=seconds)
    recent = AgentAction.objects.filter(tool=tool, target_key=target.key[:190], created_at__gte=since, status__in=OPEN)
    if recent.exclude(pk=exclude_id).exists():
        raise Blocked(f"COOLDOWN_{seconds}_S")


def check(agent, tool, target, exclude_id=None):
    """Raises Blocked with a reason code."""
    check_brake(agent)
    check_live(agent, tool, target)
    check_rate(agent, exclude_id)
    check_cooldown(tool, target, exclude_id)


def brake_if_failing(agent):
    """Brake an agent whose actions keep failing (AGENTS_BRAKE_FAILURES_PER_HOUR). A person switches it back on."""
    from . import bus
    from .models import AgentAction, AgentState

    hour = timezone.now() - timedelta(hours=1)
    failures = AgentAction.objects.filter(agent=agent, status="FAILED", created_at__gte=hour).count()
    if failures < conf.brake_failures_per_hour():
        return False
    updated = AgentState.objects.filter(name=agent).exclude(status=AgentState.Status.BRAKED).update(
        status=AgentState.Status.BRAKED, last_error=f"braked: {failures} failed actions in the last hour")
    if updated:
        bus.send(agent, "coordinator", "agent_braked", priority="HIGH",
                 text=f"{agent} was braked after {failures} failed actions in an hour. A person must check and "
                      f"switch it back on.", body={"failures": failures})
    return bool(updated)
