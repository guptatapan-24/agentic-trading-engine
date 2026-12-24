"""Outcome memory: what happened after an action, measured by code (never judged by the model).

Each executed action gets a due time by tool. When it is due, `check_due()` reads the engine and labels it HELPED,
NO_EFFECT, HURT or TOO_EARLY with the numbers behind the label. `memory.py` shows these labels to the agent the next
time it meets the same target, so it does not repeat what did not help. A person can re-label an outcome on the
/agents page (`relabel`), and the agent sees the correction on its next run.
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from .models import AgentAction

logger = logging.getLogger(__name__)

DUE_AFTER = {
    "modify_order": timedelta(minutes=5),
    "cancel_order": timedelta(minutes=5),
    "push_kite_token": timedelta(minutes=5),
    "pause_strategy": timedelta(days=1),   # the replay comparison comes with the Strategy Manager (phase 3)
}
LABELS = {c.value for c in AgentAction.Outcome}


def due_at(action):
    return timezone.now() + DUE_AFTER.get(action.tool, timedelta(hours=1))


def _bps(a, b):
    try:
        a, b = Decimal(str(a)), Decimal(str(b))
        return float(((a - b) / b) * 10000) if b else None
    except Exception:
        return None


def _order_outcome(action):
    from apps.oms.models import Order

    order = Order.objects.select_related("intent").filter(internal_id=action.arguments.get("order_id")).first()
    if order is None:
        return AgentAction.Outcome.NO_EFFECT, {"order": "missing"}
    detail = {"order_status": order.status, "filled_quantity": str(order.filled_quantity),
              "quantity": str(order.quantity)}
    if action.tool == "modify_order":
        if order.status == "FILLED":
            first = action.arguments.get("first_limit")
            detail["average_fill_price"] = str(order.average_fill_price)
            slip = _bps(order.average_fill_price, first) if first else None
            if slip is not None:
                detail["slippage_vs_first_limit_bps"] = round(slip if order.intent.side == "BUY" else -slip, 1)
            return AgentAction.Outcome.HELPED, detail
        if order.status in {"SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "QUEUED"}:
            return AgentAction.Outcome.NO_EFFECT, detail
        return AgentAction.Outcome.NO_EFFECT, detail
    if action.tool == "cancel_order":
        if order.status == "CANCELLED":
            return AgentAction.Outcome.HELPED, detail
        return AgentAction.Outcome.NO_EFFECT, detail
    return AgentAction.Outcome.TOO_EARLY, detail


def _session_outcome(action):
    from apps.broker_gateway.models import BrokerGatewaySession

    session = BrokerGatewaySession.objects.filter(pk=action.arguments.get("session_id")).first()
    status = session.status if session else "MISSING"
    label = AgentAction.Outcome.HELPED if status == "CONNECTED" else AgentAction.Outcome.NO_EFFECT
    return label, {"session_status": status}


def _strategy_outcome(action):
    from apps.strategies.models import StrategyInstance

    item = StrategyInstance.objects.filter(pk=action.strategy_instance_id).first()
    return AgentAction.Outcome.TOO_EARLY, {"state_now": item.state if item else "MISSING",
                                           "note": "measured against the nightly replay from phase 3"}


MEASURES = {"modify_order": _order_outcome, "cancel_order": _order_outcome, "push_kite_token": _session_outcome,
            "pause_strategy": _strategy_outcome}


def check_due(now=None, limit=200):
    """Label every executed action whose outcome is due. Returns how many were labelled."""
    now = now or timezone.now()
    due = AgentAction.objects.filter(outcome=AgentAction.Outcome.PENDING, status__in=["EXECUTED", "VERIFIED"],
                                     outcome_due_at__lte=now).order_by("outcome_due_at")[:limit]
    count = 0
    for action in due:
        measure = MEASURES.get(action.tool)
        try:
            label, detail = measure(action) if measure else (AgentAction.Outcome.TOO_EARLY, {})
        except Exception as exc:
            logger.exception("agents: outcome check failed for action %s", action.pk)
            label, detail = AgentAction.Outcome.TOO_EARLY, {"error": str(exc)[:200]}
        AgentAction.objects.filter(pk=action.pk, outcome=AgentAction.Outcome.PENDING).update(
            outcome=label, outcome_detail=detail, outcome_checked_at=now, outcome_set_by="code")
        count += 1
    return count


def relabel(action_id, label, *, by, note=""):
    label = str(label or "").upper()
    if label not in LABELS or label == AgentAction.Outcome.PENDING:
        raise ValueError("label must be HELPED, NO_EFFECT, HURT, TOO_EARLY or N/A")
    action = AgentAction.objects.filter(pk=action_id).first()
    if action is None:
        raise LookupError("ACTION_NOT_FOUND")
    detail = dict(action.outcome_detail or {})
    detail["relabelled"] = {"from": action.outcome, "by": str(by)[:150], "note": str(note or "")[:300],
                            "at": timezone.now().isoformat()}
    AgentAction.objects.filter(pk=action.pk).update(outcome=label, outcome_detail=detail, outcome_set_by=str(by)[:150],
                                                    outcome_checked_at=timezone.now())
    action.refresh_from_db()
    return action
