"""Life of an action: submitted by an agent, checked by the guard, approved (automatically or by a person), executed
through the engine, verified by re-reading the engine, and later given an outcome (outcomes.py).

Mode decides approval: OBSERVE records it as SIMULATED; PROPOSE waits for a person; AUTO runs LOW and MEDIUM risk
at once and sends HIGH risk to a person. CRITICAL risk always waits for a person.
"""
import logging
import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import bus, conf, guard
from .models import AgentAction, AgentState
from .tools import get as get_tool
from .tools.actions import ToolError

logger = logging.getLogger(__name__)

AUTO_RISK = {"LOW", "MEDIUM"}
WAITING = {AgentAction.Status.PROPOSED}


def agent_mode(agent):
    state = AgentState.objects.filter(name=agent).only("mode").first()
    return state.mode if state else conf.initial_mode(agent)


def summary(action):
    return {"action_id": action.pk, "tool": action.tool, "target": action.target_label, "status": action.status,
            "blocked_reason": action.blocked_reason,
            "result": (action.result.get("error") or action.result.get("data")) if action.result else None,
            "verification": action.verification}


def submit(agent, tool_name, arguments, *, reason="", run=None, situation_key=""):
    """Returns a dict the model can read. Never raises for a bad request: it reports it instead."""
    tool = get_tool(tool_name)
    if tool is None or tool.kind != "ACTION" or (tool.agents and agent not in tool.agents):
        return {"status": "REFUSED", "error": f"TOOL_NOT_ALLOWED_FOR_{agent.upper()}"}
    try:
        target = tool.handler.resolve(arguments or {})
    except ToolError as exc:
        return {"status": "INVALID", "error": str(exc)}
    except Exception as exc:
        logger.exception("agents: resolving %s failed", tool_name)
        return {"status": "INVALID", "error": f"RESOLVE_FAILED: {exc}"[:200]}
    action = AgentAction(
        agent=agent, run=run, situation_key=situation_key[:190], tool=tool_name, arguments=target.arguments or {},
        risk_level=tool.risk_level, reason=str(reason or (arguments or {}).get("reason") or "")[:2000],
        portfolio_id=target.portfolio_id, strategy_instance_id=target.strategy_instance_id,
        target_key=target.key[:190], target_label=target.label[:200],
        idempotency_key=f"{agent}:{tool_name}:{uuid.uuid4().hex}",
        expires_at=timezone.now() + timedelta(minutes=conf.action_ttl_minutes()))
    try:
        guard.check(agent, tool_name, target)
    except guard.Blocked as exc:
        action.status = AgentAction.Status.BLOCKED
        action.blocked_reason = str(exc)[:300]
        action.outcome = AgentAction.Outcome.NOT_APPLICABLE
        action.save()
        return summary(action)
    mode = agent_mode(agent)
    if mode == AgentState.Mode.OBSERVE:
        action.status = AgentAction.Status.SIMULATED
        action.outcome = AgentAction.Outcome.NOT_APPLICABLE
    elif mode == AgentState.Mode.AUTO and (tool.risk_level in AUTO_RISK or (
            tool.risk_level == "HIGH" and tool_name in conf.auto_high_tools(agent))):
        action.status = AgentAction.Status.APPROVED
        action.decided_by, action.decided_at = "auto", timezone.now()
    else:
        action.status = AgentAction.Status.PROPOSED
    action.save()
    if action.status == AgentAction.Status.APPROVED:
        action = execute(action)
    return summary(action)


