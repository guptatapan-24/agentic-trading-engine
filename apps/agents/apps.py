import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)

# Order states that wake the Execution agent at once instead of at its next 20 s tick.
ORDER_WAKE_STATUSES = {"REJECTED", "PARTIALLY_FILLED", "BROKER_BLOCKED"}
# Broker session states that wake the Operations agent at once.
SESSION_WAKE_STATUSES = {"DISCONNECTED", "WAITING_FOR_LOGIN", "ERROR", "LOGIN_FAILED"}


def _enabled():
    from django.conf import settings

    return bool(getattr(settings, "AGENTS_ENABLED", False))


def _enqueue_wake(name, reason):
    try:
        from .tasks import wake_task

        wake_task.apply_async((name, reason), retry=False, ignore_result=True)
    except Exception:
        logger.warning("agents: could not enqueue a wake-up; the supervisor tick catches up", exc_info=True)


def _after_commit(name, reason):
    from django.db import transaction

    transaction.on_commit(lambda: _enqueue_wake(name, reason))


def _on_order_saved(sender, instance, **kwargs):
    """post_save(Order): enqueue-only (no query, no write in the order path), never raises, no-op when agents are off."""
    try:
        if _enabled() and getattr(instance, "status", "") in ORDER_WAKE_STATUSES:
            _after_commit("execution", f"order {instance.internal_id} {instance.status}")
    except Exception:
        logger.exception("agents: order hook failed")


def _on_session_saved(sender, instance, **kwargs):
    try:
        if _enabled() and getattr(instance, "status", "") in SESSION_WAKE_STATUSES:
            _after_commit("operations", f"broker session {instance.status}")
    except Exception:
        logger.exception("agents: broker session hook failed")


def _on_live_alert_saved(sender, instance, created, **kwargs):
    try:
        if _enabled() and created and getattr(instance, "severity", "") == "HIGH":
            _after_commit("risk", f"live alert {instance.rule_id}")
    except Exception:
        logger.exception("agents: live alert hook failed")


class AgentsConfig(AppConfig):
    name = "apps.agents"
    label = "agents"
    verbose_name = "Trading agents"

    def ready(self):
        from django.db.models.signals import post_save

        from apps.broker_gateway.models import BrokerGatewaySession
        from apps.intelligence.models import LiveAlert
        from apps.oms.models import Order

        post_save.connect(_on_order_saved, sender=Order, dispatch_uid="agents.order_saved")
        post_save.connect(_on_session_saved, sender=BrokerGatewaySession, dispatch_uid="agents.session_saved")
        post_save.connect(_on_live_alert_saved, sender=LiveAlert, dispatch_uid="agents.live_alert_saved")
