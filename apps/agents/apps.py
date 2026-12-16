import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)

# Which agent wakes when which intelligence row changes. These rows are written by the intelligence worker, so the
# hook may call wake() (a small DB update) after commit.
INTEL_WAKES = {
    "LiveAlert": ("risk",),
    "EpisodeLiveSnapshot": (),           # too frequent; risk runs every 20 s anyway
    "ChangePointState": ("strategy",),
    "ContextItem": ("strategy",),
    "DailyBrief": ("coordinator",),
    "TradeEpisode": ("risk", "rebalance"),
}
# Engine rows: the hook only enqueues a Celery task after commit (no query, no write in the order path).
ORDER_WAKE_STATUSES = {"REJECTED", "BROKER_BLOCKED", "CANCELLED"}


def _enabled():
    from django.conf import settings

    return bool(getattr(settings, "AGENTS_ENABLED", False))


def _on_intel_saved(sender, instance, created=False, **kwargs):
    try:
        if not _enabled():
            return
        names = INTEL_WAKES.get(sender.__name__, ())
        if sender.__name__ == "ContextItem" and str(getattr(instance, "impact", "")).lower() != "high":
            return
        if sender.__name__ == "LiveAlert" and getattr(instance, "severity", "") not in {"HIGH", "MEDIUM"}:
            return
        if not names:
            return
        from django.db import transaction

        from .supervisor import wake

        reason = f"{sender.__name__} #{instance.pk} {'created' if created else 'updated'}"
        transaction.on_commit(lambda: [wake(name, reason) for name in names])
    except Exception:
        logger.exception("agents: intelligence hook failed")


def _enqueue_wake(names, reason):
    try:
        from .tasks import wake_task

        for name in names:
            wake_task.apply_async((name, reason), retry=False, ignore_result=True)
    except Exception:
        logger.warning("agents: could not enqueue a wake-up; the supervisor tick will catch up", exc_info=True)


def _on_order_saved(sender, instance, **kwargs):
    """post_save(Order): enqueue-only, never raises, no-op when agents are off."""
    try:
        if not _enabled() or getattr(instance, "status", "") not in ORDER_WAKE_STATUSES:
            return
        from django.db import transaction

        reason = f"order {instance.internal_id} {instance.status}"
        names = ("execution",) if instance.status != "CANCELLED" else ("rebalance",)
        transaction.on_commit(lambda: _enqueue_wake(names, reason))
    except Exception:
        logger.exception("agents: order hook failed")


class AgentsConfig(AppConfig):
    name = "apps.agents"
    label = "agents"
    verbose_name = "Trading agents (paper only)"

    def ready(self):
        from django.db.models.signals import post_save

        from apps.intelligence import models as intel
        from apps.oms.models import Order

        for model_name in INTEL_WAKES:
            post_save.connect(_on_intel_saved, sender=getattr(intel, model_name), dispatch_uid=f"agents.intel.{model_name}")
        post_save.connect(_on_order_saved, sender=Order, dispatch_uid="agents.order_saved")
