"""The ONE hard-coded workflow. Nothing received from the backend is used as a command, path or module name.

claim -> PREFLIGHT -> latest DB date -> DOWNLOADING (quarantine stale, fetch newer) -> stability + validation ->
INGESTING (nfo_pipeline.service.run_ingestion) -> VERIFYING -> delete verified zips -> complete.
"""
from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from . import files
from .api import BackendError
from .checks import NO_DATA_MESSAGE
from .classify import classify
from .progress import EventPump, ProgressAdapter

log = logging.getLogger("ingestion_runner.workflow")
IST = timezone(timedelta(hours=5, minutes=30))


class RunAbort(Exception):
    def __init__(self, outcome, code, message, summary=None):
        super().__init__(message)
        self.outcome, self.code, self.message, self.summary = outcome, code, message, summary or {}


def in_market_hours(moment: datetime) -> bool:
    """NSE cash hours, 09:00-15:45 IST on a weekday (holidays are not known here)."""
    local = moment.astimezone(IST)
    return local.weekday() < 5 and (9, 0) <= (local.hour, local.minute) < (15, 45)


def revision_warning(runner=subprocess.run):
    """The package records `git rev-parse HEAD` of the working directory in each batch identity."""
    try:
        runner(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=3, check=True)
        return None
    except Exception:
        return ("git rev-parse HEAD failed in the working directory, so batches are recorded as UNVERSIONED. "
                "Start the runner from inside the repository checkout.")


@dataclass
class Deps:
    """Everything the workflow takes from nfo_pipeline or the clock, so tests can replace it."""
    latest_db_session: Callable[[], Any]
    local_sessions: Callable[[Any], dict]
    validate_session: Callable[[Any], dict]
    check_disk_space: Callable[[Any, float], None]
    verify_session: Callable[[date], dict]
    build_options: Callable[..., Any]
    run_ingestion: Callable[..., dict]
    acquirer: Any
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    utcnow: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))


def default_deps(acquirer) -> Deps:
    from nfo_pipeline import service
    return Deps(latest_db_session=service.latest_db_session, local_sessions=service.local_sessions,
                validate_session=service.validate_session, check_disk_space=service.check_disk_space,
                verify_session=service.verify_session, build_options=service.build_options,
                run_ingestion=service.run_ingestion, acquirer=acquirer)


@dataclass
class RunnerState:
    run_id: int | None = None
    busy: bool = False


