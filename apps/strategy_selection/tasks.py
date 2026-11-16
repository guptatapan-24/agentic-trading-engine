"""Strategy Selection tasks. All run on the dedicated `strategy_selection` queue (its own worker), never on the
engine's strategy_evaluation / target_coordination / intent_execution / broker_commands queues."""
from __future__ import annotations

import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from celery import shared_task
from django.db import IntegrityError
from django.utils import timezone

from . import services
from .models import SelectionRun
from .registry import Config

logger = logging.getLogger(__name__)
ZONE = ZoneInfo("Asia/Kolkata")


@shared_task(ignore_result=True)
def execute_selection_run(run_id):
    run = SelectionRun.objects.filter(pk=run_id, status=SelectionRun.Status.QUEUED).first()
    if run:
        services.execute_run(run)


def current_slot(now, cfg):
    local = now.astimezone(ZONE)
    if local.weekday() >= 5:
        return None
    window = timedelta(minutes=cfg.value("regime.decision_window_minutes"))
    for slot in cfg.value("regime.decision_times"):
        hour, minute = (int(x) for x in slot.split(":"))
        start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if start <= local < start + window:
            return slot
    return None


@shared_task(ignore_result=True)
def scheduled_tick():
    """Every 5 minutes: inside a decision window, one run per portfolio with an enabled option instance.
    The unique run_key makes the tick idempotent (several ticks inside one window create one run)."""
    if not services.enabled():
        return
    from apps.strategies.models import StrategyInstance

    from .sources import STRUCTURES_BY_DEFINITION

    now = timezone.now()
    slot = current_slot(now, Config())
    if slot is None:
        return
    day = now.astimezone(ZONE).date().isoformat()
    portfolio_ids = sorted(set(StrategyInstance.objects.filter(
        enabled=True, definition__key__in=list(STRUCTURES_BY_DEFINITION)).values_list("portfolio_id", flat=True)))
    for portfolio_id in portfolio_ids:
        try:
            run = SelectionRun.objects.create(run_key=f"sched:{portfolio_id}:{day}:{slot}", portfolio_id=portfolio_id,
                                              trigger=SelectionRun.Trigger.SCHEDULED, decision_slot=slot)
        except IntegrityError:
            continue
        services.execute_run(run)


@shared_task(ignore_result=True)
def settle_shadow_outcomes():
    if services.enabled():
        services.settle_outcomes()


@shared_task(ignore_result=True)
def prune_selection_runs():
    services.prune()
