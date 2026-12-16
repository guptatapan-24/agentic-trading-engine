"""Keeps every agent alive and on time.

- `wake(name)` (called by data hooks and messages) sets a durable flag and enqueues a run at once.
- `tick()` (Celery beat, every few seconds) runs each agent that is due, woken, or whose last run died
  (lease expired), so an agent that stopped for any reason runs again as soon as it is needed.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import actions, conf
from .models import AgentState

logger = logging.getLogger(__name__)


def _enqueue(name, trigger, detail=""):
    from .tasks import run_agent_task

    try:
        run_agent_task.apply_async((name, trigger, detail), retry=False, ignore_result=True)
        return True
    except Exception:
        logger.warning("agents: could not enqueue %s; the supervisor tick will retry", name, exc_info=True)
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
        busy = state.status in {AgentState.Status.RUNNING, AgentState.Status.QUEUED} and state.lease_until and state.lease_until > now
        if busy:
            return False
        state.status = AgentState.Status.QUEUED
        state.lease_until = now + timedelta(seconds=conf.lease_seconds())
        state.save(update_fields=["status", "lease_until", "updated_at"])
    return _enqueue(name, trigger, detail)


def tick():
    """Returns {agent: trigger} for the runs it started."""
    if not conf.enabled():
        return {}
    from .runtime import ensure_state

    actions.expire_stale()
    now = timezone.now()
    started = {}
    for name in conf.AGENT_NAMES:
        state = ensure_state(name)
        if state.mode == AgentState.Mode.OFF:
            continue
        lease_dead = state.status in {AgentState.Status.RUNNING, AgentState.Status.QUEUED} and (
            state.lease_until is None or state.lease_until <= now)
        if lease_dead:
            AgentState.objects.filter(pk=state.pk).update(status=AgentState.Status.STALLED, restart_count=state.restart_count + 1,
                                                          lease_owner="", lease_until=None)
            if _start_if_idle(name, "RESTART", "previous run did not finish"):
                started[name] = "RESTART"
            continue
        if state.status in {AgentState.Status.RUNNING, AgentState.Status.QUEUED}:
            continue
        due = state.last_run_at is None or (now - state.last_run_at).total_seconds() >= conf.interval_seconds(name)
        if state.wake_requested or due:
            trigger = "EVENT" if state.wake_requested else "SCHEDULE"
            if _start_if_idle(name, trigger, state.wake_reason if state.wake_requested else ""):
                started[name] = trigger
    return started
