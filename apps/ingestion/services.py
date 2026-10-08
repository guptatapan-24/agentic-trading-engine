"""Run lifecycle for the NFO ingestion job: gate, claim, events, completion and lazy lease recovery.

Every state change is a conditional UPDATE checked by its row count, so two callers can never both win a
transition. Lease recovery is lazy (called from the request paths); there is deliberately no beat task.
"""
import re
import uuid
from datetime import date, timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Max
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.audit.models import AuditEvent

from .models import (CHECK_NAMES, ERROR_CODES, NON_TERMINAL, OUTCOMES, RUNNING, SAFE_TO_RESTART, STAGE_ORDER,
                     UNSAFE_TO_RESTART, IngestionRun, IngestionRunEvent, IngestionRunnerStatus)

LABELS = {"netbird": "NetBird", "tws": "TWS", "dropbox": "Dropbox", "disk": "Disk"}
LEVELS = ("INFO", "WARN", "ERROR")
PROGRESS_KEYS = ("session_index", "session_total", "session", "phase", "fraction", "rows")


class IngestionError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status, self.code, self.details = status, code, details or {}


# --- settings -------------------------------------------------------------------------------------------------

def heartbeat_max_age():
    return int(settings.INGESTION_HEARTBEAT_MAX_AGE_SECONDS)


def lease_seconds():
    return int(settings.INGESTION_LEASE_SECONDS)


# --- redaction ------------------------------------------------------------------------------------------------

_DB_URL = re.compile(r"(?i)postgres(?:ql)?(?:\+\w+)?://[^\s'\"<>]+")
_CRED_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*)://[^\s/@:'\"]+:[^\s/@'\"]+@")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_KEYED = re.compile(r"(?i)\b(rlkey|token|password|passwd|secret|api[_-]?key|access_token|refresh_token)=([^\s&'\"]+)")


def redact_text(value):
    value = _DB_URL.sub("postgresql://***", value)
    value = _CRED_URL.sub(lambda m: f"{m.group(1)}://***@", value)
    value = _BEARER.sub("Bearer ***", value)
    return _KEYED.sub(lambda m: f"{m.group(1)}=***", value)


