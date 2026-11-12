"""Operator-started NFO ingestion runs (the System page's "Ingest" buttons).

For when the nightly schedule fell behind. It starts exactly the existing management command
(`run_nfo_ingestion`) as a detached background process, so every guardrail of the nightly run still
applies: the idle window, one run at a time (the shared Redis lock), the per-run session cap, spot
validation before any download, and the ledger that makes re-running a finished session a no-op.
The command records its result as an NFO_INGEST_RUN audit event marked manual, which the panel shows.
"""

import subprocess
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.conf import settings

IST = ZoneInfo("Asia/Kolkata")


class ManualRunRefused(Exception):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code = code
        self.status = status


def window_open(now):
    from nfo_ingestion.spot import in_window

    return in_window(now)


def daytime_allowed():
    """(allowed, enabled strategy count): an operator run may use the day only while nothing trades."""
    from .nfo_spot import enabled_strategy_count

    enabled = enabled_strategy_count()
    return bool(getattr(settings, "NFO_INGEST_ALLOW_DAYTIME_MANUAL", False)) and enabled == 0, enabled


def run_active(state=None):
    """True/False, or None when the run state (Redis) cannot be read."""
    from nfo_ingestion.scheduler import RunState

    try:
        return (state or RunState()).is_running()
    except Exception:  # noqa: BLE001 - Redis unreachable
        return None


def _spawn(arguments):
    command = [sys.executable, str(settings.BASE_DIR / "manage.py"), "run_nfo_ingestion", *arguments]
    # Output goes to the container log like the scheduled run's; the request does not wait for it.
    process = subprocess.Popen(command, cwd=str(settings.BASE_DIR), stdin=subprocess.DEVNULL, start_new_session=True)
    return process.pid


def start_manual_run(*, session=None, dry_run=False, now=None, spawn=None, state=None):
    now = now or datetime.now(IST)
    spawn = spawn or _spawn
    arguments = []
    if session:
        try:
            day = date.fromisoformat(str(session))
        except ValueError:
            raise ManualRunRefused("INVALID_SESSION", "session must be YYYY-MM-DD", status=400) from None
        if day.weekday() >= 5:
            raise ManualRunRefused(
                "WEEKEND_SESSION", f"{day} is a weekend special session; the spot source only serves weekday sessions.",
                status=400)
        if day > now.astimezone(IST).date():
            raise ManualRunRefused("FUTURE_SESSION", f"{day} has not traded yet.", status=400)
        arguments += ["--session", day.isoformat()]
    else:
        arguments.append("--catch-up")
    if dry_run:
        arguments.append("--dry-run")
    elif not window_open(now):
        allowed, enabled = daytime_allowed()
        if not allowed:
            detail = (f"{enabled} strategy(ies) are enabled; pause them to ingest during the day, or wait until 16:30 IST."
                      if enabled else "Daytime manual runs are switched off (NFO_INGEST_ALLOW_DAYTIME_MANUAL).")
            raise ManualRunRefused(
                "OUTSIDE_WINDOW",
                "Ingestion runs between 16:30 and 08:30 IST so it never shares the gateway with trading. " + detail +
                " A dry run (check only) works at any time.")
        arguments.append("--daytime")
    active = run_active(state)
    if active is None:
        raise ManualRunRefused("STATE_UNAVAILABLE", "The ingestion run state (Redis) cannot be read; nothing was started.", status=503)
    if active:
        raise ManualRunRefused("RUN_ACTIVE", "An ingestion run is already active; wait for it to finish.")
    pid = spawn(arguments)
    return {"started": True, "pid": pid, "session": arguments[1] if session else None,
            "mode": "session" if session else "catch_up", "dry_run": bool(dry_run)}
