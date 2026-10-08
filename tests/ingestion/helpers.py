import json
import uuid

TOKEN = "test-runner-token-0123456789"
BASE = "/api/v1/ingestion/"
RUNNER = "runner-A"


def green_checks(**overrides):
    checks = {name: {"ok": True, "detail": "fine", "checked_at": "2026-10-08T10:00:00+00:00", "latency_ms": 5}
              for name in ("netbird", "tws", "dropbox", "disk")}
    for name, value in overrides.items():
        checks[name] = {**checks[name], **value}
    return checks


def auth(token=TOKEN):
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


def post(client, path, body=None, **extra):
    return client.post(BASE + path, data=json.dumps(body if body is not None else {}),
                       content_type="application/json", **extra)


def heartbeat(client, runner_id=RUNNER, run_id=None, checks=None, **fields):
    body = {"runner_id": runner_id, "version": "1.0", "busy": run_id is not None, "run_id": run_id,
            "checks": checks or green_checks(), "latest_db_date": "2026-10-07",
            "pending_dates": ["2026-10-08"], "dropbox_newest_date": "2026-10-08", **fields}
    return post(client, "runner/heartbeat/", body, **auth())


def start_run(staff_client, key=None):
    return post(staff_client, "runs/", {}, HTTP_IDEMPOTENCY_KEY=key or uuid.uuid4().hex)


def claim(client, runner_id=RUNNER):
    return post(client, "runner/claim/", {"runner_id": runner_id}, **auth())


def events(client, run_id, runner_id=RUNNER, **body):
    return post(client, f"runner/runs/{run_id}/events/", {"runner_id": runner_id, **body}, **auth())


def complete(client, run_id, outcome="COMPLETED", runner_id=RUNNER, **body):
    body.setdefault("message", "done")
    body.setdefault("summary", {})
    return post(client, f"runner/runs/{run_id}/complete/", {"runner_id": runner_id, "outcome": outcome, **body}, **auth())