def redact(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


# --- bookkeeping ----------------------------------------------------------------------------------------------

def audit(event_type, actor, run, data=None):
    AuditEvent.objects.create(
        event_type=event_type, actor=actor, aggregate_type="ingestion_run", aggregate_id=str(run.pk),
        data=redact(data or {}), idempotency_key=f"ingestion:{event_type}:{run.pk}:{uuid.uuid4().hex}")


def log(run, level, step, message, data=None, ts=None):
    seq = (IngestionRunEvent.objects.filter(run=run).aggregate(m=Max("seq"))["m"] or 0) + 1
    return IngestionRunEvent.objects.create(
        run=run, seq=seq, level=level, step=step[:64], message=redact_text(str(message))[:4000],
        data=redact(data or {}), ts=ts or timezone.now())


def _guarded_update(run, from_status, **fields):
    """Move `run` out of `from_status`; True only for the caller that actually made the change."""
    fields.setdefault("updated_at", timezone.now())
    return IngestionRun.objects.filter(pk=run.pk, status=from_status).update(**fields) == 1


# --- lazy lease recovery --------------------------------------------------------------------------------------

def recover_leases(now=None):
    now = now or timezone.now()
    max_attempts = int(settings.INGESTION_MAX_ATTEMPTS)
    pending_timeout = int(settings.INGESTION_PENDING_TIMEOUT_SECONDS)
    with transaction.atomic():
        for run in list(IngestionRun.objects.filter(status__in=SAFE_TO_RESTART, lease_expires_at__lt=now)):
            if run.attempt_count >= max_attempts:
                message = f"The runner stopped responding {run.attempt_count} times; giving up."
                if _guarded_update(run, run.status, status="FAILED", is_active=False, error_code="RUNNER_LOST",
                                   message=message, finished_at=now, lease_expires_at=None):
                    log(run, "ERROR", "recovery", message)
                    audit("ingestion.run.failed", "system", run, {"error_code": "RUNNER_LOST"})
            elif _guarded_update(run, run.status, status="PENDING", claimed_by="", lease_expires_at=None,
                                 queued_at=now, message="Runner lease expired; the run was queued again."):
                log(run, "WARN", "recovery", f"Runner lease expired during {run.status}; queued again "
                                              f"(attempt {run.attempt_count} of {max_attempts}).")
                audit("ingestion.run.requeued", "system", run, {"from_status": run.status})
        for run in list(IngestionRun.objects.filter(status__in=UNSAFE_TO_RESTART, lease_expires_at__lt=now)):
            message = (f"The runner stopped reporting during {run.status}, so the outcome is unknown. "
                       "Check the data, then run the ingestion again; the database ledger makes that safe.")
            if _guarded_update(run, run.status, status="UNCERTAIN", is_active=False, message=message,
                               finished_at=now, lease_expires_at=None):
                log(run, "ERROR", "recovery", message)
                audit("ingestion.run.uncertain", "system", run, {"from_status": run.status})
        cutoff = now - timedelta(seconds=pending_timeout)
        for run in list(IngestionRun.objects.filter(status="PENDING", queued_at__lt=cutoff)):
            message = f"No runner picked this run up within {pending_timeout} seconds."
            if _guarded_update(run, "PENDING", status="FAILED", is_active=False, error_code="RUNNER_OFFLINE",
                               message=message, finished_at=now):
                log(run, "ERROR", "recovery", message)
                audit("ingestion.run.failed", "system", run, {"error_code": "RUNNER_OFFLINE"})


# --- gate and status ------------------------------------------------------------------------------------------

def runner_online(runner, now=None):
    now = now or timezone.now()
    return bool(runner.last_heartbeat_at and (now - runner.last_heartbeat_at).total_seconds() <= heartbeat_max_age())


def gate_reasons(runner=None, now=None):
    runner = runner or IngestionRunnerStatus.load()
    if not runner_online(runner, now):
        return [f"The ingestion runner is offline (no heartbeat in the last {heartbeat_max_age()} seconds)."]
    reasons = []
    for name in CHECK_NAMES:
        check = (runner.checks or {}).get(name)
        if not isinstance(check, dict):
            reasons.append(f"{LABELS[name]} check has not been reported by the runner.")
        elif check.get("ok") is not True:
            reasons.append(f"{LABELS[name]} is not ready: {check.get('detail') or 'check failed'}")
    return reasons


def serialize_run(run, with_events=False):
    data = {
        "id": run.pk, "status": run.status, "requested_by": run.requested_by, "claimed_by": run.claimed_by,
        "attempt_count": run.attempt_count, "lease_expires_at": _iso(run.lease_expires_at), "progress": run.progress,
        "summary": run.summary, "error_code": run.error_code, "message": run.message,
        "late_completion": run.late_completion, "created_at": _iso(run.created_at),
        "claimed_at": _iso(run.claimed_at), "finished_at": _iso(run.finished_at), "updated_at": _iso(run.updated_at)}
    if with_events:
        rows = list(IngestionRunEvent.objects.filter(run=run).order_by("-seq")[:200])[::-1]
        data["events"] = [{"seq": e.seq, "level": e.level, "step": e.step, "message": e.message, "data": e.data,
                          "ts": _iso(e.ts)} for e in rows]
    return data


def _iso(value):
    return value.isoformat() if value else None


def status_payload():
    recover_leases()
    runner = IngestionRunnerStatus.load()
    active = IngestionRun.objects.filter(is_active=True).first()
    last = IngestionRun.objects.exclude(status__in=NON_TERMINAL).first()
    blocked = []
    if active:
        blocked.append(f"A run is already active (#{active.pk}, {active.status}).")
    blocked += gate_reasons(runner)
    return {
        "enabled": True,
        "runner": {"online": runner_online(runner), "last_heartbeat_at": _iso(runner.last_heartbeat_at),
                   "runner_id": runner.runner_id or None, "version": runner.version or None},
        "checks": runner.checks or {}, "latest_db_date": _iso(runner.latest_db_date),
        "pending_dates": runner.pending_dates or [], "dropbox_newest_date": _iso(runner.dropbox_newest_date),
        "can_start": not blocked, "blocked_reasons": blocked,
        "active_run": serialize_run(active) if active else None, "last_run": serialize_run(last) if last else None}


# --- operator ----------------------------------------------------------------------------------------------------

def request_run(username, key, request_hash):
    """Returns the run to report with 202. Same key and request replays; a gate failure never burns the key."""
    recover_leases()
    existing = IngestionRun.objects.filter(idempotency_key=key).first()
    if existing:
        return _replay(existing, request_hash)
    if IngestionRun.objects.filter(is_active=True).exists():
        raise IngestionError(409, "RUN_ALREADY_ACTIVE", "An ingestion run is already active.")
    reasons = gate_reasons()
    if reasons:
        raise IngestionError(422, "PREFLIGHT_NOT_GREEN", "The ingestion machine is not ready.", {"reasons": reasons})
    try:
        with transaction.atomic():
            run = IngestionRun.objects.create(idempotency_key=key, request_hash=request_hash, requested_by=username)
            log(run, "INFO", "requested", f"Ingestion requested by {username}.")
            audit("ingestion.run.requested", username, run, {"idempotency_key": key})
    except IntegrityError:
        existing = IngestionRun.objects.filter(idempotency_key=key).first()
        if existing:
            return _replay(existing, request_hash)
        raise IngestionError(409, "RUN_ALREADY_ACTIVE", "An ingestion run is already active.") from None
    return run


def _replay(run, request_hash):
    if run.request_hash != request_hash:
        raise IngestionError(409, "IDEMPOTENCY_CONFLICT", "Idempotency-Key was already used for a different request")
    return run


# --- runner ------------------------------------------------------------------------------------------------------

def _date_or_none(value, field):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise IngestionError(400, "INVALID_REQUEST", f"{field} must be YYYY-MM-DD or null") from None


def _clean_checks(raw):
    if not isinstance(raw, dict):
        raise IngestionError(400, "INVALID_REQUEST", "checks must be an object")
    cleaned = {}
    for name in CHECK_NAMES:
        check = raw.get(name)
        if check is None:
            continue
        if not isinstance(check, dict) or not isinstance(check.get("ok"), bool):
            raise IngestionError(400, "INVALID_REQUEST", f"checks.{name}.ok must be a boolean")
        latency = check.get("latency_ms")
        cleaned[name] = {
            "ok": check["ok"], "detail": redact_text(str(check.get("detail") or ""))[:500],
            "checked_at": str(check.get("checked_at") or "")[:40],
            "latency_ms": int(latency) if isinstance(latency, (int, float)) and not isinstance(latency, bool) else None}
    return cleaned


def _runner_id(payload):
    runner_id = payload.get("runner_id")
    if not isinstance(runner_id, str) or not runner_id.strip() or len(runner_id) > 128:
        raise IngestionError(400, "INVALID_REQUEST", "runner_id is required")
    return runner_id.strip()


def record_heartbeat(payload):
    runner_id = _runner_id(payload)
    run_id = payload.get("run_id")
    if run_id is not None and (not isinstance(run_id, int) or isinstance(run_id, bool)):
        raise IngestionError(400, "INVALID_REQUEST", "run_id must be an integer or null")
    pending = payload.get("pending_dates") or []
    if not isinstance(pending, list) or len(pending) > 400:
        raise IngestionError(400, "INVALID_REQUEST", "pending_dates must be a list of dates")
    pending = [_date_or_none(item, "pending_dates").isoformat() for item in pending]
    fields = {
        "runner_id": runner_id, "version": str(payload.get("version") or "")[:64],
        "busy": bool(payload.get("busy")), "run_id": run_id, "checks": _clean_checks(payload.get("checks") or {}),
        "latest_db_date": _date_or_none(payload.get("latest_db_date"), "latest_db_date"),
        "pending_dates": sorted(pending),
        "dropbox_newest_date": _date_or_none(payload.get("dropbox_newest_date"), "dropbox_newest_date")}
    now = timezone.now()
    if run_id is not None:  # renew first: a runner that is alive but a little late must not lose its run
        IngestionRun.objects.filter(pk=run_id, claimed_by=runner_id, status__in=RUNNING).update(
            lease_expires_at=now + timedelta(seconds=lease_seconds()), updated_at=now)
    recover_leases(now)
    IngestionRunnerStatus.load()
    IngestionRunnerStatus.objects.filter(pk=1).update(last_heartbeat_at=now, **fields)
    return now


def claim_run(payload):
    runner_id = _runner_id(payload)
    recover_leases()
    candidate = IngestionRun.objects.filter(status="PENDING").order_by("id").first()
    if candidate is None:
        return None
    now = timezone.now()
    won = IngestionRun.objects.filter(pk=candidate.pk, status="PENDING").update(
        status="CLAIMED", claimed_by=runner_id, claimed_at=now, attempt_count=F("attempt_count") + 1,
        lease_expires_at=now + timedelta(seconds=lease_seconds()), updated_at=now)
    if won != 1:
        return None
    run = IngestionRun.objects.get(pk=candidate.pk)
    log(run, "INFO", "claimed", f"Claimed by {runner_id} (attempt {run.attempt_count}).")
    return run


def _owned_run(run_id, runner_id):
    run = IngestionRun.objects.filter(pk=run_id).first()
    if run is None:
        raise IngestionError(404, "RUN_NOT_FOUND", "No such ingestion run")
    if run.claimed_by != runner_id:
        raise IngestionError(403, "RUNNER_MISMATCH", "This run is not claimed by that runner")
    return run


def _parse_ts(value):
    parsed = parse_datetime(value) if isinstance(value, str) else None
    if parsed is None:
        return timezone.now()
    return parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed, dt_timezone.utc)


