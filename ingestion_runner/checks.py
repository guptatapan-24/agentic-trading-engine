"""Health checks for the heartbeat: NetBird/DB, TWS, Dropbox and disk.

Each check runs on its own thread at its own cadence, so a slow check can never delay the heartbeat. None of them
calls `ensure_schema` or writes anything: the database is only ever asked `SELECT 1` and the latest-date query.
"""
from __future__ import annotations

import logging
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("ingestion_runner.checks")

# Must stay identical to nfo_pipeline.service.latest_db_session (a test pins this).
LATEST_SESSION_SQL = (
    "SELECT max(session_date) FROM nfo_ingestion_batch WHERE state='COMPLETE' AND calculation_profile=%s")
NO_DATA_MESSAGE = "empty DB, or CALCULATION_PROFILE changed"


@dataclass
class CheckResult:
    ok: bool
    detail: str
    code: str = ""  # runner error code to use if this check is red during a run's preflight
    latency_ms: int | None = None
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_payload(self, redactor):
        return {"ok": self.ok, "detail": redactor.text(self.detail)[:500], "checked_at": self.checked_at,
                "latency_ms": self.latency_ms}


def _timed(fn):
    started = time.monotonic()
    result = fn()
    result.latency_ms = int((time.monotonic() - started) * 1000)
    return result


def tcp_open(host, port, timeout=5.0):
    with socket.create_connection((host, port), timeout=timeout):
        return True


def calculation_profile():
    from nfo_pipeline.runner import CALCULATION_PROFILE  # imports ibapi, so only on a host that has it
    return CALCULATION_PROFILE


