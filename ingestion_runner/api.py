"""Outbound-only client for the backend ingestion API."""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger("ingestion_runner.api")


class BackendError(Exception):
    def __init__(self, status, code, message):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status, self.code = status, code


class BackendClient:
    def __init__(self, config, session=None, sleep=time.sleep):
        self.base = f"{config.backend_api_base}/api/v1/ingestion/"
        self.runner_id = config.runner_id
        self._headers = {"Authorization": f"Bearer {config.runner_token}", "Content-Type": "application/json"}
        self.http = session or requests.Session()
        self.sleep = sleep

    def _post(self, path, body, timeout=10):
        try:
            resp = self.http.post(self.base + path, json=body, headers=self._headers, timeout=timeout)
        except requests.RequestException as exc:  # never include the request: it carries the bearer token
            raise BackendError(0, "NETWORK", type(exc).__name__) from None
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code >= 400:
            error = payload.get("error") or {}
            raise BackendError(resp.status_code, error.get("code", "HTTP_ERROR"), str(error.get("message", ""))[:200])
        return payload.get("data") or {}

    def heartbeat(self, body):
        return self._post("runner/heartbeat/", {"runner_id": self.runner_id, **body})

    def claim(self):
        return self._post("runner/claim/", {"runner_id": self.runner_id}).get("run")

    def events(self, run_id, body):
        return self._post(f"runner/runs/{run_id}/events/", {"runner_id": self.runner_id, **body})

    def complete(self, run_id, body, attempts=8, delay=3.0):
        """Completion matters most, so a network blip is retried. Rejections (4xx) are final."""
        last = None
        for attempt in range(attempts):
            try:
                return self._post(f"runner/runs/{run_id}/complete/", {"runner_id": self.runner_id, **body}, timeout=20)
            except BackendError as exc:
                last = exc
                if exc.status and exc.status < 500:
                    raise
                log.warning("complete attempt %d failed: %s", attempt + 1, exc)
                self.sleep(delay)
        raise last
