"""Celery tasks on queue `backtest` (one worker process, `celery-backtest` in supervisord.conf).

run_backtest: one manual run, queued by the API.
nightly_replay (beat, every 30 minutes): inside the nightly window, once the ingestion ledger marks a session COMPLETE,
replays that session for every option strategy that traded it and stores a `NightlyReplayCheck` per strategy.
Neither task is in the order path or in execution readiness.
"""

import logging
from datetime import datetime, time, timedelta

from celery import shared_task
from django.conf import settings

LOG = logging.getLogger("backtest")


@shared_task(name="apps.backtest.tasks.run_backtest", ignore_result=True, acks_late=False)
def run_backtest(run_id):
    from .services import execute_run
    return execute_run(int(run_id))


def _in_window(now):
    start = time.fromisoformat(str(getattr(settings, "BACKTEST_NIGHTLY_WINDOW_START", "01:30")))
    end = time.fromisoformat(str(getattr(settings, "BACKTEST_NIGHTLY_WINDOW_END", "07:00")))
    return start <= now.time() < end


@shared_task(name="apps.backtest.tasks.nightly_replay", ignore_result=True, expires=1500)
def nightly_replay(force=False):
    from .models import NightlyReplayCheck
    from .nightly import run_for_session
    from .replay.data import IST, TimescaleReader
    from .services import recover_stale_runs

    now = datetime.now(IST)
    if not force and not _in_window(now):
        return {"skipped": "outside the nightly window"}
    try:
        recover_stale_runs()
        reader = TimescaleReader()
        # The last few sessions, so a night that was missed (worker down, ingestion late) is caught up.
        sessions = reader.completed_sessions(now.date() - timedelta(days=7), now.date())
        done = {}
        for session in sessions[-3:]:
            checked = NightlyReplayCheck.objects.filter(session_date=session).exclude(status=NightlyReplayCheck.FAILED)
            if checked.exists() and not force:
                continue
            done[session.isoformat()] = run_for_session(session, reader)
        return done or {"skipped": "every completed session is already checked"}
    except Exception:  # noqa: BLE001 - the next beat tick tries again
        LOG.exception("nightly replay failed")
        return {"failed": True}
    finally:
        if "reader" in locals():
            reader.close()