class Checks:
    """Owns the latest result of every check plus the cached DB and Dropbox facts."""

    def __init__(self, config, lister, redactor, *, psycopg_module=None, probe_client_factory=None, runner=subprocess.run):
        self.config = config
        self.lister = lister
        self.redactor = redactor
        self._psycopg = psycopg_module
        self._probe_factory = probe_client_factory
        self._run = runner
        self._lock = threading.Lock()
        self._results: dict[str, CheckResult] = {}
        self._probe: CheckResult | None = None
        self._probe_at = 0.0
        self._probe_lock = threading.Lock()  # one probe at a time: two connects with the same client id collide
        self.run_active = False
        self.latest_db_date = None
        self.pending_dates: list[str] = []
        self.dropbox_newest_date = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._intervals = {"netbird": config.heartbeat_seconds, "tws": config.heartbeat_seconds,
                           "disk": config.heartbeat_seconds, "dropbox": config.listing_seconds}

    # --- individual checks -----------------------------------------------------------------------------------

    @property
    def psycopg(self):
        if self._psycopg is None:
            import psycopg
            self._psycopg = psycopg
        return self._psycopg

    def check_netbird(self) -> CheckResult:
        cfg = self.config

        def run():
            if cfg.netbird_check:
                try:
                    out = self._run(["netbird", "status"], capture_output=True, text=True, timeout=10, check=False)
                except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
                    return CheckResult(False, f"NetBird unavailable ({type(exc).__name__})", "NETBIRD_DOWN")
                if out.returncode or "Management: Connected" not in (out.stdout or ""):
                    return CheckResult(False, "NetBird is not connected (Management: Connected not reported)", "NETBIRD_DOWN")
                prefix = "NetBird connected; "
            else:
                prefix = "not required; DB reachability checked directly; "
            if not cfg.status_db_url:
                return CheckResult(False, "TIMESCALE_DB_URL is not configured", "DB_UNREACHABLE")
            parsed = urlparse(cfg.status_db_url)
            try:
                tcp_open(parsed.hostname, parsed.port or 5432)
            except OSError:
                return CheckResult(False, "database host/port is not reachable", "DB_UNREACHABLE")
            try:
                with self.psycopg.connect(cfg.status_db_url, connect_timeout=5) as conn:
                    conn.execute("SELECT 1")
            except Exception as exc:
                return CheckResult(False, f"database login or SELECT 1 failed ({type(exc).__name__})", "DB_UNREACHABLE")
            return CheckResult(True, prefix + "TCP and SELECT 1 ok")

        return _timed(run)

    def check_tws_tcp(self) -> CheckResult:
        try:
            tcp_open(self.config.tws_host, self.config.tws_port, timeout=3.0)
        except OSError:
            return CheckResult(False, f"nothing is listening on {self.config.tws_host}:{self.config.tws_port}; "
                                      "start TWS/Gateway and log in", "TWS_UNAVAILABLE")
        return CheckResult(True, "API port is open")

    def probe_tws(self) -> CheckResult:
        """A real read-only API handshake with the PROBE client id (never the ingestion client id)."""
        cfg = self.config

        def run():
            client = None
            self._probe_lock.acquire()
            try:
                client = self._probe_factory() if self._probe_factory else _default_probe_client()
                client.connect_ready(cfg.tws_host, cfg.tws_port, cfg.tws_probe_client_id, cfg.probe_timeout)
                return CheckResult(True, f"API handshake ok (client {cfg.tws_probe_client_id})")
            except Exception as exc:
                return CheckResult(False, f"TWS handshake failed ({type(exc).__name__}); log in to TWS/Gateway "
                                          "and enable API access", "TWS_UNAVAILABLE")
            finally:
                try:
                    if client is not None:
                        client.close()
                except Exception:
                    pass
                self._probe_lock.release()

        return _timed(run)

    def check_tws(self) -> CheckResult:
        tcp = self.check_tws_tcp()
        if not tcp.ok:
            self._probe = None
            return tcp
        if self.run_active:
            return CheckResult(True, "in use by run")
        if self._probe is None or time.monotonic() - self._probe_at >= self.config.probe_seconds:
            self._probe, self._probe_at = self.probe_tws(), time.monotonic()
        return CheckResult(self._probe.ok, self._probe.detail, self._probe.code, self._probe.latency_ms)

    def check_disk(self) -> CheckResult:
        probe = Path(self.config.scratch_dir)
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        free_gb = shutil.disk_usage(probe).free / 1024 ** 3
        needed = self.config.max_local_scratch_gb
        if free_gb < needed:
            return CheckResult(False, f"{free_gb:.1f} GB free on the scratch volume, {needed:.1f} GB needed", "DISK_SPACE")
        return CheckResult(True, f"{free_gb:.1f} GB free on the scratch volume")

    def latest_db_session(self):
        """Same query and profile as nfo_pipeline.service.latest_db_session, on the optional read-only role."""
        with self.psycopg.connect(self.config.status_db_url, connect_timeout=5) as conn, conn.cursor() as cur:
            cur.execute(LATEST_SESSION_SQL, (calculation_profile(),))
            return cur.fetchone()[0]

    def check_dropbox(self) -> CheckResult:
        """Token valid and folder listable. Also refreshes the cached latest/pending/newest dates (read-only)."""
        def run():
            try:
                sessions = self.lister.list_sessions()
            except Exception as exc:
                return CheckResult(False, f"Dropbox listing failed: {self.redactor.text(str(exc))[:200]}", "DROPBOX_FAILED")
            newest = max(sessions) if sessions else None
            latest, note = None, ""
            try:
                latest = self.latest_db_session()
            except Exception as exc:
                note = f" (latest DB date unavailable: {type(exc).__name__})"
            with self._lock:
                if latest is not None or not note:
                    self.latest_db_date = latest
                self.dropbox_newest_date = newest
                self.pending_dates = sorted(d.isoformat() for d in sessions if latest and d > latest)
            return CheckResult(True, f"token valid; {len(sessions)} file(s) listed" + note)

        return _timed(run)

    # --- scheduling --------------------------------------------------------------------------------------------

    FUNCS = {"netbird": "check_netbird", "tws": "check_tws", "dropbox": "check_dropbox", "disk": "check_disk"}

    def run_one(self, name) -> CheckResult:
        try:
            result = getattr(self, self.FUNCS[name])()
        except Exception as exc:
            result = CheckResult(False, f"check crashed ({type(exc).__name__})", "RUNNER_PREFLIGHT_FAILED")
        with self._lock:
            self._results[name] = result
        return result

    def fresh_tws(self) -> CheckResult:
        tcp = self.check_tws_tcp()
        if not tcp.ok:
            return tcp
        self._probe, self._probe_at = self.probe_tws(), time.monotonic()
        return self._probe

    def run_all_fresh(self) -> dict[str, CheckResult]:
        """Used by the run's PREFLIGHT and by --check-only: every check, now, ignoring the caches."""
        results = {}
        for name in self.FUNCS:
            try:
                results[name] = self.fresh_tws() if name == "tws" else getattr(self, self.FUNCS[name])()
            except Exception as exc:
                results[name] = CheckResult(False, f"check crashed ({type(exc).__name__})", "RUNNER_PREFLIGHT_FAILED")
            with self._lock:
                self._results[name] = results[name]
        return results

    def snapshot(self, redactor=None) -> dict:
        redactor = redactor or self.redactor
        now = time.time()
        with self._lock:
            results = dict(self._results)
        payload = {}
        for name in self.FUNCS:
            result = results.get(name)
            if result is None:
                payload[name] = CheckResult(False, "not checked yet").to_payload(redactor)
                continue
            age = now - datetime.fromisoformat(result.checked_at).timestamp()
            if age > 3 * self._intervals[name] + 30:
                payload[name] = CheckResult(False, f"check is stale ({int(age)} s old)").to_payload(redactor)
            else:
                payload[name] = result.to_payload(redactor)
        return payload

    def start(self):
        for name in self.FUNCS:
            thread = threading.Thread(target=self._loop, args=(name,), name=f"check-{name}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def _loop(self, name):
        while not self._stop.is_set():
            self.run_one(name)
            self._stop.wait(self._intervals[name])

    def stop(self):
        self._stop.set()


def _default_probe_client():
    from nfo_pipeline.ibkr import ReadOnlyIBKRClient
    return ReadOnlyIBKRClient()
