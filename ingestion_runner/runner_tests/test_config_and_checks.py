"""Config validation, the heartbeat checks (NetBird/DB, TWS probe, Dropbox, disk) and the pinned latest-date query."""
import inspect
import re
import subprocess
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from ingestion_runner import checks as checks_module
from ingestion_runner.checks import LATEST_SESSION_SQL, Checks
from ingestion_runner.runner_config import ConfigError, load_config, validate_backend_base
from runner_tests.conftest import DB_URL

ENV = {"BACKEND_API_BASE": "https://api.example.com/base", "INGESTION_RUNNER_TOKEN": "tok-123456",
       "TIMESCALE_DB_URL": DB_URL}


def load(**overrides):
    return load_config(Path("nonexistent.env"), {**ENV, **overrides})


# --- config ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["https://api.example.com", "https://api.example.com/prefix/", "http://localhost:8000",
                                   "http://127.0.0.1:8000", "http://[::1]:8000"])
def test_https_and_localhost_are_accepted(value):
    assert validate_backend_base(value) == value.rstrip("/")


@pytest.mark.parametrize("value", ["http://api.example.com", "http://10.0.0.5:8000", "", "ftp://x.example.com", "api.example.com"])
def test_plain_http_to_a_remote_host_is_refused(value):
    with pytest.raises(ConfigError):
        validate_backend_base(value)


def test_backend_base_has_no_default():
    with pytest.raises(ConfigError, match="BACKEND_API_BASE"):
        load(BACKEND_API_BASE="")


def test_token_is_required_for_the_runner_but_not_for_check_only():
    with pytest.raises(ConfigError, match="INGESTION_RUNNER_TOKEN"):
        load(INGESTION_RUNNER_TOKEN="")
    cfg = load_config(Path("nonexistent.env"), {"TIMESCALE_DB_URL": DB_URL}, require_backend=False)
    assert cfg.backend_api_base == ""


def test_probe_client_id_must_differ_from_the_ingestion_client_id():
    with pytest.raises(ConfigError, match="differ"):
        load(TWS_CLIENT_ID="9300", TWS_PROBE_CLIENT_ID="9300")


def test_defaults_match_the_package():
    cfg = load()
    assert (cfg.tws_host, cfg.tws_port, cfg.tws_client_id, cfg.tws_probe_client_id) == ("127.0.0.1", 7497, 9241, 9242)
    assert cfg.netbird_check is True and cfg.status_db_url == DB_URL
    assert cfg.input_dir == cfg.work_dir / "input" and cfg.scratch_dir == cfg.work_dir / "scratch"
    assert cfg.ledger_path == cfg.work_dir / "ledger.jsonl"
    assert not str(cfg.quarantine_dir).startswith(str(cfg.input_dir))


def test_status_db_url_falls_back_and_can_be_overridden():
    other = "postgresql://reader:readonlypw@db/market"
    assert load(TIMESCALE_STATUS_DB_URL=other).status_db_url == other
    assert load().status_db_url == DB_URL


def test_netbird_switch():
    assert load(NETBIRD_CHECK="off").netbird_check is False
    with pytest.raises(ConfigError):
        load(NETBIRD_CHECK="maybe")


def test_secrets_list_has_token_url_and_password():
    secrets = load().secrets()
    assert "tok-123456" in secrets and DB_URL in secrets and "s3cretpw" in secrets


# --- checks ---------------------------------------------------------------------------------------------------

class FakeProbe:
    instances = []

    def __init__(self, fail=False):
        self.fail, self.closed, self.connect_args = fail, False, None
        FakeProbe.instances.append(self)

    def connect_ready(self, host, port, client_id, timeout):
        self.connect_args = (host, port, client_id, timeout)
        if self.fail:
            raise TimeoutError("TWS/Gateway did not complete the API handshake")

    def close(self):
        self.closed = True


class FakeConn:
    def __init__(self, fail=False, row=None):
        self.fail, self.row, self.queries = fail, row, []

    def __enter__(self):
        if self.fail:
            raise OSError("down")
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.queries.append((sql, params))

    def cursor(self):
        return self

    def fetchone(self):
        return (self.row,)


