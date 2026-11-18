"""Detect a required Flink job whose checkpoints stopped, keep the evidence,
and resubmit it without a Backend redeploy.

A job can stay RUNNING while every checkpoint fails (or while it restart-loops
replaying old input). The readiness preflight then blocks strategies with
FLINK_CHECKPOINT_STALE until someone redeploys. This watchdog runs once a
minute in the existing scheduler:

1. Reads the same diagnostics the System page shows (one REST call per job).
2. If a required RUNNING job has had no completed checkpoint for longer than
   ``FLINK_WATCHDOG_STALE_SECONDS`` (measured from its last checkpoint, or
   from its start when it has none), it records an incident: the job's root
   exception and checkpoint failure reason, plus the tail of every
   TaskManager log fetched through Flink's REST API -- the evidence that
   otherwise needs a shell on the Flink host. The tail is also printed to the
   container log.
3. If ``FLINK_WATCHDOG_AUTO_REPAIR`` is on and no repair ran within
   ``FLINK_WATCHDOG_REPAIR_COOLDOWN_SECONDS``, it starts the same two
   commands the entrypoint uses (cancel the required jobs, then bootstrap),
   detached, so no Celery worker is held. The bootstrap resumes from the
   cancelled job's retained checkpoint when one exists (FLINK_CHECKPOINT_DIR)
   and serialises with the entrypoint through its PostgreSQL lock.
"""

import logging
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import requests
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.event_bus.models import StreamHealthMetric

from .flink_diagnostics import (
    FlinkDiagnosticError,
    FlinkRestClient,
    collect_flink_diagnostics,
    _redact_text,
)


logger = logging.getLogger(__name__)

COMPONENT = "flink-watchdog"
BASE_DIR = Path(__file__).resolve().parents[2]
REPAIR_LOG = Path("/tmp/flink-watchdog-repair.log")


def _setting(name, default):
    return getattr(settings, name, default)


STUCK_STATES = {"RESTARTING", "FAILING", "CREATED", "INITIALIZING"}


def stale_jobs(diagnostics, *, now, stale_seconds):
    """Required jobs that are not doing their work:

    * RUNNING with no completed checkpoint for longer than the limit, or
    * stuck in a restart loop (RESTARTING etc.) for longer than the limit
      since submission, with no RUNNING copy of the same job. On 18 Nov the
      market pipeline restart-looped on an OOM for minutes while this check,
      which used to look at RUNNING jobs only, reported HEALTHY.
    """
    jobs = diagnostics.get("jobs") or []
    running_names = {job.get("name") for job in jobs if job.get("state") == "RUNNING"}
    stale = []
    for job in jobs:
        if not job.get("required"):
            continue
        if job.get("state") in STUCK_STATES and job.get("name") not in running_names:
            started = parse_datetime(str(job.get("start_time") or ""))
            if started is not None and (now - started).total_seconds() > stale_seconds:
                stale.append({**job, "stale_for_seconds": round((now - started).total_seconds(), 1)})
            continue
        if job.get("state") != "RUNNING":
            continue
        age = job.get("checkpoint_age_seconds")
        if age is None:
            # No completed checkpoint yet: count from the job's start, so a
            # job that is merely warming up is left alone.
            started = parse_datetime(str(job.get("start_time") or ""))
            if started is None:
                continue
            age = (now - started).total_seconds()
        if age > stale_seconds:
            stale.append({**job, "stale_for_seconds": round(age, 1)})
    return stale


def taskmanager_log_tails(*, session=None, max_chars=None):
    """Last ``max_chars`` of each TaskManager's main log, via the REST API."""
    max_chars = int(max_chars or _setting("FLINK_WATCHDOG_LOG_TAIL_CHARS", 20000))
    timeout = float(_setting("FLINK_DIAGNOSTICS_HTTP_TIMEOUT_SECONDS", 5))
    tails = []
    try:
        client = FlinkRestClient(settings.FLINK_REST_URL, timeout, session=session)
        managers = client.get_json("/taskmanagers").get("taskmanagers") or []
    except (FlinkDiagnosticError, TypeError, ValueError) as exc:
        return [{"taskmanager": None, "error": str(exc)[:255]}]
    for manager in managers:
        manager_id = str(manager.get("id") or "")
        if not manager_id:
            continue
        try:
            response = client.session.get(
                client._url(f"/taskmanagers/{manager_id}/log"), timeout=max(timeout, 15), stream=True
            )
            response.raise_for_status()
            tail = ""
            for chunk in response.iter_content(chunk_size=65536, decode_unicode=True):
                tail = (tail + (chunk if isinstance(chunk, str) else chunk.decode("utf-8", "replace")))[-max_chars:]
            tails.append({"taskmanager": manager_id, "log_tail": tail})
        except requests.RequestException as exc:
            tails.append({"taskmanager": manager_id, "error": type(exc).__name__})
    return tails


