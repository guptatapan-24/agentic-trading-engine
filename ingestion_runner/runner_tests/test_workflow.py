"""The claimed-run workflow against a fake backend server, fake acquirer and fake nfo_pipeline surface."""
from datetime import date, datetime, timezone

import pytest

from ingestion_runner.checks import CheckResult
from nfo_pipeline.service import IngestError
from runner_tests.conftest import DB_URL, TOKEN, make_zip

D7, D8, D9 = date(2026, 10, 7), date(2026, 10, 8), date(2026, 10, 9)


def red(code, detail="broken"):
    return CheckResult(False, detail, code)


def checks_with(**overrides):
    base = {n: CheckResult(True, "fine") for n in ("netbird", "tws", "dropbox", "disk")}
    base.update(overrides)
    return base


@pytest.mark.parametrize("name,code", [("netbird", "NETBIRD_DOWN"), ("tws", "TWS_UNAVAILABLE"), ("dropbox", "DROPBOX_FAILED"),
                                       ("disk", "DISK_SPACE")])
def test_a_red_check_fails_before_anything_is_downloaded(build_workflow, backend, pipeline, name, code):
    workflow, checks, acquirer, _ = build_workflow([D8], results=checks_with(**{name: red(code)}))
    assert workflow.execute(41) == "FAILED"
    done = backend.completes[0]
    assert done["outcome"] == "FAILED" and done["error_code"] == code and name in done["message"]
    assert acquirer.calls == [] and pipeline.calls == []  # no download, no database read
    assert backend.statuses() == ["PREFLIGHT"]


def test_every_check_is_rerun_fresh_at_the_start_of_a_run(build_workflow, backend):
    workflow, checks, _, _ = build_workflow([])
    workflow.execute(1)
    assert checks.fresh_calls == 1


def test_empty_database_fails_with_no_data(build_workflow, backend, pipeline):
    pipeline.latest = None
    workflow, _, acquirer, _ = build_workflow([D8])
    workflow.execute(1)
    done = backend.completes[0]
    assert done["error_code"] == "NO_DATA" and done["message"] == "empty DB, or CALCULATION_PROFILE changed"
    assert acquirer.calls == []


def test_nothing_new_on_dropbox_is_nothing_to_do(build_workflow, backend, pipeline):
    workflow, _, acquirer, _ = build_workflow([])
    assert workflow.execute(1) == "NOTHING_TO_DO"
    done = backend.completes[0]
    assert done["outcome"] == "NOTHING_TO_DO" and done["summary"]["db_latest_after"] == "2026-10-07"
    assert acquirer.calls == [(D7, set())] and "ingest" not in pipeline.calls
    assert backend.statuses() == ["PREFLIGHT", "DOWNLOADING"]


def test_happy_path_two_sessions_oldest_first(build_workflow, backend, pipeline, cfg):
    pipeline.latest_after = D9
    workflow, _, acquirer, state = build_workflow([D9, D8])
    assert workflow.execute(7) == "COMPLETED"
    assert pipeline.calls == ["latest", "validate 2026-10-08", "disk 2.0", "validate 2026-10-09", "disk 2.0", "ingest",
                              "verify 2026-10-08", "verify 2026-10-09", "latest"]
    assert backend.statuses() == ["PREFLIGHT", "DOWNLOADING", "INGESTING", "VERIFYING"]
    done = backend.completes[0]
    assert done["outcome"] == "COMPLETED"
    assert done["summary"] == {"dates_ingested": ["2026-10-08", "2026-10-09"], "dates_skipped": [],
                               "rows_by_date": {"2026-10-08": 1000, "2026-10-09": 1000}, "db_latest_after": "2026-10-09"}
    assert state.run_id is None and state.busy is False
    assert list(cfg.input_dir.rglob("*.zip")) == []  # verified zips are deleted
    ledger = [line for line in cfg.ledger_path.read_text().splitlines()]
    assert len(ledger) == 2 and '"date": "2026-10-08"' in ledger[0] and "sha256" in ledger[0]


def test_ingestion_options_are_the_hard_coded_ones(build_workflow, pipeline, cfg):
    workflow, _, _, _ = build_workflow([D8])
    workflow.execute(1)
    o = pipeline.options
    assert (o.resume, o.copy_workers, o.max_local_scratch_gb) == (True, 4, 2.0)
    assert o.input_dir == cfg.input_dir and o.scratch_dir == cfg.scratch_dir
    assert (o.tws_host, o.tws_port, o.tws_client_id) == ("127.0.0.1", 7497, 9241)
    assert o.skip_netbird_check is False
    assert not hasattr(o, "session") and not hasattr(o, "from_date") and not hasattr(o, "to_date")


