"""Agents API (`/api/v1/agents/...`). Envelope {ok,data,error,meta}; Idempotency-Key on every state change; open to
any caller like the intelligence API; not CSRF-exempt."""
from django.db.models import Count, Q
from django.utils import timezone

from apps.core.views import response
from apps.intelligence.api_utils import error, json_body, run_idempotent

from . import conf
from .actions import DecisionError, decide
from .models import AgentAction, AgentMessage, AgentRun, AgentSituation, AgentState
from .registry import AGENTS
from .runtime import ensure_state


def _page(request, default=50):
    try:
        limit = max(1, min(int(request.GET.get("limit", default)), 200))
        offset = max(0, int(request.GET.get("offset", 0)))
    except ValueError:
        limit, offset = default, 0
    return limit, offset


def _iso(value):
    return value.isoformat() if value else None


def _state_row(state, counts):
    agent = AGENTS[state.name]
    return {"name": state.name, "title": agent.title, "mode": state.mode, "status": state.status,
            "wake_requested": state.wake_requested, "wake_reason": state.wake_reason,
            "last_run_at": _iso(state.last_run_at), "last_finished_at": _iso(state.last_finished_at),
            "last_error": state.last_error, "run_count": state.run_count, "restart_count": state.restart_count,
            "interval_seconds": conf.interval_seconds(state.name),
            "open_situations": counts.get(("situations", state.name), 0),
            "pending_actions": counts.get(("actions", state.name), 0),
            "unread_messages": counts.get(("messages", state.name), 0)}


def _counts():
    counts = {}
    for row in AgentSituation.objects.filter(status__in=["OPEN", "WAITING"]).values("agent").annotate(n=Count("id")):
        counts[("situations", row["agent"])] = row["n"]
    for row in AgentAction.objects.filter(status__in=["PROPOSED", "REVIEW"]).values("agent").annotate(n=Count("id")):
        counts[("actions", row["agent"])] = row["n"]
    for row in AgentMessage.objects.filter(status="NEW").values("recipient").annotate(n=Count("id")):
        counts[("messages", row["recipient"])] = row["n"]
    return counts


