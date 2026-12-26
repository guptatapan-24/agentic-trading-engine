"""Agents API (`/api/v1/agents/...`). Envelope {ok,data,error,meta}; Idempotency-Key on every state change.

Reading is open to any logged-in user (the API login middleware applies). Changing anything (approve or reject an
action, change a mode, run now, re-label an outcome, stop all agents) needs an approver: a superuser, a staff user or
a member of the AGENTS_APPROVER_GROUP group (default "agent-approvers"; see `manage.py agents_grant_approver`). The
person comes from the login session, never from a request field.
"""
from django.db.models import Count, Q
from django.utils import timezone

from apps.core.views import response
from apps.intelligence.api_utils import error, json_body, run_idempotent

from . import clock, conf
from .actions import DecisionError, decide
from .models import AgentAction, AgentDailyReport, AgentMessage, AgentSituation, AgentState, AgentTaskRun
from .registry import AGENTS
from .runtime import ensure_state


class ApiError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status


def can_approve(user):
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    if user.is_superuser or user.is_staff:
        return True
    if user.get_username().lower() in conf.approver_usernames():
        return True
    return user.groups.filter(name=conf.approver_group()).exists()


def _who(request):
    return request.user.get_username()


def _approver_or_403(request):
    if not can_approve(getattr(request, "user", None)):
        return error(403, "APPROVER_REQUIRED",
                     f"Only an agent approver can do this (staff, AGENTS_APPROVER_USERNAMES, or the '{conf.approver_group()}' group)")
    return None


def _page(request, default=50):
    try:
        limit = max(1, min(int(request.GET.get("limit", default)), 200))
        offset = max(0, int(request.GET.get("offset", 0)))
    except ValueError:
        limit, offset = default, 0
    return limit, offset


def _iso(value):
    return value.isoformat() if value else None


def _counts():
    counts = {}
    for row in AgentSituation.objects.filter(status__in=["OPEN", "WAITING"]).values("agent").annotate(n=Count("id")):
        counts[("situations", row["agent"])] = row["n"]
    for row in AgentAction.objects.filter(status="PROPOSED").values("agent").annotate(n=Count("id")):
        counts[("actions", row["agent"])] = row["n"]
    for row in AgentMessage.objects.filter(status="NEW").values("recipient").annotate(n=Count("id")):
        counts[("messages", row["recipient"])] = row["n"]
    return counts


def _state_row(state, counts, phase):
    agent = AGENTS[state.name]
    return {"name": state.name, "title": agent.title, "mode": state.mode, "status": state.status,
            "wake_requested": state.wake_requested, "wake_reason": state.wake_reason,
            "last_run_at": _iso(state.last_run_at), "last_finished_at": _iso(state.last_finished_at),
            "last_error": state.last_error, "run_count": state.run_count, "restart_count": state.restart_count,
            "interval_seconds": conf.interval_seconds(state.name, phase),
            "open_situations": counts.get(("situations", state.name), 0),
            "pending_actions": counts.get(("actions", state.name), 0),
            "unread_messages": counts.get(("messages", state.name), 0)}


def _meta(request):
    return {"enabled": conf.enabled(), "market_phase": clock.phase(), "live_agents": sorted(conf.live_agents()),
            "can_approve": can_approve(getattr(request, "user", None))}


