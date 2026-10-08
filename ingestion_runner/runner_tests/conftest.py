"""Fixtures for the runner tests: a real local HTTP server standing in for the backend, a fake acquirer and a
fake nfo_pipeline surface. No network, no TWS, no database, and `ibapi` is never imported."""
import json
import os
import threading
import time
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import ingestion_runner  # noqa: F401  (puts ingestion_runner/ on sys.path so nfo_pipeline imports)
from ingestion_runner.api import BackendClient
from ingestion_runner.checks import CheckResult
from ingestion_runner.redact import Redactor
from ingestion_runner.runner_config import RunnerConfig
from ingestion_runner.workflow import Deps, RunnerState, Workflow
from nfo_pipeline.acquire import daily_session

TOKEN = "runner-token-for-tests-123456"
DB_URL = "postgresql://writer:s3cretpw@db.example.internal:5432/market"


class FakeBackend:
    def __init__(self):
        self.calls = []          # (path, body)
        self.claims = []         # run ids to hand out, one per claim
        self.reject_events = None
        self.require_token = TOKEN
        self.heartbeat_ok = True
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                path = self.path.split("/api/v1/ingestion/", 1)[1]
                if self.headers.get("Authorization") != f"Bearer {backend.require_token}":
                    return self._send(401, {"ok": False, "error": {"code": "RUNNER_UNAUTHORIZED", "message": "no"}})
                backend.calls.append((path, body))
                if path == "runner/heartbeat/":
                    if not backend.heartbeat_ok:
                        return self._send(503, {"ok": False, "error": {"code": "INGESTION_DISABLED", "message": "off"}})
                    return self._send(200, {"ok": True, "data": {"server_time": "now"}})
                if path == "runner/claim/":
                    run = {"id": backend.claims.pop(0), "created_at": "x", "lease_expires_at": "y"} if backend.claims else None
                    return self._send(200, {"ok": True, "data": {"run": run}})
                if path.endswith("/events/"):
                    if backend.reject_events:
                        return self._send(409, {"ok": False, "error": {"code": backend.reject_events, "message": "no"}})
                    return self._send(200, {"ok": True, "data": {"lease_expires_at": "z"}})
                if path.endswith("/complete/"):
                    return self._send(200, {"ok": True, "data": {"run": {}}})
                return self._send(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": path}})

            def _send(self, status, payload):
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def named(self, suffix):
        return [body for path, body in self.calls if path.endswith(suffix)]

    @property
    def completes(self):
        return self.named("/complete/")

    def event_messages(self):
        return [e["message"] for body in self.named("/events/") for e in body.get("events", [])]

    def event_levels(self):
        return [(e["level"], e["step"]) for body in self.named("/events/") for e in body.get("events", [])]

    def statuses(self):
        return [b["status"] for b in self.named("/events/") if "status" in b]

    def close(self):
        self.server.shutdown()


@pytest.fixture
def backend():
    server = FakeBackend()
    yield server
    server.close()


@pytest.fixture
def cfg(tmp_path, backend):
    work = tmp_path / "work"
    (work / "input").mkdir(parents=True)
    (work / "scratch").mkdir()
    return RunnerConfig(
        env_file=tmp_path / ".env", backend_api_base=backend.url, runner_token=TOKEN, runner_id="runner-test",
        work_dir=work, tws_host="127.0.0.1", tws_port=7497, tws_client_id=9241, tws_probe_client_id=9242,
        netbird_check=True, db_url=DB_URL, status_db_url=DB_URL, stability_wait_seconds=300.0)


@pytest.fixture
def redactor(cfg):
    return Redactor(cfg.secrets())


@pytest.fixture
def api(cfg):
    return BackendClient(cfg, sleep=lambda s: None)


class FakeClock:
    def __init__(self, start=None):
        self.start = time.time() if start is None else start
        self.t = self.start

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds

    def __call__(self):
        return self.t


class FakeChecks:
    """Stands in for checks.Checks inside the workflow."""

    def __init__(self, results=None):
        self.results = results or {n: CheckResult(True, "fine") for n in ("netbird", "tws", "dropbox", "disk")}
        self.run_active = False
        self.fresh_calls = 0
        self.active_during_fresh = None
        self.psycopg = SimpleNamespace(connect=lambda *a, **k: (_ for _ in ()).throw(OSError("no db in tests")))

    def run_all_fresh(self):
        self.fresh_calls += 1
        return self.results


def make_zip(directory, session: date, age_seconds=3600):
    """An empty file with a GFDLNFO name; the workflow only reads names and mtimes (the package calls are faked)."""
    path = directory / f"GFDLNFO_CONTRACT_{session:%d%m%Y}.zip"
    path.write_bytes(b"PK-test-" + session.isoformat().encode())
    old = time.time() - age_seconds
    os.utime(path, (old, old))
    return path


class FakeAcquirer:
    def __init__(self, input_dir, sessions=(), age_seconds=3600):
        self.input_dir, self.sessions, self.age = input_dir, list(sessions), age_seconds
        self.calls = []

    def acquire(self, input_dir, latest, have):
        self.calls.append((latest, set(have)))
        for session in self.sessions:
            if session > latest:
                make_zip(self.input_dir, session, self.age)
        return {"downloaded": [str(s) for s in self.sessions], "message": f"Downloaded {len(self.sessions)} new session file(s)."}


class FakePipeline:
    """Replaces nfo_pipeline.service + run_ingestion. Records calls in order."""

    def __init__(self, cfg, latest=date(2026, 10, 7)):
        self.cfg, self.latest, self.calls, self.options = cfg, latest, [], None
        self.ingest_error = None
        self.verify_error = None
        self.skip = set()
        self.rows = 1000
        self.latest_after = None
        self.validate_error = None

    def latest_db_session(self):
        self._latest_calls = getattr(self, "_latest_calls", 0) + 1
        self.calls.append("latest")
        if self._latest_calls > 1 and self.latest_after is not None:
            return self.latest_after
        return self.latest

    def local_sessions(self, input_dir):
        from ingestion_runner.files import zip_sessions
        return {s: SimpleNamespace(session_date=s, archive=p) for s, p in zip_sessions(input_dir) if s}

    def validate_session(self, job):
        self.calls.append(f"validate {job.session_date}")
        if self.validate_error:
            raise self.validate_error
        return {}

    def check_disk_space(self, scratch, needed):
        self.calls.append(f"disk {needed}")

    def build_options(self, **kwargs):
        self.options = SimpleNamespace(**kwargs)
        return self.options

    def run_ingestion(self, options, stdout=print, progress=None):
        self.calls.append("ingest")
        sessions = sorted(p.name for p in self.cfg.input_dir.rglob("*.zip"))
        progress.update(session_index=0, session_total=len(sessions), session="-", phase="PREFLIGHT_NETBIRD", fraction=0.0, message="Checking NetBird")
        progress.update(session_index=0, session_total=len(sessions), session="-", phase="PREFLIGHT_OK", fraction=0.0, message="ok")
        for number, name in enumerate(sessions, 1):
            iso = daily_session(name).isoformat()
            progress.update(session_index=number, session_total=len(sessions), session=iso, phase="START", fraction=0.0, message="start")
            if self.ingest_error and number == 1:
                raise self.ingest_error
            phase = "SKIPPED" if iso in self.skip else "STAGING"
            progress.update(session_index=number, session_total=len(sessions), session=iso, phase=phase, fraction=0.5, message="working")
            stdout(f"{iso} processed")
        progress.update(session_index=len(sessions), session_total=len(sessions), session="-", phase="COMPLETE", fraction=1.0, message="done")
        return {"sessions": len(sessions), "completed": len(sessions), "skipped": 0}

    def verify_session(self, session):
        self.calls.append(f"verify {session}")
        if self.verify_error:
            raise self.verify_error
        return {"rows": self.rows, "expected": self.rows}


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def pipeline(cfg):
    return FakePipeline(cfg)


@pytest.fixture
def build_workflow(cfg, api, redactor, pipeline, clock, backend):
    def build(sessions=(), results=None, age_seconds=3600, utcnow=None):
        checks = FakeChecks(results)
        acquirer = FakeAcquirer(cfg.input_dir, sessions, age_seconds)
        deps = Deps(
            latest_db_session=pipeline.latest_db_session, local_sessions=pipeline.local_sessions,
            validate_session=pipeline.validate_session, check_disk_space=pipeline.check_disk_space,
            verify_session=pipeline.verify_session, build_options=pipeline.build_options,
            run_ingestion=pipeline.run_ingestion, acquirer=acquirer, now=clock.now, sleep=clock.sleep,
            utcnow=utcnow or (lambda: datetime(2026, 10, 10, 20, 0, tzinfo=timezone.utc)))  # a Saturday
        state = RunnerState()
        return Workflow(cfg, api, checks, redactor, deps, state), checks, acquirer, state
    return build