def test_netbird_off_passes_skip_netbird_check(build_workflow, pipeline, cfg):
    from dataclasses import replace
    workflow, _, _, _ = build_workflow([D8])
    workflow.cfg = replace(cfg, netbird_check=False)
    workflow.execute(1)
    assert pipeline.options.skip_netbird_check is True


def test_skipped_sessions_are_reported_as_skipped(build_workflow, backend, pipeline):
    pipeline.skip = {"2026-10-08"}
    workflow, _, _, _ = build_workflow([D8, D9])
    workflow.execute(1)
    summary = backend.completes[0]["summary"]
    assert summary["dates_skipped"] == ["2026-10-08"] and summary["dates_ingested"] == ["2026-10-09"]


def test_waits_for_the_stability_window_then_continues(build_workflow, backend, pipeline, clock):
    workflow, _, _, _ = build_workflow([D8], age_seconds=30)  # modified 30 s ago, window is 120 s
    assert workflow.execute(1) == "COMPLETED"
    assert any("waiting" in m for m in backend.event_messages())
    assert ("WARN", "stability") in backend.event_levels()
    assert clock.t >= clock.start + 85


def test_stability_window_never_met_fails_and_keeps_the_zip(build_workflow, backend, pipeline, cfg):
    workflow, _, _, _ = build_workflow([D8], age_seconds=0)
    workflow.cfg = __import__("dataclasses").replace(cfg, stable_file_seconds=10_000_000)
    assert workflow.execute(1) == "FAILED"
    assert backend.completes[0]["error_code"] == "STABILITY_WINDOW"
    assert "ingest" not in pipeline.calls and len(list(cfg.input_dir.rglob("*.zip"))) == 1


def test_validation_failure_maps_and_keeps_the_zip(build_workflow, backend, pipeline, cfg):
    pipeline.validate_error = IngestError("validation_failed", "2026-10-08: missing columns ['Open']")
    workflow, _, _, _ = build_workflow([D8])
    workflow.execute(1)
    assert backend.completes[0]["error_code"] == "VALIDATION_FAILED"
    assert "ingest" not in pipeline.calls and len(list(cfg.input_dir.rglob("*.zip"))) == 1


@pytest.mark.parametrize("phase,exc,code", [
    ("PREFLIGHT_NETBIRD", RuntimeError("NetBird is not connected; remote ingestion is disabled"), "NETBIRD_DOWN"),
    ("PREFLIGHT_TCP", RuntimeError("The configured TimescaleDB endpoint is unreachable"), "DB_UNREACHABLE"),
    ("PREFLIGHT_DATABASE", RuntimeError("TimescaleDB authentication or schema preflight failed"), "DB_UNREACHABLE"),
    ("PREFLIGHT_IBKR", TimeoutError("TWS/Gateway did not complete the API handshake"), "TWS_UNAVAILABLE"),
    ("STAGING", ValueError("Staging row mismatch: expected 10, found 9"), "VALIDATION_FAILED"),
    ("STAGING", RuntimeError("Source archive is still inside the stability window: x.zip"), "STABILITY_WINDOW"),
    ("PROMOTION", RuntimeError("Independent post-promotion verification failed"), "INGESTION_FAILED"),
])
def test_package_failures_are_classified_by_phase_type_and_message(build_workflow, backend, pipeline, cfg, phase, exc, code):
    def boom(options, stdout=print, progress=None):
        progress.update(session_index=1, session_total=1, session="2026-10-08", phase=phase, fraction=0.1, message="x")
        raise exc
    pipeline.run_ingestion = boom
    workflow, _, _, _ = build_workflow([D8])
    workflow.deps.run_ingestion = boom
    assert workflow.execute(1) == "FAILED"
    done = backend.completes[0]
    assert done["error_code"] == code and str(exc) in done["message"]
    assert len(list(cfg.input_dir.rglob("*.zip"))) == 1  # zips are kept on failure
    assert not cfg.ledger_path.exists()


def test_unmapped_exception_becomes_ingestion_failed_with_message(build_workflow, backend, pipeline):
    pipeline.ingest_error = KeyError("weird")
    workflow, _, _, _ = build_workflow([D8])
    workflow.execute(1)
    assert backend.completes[0]["error_code"] == "INGESTION_FAILED" and "weird" in backend.completes[0]["message"]


def test_verification_failure_keeps_only_the_unverified_zip(build_workflow, backend, pipeline, cfg):
    calls = {"n": 0}

    def verify(session):
        calls["n"] += 1
        if calls["n"] == 2:
            raise IngestError("verification_failed", "2026-10-09: DB holds 3 rows, expected about 1,000")
        return {"rows": 1000}
    workflow, _, _, _ = build_workflow([D8, D9])
    workflow.deps.verify_session = verify
    workflow.execute(1)
    assert backend.completes[0]["error_code"] == "VERIFICATION_FAILED"
    left = [p.name for p in cfg.input_dir.rglob("*.zip")]
    assert left == ["GFDLNFO_CONTRACT_09102026.zip"]  # 08 Oct was verified and removed, 09 Oct stays


