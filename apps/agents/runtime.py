"""One run of one agent: take the lease, refresh situations, handle the most severe new ones, release the lease.

Each situation goes down one path: a playbook (fixed actions, no model), a rule handler (code), the model's tool loop
(judgment), or it is only recorded. Situations whose facts have not changed since they were handled are skipped.
"""
import logging
import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import actions, bus, clock, conf, reasoning
from .base import RunContext, by_severity
from .models import AgentAction, AgentSituation, AgentState, AgentTaskRun
from .registry import get_agent

logger = logging.getLogger(__name__)

WAITING = {AgentAction.Status.PROPOSED}


def ensure_state(name):
    state, _ = AgentState.objects.get_or_create(name=name, defaults={"mode": conf.initial_mode(name)})
    return state


def remember(name, key, value):
    """Store a small cursor in the agent's state (e.g. a scheduled job done today)."""
    with transaction.atomic():
        state = AgentState.objects.select_for_update().get(pk=ensure_state(name).pk)
        memory = dict(state.memory or {})
        memory[key] = value
        AgentState.objects.filter(pk=state.pk).update(memory=memory)


def recall(name, key, default=None):
    state = AgentState.objects.filter(name=name).only("memory").first()
    return (state.memory or {}).get(key, default) if state else default


def _acquire(name, owner):
    now = timezone.now()
    with transaction.atomic():
        state = AgentState.objects.select_for_update().get(pk=ensure_state(name).pk)
        if state.lease_owner and state.lease_until and state.lease_until > now:
            return None  # another run holds the lease
        braked = state.status == AgentState.Status.BRAKED
        state.status = AgentState.Status.BRAKED if braked else AgentState.Status.RUNNING
        state.lease_owner = owner
        state.lease_until = now + timedelta(seconds=conf.lease_seconds())
        state.wake_requested = False
        state.last_run_at = now
        state.run_count += 1
        state.save(update_fields=["status", "lease_owner", "lease_until", "wake_requested", "last_run_at", "run_count",
                                  "updated_at"])
        return state


def _release(state, owner, error=""):
    rows = AgentState.objects.filter(pk=state.pk, lease_owner=owner)
    fields = {"lease_owner": "", "lease_until": None, "last_finished_at": timezone.now()}
    if error:
        fields["last_error"] = error[:500]
    rows.exclude(status=AgentState.Status.BRAKED).update(
        status=AgentState.Status.ERROR if error else AgentState.Status.IDLE, **fields)
    rows.filter(status=AgentState.Status.BRAKED).update(**fields)


def _upsert(agent_name, situation, now):
    digest = situation.facts_hash()
    row, created = AgentSituation.objects.get_or_create(agent=agent_name, key=situation.key[:190], defaults={
        "kind": situation.kind[:48], "severity": situation.severity, "title": situation.title[:300],
        "facts": situation.facts, "facts_hash": digest, "portfolio_id": situation.portfolio_id,
        "strategy_instance_id": situation.strategy_instance_id, "needs_person": situation.needs_person,
        "first_seen": now, "last_seen": now})
    if not created:
        row.facts, row.facts_hash, row.last_seen = situation.facts, digest, now
        row.severity, row.title, row.needs_person = situation.severity, situation.title[:300], situation.needs_person
        if row.status == AgentSituation.Status.CLEARED:
            row.status, row.cleared_at, row.handled_hash = AgentSituation.Status.OPEN, None, ""
        if row.status == AgentSituation.Status.WAITING and not AgentAction.objects.filter(
                agent=agent_name, situation_key=row.key, status__in=WAITING).exists():
            row.status = AgentSituation.Status.OPEN
        if row.status == AgentSituation.Status.HANDLED and row.handled_hash != digest:
            row.status = AgentSituation.Status.OPEN
        row.save(update_fields=["facts", "facts_hash", "last_seen", "severity", "title", "needs_person", "status",
                                "cleared_at", "handled_hash"])
    return row


def _clear_missing(agent_name, seen_keys, now):
    AgentSituation.objects.filter(agent=agent_name).exclude(status=AgentSituation.Status.CLEARED).exclude(
        key__in=seen_keys).exclude(key__startswith="msg:").update(status=AgentSituation.Status.CLEARED, cleared_at=now)


