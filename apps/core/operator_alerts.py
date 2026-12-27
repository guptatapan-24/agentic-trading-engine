"""Operator alerts (O3): things a person must act on, computed from the database only.

No gateway call, no network: the endpoint stays cheap and works while the broker is down. Alerts are returned as
{code, severity, title, detail, since, links}; the terminal shows them as a banner.
"""
from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

IST = ZoneInfo("Asia/Kolkata")
STALL_WINDOW = (time(9, 20), time(15, 30))
LOGIN_STATUSES = ("WAITING_FOR_LOGIN", "DISCONNECTED")
HELD_STATES = ("ERROR", "BLOCKED", "PAUSED")
BOARD_OPEN_STATUSES = ("OPEN", "PENDING_ENTRY", "PENDING_EXIT")
BROKER_LINK = {"label": "Broker Sessions", "path": "/broker-sessions"}


def _alert(code, severity, title, detail, since=None, links=None):
    return {"code": code, "severity": severity, "title": title, "detail": detail,
            "since": since.isoformat() if since else None, "links": links or []}


def _zerodha_sessions():
    from apps.broker_gateway.models import BrokerGatewaySession
    return BrokerGatewaySession.objects.filter(broker="ZERODHA", deleted_at__isnull=True)


def _login_required():
    from apps.portfolios.models import PortfolioPosition
    from apps.strategies.models import StrategyInstance
    out = []
    for session in _zerodha_sessions().filter(status__in=LOGIN_STATUSES).only("id", "status", "updated_at"):
        strategies = StrategyInstance.objects.filter(portfolio__gateway_session=session, enabled=True).count()
        positions = PortfolioPosition.objects.filter(portfolio__gateway_session=session).exclude(quantity=0).count()
        if not strategies and not positions:
            continue
        out.append(_alert(
            "BROKER_LOGIN_REQUIRED", "CRITICAL", "Zerodha login required",
            f"Log in to Zerodha. {strategies} strategies and {positions} open positions are not managed.",
            session.updated_at, [dict(BROKER_LINK)]))
    return out


def _in_stall_window(now):
    from config import nse_holidays
    local = now.astimezone(IST)
    if local.weekday() >= 5 or local.date() in nse_holidays.configured():
        return False
    return STALL_WINDOW[0] <= local.time() < STALL_WINDOW[1]


def _market_data_stalled(now):
    """Whole feed silent: every active KITE subscription with consumers is older than the limit. One quiet strike
    is normal, so a single old subscription never raises this."""
    if not _in_stall_window(now):
        return []
    from apps.market_streams.models import MarketDataSubscription
    limit = int(getattr(settings, "MARKET_DATA_STALL_SECONDS", 180))
    rows = list(MarketDataSubscription.objects.filter(
        active_provider="KITE", state="ACTIVE", consumer_count__gt=0,
    ).values_list("last_primary_event_at", "updated_at"))
    if not rows:
        return []
    latest = max((last or updated) for last, updated in rows)
    age = (now - latest).total_seconds()
    if age <= limit:
        return []
    return [_alert(
        "MARKET_DATA_STALLED", "CRITICAL", "Market data has stopped",
        f"No data on any of {len(rows)} active subscriptions for {int(age // 60)} min {int(age % 60)} s "
        f"(limit {limit} s). Strategies are not receiving bars.", latest)]


def _held_not_managed():
    from apps.strategies.models import StrategyAttributedPosition
    held = StrategyAttributedPosition.objects.filter(
        strategy_instance__state__in=HELD_STATES).exclude(quantity=0)
    names = sorted(set(held.values_list("strategy_instance__name", flat=True)))
    if not names:
        return []
    return [_alert(
        "HELD_STRATEGY_NOT_MANAGED", "CRITICAL", "Open positions are not managed",
        f"{len(names)} strategy instance(s) in ERROR, BLOCKED or PAUSED still hold a position: "
        + ", ".join(names[:5]) + (" ..." if len(names) > 5 else "") + ".")]


def _board_engine_disconnected():
    from apps.strategy_engine.models import EngineAlert, EnginePosition
    flag = EngineAlert.objects.filter(key="engine:disconnected", active=True).only("first_at").first()
    if flag is None:
        return []
    count = EnginePosition.objects.filter(status__in=BOARD_OPEN_STATUSES).count()
    if not count:
        return []
    return [_alert(
        "BOARD_ENGINE_DISCONNECTED_WITH_POSITIONS", "CRITICAL", "Board engine has no broker connection",
        f"The board engine holds {count} open or pending position(s) and its last run was disconnected.",
        flag.first_at)]


