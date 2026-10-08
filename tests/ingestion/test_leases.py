"""Lazy lease recovery in both directions, on every entry point, with no beat task."""
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.ingestion.models import IngestionRun
from tests.ingestion.helpers import BASE, claim, events, heartbeat, start_run


def make_run(staff_client, runner_client, status="PENDING"):
    heartbeat(runner_client)
    run_id = start_run(staff_client).json()["data"]["run"]["id"]
    if status != "PENDING":
        assert claim(runner_client).json()["data"]["run"]["id"] == run_id
        if status != "CLAIMED":
            events(runner_client, run_id, status=status)
    return run_id


def expire(run_id, seconds=1):
    IngestionRun.objects.filter(pk=run_id).update(lease_expires_at=timezone.now() - timedelta(seconds=seconds))


@pytest.mark.parametrize("status", ["CLAIMED", "PREFLIGHT", "DOWNLOADING"])
def test_safe_phase_with_expired_lease_goes_back_to_pending(db, staff_client, runner_client, status):
    run_id = make_run(staff_client, runner_client, status)
    expire(run_id)
    staff_client.get(BASE + "status/")
    run = IngestionRun.objects.get(pk=run_id)
    assert run.status == "PENDING" and run.claimed_by == "" and run.lease_expires_at is None
    assert run.is_active and run.attempt_count == 1


@pytest.mark.parametrize("status", ["INGESTING", "VERIFYING"])
def test_unsafe_phase_with_expired_lease_becomes_uncertain_and_is_never_restarted(db, staff_client, runner_client, status):
    run_id = make_run(staff_client, runner_client, status)
    expire(run_id)
    staff_client.get(BASE + "status/")
    run = IngestionRun.objects.get(pk=run_id)
    assert run.status == "UNCERTAIN" and not run.is_active and run.claimed_by == "runner-A"
    assert claim(runner_client).json()["data"]["run"] is None
    assert IngestionRun.objects.get(pk=run_id).status == "UNCERTAIN"


def test_three_lost_attempts_end_in_runner_lost(db, staff_client, runner_client):
    run_id = make_run(staff_client, runner_client)
    for attempt in (1, 2, 3):
        heartbeat(runner_client)
        assert claim(runner_client).json()["data"]["run"]["id"] == run_id
        assert IngestionRun.objects.get(pk=run_id).attempt_count == attempt
        expire(run_id)
        heartbeat(runner_client)  # recovery runs on the heartbeat
    run = IngestionRun.objects.get(pk=run_id)
    assert run.status == "FAILED" and run.error_code == "RUNNER_LOST" and not run.is_active


def test_unclaimed_pending_run_times_out_as_runner_offline(db, staff_client, runner_client):
    run_id = make_run(staff_client, runner_client)
    IngestionRun.objects.filter(pk=run_id).update(queued_at=timezone.now() - timedelta(seconds=601))
    staff_client.get(BASE + "status/")
    run = IngestionRun.objects.get(pk=run_id)
    assert run.status == "FAILED" and run.error_code == "RUNNER_OFFLINE" and not run.is_active


def test_pending_run_inside_the_window_is_kept(db, staff_client, runner_client):
    run_id = make_run(staff_client, runner_client)
    IngestionRun.objects.filter(pk=run_id).update(queued_at=timezone.now() - timedelta(seconds=599))
    staff_client.get(BASE + "status/")
    assert IngestionRun.objects.get(pk=run_id).status == "PENDING"


@pytest.mark.parametrize("entry", ["status", "heartbeat", "claim", "start"])
def test_recovery_runs_on_every_entry_point(db, staff_client, runner_client, entry):
    run_id = make_run(staff_client, runner_client, "INGESTING")
    expire(run_id)
    if entry == "status":
        staff_client.get(BASE + "status/")
    elif entry == "heartbeat":
        heartbeat(runner_client)
    elif entry == "claim":
        claim(runner_client)
    else:
        heartbeat(runner_client)
        response = start_run(staff_client)
        assert response.status_code == 202  # the stale active run no longer blocks a new one
    assert IngestionRun.objects.get(pk=run_id).status == "UNCERTAIN"


def test_events_and_heartbeat_with_run_id_renew_the_lease(db, staff_client, runner_client):
    run_id = make_run(staff_client, runner_client, "INGESTING")
    expire(run_id, seconds=-5)  # lease ends in 5 s
    before = IngestionRun.objects.get(pk=run_id).lease_expires_at
    heartbeat(runner_client, run_id=run_id)
    after_heartbeat = IngestionRun.objects.get(pk=run_id).lease_expires_at
    assert after_heartbeat > before + timedelta(seconds=100)
    expire(run_id, seconds=-5)
    response = events(runner_client, run_id, events=[])
    assert response.status_code == 200
    assert IngestionRun.objects.get(pk=run_id).lease_expires_at > timezone.now() + timedelta(seconds=100)


def test_recovery_leaves_an_audit_trail(db, staff_client, runner_client):
    run_id = make_run(staff_client, runner_client, "INGESTING")
    expire(run_id)
    staff_client.get(BASE + "status/")
    assert AuditEvent.objects.filter(event_type="ingestion.run.uncertain", aggregate_id=str(run_id)).exists()


def test_no_beat_entry_or_queue_mentions_ingestion():
    import pathlib
    from django.conf import settings
    assert "ingestion" not in str(settings.CELERY_BEAT_SCHEDULE).lower()
    root = pathlib.Path(__file__).resolve().parents[2]
    for name in ("supervisord.conf", "config/celery.py"):
        assert "ingestion" not in (root / name).read_text(encoding="utf-8").lower(), name