def execute(action):
    """Runs once per action (row lock). Re-checks the target and the live gate right before calling the engine."""
    from . import outcomes

    with transaction.atomic():
        action = AgentAction.objects.select_for_update().get(pk=action.pk)
        if action.status != AgentAction.Status.APPROVED:
            return action
        action.status = AgentAction.Status.EXECUTING
        action.save(update_fields=["status"])
    tool = get_tool(action.tool)
    try:
        target = tool.handler.resolve(action.arguments)
        guard.check_brake(action.agent)
        guard.check_live(action.agent, action.tool, target)
    except (ToolError, guard.Blocked) as exc:
        action.status = AgentAction.Status.BLOCKED
        action.blocked_reason = f"AT_EXECUTION: {exc}"[:300]
        action.outcome = AgentAction.Outcome.NOT_APPLICABLE
        action.save(update_fields=["status", "blocked_reason", "outcome"])
        return action
    result = tool.handler.execute(action)
    action.engine_status = result.status
    action.result = result.as_dict()
    action.executed_at = timezone.now()
    action.status = AgentAction.Status.EXECUTED if result.ok else AgentAction.Status.FAILED
    if result.ok:
        try:
            action.verification = tool.handler.verify(action) or {}
            if action.verification.get("as_expected"):
                action.status = AgentAction.Status.VERIFIED
        except Exception as exc:
            action.verification = {"error": str(exc)[:200]}
        action.outcome_due_at = outcomes.due_at(action)
    else:
        action.outcome = AgentAction.Outcome.NOT_APPLICABLE
    action.save(update_fields=["engine_status", "result", "executed_at", "status", "verification", "outcome",
                               "outcome_due_at"])
    if action.status == AgentAction.Status.FAILED:
        error = action.result.get("error") or {}
        bus.send(action.agent, "coordinator", "action_failed",
                 text=f"{action.tool} on {action.target_label} failed: {error.get('code', '')} {error.get('message', '')}"[:500],
                 body={"action_id": action.pk}, correlation_id=action.target_key)
        guard.brake_if_failing(action.agent)
    elif action.risk_level in {"HIGH", "CRITICAL"}:
        bus.send(action.agent, "coordinator", "action_done", text=f"{action.tool} on {action.target_label}: {action.status}",
                 body={"action_id": action.pk}, correlation_id=action.target_key)
    return action


class DecisionError(Exception):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.status = code, status


def decide(action_id, approve, *, by, note=""):
    """A person approves or rejects a PROPOSED action."""
    with transaction.atomic():
        action = AgentAction.objects.select_for_update().filter(pk=action_id).first()
        if action is None:
            raise DecisionError("ACTION_NOT_FOUND", "Action not found", 404)
        if action.status not in WAITING:
            raise DecisionError("ACTION_NOT_PENDING", f"Action is {action.status}")
        if action.expires_at and action.expires_at < timezone.now():
            action.status = AgentAction.Status.EXPIRED
            action.outcome = AgentAction.Outcome.NOT_APPLICABLE
            action.save(update_fields=["status", "outcome"])
            raise DecisionError("ACTION_EXPIRED", "The action expired; the agent proposes again if it is still needed")
        action.decided_by, action.decided_at, action.decision_note = str(by)[:150], timezone.now(), str(note or "")[:500]
        if not approve:
            action.status = AgentAction.Status.REJECTED
            action.outcome = AgentAction.Outcome.NOT_APPLICABLE
            action.save(update_fields=["status", "decided_by", "decided_at", "decision_note", "outcome"])
            bus.send("coordinator", action.agent, "action_rejected",
                     text=f"{action.tool} on {action.target_label} was rejected by {action.decided_by}: "
                          f"{action.decision_note}"[:500], body={"action_id": action.pk}, correlation_id=action.target_key)
            return action
        tool = get_tool(action.tool)
        try:
            target = tool.handler.resolve(action.arguments)
            guard.check(action.agent, action.tool, target, exclude_id=action.pk)
        except (ToolError, guard.Blocked) as exc:
            action.status = AgentAction.Status.BLOCKED
            action.blocked_reason = f"AT_APPROVAL: {exc}"[:300]
            action.outcome = AgentAction.Outcome.NOT_APPLICABLE
            action.save(update_fields=["status", "blocked_reason", "decided_by", "decided_at", "decision_note", "outcome"])
            return action
        action.status = AgentAction.Status.APPROVED
        action.save(update_fields=["status", "decided_by", "decided_at", "decision_note"])
    return execute(action)


def expire_stale():
    return AgentAction.objects.filter(status__in=WAITING, expires_at__lt=timezone.now()).update(
        status=AgentAction.Status.EXPIRED, outcome=AgentAction.Outcome.NOT_APPLICABLE)