def run_agent(name, trigger="SCHEDULE", detail="", client=None, now=None):
    agent = get_agent(name)
    owner = uuid.uuid4().hex[:16]
    state = _acquire(name, owner)
    if state is None:
        AgentState.objects.filter(name=name).update(wake_requested=True)  # run again right after the current run
        return None
    if state.mode == AgentState.Mode.OFF or not conf.enabled():
        _release(state, owner)
        return None
    now = now or timezone.now()
    run = AgentTaskRun.objects.create(agent=name, trigger=trigger[:24], trigger_detail=str(detail)[:200],
                                      market_phase=clock.phase(now), started_at=timezone.now())
    try:
        _execute_run(agent, state, run, now, client)
        run.status = AgentTaskRun.Status.OK if run.situations else AgentTaskRun.Status.NO_WORK
        _release(state, owner)
    except Exception as exc:
        logger.exception("agents: %s run failed", name)
        run.status, run.error = AgentTaskRun.Status.FAILED, str(exc)[:500]
        _release(state, owner, error=str(exc))
    run.finished_at = timezone.now()
    run.save()
    return run


def _handle(agent, situation, row, run, ctx, client):
    entry = {"key": situation.key, "kind": situation.kind, "severity": situation.severity, "title": situation.title}
    if situation.handler is not None:
        entry["path"] = "RULES"
        entry["outcome"] = situation.handler(run)
    elif situation.playbook:
        entry["path"] = "PLAYBOOK"
        entry["actions"] = [actions.submit(agent.name, tool, args, reason=why, run=run, situation_key=situation.key)
                            for tool, args, why in situation.playbook]
    elif situation.use_ai:
        try:
            summary, steps = reasoning.reason(agent, situation, run, ctx, client=client)
        except reasoning.ReasoningUnavailable as exc:
            entry.update(path="SKIPPED", note=str(exc))
            return entry, False  # stays OPEN: the next run tries again
        entry.update(path="AI", summary=summary)
        run.steps = run.steps + [{"situation": situation.key, **step} for step in steps]
        run.decision = (run.decision + "\n" if run.decision else "") + f"[{situation.kind}] {summary}"
    else:
        entry["path"] = "RECORDED"
    return entry, True


def _execute_run(agent, state, run, now, client):
    inbox = bus.inbox(agent.name)
    ctx = RunContext(now=now, phase=run.market_phase, inbox=inbox, mode=state.mode, run=run, state=state)
    detected = agent.detect(ctx)
    situations = detected + agent.from_messages(ctx)
    rows = {s.key: _upsert(agent.name, s, now) for s in situations}
    _clear_missing(agent.name, [s.key for s in situations], now)

    todo = [s for s in by_severity(situations)
            if rows[s.key].status == AgentSituation.Status.OPEN and rows[s.key].handled_hash != rows[s.key].facts_hash]
    budget = conf.max_situations_per_run()
    handled_messages = set()
    for situation in todo[:budget]:
        row = rows[situation.key]
        entry, done = _handle(agent, situation, row, run, ctx, client)
        run.situations = run.situations + [entry]
        if not done:
            continue
        if situation.from_message:
            handled_messages.add(situation.key)
            row.status, row.cleared_at = AgentSituation.Status.CLEARED, timezone.now()
        else:
            waiting = AgentAction.objects.filter(agent=agent.name, situation_key=situation.key, status__in=WAITING).exists()
            row.status = AgentSituation.Status.WAITING if waiting else AgentSituation.Status.HANDLED
        row.handled_hash = row.facts_hash
        row.save(update_fields=["status", "handled_hash", "cleared_at"])
    if len(todo) > budget:
        AgentState.objects.filter(pk=state.pk).update(wake_requested=True, wake_reason="more situations waiting")
    # Messages beyond this run's budget stay unread and wake the agent again.
    bus.mark_read(agent.name, [m for m in inbox if f"msg:{m.pk}" in handled_messages or f"msg:{m.pk}" not in rows])