def test_verification_that_cannot_reach_the_db_is_uncertain(build_workflow, backend, pipeline):
    pipeline.verify_error = IngestError("db_unreachable", "Database unreachable - check that NetBird/VPN is connected.")
    workflow, _, _, _ = build_workflow([D8])
    assert workflow.execute(1) == "UNCERTAIN"
    assert backend.completes[0]["outcome"] == "UNCERTAIN"


def test_stale_zips_are_quarantined_never_deleted(build_workflow, backend, pipeline, cfg):
    make_zip(cfg.input_dir, date(2026, 10, 6))
    make_zip(cfg.input_dir, D7)
    (cfg.input_dir / "notes.zip").write_bytes(b"x")
    workflow, _, _, _ = build_workflow([D8])
    assert workflow.execute(1) == "COMPLETED"
    moved = sorted(p.name for p in cfg.quarantine_dir.rglob("*.zip"))
    assert moved == ["GFDLNFO_CONTRACT_06102026.zip", "GFDLNFO_CONTRACT_07102026.zip", "notes.zip"]
    assert not str(cfg.quarantine_dir).startswith(str(cfg.input_dir))
    assert [p.name for p in cfg.input_dir.rglob("*.zip")] == []  # only the verified 08 Oct was removed afterwards


def test_dates_come_from_file_names_not_mtime(build_workflow, backend, pipeline, cfg):
    make_zip(cfg.input_dir, date(2026, 10, 5), age_seconds=0)  # brand new file, old session: still stale
    workflow, _, _, _ = build_workflow([])
    assert workflow.execute(1) == "NOTHING_TO_DO"
    assert [p.name for p in cfg.quarantine_dir.rglob("*.zip")] == ["GFDLNFO_CONTRACT_05102026.zip"]


def test_retained_scratch_is_reported_and_never_deleted(build_workflow, backend, pipeline, cfg):
    scratch = cfg.scratch_dir / "2026-10-07_abcdef123456.parquet"
    scratch.write_bytes(b"parquet")
    pipeline.ingest_error = RuntimeError("Retained scratch belongs to a different source or batch: x.parquet.")
    workflow, _, _, _ = build_workflow([D8])
    workflow.execute(1)
    done = backend.completes[0]
    assert done["error_code"] == "INGESTION_FAILED" and "Retained scratch" in done["message"]
    assert "abcdef123456" in done["message"] and "ledger" in done["message"].lower()
    assert scratch.exists()


def test_market_hours_warning_on_a_weekday(build_workflow, backend):
    during = datetime(2026, 10, 8, 5, 0, tzinfo=timezone.utc)   # Thursday 10:30 IST
    workflow, _, _, _ = build_workflow([], utcnow=lambda: during)
    workflow.execute(1)
    assert ("WARN", "market_hours") in backend.event_levels()


@pytest.mark.parametrize("moment", [datetime(2026, 10, 10, 5, 0, tzinfo=timezone.utc),    # Saturday
                                    datetime(2026, 10, 8, 11, 0, tzinfo=timezone.utc),    # Thursday 16:30 IST
                                    datetime(2026, 10, 8, 3, 0, tzinfo=timezone.utc)])    # Thursday 08:30 IST
def test_no_market_hours_warning_outside_the_session(build_workflow, backend, moment):
    workflow, _, _, _ = build_workflow([], utcnow=lambda: moment)
    workflow.execute(1)
    assert ("WARN", "market_hours") not in backend.event_levels()


def test_secrets_and_db_urls_never_reach_the_backend(build_workflow, backend, pipeline):
    pipeline.ingest_error = RuntimeError(f"connect failed for {DB_URL} using Bearer {TOKEN} and password=hunter22")
    workflow, _, _, _ = build_workflow([D8])
    workflow.execute(1)
    everything = str(backend.calls)
    for secret in ("s3cretpw", "hunter22", DB_URL):
        assert secret not in everything
    assert TOKEN not in str(backend.completes) and TOKEN not in "".join(backend.event_messages())


def test_a_red_check_detail_with_a_url_is_redacted(build_workflow, backend):
    workflow, _, _, _ = build_workflow([], results=checks_with(netbird=red("DB_UNREACHABLE", f"cannot reach {DB_URL}")))
    workflow.execute(1)
    assert "s3cretpw" not in str(backend.calls)


def test_workflow_source_has_no_dynamic_execution():
    import inspect
    from ingestion_runner import workflow
    source = inspect.getsource(workflow)
    for banned in ("shell=True", "eval(", "exec(", "os.system", "__import__"):
        assert banned not in source