def make_checks(cfg, redactor, *, runner=None, conn=None, lister=None, probe_fail=False):
    FakeProbe.instances = []
    psycopg = SimpleNamespace(connect=lambda *a, **k: conn or FakeConn())
    return Checks(cfg, lister or SimpleNamespace(list_sessions=lambda: {}), redactor, psycopg_module=psycopg,
                  probe_client_factory=lambda: FakeProbe(probe_fail), runner=runner or ok_netbird)


def ok_netbird(cmd, **kwargs):
    assert cmd == ["netbird", "status"] and kwargs.get("shell") is not True
    return SimpleNamespace(returncode=0, stdout="Management: Connected\nSignal: Connected")


@pytest.fixture
def tcp_up(monkeypatch):
    monkeypatch.setattr(checks_module, "tcp_open", lambda *a, **k: True)


def test_netbird_check_needs_connected_then_tcp_then_select_1(cfg, redactor, tcp_up):
    conn = FakeConn()
    result = make_checks(cfg, redactor, conn=conn).check_netbird()
    assert result.ok and conn.queries == [("SELECT 1", None)]


@pytest.mark.parametrize("stdout,returncode", [("Management: Disconnected", 0), ("", 1)])
def test_netbird_not_connected_is_red_with_netbird_code(cfg, redactor, tcp_up, stdout, returncode):
    runner = lambda cmd, **k: SimpleNamespace(returncode=returncode, stdout=stdout)
    result = make_checks(cfg, redactor, runner=runner).check_netbird()
    assert not result.ok and result.code == "NETBIRD_DOWN"


def test_missing_netbird_binary_is_red(cfg, redactor, tcp_up):
    def runner(cmd, **k):
        raise FileNotFoundError("netbird")
    assert make_checks(cfg, redactor, runner=runner).check_netbird().code == "NETBIRD_DOWN"


def test_netbird_off_still_checks_tcp_and_select_1(cfg, redactor, tcp_up):
    from dataclasses import replace
    cfg = replace(cfg, netbird_check=False)
    def runner(cmd, **k):
        raise AssertionError("netbird must not be called when the check is off")
    conn = FakeConn()
    result = make_checks(cfg, redactor, runner=runner, conn=conn).check_netbird()
    assert result.ok and "not required; DB reachability checked directly" in result.detail
    assert conn.queries == [("SELECT 1", None)]


def test_db_tcp_failure_and_login_failure_are_db_unreachable(cfg, redactor, monkeypatch):
    def refuse(*a, **k):
        raise OSError("refused")
    monkeypatch.setattr(checks_module, "tcp_open", refuse)
    assert make_checks(cfg, redactor).check_netbird().code == "DB_UNREACHABLE"
    monkeypatch.setattr(checks_module, "tcp_open", lambda *a, **k: True)
    assert make_checks(cfg, redactor, conn=FakeConn(fail=True)).check_netbird().code == "DB_UNREACHABLE"


def test_select_1_uses_the_status_url_when_given(cfg, redactor, tcp_up):
    from dataclasses import replace
    urls = []
    cfg = replace(cfg, status_db_url="postgresql://reader:readonlypw@db/market")
    checks = Checks(cfg, SimpleNamespace(list_sessions=lambda: {}), redactor, runner=ok_netbird,
                    psycopg_module=SimpleNamespace(connect=lambda url, **k: urls.append(url) or FakeConn()))
    checks.check_netbird()
    assert urls == ["postgresql://reader:readonlypw@db/market"]


def test_tws_probe_uses_the_probe_client_id_never_the_ingestion_one(cfg, redactor, tcp_up):
    checks = make_checks(cfg, redactor)
    result = checks.check_tws()
    assert result.ok
    probe = FakeProbe.instances[0]
    assert probe.connect_args == ("127.0.0.1", 7497, 9242, 8.0)
    assert probe.connect_args[2] != cfg.tws_client_id == 9241
    assert probe.closed


def test_tws_probe_failure_is_red_with_tws_code(cfg, redactor, tcp_up):
    result = make_checks(cfg, redactor, probe_fail=True).check_tws()
    assert not result.ok and result.code == "TWS_UNAVAILABLE" and FakeProbe.instances[0].closed


def test_tws_port_closed_is_red_without_probing(cfg, redactor, monkeypatch):
    def refuse(*a, **k):
        raise OSError("refused")
    monkeypatch.setattr(checks_module, "tcp_open", refuse)
    checks = make_checks(cfg, redactor)
    assert checks.check_tws().code == "TWS_UNAVAILABLE" and FakeProbe.instances == []


