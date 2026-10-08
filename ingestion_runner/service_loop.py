"""The two loops: a heartbeat thread (also alive during a run, carrying run_id) and the claim loop."""
from __future__ import annotations

import logging
import threading
import time

from . import __version__
from .api import BackendError

log = logging.getLogger("ingestion_runner.loop")


class HeartbeatLoop:
    def __init__(self, config, api, checks, state, clock=time.monotonic):
        self.cfg, self.api, self.checks, self.state, self.clock = config, api, checks, state, clock
        self.last_accepted_at = None
        self._stop = threading.Event()
        self._thread = None

    def payload(self):
        checks = self.checks
        with checks._lock:
            latest, pending, newest = checks.latest_db_date, list(checks.pending_dates), checks.dropbox_newest_date
        return {
            "version": __version__, "busy": self.state.busy, "run_id": self.state.run_id,
            "checks": checks.snapshot(),
            "latest_db_date": latest.isoformat() if latest else None, "pending_dates": pending,
            "dropbox_newest_date": newest.isoformat() if newest else None}

    def beat(self):
        try:
            self.api.heartbeat(self.payload())
        except BackendError as exc:
            log.warning("heartbeat not accepted: %s", exc)
            return False
        self.last_accepted_at = self.clock()
        return True

    def accepted_recently(self):
        return self.last_accepted_at is not None and self.clock() - self.last_accepted_at <= 3 * self.cfg.heartbeat_seconds

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="heartbeat", daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop.is_set():
            self.beat()
            self._stop.wait(self.cfg.heartbeat_seconds)

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)


def claim_loop(config, api, heartbeat, workflow, *, once=False, idle_timeout=0.0, stop=None, sleep=time.sleep,
               clock=time.monotonic):
    """Poll for a requested run while idle. The runner never resumes anything on its own after a restart."""
    stop = stop or threading.Event()
    started = clock()
    while not stop.is_set():
        if heartbeat.accepted_recently():
            try:
                run = api.claim()
            except BackendError as exc:
                log.warning("claim failed: %s", exc)
                run = None
            if run:
                log.info("claimed run %s", run["id"])
                workflow.execute(run["id"])
                if once:
                    return True
        if once and idle_timeout and clock() - started >= idle_timeout:
            return False
        sleep(config.claim_seconds)
    return False