def _clean_progress(raw):
    if not isinstance(raw, dict):
        raise IngestionError(400, "INVALID_REQUEST", "progress must be an object")
    cleaned = {key: raw[key] for key in PROGRESS_KEYS if key in raw}
    if "phase" in cleaned:
        cleaned["phase"] = redact_text(str(cleaned["phase"]))[:64]
    if "session" in cleaned:
        cleaned["session"] = str(cleaned["session"])[:32]
    for key in ("session_index", "session_total", "rows"):
        if cleaned.get(key) is not None and (not isinstance(cleaned[key], int) or isinstance(cleaned[key], bool)):
            raise IngestionError(400, "INVALID_REQUEST", f"progress.{key} must be an integer")
    if "fraction" in cleaned and (isinstance(cleaned["fraction"], bool) or not isinstance(cleaned["fraction"], (int, float))):
        raise IngestionError(400, "INVALID_REQUEST", "progress.fraction must be a number")
    return cleaned


def record_events(run_id, payload):
    runner_id = _runner_id(payload)
    status = payload.get("status")
    if status is not None and (status not in STAGE_ORDER or status == "CLAIMED"):
        raise IngestionError(400, "INVALID_REQUEST", "status must be PREFLIGHT, DOWNLOADING, INGESTING or VERIFYING")
    items = payload.get("events") or []
    if not isinstance(items, list) or len(items) > 200:
        raise IngestionError(400, "INVALID_REQUEST", "events must be a list of at most 200 items")
    rows = []
    for item in items:
        if not isinstance(item, dict) or item.get("level") not in LEVELS:
            raise IngestionError(400, "INVALID_REQUEST", "each event needs a level of INFO, WARN or ERROR")
        data = item.get("data")
        rows.append((item["level"], str(item.get("step") or ""), str(item.get("message") or ""),
                     data if isinstance(data, dict) else {}, _parse_ts(item.get("ts"))))
    progress = _clean_progress(payload["progress"]) if payload.get("progress") is not None else None
    run = _owned_run(run_id, runner_id)
    if run.status not in RUNNING:
        raise IngestionError(409, "RUN_NOT_ACTIVE", f"The run is {run.status}; it no longer accepts events")
    if status is not None and STAGE_ORDER[status] < STAGE_ORDER[run.status]:
        raise IngestionError(409, "INVALID_TRANSITION", f"Cannot go from {run.status} back to {status}")
    now = timezone.now()
    fields = {"lease_expires_at": now + timedelta(seconds=lease_seconds()), "updated_at": now}
    if status is not None:
        fields["status"] = status
    if progress is not None:
        fields["progress"] = {**run.progress, **progress}
    with transaction.atomic():
        if IngestionRun.objects.filter(pk=run.pk, claimed_by=runner_id, status=run.status).update(**fields) != 1:
            raise IngestionError(409, "RUN_NOT_ACTIVE", "The run changed state; it no longer accepts events")
        for level, step, message, data, ts in rows:
            log(run, level, step, message, data, ts)
    return fields["lease_expires_at"]