def test_tws_probe_runs_at_most_once_a_minute_but_tcp_every_time(cfg, redactor, tcp_up, monkeypatch):
    checks = make_checks(cfg, redactor)
    clock = {"t": 1000.0}
    monkeypatch.setattr(checks_module.time, "monotonic", lambda: clock["t"])
    checks.check_tws()
    clock["t"] += 10
    checks.check_tws()
    assert len(FakeProbe.instances) == 1
    clock["t"] += 51
    checks.check_tws()
    assert len(FakeProbe.instances) == 2


def test_tws_probe_is_skipped_while_a_run_is_active(cfg, redactor, tcp_up):
    checks = make_checks(cfg, redactor)
    checks.run_active = True
    result = checks.check_tws()
    assert result.ok and result.detail == "in use by run" and FakeProbe.instances == []


def test_preflight_probe_still_runs_during_the_claim_window(cfg, redactor, tcp_up):
    checks = make_checks(cfg, redactor)
    checks.run_active = True  # set at claim time; the fresh preflight must still really probe
    assert checks.fresh_tws().ok and len(FakeProbe.instances) == 1


def test_disk_check_uses_the_scratch_volume(cfg, redactor, monkeypatch):
    checks = make_checks(cfg, redactor)
    monkeypatch.setattr(checks_module.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(5 * 1024 ** 3)))
    assert checks.check_disk().ok
    monkeypatch.setattr(checks_module.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(1 * 1024 ** 3)))
    result = checks.check_disk()
    assert not result.ok and result.code == "DISK_SPACE" and "needed" in result.detail


def test_dropbox_check_lists_only_and_caches_the_dates(cfg, redactor, monkeypatch):
    sessions = {date(2026, 10, 7): {}, date(2026, 10, 8): {}, date(2026, 10, 9): {}}
    monkeypatch.setattr(checks_module, "calculation_profile", lambda: "PROFILE")
    conn = FakeConn(row=date(2026, 10, 7))
    checks = make_checks(cfg, redactor, conn=conn, lister=SimpleNamespace(list_sessions=lambda: sessions))
    result = checks.check_dropbox()
    assert result.ok and checks.pending_dates == ["2026-10-08", "2026-10-09"]
    assert checks.latest_db_date == date(2026, 10, 7) and checks.dropbox_newest_date == date(2026, 10, 9)
    assert conn.queries == [(LATEST_SESSION_SQL, ("PROFILE",))]


def test_dropbox_failure_is_red_with_dropbox_code(cfg, redactor):
    def boom():
        raise RuntimeError(f"HTTP 401 for {DB_URL}")
    result = make_checks(cfg, redactor, lister=SimpleNamespace(list_sessions=boom)).check_dropbox()
    assert not result.ok and result.code == "DROPBOX_FAILED"
    payload = result.to_payload(redactor)
    assert "s3cretpw" not in payload["detail"]


def test_snapshot_marks_unchecked_and_stale_checks_red(cfg, redactor, tcp_up):
    checks = make_checks(cfg, redactor)
    assert all(not v["ok"] for v in checks.snapshot().values())
    checks.run_all_fresh()
    assert checks.snapshot()["disk"]["ok"] is True


def test_latest_date_sql_is_identical_to_the_package_query():
    from nfo_pipeline import service
    source = inspect.getsource(service.latest_db_session)
    package_sql = re.search(r'"(SELECT max\(session_date\).*?)"', source).group(1)
    assert LATEST_SESSION_SQL == package_sql
    assert "state='COMPLETE'" in LATEST_SESSION_SQL and "calculation_profile=%s" in LATEST_SESSION_SQL
    runner_source = (Path(service.__file__).parent / "runner.py").read_text(encoding="utf-8")
    assert re.search(r'^CALCULATION_PROFILE = "', runner_source, re.M)


def test_ensure_schema_is_never_reachable_from_the_status_path():
    from ingestion_runner import checks, service_loop
    for module in (checks, service_loop):
        assert "ensure_schema" not in inspect.getsource(module).replace("`ensure_schema`", "")
    assert "nfo_pipeline.schema" not in inspect.getsource(checks)
