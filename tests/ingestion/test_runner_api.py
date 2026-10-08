"""Runner contract: heartbeat, claim, events, complete, late completion, mismatch, and a fake runner end to end."""
from datetime import timedelta

from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.ingestion.models import ERROR_CODES, IngestionRun, IngestionRunEvent
from tests.ingestion.helpers import BASE, RUNNER, auth, claim, complete, events, green_checks, heartbeat, post, start_run


def queued(staff_client, runner_client):
    heartbeat(runner_client)
    return start_run(staff_client).json()["data"]["run"]["id"]


def test_heartbeat_stores_state_and_returns_server_time(db, runner_client, staff_client):
    response = heartbeat(runner_client)
    assert response.status_code == 200 and response.json()["data"]["server_time"]
    status = staff_client.get(BASE + "status/").json()["data"]
    assert status["enabled"] is True
    assert status["runner"]["online"] is True and status["runner"]["runner_id"] == RUNNER
    assert status["checks"]["tws"]["ok"] is True
    assert status["latest_db_date"] == "2026-10-07" and status["pending_dates"] == ["2026-10-08"]
    assert status["dropbox_newest_date"] == "2026-10-08"
    assert status["can_start"] is True and status["blocked_reasons"] == []
    assert status["active_run"] is None and status["last_run"] is None


def test_status_before_any_heartbeat(db, staff_client):
    status = staff_client.get(BASE + "status/").json()["data"]
    assert status["runner"]["online"] is False and status["can_start"] is False
    assert status["blocked_reasons"]


def test_heartbeat_rejects_malformed_payloads(db, runner_client):
    assert post(runner_client, "runner/heartbeat/", {}, **auth()).status_code == 400
    assert heartbeat(runner_client, pending_dates=["not-a-date"]).status_code == 400
    assert heartbeat(runner_client, latest_db_date="yesterday").status_code == 400
    assert post(runner_client, "runner/heartbeat/", [], **auth()).status_code == 400


def test_heartbeat_redacts_database_urls_from_check_detail(db, runner_client, staff_client):
    checks = green_checks(netbird={"detail": "failed postgresql://user:hunter2@db.internal:5432/x"})
    heartbeat(runner_client, checks=checks)
    text = staff_client.get(BASE + "status/").content.decode()
    assert "hunter2" not in text and "postgresql://user" not in text


def test_claim_returns_null_when_nothing_pending(db, runner_client):
    heartbeat(runner_client)
    assert claim(runner_client).json()["data"] == {"run": None}


