"""Celery tasks on queue `strategy_engine` (one worker process; see supervisord.conf).

The 5-minute cycle and 60-second monitor replace the reference's in-process Scheduler thread. Every task records its
error in the engine settings (shown on the board) instead of raising into Celery retries.
"""
import logging

from celery import shared_task

LOG = logging.getLogger("strategy_engine")


def _record_error(e):
    try:
        from .store import DjangoStore
        DjangoStore().set_setting("scheduler_last_error", f"{type(e).__name__}: {e}")
    except Exception:
        LOG.exception("strategy engine: could not record error")


@shared_task(name="apps.strategy_engine.tasks.scheduled_cycle", ignore_result=True, expires=280)
def scheduled_cycle():
    from . import service
    try:
        due, why = service.scheduled_cycle_due()
        if not due:
            return {"skipped": why}
        return service.run_cycle("scheduled")
    except Exception as e:
        LOG.exception("strategy engine: scheduled cycle failed")
        _record_error(e)
        return {"error": str(e)}


@shared_task(name="apps.strategy_engine.tasks.monitor", ignore_result=True, expires=55)
def monitor():
    from . import service
    try:
        from .store import DjangoStore
        if not DjangoStore().get_setting("scheduler_on", True):
            return {"skipped": "Scheduler switched off"}
        return service.run_monitor()
    except Exception as e:
        LOG.exception("strategy engine: monitor failed")
        _record_error(e)
        return {"error": str(e)}


@shared_task(name="apps.strategy_engine.tasks.manual", ignore_result=True)
def manual(action, actor="UNKNOWN"):
    """Operator-triggered work that needs IBKR (evaluate, cycle, cancel-all, flatten), run in the engine worker."""
    from . import service
    try:
        e = service.engine()
        if action == "evaluate":
            return {"run_id": e.evaluate("manual")["run_id"]}
        if action == "cycle":
            return service.run_cycle("manual")
        if action == "cancel_all":
            e.store.log_decision(None, None, None, "CONTROL", "CANCEL_ALL", "Cancel all working engine orders", actor=actor)
            return {"cancelled": e.execution.cancel_all()}
        if action == "flatten":
            return service.flatten(actor)
        if action == "connect":
            return e.gw.connect()
        raise ValueError(action)
    except Exception as e:
        LOG.exception("strategy engine: manual %s failed", action)
        _record_error(e)
        return {"error": str(e)}
