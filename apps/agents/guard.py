"""Guardrails every action passes in code, whatever the model said. A failed check BLOCKS the action."""
from datetime import timedelta

from django.utils import timezone

from . import conf

COOLDOWN_MINUTES = {"cancel_order": 2, "pause_strategy": 15, "flatten_strategy": 30, "enable_strategy": 60,
                    "rebalance_portfolio": 30, "place_order": 5, "acknowledge_alert": 0}


class Blocked(Exception):
    pass


def _portfolio_mode(portfolio_id):
    from apps.execution.modes import ExecutionMode, execution_mode_for_portfolio
    from apps.portfolios.models import TradingPortfolio

    portfolio = TradingPortfolio.objects.select_related("gateway_session").filter(pk=portfolio_id).first()
    if portfolio is None:
        raise Blocked("PORTFOLIO_NOT_FOUND")
    try:
        return execution_mode_for_portfolio(portfolio, require_session=False), ExecutionMode.PAPER
    except Exception as exc:  # an unbound or broken portfolio is never traded by an agent
        raise Blocked(f"PORTFOLIO_MODE_UNKNOWN: {exc}"[:200]) from exc


def check_paper_only(target):
    """Agents act on PAPER only. A LIVE portfolio or LIVE strategy instance is refused, always."""
    if target.portfolio_id is not None:
        mode, paper = _portfolio_mode(target.portfolio_id)
        if mode != paper:
            raise Blocked("LIVE_PORTFOLIO_REFUSED")
    if target.strategy_instance_id is not None:
        from apps.strategies.models import StrategyInstance

        mode = StrategyInstance.objects.filter(pk=target.strategy_instance_id).values_list("execution_mode", flat=True).first()
        if mode is not None and mode != "PAPER":
            raise Blocked("LIVE_STRATEGY_REFUSED")


def check_rate(agent, tool, exclude_id=None):
    from .models import AgentAction

    done = ["APPROVED", "EXECUTING", "EXECUTED", "VERIFIED"]
    hour = timezone.now() - timedelta(hours=1)
    if AgentAction.objects.filter(agent=agent, status__in=done, created_at__gte=hour).exclude(pk=exclude_id).count() >= conf.max_actions_per_hour(agent):
        raise Blocked("AGENT_HOURLY_ACTION_LIMIT")
    if tool == "place_order":
        day = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        if AgentAction.objects.filter(tool="place_order", status__in=done, created_at__gte=day).exclude(
                pk=exclude_id).count() >= conf.max_daily_orders():
            raise Blocked("DAILY_AGENT_ORDER_LIMIT")


def check_cooldown(tool, target, exclude_id=None):
    from .models import AgentAction

    minutes = COOLDOWN_MINUTES.get(tool, 10)
    if not minutes:
        return
    since = timezone.now() - timedelta(minutes=minutes)
    recent = AgentAction.objects.filter(tool=tool, target_label=target.label[:200], created_at__gte=since,
                                        status__in=["PROPOSED", "REVIEW", "APPROVED", "EXECUTING", "EXECUTED", "VERIFIED"])
    if recent.exclude(pk=exclude_id).exists():
        raise Blocked(f"COOLDOWN_{minutes}_MIN")


def check_place_order(target):
    from apps.strategies.models import StrategyInstance

    allowed = conf.trading_portfolio_ids()
    if target.portfolio_id not in allowed:
        raise Blocked("PORTFOLIO_NOT_RESERVED_FOR_AGENTS")
    if StrategyInstance.objects.filter(portfolio_id=target.portfolio_id, instrument_id=target.instrument_id,
                                       enabled=True).exists():
        raise Blocked("INSTRUMENT_OWNED_BY_A_STRATEGY")
    cap = conf.max_order_notional()
    if cap > 0 and target.notional is not None and target.notional > cap:
        raise Blocked(f"ORDER_NOTIONAL_ABOVE_LIMIT ({target.notional:.2f} > {cap})")


def check(agent, tool, target, exclude_id=None):
    """Raises Blocked with a reason code. Order: paper-only, tool-specific limits, rate, cooldown."""
    check_paper_only(target)
    if tool == "place_order":
        check_place_order(target)
    check_rate(agent, tool, exclude_id)
    check_cooldown(tool, target, exclude_id)