def test_claim_is_atomic_and_single_winner(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    first = claim(runner_client, "runner-A").json()["data"]["run"]
    second = claim(runner_client, "runner-B").json()["data"]["run"]
    assert first["id"] == run_id and set(first) == {"id", "created_at", "lease_expires_at"}
    assert second is None
    run = IngestionRun.objects.get(pk=run_id)
    assert run.status == "CLAIMED" and run.claimed_by == "runner-A" and run.attempt_count == 1


def test_claim_uses_a_conditional_update_not_select_for_update():
    import inspect
    from apps.ingestion import services
    assert "select_for_update" not in inspect.getsource(services)


def test_events_store_log_progress_and_status_and_renew_lease(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    claim(runner_client)
    progress = {"session_index": 1, "session_total": 2, "session": "2026-10-08", "phase": "SOMETHING_NEW",
                "fraction": 0.5, "rows": 10}
    response = events(runner_client, run_id, status="PREFLIGHT", progress=progress, events=[
        {"level": "INFO", "step": "preflight", "message": "ok", "ts": "2026-10-08T10:00:00+00:00"},
        {"level": "WARN", "step": "market", "message": "market hours", "data": {"x": 1}, "ts": "2026-10-08T10:00:01+00:00"}])
    assert response.status_code == 200 and response.json()["data"]["lease_expires_at"]
    detail = staff_client.get(BASE + f"runs/{run_id}/").json()["data"]["run"]
    assert detail["status"] == "PREFLIGHT" and detail["progress"]["phase"] == "SOMETHING_NEW"
    assert [e["message"] for e in detail["events"]][-2:] == ["ok", "market hours"]  # after the "claimed" entry
    assert [e["seq"] for e in detail["events"]] == [1, 2, 3, 4]


def test_run_detail_returns_only_the_last_200_events(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    claim(runner_client)
    batch = [{"level": "INFO", "step": "s", "message": f"m{i}", "ts": "2026-10-08T10:00:00+00:00"} for i in range(100)]
    for _ in range(3):
        events(runner_client, run_id, events=batch)
    detail = staff_client.get(BASE + f"runs/{run_id}/").json()["data"]["run"]
    total = IngestionRunEvent.objects.filter(run_id=run_id).count()
    assert total == 302  # "requested", "claimed" and the 300 sent
    assert len(detail["events"]) == 200 and detail["events"][-1]["seq"] == total


def test_events_validation_and_status_rules(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    claim(runner_client)
    assert events(runner_client, run_id, status="COMPLETED").status_code == 400
    assert events(runner_client, run_id, status="INGESTING").status_code == 200
    assert events(runner_client, run_id, status="PREFLIGHT").status_code == 409  # cannot go backwards
    assert events(runner_client, run_id, events=[{"level": "LOUD", "step": "s", "message": "m"}]).status_code == 400
    assert post(runner_client, f"runner/runs/{run_id}/events/", {"events": []}, **auth()).status_code == 400
    assert events(runner_client, 999999).status_code == 404


def test_events_from_another_runner_are_a_mismatch(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    claim(runner_client, "runner-A")
    response = events(runner_client, run_id, runner_id="runner-B", events=[])
    assert response.status_code == 403 and response.json()["error"]["code"] == "RUNNER_MISMATCH"
    assert complete(runner_client, run_id, runner_id="runner-B").json()["error"]["code"] == "RUNNER_MISMATCH"
    assert IngestionRun.objects.get(pk=run_id).status == "CLAIMED"


def test_stored_events_never_contain_database_urls(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    claim(runner_client)
    events(runner_client, run_id, events=[{"level": "ERROR", "step": "db", "ts": "2026-10-08T10:00:00+00:00",
                                           "message": "connect postgresql://u:topsecret@host/db failed",
                                           "data": {"url": "postgres://u:topsecret@host/db"}}])
    complete(runner_client, run_id, "FAILED", error_code="DB_UNREACHABLE", message="postgresql://u:topsecret@h/d bad")
    everything = staff_client.get(BASE + f"runs/{run_id}/").content.decode()
    assert "topsecret" not in everything


def test_complete_success_and_idempotent_repeat(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    claim(runner_client)
    summary = {"dates_ingested": ["2026-10-08"], "dates_skipped": [], "rows_by_date": {"2026-10-08": 5},
               "db_latest_after": "2026-10-08"}
    assert complete(runner_client, run_id, "COMPLETED", summary=summary).status_code == 200
    assert complete(runner_client, run_id, "COMPLETED", summary=summary).status_code == 200
    run = IngestionRun.objects.get(pk=run_id)
    assert run.status == "COMPLETED" and run.summary["db_latest_after"] == "2026-10-08" and not run.is_active
    assert complete(runner_client, run_id, "FAILED", error_code="INGESTION_FAILED").status_code == 409
    assert IngestionRun.objects.get(pk=run_id).status == "COMPLETED"


def test_complete_failed_requires_known_error_code(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    claim(runner_client)
    assert complete(runner_client, run_id, "FAILED", error_code="MADE_UP").status_code == 400
    assert complete(runner_client, run_id, "NOT_AN_OUTCOME").status_code == 400
    assert complete(runner_client, run_id, "FAILED", error_code="TWS_UNAVAILABLE", message="down").status_code == 200
    run = IngestionRun.objects.get(pk=run_id)
    assert run.status == "FAILED" and run.error_code == "TWS_UNAVAILABLE" and run.message == "down"


def test_all_contract_error_codes_exist():
    required = {"DB_UNREACHABLE", "NETBIRD_DOWN", "TWS_UNAVAILABLE", "DROPBOX_FAILED", "NO_DATA", "DOWNLOAD_FAILED",
                "VALIDATION_FAILED", "DISK_SPACE", "INGESTION_FAILED", "VERIFICATION_FAILED", "STABILITY_WINDOW",
                "RUNNER_PREFLIGHT_FAILED", "RUNNER_LOST", "RUNNER_OFFLINE", "RUNNER_MISMATCH"}
    assert required <= set(ERROR_CODES)


def test_late_completion_on_uncertain_run(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    claim(runner_client)
    events(runner_client, run_id, status="INGESTING")
    IngestionRun.objects.filter(pk=run_id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    staff_client.get(BASE + "status/")
    assert IngestionRun.objects.get(pk=run_id).status == "UNCERTAIN"
    assert complete(runner_client, run_id, "COMPLETED", runner_id="runner-B").status_code == 403
    assert complete(runner_client, run_id, "COMPLETED").status_code == 200
    run = IngestionRun.objects.get(pk=run_id)
    assert run.status == "COMPLETED" and run.late_completion is True
    assert AuditEvent.objects.filter(event_type="ingestion.run.late_completion", aggregate_id=str(run_id)).exists()
    assert complete(runner_client, run_id, "COMPLETED").status_code == 200  # a repeat is still idempotent


def test_complete_on_a_pending_run_is_rejected(db, staff_client, runner_client):
    run_id = queued(staff_client, runner_client)
    assert complete(runner_client, run_id).status_code == 403  # nobody claimed it


def test_list_endpoint_orders_newest_first(db, staff_client, runner_client):
    for key in ("a", "b"):
        heartbeat(runner_client)
        run_id = start_run(staff_client, key=key).json()["data"]["run"]["id"]
        claim(runner_client)
        complete(runner_client, run_id, "NOTHING_TO_DO")
    rows = staff_client.get(BASE + "runs/").json()["data"]["runs"]
    assert len(rows) == 2 and rows[0]["id"] > rows[1]["id"]
    assert staff_client.get(BASE + "runs/999/").status_code == 404


def test_fake_runner_drives_a_run_end_to_end(db, staff_client, runner_client):
    """Operator clicks, runner claims, reports every stage, completes; the status panel follows along."""
    heartbeat(runner_client)
    run_id = start_run(staff_client).json()["data"]["run"]["id"]
    status = staff_client.get(BASE + "status/").json()["data"]
    assert status["active_run"]["id"] == run_id and status["can_start"] is False and status["blocked_reasons"]

    assert claim(runner_client).json()["data"]["run"]["id"] == run_id
    for stage in ("PREFLIGHT", "DOWNLOADING", "INGESTING", "VERIFYING"):
        assert events(runner_client, run_id, status=stage, events=[
            {"level": "INFO", "step": stage.lower(), "message": f"entering {stage}", "ts": "2026-10-08T10:00:00+00:00"}],
            progress={"session_index": 1, "session_total": 1, "session": "2026-10-08", "phase": stage,
                      "fraction": 0.5, "rows": None}).status_code == 200
        heartbeat(runner_client, run_id=run_id)
        assert staff_client.get(BASE + "status/").json()["data"]["active_run"]["status"] == stage
    summary = {"dates_ingested": ["2026-10-08"], "dates_skipped": [], "rows_by_date": {"2026-10-08": 123},
               "db_latest_after": "2026-10-08"}
    assert complete(runner_client, run_id, "COMPLETED", summary=summary, message="all good").status_code == 200

    status = staff_client.get(BASE + "status/").json()["data"]
    assert status["active_run"] is None and status["last_run"]["status"] == "COMPLETED"
    assert status["last_run"]["summary"]["rows_by_date"]["2026-10-08"] == 123
    assert start_run(staff_client).status_code == 202  # the next day's run is allowed again
    assert IngestionRun.objects.filter(is_active=True).count() == 1


def test_nothing_outside_the_app_imports_it():
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[2]
    pattern = re.compile(r"apps\.ingestion|from apps import ingestion")
    offenders = []
    for folder in ("apps", "config", "gateway", "streaming", "scripts"):
        for path in (root / folder).rglob("*.py"):
            rel = path.relative_to(root).as_posix()
            if rel.startswith("apps/ingestion/") or rel in ("config/urls.py", "config/settings.py"):
                continue
            if pattern.search(path.read_text(encoding="utf-8", errors="ignore")):
                offenders.append(rel)
    assert offenders == []


def test_paths_without_a_trailing_slash_work_like_the_ui_calls_them(db, staff_client, runner_client):
    heartbeat(runner_client)
    assert staff_client.get("/api/v1/ingestion/status").status_code == 200
    response = staff_client.post("/api/v1/ingestion/runs", data="{}", content_type="application/json",
                                 HTTP_IDEMPOTENCY_KEY="no-slash")
    assert response.status_code == 202
    assert staff_client.get(f"/api/v1/ingestion/runs/{response.json()['data']['run']['id']}").status_code == 200