def agents(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    counts = _counts()
    rows = [_state_row(ensure_state(name), counts) for name in conf.AGENT_NAMES]
    return response(rows, meta={"enabled": conf.enabled(), "paper_only": True})


def control(request, name):
    if request.method != "POST":
        return error(405, "METHOD_NOT_ALLOWED", "POST required")
    if name not in AGENTS:
        return error(404, "AGENT_NOT_FOUND", "Unknown agent")
    payload = json_body(request)
    if payload is None:
        return error(400, "INVALID_JSON", "Body must be a JSON object")
    mode = payload.get("mode")
    if mode is not None and str(mode).upper() not in conf.MODES:
        return error(400, "INVALID_MODE", f"mode must be one of {', '.join(conf.MODES)}")

    def handler():
        state = ensure_state(name)
        if mode is not None:
            AgentState.objects.filter(pk=state.pk).update(mode=str(mode).upper())
        if payload.get("run_now"):
            from .supervisor import wake

            wake(name, "run requested from the UI")
        return 200, _state_row(AgentState.objects.get(pk=state.pk), _counts())

    return run_idempotent(request, f"agents.control.{name}", payload, handler)


def _action_row(action, full=False):
    row = {"id": action.pk, "agent": action.agent, "tool": action.tool, "risk_level": action.risk_level,
           "status": action.status, "target": action.target_label, "reason": action.reason,
           "blocked_reason": action.blocked_reason, "portfolio_id": action.portfolio_id,
           "strategy_instance_id": action.strategy_instance_id, "decided_by": action.decided_by,
           "decided_at": _iso(action.decided_at), "decision_note": action.decision_note,
           "created_at": _iso(action.created_at), "executed_at": _iso(action.executed_at),
           "expires_at": _iso(action.expires_at), "run_id": action.run_id}
    if full:
        row.update(arguments=action.arguments, result=action.result, verification=action.verification,
                   engine_status=action.engine_status)
    return row


def actions(request, action_id=None):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    if action_id:
        action = AgentAction.objects.filter(pk=action_id).first()
        return response(_action_row(action, True)) if action else error(404, "ACTION_NOT_FOUND", "Action not found")
    query = AgentAction.objects.all()
    if request.GET.get("agent"):
        query = query.filter(agent=request.GET["agent"])
    if request.GET.get("status"):
        query = query.filter(status__in=[s.strip().upper() for s in request.GET["status"].split(",")])
    limit, offset = _page(request)
    total = query.count()
    rows = [_action_row(a) for a in query.order_by("-created_at")[offset:offset + limit]]
    return response(rows, meta={"count": total, "limit": limit, "offset": offset})


def decide_action(request, action_id, decision):
    if request.method != "POST":
        return error(405, "METHOD_NOT_ALLOWED", "POST required")
    payload = json_body(request)
    if payload is None:
        return error(400, "INVALID_JSON", "Body must be a JSON object")
    user = getattr(request, "user", None)
    by = user.get_username() if user is not None and user.is_authenticated else "operator"

    def handler():
        action = decide(action_id, decision == "approve", by=by, note=str(payload.get("note") or "")[:500])
        return 200, _action_row(action, True)

    try:
        return run_idempotent(request, f"agents.action.{decision}", {"action_id": action_id, **payload}, handler)
    except DecisionError as exc:  # raised before the idempotency record stores a response
        return error(exc.status, exc.code, str(exc))


def runs(request, run_id=None):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")

    def row(run, full=False):
        data = {"id": run.pk, "agent": run.agent, "trigger": run.trigger, "trigger_detail": run.trigger_detail,
                "status": run.status, "situations": run.situations, "decision": run.decision, "llm_calls": run.llm_calls,
                "cost_usd": float(run.cost_usd or 0), "error": run.error, "started_at": _iso(run.started_at),
                "finished_at": _iso(run.finished_at), "action_count": run.actions.count()}
        if full:
            data["steps"] = run.steps
            data["actions"] = [_action_row(a) for a in run.actions.order_by("pk")]
        return data

    if run_id:
        run = AgentRun.objects.filter(pk=run_id).first()
        return response(row(run, True)) if run else error(404, "RUN_NOT_FOUND", "Run not found")
    query = AgentRun.objects.all()
    if request.GET.get("agent"):
        query = query.filter(agent=request.GET["agent"])
    if request.GET.get("with_work") in {"1", "true"}:
        query = query.exclude(status="NO_WORK")
    limit, offset = _page(request)
    total = query.count()
    return response([row(r) for r in query.order_by("-started_at")[offset:offset + limit]],
                    meta={"count": total, "limit": limit, "offset": offset})


def situations(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    query = AgentSituation.objects.all()
    if request.GET.get("agent"):
        query = query.filter(agent=request.GET["agent"])
    statuses = request.GET.get("status", "OPEN,WAITING,HANDLED")
    query = query.filter(status__in=[s.strip().upper() for s in statuses.split(",")])
    limit, offset = _page(request)
    rows = [{"id": s.pk, "agent": s.agent, "key": s.key, "kind": s.kind, "severity": s.severity, "title": s.title,
             "status": s.status, "facts": s.facts, "portfolio_id": s.portfolio_id,
             "strategy_instance_id": s.strategy_instance_id, "first_seen": _iso(s.first_seen), "last_seen": _iso(s.last_seen)}
            for s in query.order_by("-last_seen")[offset:offset + limit]]
    return response(rows, meta={"count": query.count(), "limit": limit, "offset": offset})


def messages(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    query = AgentMessage.objects.all()
    agent = request.GET.get("agent")
    if agent:
        query = query.filter(Q(sender=agent) | Q(recipient__in=[agent, "*"]))
    limit, offset = _page(request)
    rows = [{"id": m.pk, "from": m.sender, "to": m.recipient, "topic": m.topic, "text": m.text, "priority": m.priority,
             "status": m.status, "created_at": _iso(m.created_at), "body": m.body}
            for m in query.order_by("-created_at")[offset:offset + limit]]
    return response(rows, meta={"count": query.count(), "limit": limit, "offset": offset})


def health(request):
    if request.method != "GET":
        return error(405, "METHOD_NOT_ALLOWED", "GET required")
    from .reasoning import available

    now = timezone.now()
    states = {s.name: s for s in AgentState.objects.all()}
    stale = [n for n, s in states.items() if s.mode != "OFF" and s.last_run_at
             and (now - s.last_run_at).total_seconds() > 5 * conf.interval_seconds(n)]
    return response({"enabled": conf.enabled(), "paper_only": True, "reasoning_available": available(),
                     "agents": {n: {"mode": s.mode, "status": s.status} for n, s in states.items()},
                     "late_agents": stale, "trading_portfolios": sorted(conf.trading_portfolio_ids()),
                     "pending_actions": AgentAction.objects.filter(status__in=["PROPOSED", "REVIEW"]).count()})