def complete_run(run_id, payload):
    runner_id = _runner_id(payload)
    outcome = payload.get("outcome")
    if outcome not in OUTCOMES:
        raise IngestionError(400, "INVALID_REQUEST", "outcome must be one of " + ", ".join(OUTCOMES))
    error_code = payload.get("error_code") or ""
    if error_code and error_code not in ERROR_CODES:
        raise IngestionError(400, "INVALID_REQUEST", f"Unknown error_code {error_code}")
    if outcome == "FAILED" and not error_code:
        error_code = "INGESTION_FAILED"
    if outcome in ("COMPLETED", "NOTHING_TO_DO"):
        error_code = ""
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    message = redact_text(str(payload.get("message") or ""))[:4000]
    run = _owned_run(run_id, runner_id)
    if run.status == outcome:
        return run  # a repeat of the same outcome
    late = run.status == "UNCERTAIN" and not run.late_completion
    if run.status not in RUNNING and not late:
        raise IngestionError(409, "RUN_ALREADY_FINISHED", f"The run already finished as {run.status}")
    now = timezone.now()
    with transaction.atomic():
        won = IngestionRun.objects.filter(pk=run.pk, claimed_by=runner_id, status=run.status).update(
            status=outcome, is_active=False, summary=redact(summary), error_code=error_code, message=message,
            finished_at=now, lease_expires_at=None, late_completion=late or run.late_completion, updated_at=now)
        if won != 1:
            raise IngestionError(409, "RUN_ALREADY_FINISHED", "The run changed state while completing")
        log(run, "ERROR" if outcome == "FAILED" else "INFO", "complete", message or outcome)
        audit("ingestion.run.late_completion" if late else "ingestion.run.completed", runner_id, run,
              {"outcome": outcome, "error_code": error_code, "previous_status": run.status})
    return IngestionRun.objects.get(pk=run.pk)