class Workflow:
    def __init__(self, config, api, checks, redactor, deps: Deps, state: RunnerState, pump_factory=EventPump):
        self.cfg, self.api, self.checks, self.redactor = config, api, checks, redactor
        self.deps, self.state, self.pump_factory = deps, state, pump_factory

    # --- entry point -----------------------------------------------------------------------------------------

    def execute(self, run_id):
        pump = self.pump_factory(self.api, run_id, self.redactor)
        adapter = ProgressAdapter(pump)
        self.state.run_id, self.state.busy = run_id, True
        self.checks.run_active = True
        pump.start()
        try:
            try:
                outcome, code, message, summary = self._steps(pump, adapter)
            except RunAbort as abort:
                outcome, code, message, summary = abort.outcome, abort.code, abort.message, abort.summary
            except Exception as exc:  # the package raises plain RuntimeError/ValueError, so classify by phase
                code, message = classify(exc, adapter.last_phase, getattr(self, "_stage", ""))
                message = self._with_scratch_context(message)
                outcome = "FAILED"
                summary = {}
            message = self.redactor.text(message)
            level = "ERROR" if outcome in ("FAILED", "UNCERTAIN") else "INFO"
            pump.add(level, "complete", message or outcome)
        finally:
            pump.stop()
        body = {"outcome": outcome, "message": message, "summary": self._full_summary(summary)}
        if outcome == "FAILED":
            body["error_code"] = code
        try:
            self.api.complete(run_id, self.redactor.data(body))
        finally:
            self.state.run_id, self.state.busy = None, False
            self.checks.run_active = False
        return outcome

    @staticmethod
    def _full_summary(summary):
        base = {"dates_ingested": [], "dates_skipped": [], "rows_by_date": {}, "db_latest_after": None}
        base.update(summary or {})
        return base

    # --- steps -------------------------------------------------------------------------------------------------

    def _steps(self, pump, adapter):
        cfg, deps = self.cfg, self.deps
        self._stage = ""
        pump.set_status("PREFLIGHT")
        pump.add("INFO", "preflight", "Re-checking NetBird, database, TWS, Dropbox and disk before any download")
        if in_market_hours(deps.utcnow()):
            pump.add("WARN", "market_hours", "NSE market hours: ensure_schema can take brief table locks while the "
                                             "engine reads the same database.")
        warning = revision_warning()
        if warning:
            pump.add("WARN", "unversioned", warning)

        for name, result in self.checks.run_all_fresh().items():
            if not result.ok:
                raise RunAbort("FAILED", result.code or "RUNNER_PREFLIGHT_FAILED",
                               f"{name} check failed before any download: {result.detail}")

        self._stage = "ledger"
        latest = deps.latest_db_session()
        if latest is None:
            raise RunAbort("FAILED", "NO_DATA", NO_DATA_MESSAGE)
        pump.add("INFO", "ledger", f"Database has COMPLETE sessions through {latest}")

        pump.set_status("DOWNLOADING")
        for name, target in files.quarantine_stale(cfg.input_dir, cfg.quarantine_dir, latest):
            pump.add("WARN", "quarantine", f"Moved stale file {name} to quarantine (kept, not deleted)")
        self._stage = "acquire"
        result = deps.acquirer.acquire(cfg.input_dir, latest, set())
        self._stage = ""
        pump.add("INFO", "download", (result or {}).get("message", "Dropbox check finished"))
        pending = sorted((s, p) for s, p in files.zip_sessions(cfg.input_dir) if s is not None and s > latest)
        if not pending:
            return "NOTHING_TO_DO", "", f"No Dropbox sessions newer than {latest}.", {"db_latest_after": latest.isoformat()}
        dates = [s for s, _ in pending]
        pump.add("INFO", "pending", "Sessions to ingest, oldest first: " + ", ".join(d.isoformat() for d in dates))

        self._wait_for_stability(pump, pending)
        jobs = deps.local_sessions(cfg.input_dir)
        for session in dates:
            if session not in jobs:
                raise RunAbort("FAILED", "VALIDATION_FAILED", f"{session}: no readable CSV found in its archive")
            deps.validate_session(jobs[session])
            deps.check_disk_space(cfg.scratch_dir, cfg.max_local_scratch_gb)
            pump.add("INFO", "validate", f"{session}: archive validated")
        self._warn_retained_scratch(pump)

        pump.set_status("INGESTING")
        options = deps.build_options(
            input_dir=cfg.input_dir, scratch_dir=cfg.scratch_dir, resume=True, copy_workers=4,
            max_local_scratch_gb=cfg.max_local_scratch_gb, tws_host=cfg.tws_host, tws_port=cfg.tws_port,
            tws_client_id=cfg.tws_client_id, skip_netbird_check=not cfg.netbird_check)
        deps.run_ingestion(options, stdout=adapter.log, progress=adapter)

        pump.set_status("VERIFYING")
        rows = {}
        by_date = dict(pending)
        for session in dates:
            try:
                rows[session.isoformat()] = int(deps.verify_session(session)["rows"])
            except Exception as exc:
                code, message = classify(exc, adapter.last_phase)
                if code == "DB_UNREACHABLE":  # the data may be fine, we just cannot confirm it
                    raise RunAbort("UNCERTAIN", code, f"Could not verify {session}: {message}") from None
                raise
            pump.add("INFO", "verify", f"{session}: verified, {rows[session.isoformat()]:,} rows")
            self._finish_file(session, by_date[session], pump)  # only a verified date's zip is ever deleted
        latest_after = deps.latest_db_session()

        skipped = sorted(s for s in rows if s in adapter.skipped_sessions)
        ingested = sorted(s for s in rows if s not in adapter.skipped_sessions)
        summary = {"dates_ingested": ingested, "dates_skipped": skipped, "rows_by_date": rows,
                   "db_latest_after": latest_after.isoformat() if latest_after else None}
        return "COMPLETED", "", f"Ingested {len(ingested)} session(s), {len(skipped)} already complete.", summary

    def _wait_for_stability(self, pump, pending):
        deps, cfg = self.deps, self.cfg
        started = deps.now()
        last_warn = None
        for session, path in pending:
            while True:
                remaining = cfg.stable_file_seconds - (deps.now() - path.stat().st_mtime)
                if remaining <= 0:
                    break
                if deps.now() - started > cfg.stability_wait_seconds:
                    raise RunAbort("FAILED", "STABILITY_WINDOW",
                                   f"{path.name} is still inside the {cfg.stable_file_seconds} s stability window "
                                   f"after waiting {int(cfg.stability_wait_seconds)} s")
                if last_warn is None or deps.now() - last_warn >= 30:
                    pump.add("WARN", "stability", f"{path.name} was modified recently; waiting about {int(remaining) + 1} s")
                    last_warn = deps.now()
                deps.sleep(min(remaining + 1, 10))

    def _finish_file(self, session, path, pump):
        """Called only for sessions verify_session confirmed. Failed sessions never reach this."""
        if not path.exists():
            return
        digest = files.sha256_file(path)
        name = path.name
        path.unlink()
        files.append_ledger(self.cfg.ledger_path, name, session, digest)
        pump.add("INFO", "cleanup", f"{session}: verified; deleted {name} (sha256 {digest[:12]}...)")

    # --- retained scratch --------------------------------------------------------------------------------------

    def _warn_retained_scratch(self, pump):
        for path in files.retained_scratch(self.cfg.scratch_dir):
            pump.add("WARN", "scratch", f"Retained scratch file {path.name} from an earlier run: "
                                        + self.describe_scratch(path))

    def describe_scratch(self, path):
        prefix = files.scratch_batch_prefix(path)
        if not prefix:
            return "unrecognised name, no ledger lookup"
        try:
            with self.checks.psycopg.connect(self.cfg.status_db_url, connect_timeout=5) as conn, conn.cursor() as cur:
                cur.execute("SELECT state, error_category FROM nfo_ingestion_batch WHERE batch_id LIKE %s LIMIT 1",
                            (prefix + "%",))
                row = cur.fetchone()
        except Exception as exc:
            return f"ledger state unavailable ({type(exc).__name__})"
        if not row:
            return f"batch {prefix} is not in the ledger"
        return f"ledger state of batch {prefix}: {row[0]}" + (f" ({row[1]})" if row[1] else "")

    def _with_scratch_context(self, message):
        if "retained scratch" not in message.lower():
            return message
        extra = "; ".join(f"{p.name}: {self.describe_scratch(p)}" for p in files.retained_scratch(self.cfg.scratch_dir))
        hint = ("Nothing was deleted. After checking the ledger state, an operator can move it aside with "
                "`python -m ingestion_runner --discard-scratch --yes`.")
        return f"{message} [{extra}] {hint}"