def _start_repair():
    """Run cancel + bootstrap detached; return the child's pid."""
    python = sys.executable
    script = BASE_DIR / "scripts" / "ensure_flink_jobs.py"
    command = f'"{python}" -u "{script}" --cancel-required && "{python}" -u "{script}"'
    log = open(REPAIR_LOG, "a", encoding="utf-8")
    process = subprocess.Popen(
        ["/bin/sh", "-c", command], cwd=str(BASE_DIR), stdout=log, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    log.close()
    return process.pid


def run_flink_watchdog(*, now=None, collect=collect_flink_diagnostics, fetch_logs=taskmanager_log_tails,
                       start_repair=_start_repair):
    now = now or timezone.now()
    stale_seconds = int(_setting("FLINK_WATCHDOG_STALE_SECONDS", 600))
    diagnostics = collect(now=now)
    if not diagnostics.get("reachable"):
        return {"status": "FLINK_UNREACHABLE"}
    stale = stale_jobs(diagnostics, now=now, stale_seconds=stale_seconds)
    state, _ = StreamHealthMetric.objects.get_or_create(
        component=COMPONENT, metric="checkpoints", defaults={"status": "HEALTHY", "value": {}}
    )
    previous = dict(state.value or {})
    if not stale:
        state.status = "HEALTHY"
        state.value = {**previous, "stale_jobs": [], "checked_at": now.isoformat()}
        state.save(update_fields=["status", "value", "observed_at"])
        return {"status": "HEALTHY"}

    tails = fetch_logs()
    incident = {
        "detected_at": now.isoformat(),
        "jobs": [
            {
                "name": job.get("name"), "job_id": job.get("job_id"),
                "stale_for_seconds": job["stale_for_seconds"],
                "root_exception": job.get("root_exception"),
                "checkpoint_failure_reason": job.get("checkpoint_failure_reason"),
                "restart_count": job.get("restart_count"),
                "failing_vertex": job.get("failing_vertex"),
            }
            for job in stale
        ],
        "probable_cause": (diagnostics.get("summary") or {}).get("probable_cause"),
    }
    for tail in tails:
        if tail.get("log_tail"):
            # The container log is what the operator can read; keep the full
            # tail there and a shorter redacted copy in the database.
            print(f"FLINK_WATCHDOG taskmanager={tail['taskmanager']} log tail begins", flush=True)
            print(tail["log_tail"], flush=True)
            print("FLINK_WATCHDOG log tail ends", flush=True)
    incident["taskmanager_logs"] = [
        {**tail, "log_tail": _redact_text(tail.get("log_tail"), 8000)} if tail.get("log_tail") else tail
        for tail in tails
    ]
    StreamHealthMetric.objects.update_or_create(
        component=COMPONENT, metric="last_incident", defaults={"status": "DEGRADED", "value": incident}
    )
    logger.error("flink_watchdog stage=stale_checkpoint jobs=%s", [job["name"] for job in incident["jobs"]])

    repair = {"started": False}
    cooldown = int(_setting("FLINK_WATCHDOG_REPAIR_COOLDOWN_SECONDS", 1800))
    last_repair = parse_datetime(str(previous.get("last_repair_at") or ""))
    if not bool(_setting("FLINK_WATCHDOG_AUTO_REPAIR", True)):
        repair["reason"] = "auto repair disabled"
    elif last_repair and now - last_repair < timedelta(seconds=cooldown):
        repair["reason"] = "cooldown"
    else:
        repair = {"started": True, "pid": start_repair()}
        previous["last_repair_at"] = now.isoformat()
        logger.warning("flink_watchdog stage=repair_started pid=%s", repair["pid"])
    state.status = "DEGRADED"
    state.value = {**previous, "stale_jobs": [job["name"] for job in stale], "checked_at": now.isoformat(),
                   "repair": repair}
    state.save(update_fields=["status", "value", "observed_at"])
    return {"status": "DEGRADED", "repair": repair}