def _holidays_out_of_date():
    out = []
    for session in _zerodha_sessions().only("id", "last_gateway_state", "updated_at"):
        warnings = (session.last_gateway_state or {}).get("warnings") or []
        if any(w.get("code") == "BROKER_HOLIDAYS_OUT_OF_DATE" for w in warnings):
            out.append(_alert(
                "BROKER_HOLIDAYS_OUT_OF_DATE", "WARNING", "Broker holiday list is out of date",
                "Recreate this broker session outside market hours, then log in to Zerodha again.",
                session.updated_at, [dict(BROKER_LINK)]))
    return out


def _enable_refused():
    """An enable refused for a reason that can clear (retryable) leaves the strategy BLOCKED and disabled, and nothing
    retries it: a person enables it again once the reason has cleared."""
    from django.db.models import OuterRef, Subquery
    from apps.strategies.models import StrategyAction, StrategyInstance
    latest = StrategyAction.objects.filter(strategy_instance_id=OuterRef("pk"), action="enable").order_by("-created_at", "-pk")
    rows = list(StrategyInstance.objects.filter(state="BLOCKED", enabled=False).annotate(
        last_status=Subquery(latest.values("status")[:1]), last_retryable=Subquery(latest.values("retryable")[:1]),
        last_at=Subquery(latest.values("completed_at")[:1]),
    ).filter(last_status="FAILED", last_retryable=True).order_by("pk").values_list("name", "block_reason", "last_at"))
    if not rows:
        return []
    names = [name for name, _reason, _at in rows]
    return [_alert(
        "STRATEGY_ENABLE_REFUSED", "WARNING", "Strategies did not start",
        f"{len(rows)} strategy instance(s) were refused at enable and will not start on their own: "
        + ", ".join(names[:5]) + (" ..." if len(names) > 5 else "")
        + f". Enable them again once the reason has cleared ({rows[0][1]}).",
        min((at for _n, _r, at in rows if at), default=None))]


def _exit_not_filled(now):
    """A 1-minute strategy (fast exits on) that decided an exit and still holds a leg OPTION_EXIT_STUCK_ALERT_SECONDS
    after its exit bar ended. The exit time is the re-entry guard's `last_exit_at`; a strategy without it is skipped."""
    from apps.oms.option_pricing import fast_exit_strategy
    from apps.strategies.models import StrategyAttributedPosition, StrategyInstance
    from apps.strategies.option_analytics import reentry_guard

    limit = int(getattr(settings, "OPTION_EXIT_STUCK_ALERT_SECONDS", 90) or 0)
    if limit <= 0:
        return []
    stuck, oldest = [], None
    for instance in StrategyInstance.objects.filter(state_data__exit_requested=True).only(
            "id", "name", "timeframe", "parameters", "state_data"):
        if not fast_exit_strategy(instance.parameters, instance.timeframe):
            continue
        book = (instance.state_data or {}).get(reentry_guard.STATE_KEY) or {}
        try:
            started = datetime.fromisoformat(str(book["last_exit_at"]))
        except (KeyError, TypeError, ValueError):
            continue
        if (now - started).total_seconds() < limit:
            continue
        if not StrategyAttributedPosition.objects.filter(strategy_instance=instance).exclude(quantity=0).exists():
            continue
        stuck.append(instance.name)
        oldest = started if oldest is None or started < oldest else oldest
    if not stuck:
        return []
    return [_alert(
        "OPTION_EXIT_NOT_FILLED", "CRITICAL", "Exit not finished",
        f"{len(stuck)} strategy instance(s) decided an exit more than {limit} s ago and still hold a leg: "
        + ", ".join(sorted(stuck)[:5]) + (" ..." if len(stuck) > 5 else "") + ". Check the open orders.", oldest)]


def compute_alerts(now=None):
    now = now or timezone.now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    alerts = (_login_required() + _market_data_stalled(now) + _held_not_managed()
              + _board_engine_disconnected() + _holidays_out_of_date() + _enable_refused() + _exit_not_filled(now))
    order = {"CRITICAL": 0, "WARNING": 1}
    return sorted(alerts, key=lambda a: order.get(a["severity"], 9))
