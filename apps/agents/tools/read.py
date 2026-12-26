"""Read tools: data from the engine and the intelligence layer, no side effects. Results are small and plain."""
from datetime import timedelta

from django.utils import timezone

from . import Tool, obj, register

INT = {"type": "integer"}
STR = {"type": "string"}
WORKING = ["QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "UNKNOWN", "BROKER_BLOCKED", "CANCEL_PENDING"]


def _f(value):
    return None if value is None else float(value)


def _iso(value):
    return value.isoformat() if value else None


def order_row(order, now=None):
    now = now or timezone.now()
    intent = order.intent
    return {"order_id": order.internal_id, "status": order.status, "side": intent.side,
            "symbol": intent.instrument.symbol, "asset_class": intent.instrument.asset_class,
            "quantity": _f(order.quantity), "filled_quantity": _f(order.filled_quantity),
            "order_type": intent.order_type, "limit_price": _f(intent.limit_price), "origin": intent.origin,
            "mode": intent.mode, "portfolio_id": intent.portfolio_id, "strategy_instance_id": intent.strategy_instance_id,
            "age_seconds": int((now - order.created_at).total_seconds()), "updated_at": _iso(order.updated_at)}


def get_orders(status="WORKING", strategy_instance_id=None, limit=20):
    from apps.oms.models import Order

    query = Order.objects.select_related("intent__instrument").order_by("-created_at")
    statuses = WORKING if str(status).upper() == "WORKING" else [s.strip().upper() for s in str(status).split(",")]
    query = query.filter(status__in=statuses)
    if strategy_instance_id:
        query = query.filter(intent__strategy_instance_id=strategy_instance_id)
    return {"orders": [order_row(o) for o in query[:max(1, min(int(limit), 50))]]}


def get_order(order_id):
    from apps.oms.models import Order

    from .actions import limit_history

    order = Order.objects.select_related("intent__instrument").filter(internal_id=str(order_id)).first()
    if order is None:
        return {"error": "ORDER_NOT_FOUND"}
    history = [{"to": h.to_status, "reason_code": h.reason_code, "reason": h.reason, "broker_status": h.broker_status,
                "at": _iso(h.occurred_at)} for h in order.status_history.order_by("-occurred_at")[:10]]
    first, current, steps = limit_history(order)
    return {"order": order_row(order), "status_history": history,
            "limits": {"first": _f(first), "current": _f(current), "agent_reprice_steps": steps}}


def get_quote(symbol=None, instrument_id=None):
    from apps.instruments.models import Instrument

    query = Instrument.objects.select_related("market_state")
    item = query.filter(pk=instrument_id).first() if instrument_id else query.filter(symbol__iexact=str(symbol or "")).first()
    if item is None:
        return {"error": "INSTRUMENT_NOT_FOUND"}
    state = getattr(item, "market_state", None)
    if state is None:
        return {"symbol": item.symbol, "price": None, "usable": False}
    now = timezone.now()
    return {"symbol": item.symbol, "price": _f(state.reference_price), "bid": _f(state.quote_bid),
            "ask": _f(state.quote_ask), "status": state.status, "usable": state.is_usable(now),
            "age_seconds": int((now - state.latest_event_at).total_seconds()) if state.latest_event_at else None,
            "min_tick": _f(getattr(item, "min_tick", None))}


def get_strategy(strategy_instance_id):
    from apps.strategies.models import StrategyInstance

    item = StrategyInstance.objects.select_related("instrument", "definition").filter(pk=strategy_instance_id).first()
    if item is None:
        return {"error": "STRATEGY_NOT_FOUND"}
    return {"id": item.pk, "name": item.name, "definition": item.definition.key, "symbol": item.instrument.symbol,
            "state": item.state, "enabled": item.enabled, "execution_mode": item.execution_mode,
            "block_reason": item.block_reason, "kill_switch": item.kill_switch, "portfolio_id": item.portfolio_id,
            "allocated_capital": _f(item.allocated_capital), "has_risk_policy": bool(item.risk_policy_id)}


def get_system_status():
    from apps.broker_gateway.models import BrokerGatewaySession
    from apps.core.operator_alerts import compute_alerts

    sessions = [{"id": str(s.pk), "name": s.display_name, "broker": s.broker, "status": s.status,
                 "has_valid_kite_token": s.has_valid_kite_token(), "updated_at": _iso(s.updated_at)}
                for s in BrokerGatewaySession.objects.filter(deleted_at__isnull=True).order_by("display_name")[:20]]
    return {"operator_alerts": compute_alerts(), "broker_sessions": sessions}


def get_recon_breaks(limit=20):
    from apps.reconciliation.models import ReconciliationBreak

    rows = ReconciliationBreak.objects.filter(resolved=False).order_by("-created_at")[:max(1, min(int(limit), 50))]
    return {"breaks": [{"id": b.pk, "category": b.category, "severity": b.severity, "material": b.material,
                        "internal": b.internal_value, "broker": b.broker_value, "created_at": _iso(b.created_at)}
                       for b in rows]}


def get_my_history(strategy_instance_id=None, target_key=None, agent=None, limit=20):
    from apps.agents.memory import history

    return history(strategy_instance_id=strategy_instance_id, target_key=target_key, agent=agent,
                   limit=max(1, min(int(limit), 50)))


def get_agent_activity(minutes=60):
    from apps.agents.models import AgentAction, AgentSituation

    since = timezone.now() - timedelta(minutes=max(1, min(int(minutes), 1440)))
    acts = AgentAction.objects.filter(created_at__gte=since).order_by("-created_at")[:40]
    open_rows = AgentSituation.objects.filter(status__in=["OPEN", "WAITING"]).order_by("-last_seen")[:40]
    return {"actions": [{"agent": a.agent, "tool": a.tool, "target": a.target_label, "status": a.status,
                         "outcome": a.outcome, "at": _iso(a.created_at)} for a in acts],
            "open_situations": [{"agent": s.agent, "kind": s.kind, "severity": s.severity, "title": s.title,
                                 "needs_person": s.needs_person} for s in open_rows]}


def get_live_alerts(limit=20):
    from apps.intelligence.models import LiveAlert

    rows = (LiveAlert.objects.select_related("episode").filter(acknowledged_at__isnull=True)
            .order_by("-last_seen")[:max(1, min(int(limit), 50))])
    return {"alerts": [{"id": a.pk, "rule": a.rule_id, "severity": a.severity, "text": a.text,
                        "strategy_instance_id": a.episode.instance_id, "last_seen": _iso(a.last_seen)} for a in rows]}


def search_knowledge(question, limit=3):
    from apps.intelligence.knowledge.search import find

    return {"cards": [{"title": c.title, "summary": c.summary[:600], "link": c.link, "score": s}
                      for c, s in find(str(question)[:300], limit=max(1, min(int(limit), 5)))]}


for _tool in [
    Tool("get_orders", "Orders with their status, age and origin. status='WORKING' (default) or a comma list.",
         obj({"status": STR, "strategy_instance_id": INT, "limit": INT}), "READ", get_orders),
    Tool("get_order", "One order with its status history and the agent re-price steps so far.",
         obj({"order_id": STR}, ["order_id"]), "READ", get_order),
    Tool("get_quote", "Latest price, bid/ask and whether the quote is fresh enough to act on.",
         obj({"symbol": STR, "instrument_id": INT}), "READ", get_quote),
    Tool("get_strategy", "A strategy instance: state, mode, block reason, kill switch, risk policy.",
         obj({"strategy_instance_id": INT}, ["strategy_instance_id"]), "READ", get_strategy),
    Tool("get_system_status", "Operator alerts and broker session status.", obj(), "READ", get_system_status,
         agents=("operations", "coordinator")),
    Tool("get_recon_breaks", "Open reconciliation breaks between the platform and the broker.",
         obj({"limit": INT}), "READ", get_recon_breaks, agents=("operations", "coordinator")),
    Tool("get_my_history", "Agents' earlier actions on a strategy or target, with their measured outcomes.",
         obj({"strategy_instance_id": INT, "target_key": STR, "agent": STR, "limit": INT}), "READ", get_my_history),
    Tool("get_agent_activity", "What every agent did recently and what is still open.",
         obj({"minutes": INT}), "READ", get_agent_activity, agents=("coordinator",)),
    Tool("get_live_alerts", "Unacknowledged intelligence live alerts on open trades.", obj({"limit": INT}), "READ",
         get_live_alerts, agents=("coordinator", "risk")),
    Tool("search_knowledge", "Search the intelligence knowledge base (house rules, strategy cards, how the system works).",
         obj({"question": STR, "limit": INT}, ["question"]), "READ", search_knowledge),
]:
    register(_tool)
