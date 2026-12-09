"""Celery tasks on queue `scorecard` (one worker process).

tick (every 5 minutes): in session -> a P&L snapshot for every instance; after the close -> the close snapshot
(retried until `close_retry_minutes`); `eod_delay_minutes` after the close -> the end-of-day scoring run once per
trading day. calendar_sync (every 6 hours) and capital_sync (daily) keep the calendar and capital history current.
"""
import logging
from datetime import datetime, timedelta

from celery import shared_task

LOG = logging.getLogger("scorecard")


@shared_task(name="apps.scorecard.tasks.tick", ignore_result=True, expires=280)
def tick():
    from .calendar_service import Calendar
    from .instances import get_settings, sync_capital
    from .models import ScRun
    from .recorder import now_ist, record
    from .scoring import run
    try:
        now, cal, st = now_ist(), Calendar(), get_settings()
        today = now.date()
        if not cal.is_trading_day(today):
            return {"skipped": "not a trading day"}
        close = datetime.combine(today, cal.session_close(today))
        if cal.is_open(now):
            return record(close=False, now=now)
        if now >= close:
            out = {"close": record(close=True, now=now)}
            if now >= close + timedelta(minutes=float(st["eod_delay_minutes"])) and \
                    not ScRun.objects.filter(as_of=today, trigger="scheduled", status__in=["COMPLETED", "RUNNING"]).exists():
                sync_capital(today)
                out["benchmark"] = _sync_benchmark_safely(now)
                out["run"] = run(as_of=today, trigger="scheduled")
            return out
        return {"skipped": "before the open"}
    except Exception as e:
        LOG.exception("scorecard tick failed")
        return {"error": str(e)}


@shared_task(name="apps.scorecard.tasks.calendar_sync", ignore_result=True)
def calendar_sync():
    from .calendar_service import sync
    try:
        return sync()
    except Exception as e:
        LOG.exception("scorecard calendar sync failed")
        return {"error": str(e)}


@shared_task(name="apps.scorecard.tasks.manual_run", ignore_result=True)
def manual_run(as_of=None, instance=None, actor="UNKNOWN"):
    from datetime import date
    from .scoring import run
    try:
        _sync_benchmark_safely(trigger="scoring run")
        return run(as_of=date.fromisoformat(as_of) if as_of else None, instance=instance, trigger="manual", actor=actor)
    except Exception as e:
        LOG.exception("scorecard manual run failed")
        return {"error": str(e)}


def _sync_benchmark_safely(now=None, trigger="end-of-day"):
    """NIFTY 50 closes for the Weekly CAGR page. A failure is logged and never stops scoring."""
    try:
        from .benchmark import sync_benchmark
        return sync_benchmark(now=now, trigger=trigger)
    except Exception as e:
        LOG.exception("scorecard benchmark sync failed")
        return {"error": str(e)}


@shared_task(name="apps.scorecard.tasks.benchmark_sync", ignore_result=True)
def benchmark_sync(force=True):
    """Fetch NIFTY 50 closes. From beat (force=False) only when the last completed session's close is not stored yet,
    so a fresh deployment fills the Weekly CAGR page by itself and later ticks cost no gateway request."""
    if not force:
        try:
            from .benchmark import SYMBOL
            from .calendar_service import Calendar
            from .models import ScBenchmarkClose
            from .recorder import now_ist
            last_session = Calendar().last_completed_session(now_ist())
            if ScBenchmarkClose.objects.filter(symbol=SYMBOL, date__gte=last_session).exists():
                return {"skipped": f"close for {last_session} already stored"}
        except Exception as e:
            LOG.exception("scorecard benchmark sync check failed")
            return {"error": str(e)}
    return _sync_benchmark_safely(trigger="manual" if force else "scheduled")
