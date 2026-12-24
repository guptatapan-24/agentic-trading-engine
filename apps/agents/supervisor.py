"""Keeps every agent alive and on time.

- `wake(name)` (data hooks and messages) sets a durable flag and enqueues a run at once.
- `tick()` (Celery beat, every 10 s) runs each agent that is due for its market phase, woken, or whose last run died
  (lease expired). An agent with no timer in the current phase runs only when woken. Before a scheduled run the
  agent's cheap `has_work` check decides whether to run at all (Execution: only while orders are working).
- Expires approvals nobody answered, and labels action outcomes that are due.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import actions, clock, conf
from .models import AgentState

logger = logging.getLogger(__name__)


def _enqueue(name, trigger, detail=""):
    from .tasks import run_agent_task

    try:
        run_agent_task.apply_async((name, trigger, detail), retry=False, ignore_result=True)
        return True
    except Exception:
        logger.warning("agents: could not enqueue %s; the next tick retries", name, exc_info=True)
        AgentState.objects.filter(name=name, status=AgentState.Status.QUEUED).update(
            status=AgentState.Status.IDLE, lease_until=None)
        return False


def wake(name, reason=""):
    """Never raises: a wake-up is best effort and the flag makes the next tick pick it up anyway."""
    try:
        if not conf.enabled() or name not in conf.AGENT_NAMES:
            return
        from .runtime import ensure_state

        ensure_state(name)
        AgentState.objects.filter(name=name).update(wake_requested=True, wake_reason=str(reason)[:200])
        if not getattr(settings, "AGENTS_WAKE_ENQUEUE", True):
            return
        transaction.on_commit(lambda: _start_if_idle(name, "EVENT", reason))
    except Exception:
        logger.exception("agents: wake(%s) failed", name)


def _start_if_idle(name, trigger, detail):
    now = timezone.now()
    with transaction.atomic():
        state = AgentState.objects.select_for_update().filter(name=name).first()
        if state is None or state.mode == AgentState.Mode.OFF:
            return False
        busy = state.status in {AgentState.Status.RUNNING, AgentState.Status.QUEUED} and state.lease_until \
            and state.lease_until > now
        if busy:
            return False
        if state.status != AgentState.Status.BRAKED:
            state.status = AgentState.Status.QUEUED
        state.lease_until = now + timedelta(seconds=conf.lease_seconds())
        state.save(update_fields=["status", "lease_until", "updated_at"])
    return _enqueue(name, trigger, detail)


def tick(now=None):
    """Returns {agent: trigger} for the runs it started."""
    if not conf.enabled():
        return {}
    from . import outcomes
    from .registry import get_agent
    from .runtime import ensure_state

    actions.expire_stale()
    try:
        outcomes.check_due()
    except Exception:
        logger.exception("agents: outcome checks failed")
    now = now or timezone.now()
    phase = clock.phase(now)
    started = {}
    for name in conf.AGENT_NAMES:
        state = ensure_state(name)
        if state.mode == AgentState.Mode.OFF:
            continue
        lease_dead = state.status in {AgentState.Status.RUNNING, AgentState.Status.QUEUED} and (
            state.lease_until is None or state.lease_until <= now)
        if lease_dead:
            AgentState.objects.filter(pk=state.pk).update(status=AgentState.Status.STALLED, lease_owner="",
                                                          lease_until=None, restart_count=state.restart_count + 1)
            if _start_if_idle(name, "RESTART", "previous run did not finish"):
                started[name] = "RESTART"
            continue
        if state.status in {AgentState.Status.RUNNING, AgentState.Status.QUEUED}:
            continue
        if state.wake_requested:
            if _start_if_idle(name, "EVENT", state.wake_reason):
                started[name] = "EVENT"
            continue
        interval = conf.interval_seconds(name, phase)
        if interval is None:
            continue
        due = state.last_run_at is None or (now - state.last_run_at).total_seconds() >= interval
        if not due:
            continue
        try:
            wanted = get_agent(name).has_work(now, phase)
        except Exception:
            logger.exception("agents: has_work(%s) failed; running anyway", name)
            wanted = True
        if wanted and _start_if_idle(name, "SCHEDULE", phase):
            started[name] = "SCHEDULE"
    return started
