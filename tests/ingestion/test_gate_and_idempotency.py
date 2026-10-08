"""POST runs/: the preflight gate, single active run, Idempotency-Key replay and conflict, audit."""
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.ingestion.models import IngestionRun, IngestionRunnerStatus
from tests.ingestion.helpers import green_checks, heartbeat, post, start_run


def test_no_idempotency_key_is_rejected(db, staff_client, runner_client):
    heartbeat(runner_client)
    response = post(staff_client, "runs/", {})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_gate_green_returns_202_and_pending_run(db, staff_client, runner_client):
    heartbeat(runner_client)
    response = start_run(staff_client)
    assert response.status_code == 202
    run = response.json()["data"]["run"]
    assert run["status"] == "PENDING" and run["requested_by"] == "operator"
    assert IngestionRun.objects.get(pk=run["id"]).is_active


def test_no_heartbeat_at_all_is_not_green(db, staff_client):
    response = start_run(staff_client)
    assert response.status_code == 422
    body = response.json()["error"]
    assert body["code"] == "PREFLIGHT_NOT_GREEN"
    assert any("offline" in reason.lower() for reason in body["details"]["reasons"])


def test_stale_heartbeat_is_not_green(db, staff_client, runner_client):
    heartbeat(runner_client)
    IngestionRunnerStatus.objects.update(last_heartbeat_at=timezone.now() - timedelta(seconds=31))
    response = start_run(staff_client)
    assert response.status_code == 422
    assert IngestionRun.objects.count() == 0


def test_heartbeat_at_29_seconds_is_still_green(db, staff_client, runner_client):
    heartbeat(runner_client)
    IngestionRunnerStatus.objects.update(last_heartbeat_at=timezone.now() - timedelta(seconds=29))
    assert start_run(staff_client).status_code == 202


def test_each_red_check_blocks_with_a_readable_reason(db, staff_client, runner_client):
    for name in ("netbird", "tws", "dropbox", "disk"):
        heartbeat(runner_client, checks=green_checks(**{name: {"ok": False, "detail": f"{name} exploded"}}))
        response = start_run(staff_client)
        assert response.status_code == 422, name
        reasons = response.json()["error"]["details"]["reasons"]
        assert any(name.lower() in reason.lower() and f"{name} exploded" in reason for reason in reasons), reasons
    assert IngestionRun.objects.count() == 0


def test_missing_check_counts_as_red(db, staff_client, runner_client):
    checks = green_checks()
    del checks["tws"]
    heartbeat(runner_client, checks=checks)
    assert start_run(staff_client).status_code == 422


def test_empty_pending_dates_does_not_block(db, staff_client, runner_client):
    heartbeat(runner_client, pending_dates=[])
    assert start_run(staff_client).status_code == 202


def test_second_active_run_is_409(db, staff_client, runner_client):
    heartbeat(runner_client)
    assert start_run(staff_client, key="a").status_code == 202
    second = start_run(staff_client, key="b")
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "RUN_ALREADY_ACTIVE"
    assert IngestionRun.objects.count() == 1


def test_database_allows_only_one_non_terminal_run(db):
    IngestionRun.objects.create(idempotency_key="1", request_hash="h", requested_by="a")
    try:
        with transaction.atomic():
            IngestionRun.objects.create(idempotency_key="2", request_hash="h", requested_by="a")
        raise AssertionError("second non-terminal run was accepted")
    except IntegrityError:
        pass
    IngestionRun.objects.update(status="COMPLETED", is_active=False)
    IngestionRun.objects.create(idempotency_key="3", request_hash="h", requested_by="a")


def test_same_key_same_body_replays_the_same_run(db, staff_client, runner_client):
    heartbeat(runner_client)
    first = start_run(staff_client, key="k1")
    again = start_run(staff_client, key="k1")
    assert again.status_code == 202
    assert again.json()["data"]["run"]["id"] == first.json()["data"]["run"]["id"]
    assert IngestionRun.objects.count() == 1
    assert AuditEvent.objects.filter(event_type="ingestion.run.requested").count() == 1


def test_same_key_replays_even_after_the_run_finished(db, staff_client, runner_client):
    heartbeat(runner_client)
    first = start_run(staff_client, key="k1")
    IngestionRun.objects.update(status="FAILED", is_active=False)
    again = start_run(staff_client, key="k1")
    assert again.status_code == 202
    assert again.json()["data"]["run"]["id"] == first.json()["data"]["run"]["id"]


def test_same_key_different_body_is_conflict(db, staff_client, runner_client):
    heartbeat(runner_client)
    assert post(staff_client, "runs/", {}, HTTP_IDEMPOTENCY_KEY="k1").status_code == 202
    other = post(staff_client, "runs/", {"note": "different"}, HTTP_IDEMPOTENCY_KEY="k1")
    assert other.status_code == 409
    assert other.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_blocked_request_does_not_burn_the_key(db, staff_client, runner_client):
    assert start_run(staff_client, key="k1").status_code == 422
    heartbeat(runner_client)
    assert start_run(staff_client, key="k1").status_code == 202


def test_operator_actions_write_audit_events_with_unique_keys(db, staff_client, runner_client):
    heartbeat(runner_client)
    start_run(staff_client, key="k1")
    event = AuditEvent.objects.get(event_type="ingestion.run.requested")
    assert event.actor == "operator" and event.aggregate_type == "ingestion_run"
    assert event.idempotency_key.startswith("ingestion:")
