"""Forward the package's progress to the backend: throttled to about one call per 2 s, phase changes at once,
and never more than 30 s between calls (the lease keeps renewing even when the package is busy in a long step)."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from .api import BackendError

log = logging.getLogger("ingestion_runner.progress")

THROTTLE_SECONDS = 2.0
KEEPALIVE_SECONDS = 25.0
MAX_BUFFER = 1000
MAX_PER_CALL = 200


def _now():
    return datetime.now(timezone.utc).isoformat()


class EventPump:
    def __init__(self, api, run_id, redactor, *, clock=time.monotonic, throttle=THROTTLE_SECONDS, keepalive=KEEPALIVE_SECONDS):
        self.api, self.run_id, self.redactor = api, run_id, redactor
        self.clock, self.throttle, self.keepalive = clock, throttle, keepalive
        self._lock = threading.Lock()
        self._events: list[dict] = []
        self._progress: dict | None = None
        self._status: str | None = None
        self._last_sent = clock()
        self._dirty = False
        self._stop = threading.Event()
        self._thread = None
        self.rejected = None  # set when the backend says this run is no longer ours
        self.calls = 0

    def add(self, level, step, message, data=None):
        with self._lock:
            if len(self._events) >= MAX_BUFFER:
                del self._events[0]
            event = {"level": level, "step": step, "message": self.redactor.text(message)[:2000], "ts": _now()}
            if data:
                event["data"] = self.redactor.data(data)
            self._events.append(event)
            self._dirty = True

    def set_status(self, status):
        with self._lock:
            self._status = status
            self._dirty = True
        self.flush()

    def set_progress(self, progress, immediate=False):
        with self._lock:
            self._progress = progress
            self._dirty = True
        if immediate:
            self.flush()

    def due(self):
        with self._lock:
            elapsed = self.clock() - self._last_sent
            return (self._dirty and elapsed >= self.throttle) or elapsed >= self.keepalive

    def flush(self):
        with self._lock:
            batch, self._events = self._events[:MAX_PER_CALL], self._events[MAX_PER_CALL:]
            body = {"events": batch}
            sent_status = self._status
            if self._progress is not None:
                body["progress"] = self._progress
            if sent_status is not None:
                body["status"] = sent_status
            self._dirty = bool(self._events)
        try:
            self.api.events(self.run_id, body)
        except BackendError as exc:
            if exc.status in (403, 409):
                self.rejected = exc.code
            with self._lock:  # keep what could not be delivered
                self._events = batch + self._events
            log.warning("events call failed: %s", exc)
        else:
            with self._lock:
                self._last_sent = self.clock()
                self.calls += 1
                if self._status == sent_status:
                    self._status = None

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="event-pump", daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop.wait(0.5):
            if self.due():
                self.flush()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.flush()


class ProgressAdapter:
    """Drop-in for nfo_pipeline.progress.IngestionProgress: same `update` keywords, plus __call__ and log."""

    def __init__(self, pump):
        self.pump = pump
        self.last_phase = ""
        self.skipped_sessions: set[str] = set()
        self._phase_key = None

    def __call__(self, message):
        self.log(str(message))

    def log(self, message):
        self.pump.add("INFO", self.last_phase.lower() or "ingest", str(message))

    def update(self, *, session_index=0, session_total=0, session="-", phase, fraction=0.0, message="", rows=None):
        phase = str(phase).upper()
        self.last_phase = phase
        if phase == "SKIPPED":
            self.skipped_sessions.add(str(session))
        progress = {"session_index": int(session_index), "session_total": int(session_total), "session": str(session),
                    "phase": phase, "fraction": max(0.0, min(1.0, float(fraction))),
                    "rows": int(rows) if rows is not None else None}
        key = (int(session_index), phase)
        changed = key != self._phase_key
        self._phase_key = key
        if changed:
            self.pump.add("ERROR" if phase == "FAILED" else "INFO", phase.lower(), message or phase)
        self.pump.set_progress(progress, immediate=changed)

    def close(self):
        pass