def agents(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    counts, phase = _counts(), clock.phase()
    rows = [_state_row(ensure_state(name), counts, phase) for name in conf.AGENT_NAMES]
    return response(rows, meta=_meta(request))


def control(request, name):
    if request.method != "POST":
        return error(405, "METHOD_NOT_ALLOWED", "POST required")
    if name not in AGENTS:
        return error(404, "AGENT_NOT_FOUND", "Unknown agent")
    denied = _approver_or_403(request)
    if denied:
        return denied
    payload = json_body(request)
    if payload is None:
        return error(400, "INVALID_JSON", "Body must be a JSON object")
    mode = payload.get("mode")
    if mode is not None and str(mode).upper() not in conf.MODES:
        return error(400, "INVALID_MODE", f"mode must be one of {', '.join(conf.MODES)}")
    who = _who(request)

    def handler():
        state = ensure_state(name)
        updates = {}
        if mode is not None:
            updates["mode"] = str(mode).upper()
        if payload.get("release_brake") and state.status == AgentState.Status.BRAKED:
            updates.update(status=AgentState.Status.IDLE, last_error=f"brake released by {who}"[:500])
        if updates:
            AgentState.objects.filter(pk=state.pk).update(**updates)
        if payload.get("run_now"):
            from .supervisor import wake

            wake(name, f"run requested by {who}"[:200])
        return 200, _state_row(AgentState.objects.get(pk=state.pk), _counts(), clock.phase())

    return run_idempotent(request, f"agents.control.{name}", payload, handler)


def stop_all(request):
    """The one switch: every agent to OFF. AGENTS_ENABLED=false in the environment stops them as well."""
    if request.method != "POST":
        return error(405, "METHOD_NOT_ALLOWED", "POST required")
    denied = _approver_or_403(request)
    if denied:
        return denied
    payload = json_body(request) or {}

    def handler():
        for name in conf.AGENT_NAMES:
            ensure_state(name)
        changed = AgentState.objects.exclude(mode=AgentState.Mode.OFF).update(mode=AgentState.Mode.OFF)
        expired = AgentAction.objects.filter(status="PROPOSED").update(status="EXPIRED", outcome="N/A")
        return 200, {"agents_switched_off": changed, "proposals_withdrawn": expired}

    return run_idempotent(request, "agents.stop_all", payload, handler)


def _action_row(action, full=False):
    row = {"id": action.pk, "agent": action.agent, "tool": action.tool, "risk_level": action.risk_level,
           "status": action.status, "target": action.target_label, "target_key": action.target_key,
           "reason": action.reason, "blocked_reason": action.blocked_reason, "portfolio_id": action.portfolio_id,
           "strategy_instance_id": action.strategy_instance_id, "decided_by": action.decided_by,
           "decided_at": _iso(action.decided_at), "decision_note": action.decision_note,
           "created_at": _iso(action.created_at), "executed_at": _iso(action.executed_at),
           "expires_at": _iso(action.expires_at), "run_id": action.run_id, "outcome": action.outcome,
           "outcome_detail": action.outcome_detail, "outcome_checked_at": _iso(action.outcome_checked_at)}
    if full:
        row.update(arguments=action.arguments, result=action.result, verification=action.verification,
                   engine_status=action.engine_status, outcome_set_by=action.outcome_set_by)
    return row


def actions(request, action_id=None):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    if action_id:
        action = AgentAction.objects.filter(pk=action_id).first()
        return response(_action_row(action, True)) if action else error(404, "ACTION_NOT_FOUND", "Action not found")
    query = AgentAction.objects.all()
    for field in ("agent", "strategy_instance_id", "target_key"):
        if request.GET.get(field):
            query = query.filter(**{field: request.GET[field]})
    if request.GET.get("status"):
        query = query.filter(status__in=[s.strip().upper() for s in request.GET["status"].split(",")])
    limit, offset = _page(request)
    total = query.count()
    rows = [_action_row(a) for a in query.order_by("-created_at")[offset:offset + limit]]
    return response(rows, meta={"count": total, "limit": limit, "offset": offset})


def decide_action(request, action_id, decision):
    if request.method != "POST":
        return error(405, "METHOD_NOT_ALLOWED", "POST required")
    denied = _approver_or_403(request)
    if denied:
        return denied
    payload = json_body(request)
    if payload is None:
        return error(400, "INVALID_JSON", "Body must be a JSON object")
    who = _who(request)

    def handler():
        action = decide(action_id, decision == "approve", by=who, note=str(payload.get("note") or "")[:500])
        return 200, _action_row(action, True)

    return run_idempotent(request, f"agents.action.{decision}", {"action_id": action_id, **payload}, handler)


def relabel_outcome(request, action_id):
    if request.method != "POST":
        return error(405, "METHOD_NOT_ALLOWED", "POST required")
    denied = _approver_or_403(request)
    if denied:
        return denied
    payload = json_body(request)
    if payload is None:
        return error(400, "INVALID_JSON", "Body must be a JSON object")
    who = _who(request)

    def handler():
        from .outcomes import relabel

        try:
            action = relabel(action_id, payload.get("outcome"), by=who, note=payload.get("note", ""))
        except LookupError:
            raise ApiError("ACTION_NOT_FOUND", "Action not found", 404) from None
        except ValueError as exc:
            raise ApiError("INVALID_OUTCOME", str(exc), 400) from None
        return 200, _action_row(action, True)

    return run_idempotent(request, "agents.action.outcome", {"action_id": action_id, **payload}, handler)


def runs(request, run_id=None):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")

    def row(run, full=False):
        data = {"id": run.pk, "agent": run.agent, "trigger": run.trigger, "trigger_detail": run.trigger_detail,
                "market_phase": run.market_phase, "status": run.status, "situations": run.situations,
                "decision": run.decision, "llm_calls": run.llm_calls, "cost_usd": float(run.cost_usd or 0),
                "error": run.error, "started_at": _iso(run.started_at), "finished_at": _iso(run.finished_at)}
        if full:
            data["steps"] = run.steps
            data["actions"] = [_action_row(a) for a in run.actions.order_by("pk")]
        return data

    if run_id:
        run = AgentTaskRun.objects.filter(pk=run_id).first()
        return response(row(run, True)) if run else error(404, "RUN_NOT_FOUND", "Run not found")
    query = AgentTaskRun.objects.all()
    if request.GET.get("agent"):
        query = query.filter(agent=request.GET["agent"])
    if request.GET.get("with_work") in {"1", "true"}:
        query = query.exclude(status="NO_WORK")
    limit, offset = _page(request)
    total = query.count()
    return response([row(r) for r in query.order_by("-started_at")[offset:offset + limit]],
                    meta={"count": total, "limit": limit, "offset": offset})


def _situation_row(s):
    return {"id": s.pk, "agent": s.agent, "key": s.key, "kind": s.kind, "severity": s.severity, "title": s.title,
            "status": s.status, "needs_person": s.needs_person, "facts": s.facts, "portfolio_id": s.portfolio_id,
            "strategy_instance_id": s.strategy_instance_id, "first_seen": _iso(s.first_seen),
            "last_seen": _iso(s.last_seen)}


def situations(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    query = AgentSituation.objects.all()
    if request.GET.get("agent"):
        query = query.filter(agent=request.GET["agent"])
    statuses = request.GET.get("status", "OPEN,WAITING,HANDLED")
    query = query.filter(status__in=[s.strip().upper() for s in statuses.split(",")])
    limit, offset = _page(request)
    rows = [_situation_row(s) for s in query.order_by("-last_seen")[offset:offset + limit]]
    return response(rows, meta={"count": query.count(), "limit": limit, "offset": offset})


def attention(request):
    """What only a person can do now: problems agents escalated, and actions waiting for approval."""
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    people = AgentSituation.objects.filter(needs_person=True).exclude(status="CLEARED").order_by("-last_seen")[:50]
    pending = AgentAction.objects.filter(status="PROPOSED").order_by("created_at")[:50]
    return response({"needs_person": [_situation_row(s) for s in people],
                     "approvals": [_action_row(a, True) for a in pending]}, meta=_meta(request))


def messages(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    query = AgentMessage.objects.all()
    agent = request.GET.get("agent")
    if agent:
        query = query.filter(Q(sender=agent) | Q(recipient__in=[agent, "*"]))
    limit, offset = _page(request)
    rows = [{"id": m.pk, "from": m.sender, "to": m.recipient, "topic": m.topic, "text": m.text, "priority": m.priority,
             "status": m.status, "created_at": _iso(m.created_at), "correlation_id": m.correlation_id, "body": m.body}
            for m in query.order_by("-created_at")[offset:offset + limit]]
    return response(rows, meta={"count": query.count(), "limit": limit, "offset": offset})


def reports(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    limit, offset = _page(request, 14)
    rows = [{"date": r.report_date.isoformat(), "text": r.text, "content": r.content, "updated_at": _iso(r.updated_at)}
            for r in AgentDailyReport.objects.order_by("-report_date")[offset:offset + limit]]
    return response(rows)


def memory(request):
    """Agents' decisions and outcomes on a strategy or target. Read-only; also meant for the Assistant later."""
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    from .memory import history

    sid = request.GET.get("strategy_instance_id")
    key = request.GET.get("target_key")
    if not sid and not key:
        return error(400, "TARGET_REQUIRED", "Give strategy_instance_id or target_key")
    try:
        sid = int(sid) if sid else None
    except ValueError:
        return error(400, "INVALID_STRATEGY", "strategy_instance_id must be a number")
    return response(history(strategy_instance_id=sid, target_key=key, agent=request.GET.get("agent"), limit=30))


def health(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    from .reasoning import available, spent_today_usd

    now = timezone.now()
    phase = clock.phase(now)
    states = {s.name: s for s in AgentState.objects.all()}
    late = []
    for name, state in states.items():
        interval = conf.interval_seconds(name, phase)
        if state.mode != "OFF" and interval and state.last_run_at and (now - state.last_run_at).total_seconds() > 5 * interval:
            late.append(name)
    return response({"enabled": conf.enabled(), "market_phase": phase, "reasoning_available": available(),
                     "can_approve": can_approve(getattr(request, "user", None)),
                     "agents": {n: {"mode": s.mode, "status": s.status} for n, s in states.items()},
                     "late_agents": late, "live_agents": sorted(conf.live_agents()),
                     "llm_spent_today_usd": float(spent_today_usd()),
                     "llm_budget_usd": float(conf.daily_budget_usd()),
                     "pending_actions": AgentAction.objects.filter(status="PROPOSED").count()})
