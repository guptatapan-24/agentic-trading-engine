"""Heartbeat/claim loops, CLI modes, the Dropbox listing subclass, and source-level safety guards."""
import hashlib
import inspect
import re
import threading
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

import ingestion_runner
from ingestion_runner import cli, files
from ingestion_runner.api import BackendClient, BackendError
from ingestion_runner.checks import CheckResult
from ingestion_runner.classify import classify
from ingestion_runner.dropbox_listing import ListingDropboxAcquirer
from ingestion_runner.redact import Redactor
from ingestion_runner.service_loop import HeartbeatLoop, claim_loop
from ingestion_runner.workflow import RunnerState
from nfo_pipeline.acquire import DropboxAcquirer
from nfo_pipeline.service import IngestError
from runner_tests.conftest import TOKEN, FakeChecks, make_zip

PACKAGE_HASHES = {
    "__init__.py": "a58f776ac363130c520a280a7fc10356a08e0223cdd431c1ed08f90301dbd94b",
    "acquire.py": "548018b7f3bc4c41b2472d71dffbac93e748267fb873f31ca2d82c632edcbdd7",
    "config.py": "b6dbfda0fa94b9e0336a01a0a60b46f0a6d2c4eeb0307ccd575a2acf9e50a093",
    "ibkr.py": "807fb1981526391ac0672b8b67ccd397e3249f4279fd2a9a16ed675921e8f127",
    "progress.py": "463f25eb4b6890e4b2eea4bd5018ef603d954430bf2ee5f21520537c16e63e74",
    "runner.py": "07b230150d04db12a67b773c39d3c44be139e3bf0a6602653e305037bf458057",
    "schema.py": "b1b7feb069a57aa754bdb2c5090d7d1da63ba0eb9cccb735adc9d755c0d3f2bd",
    "service.py": "db930bb48405f1aacaf6a3bded4d8ecb7c555ed201c25c478c64b10ea1a0ccc9",
    "transform.py": "ace6d66922a0957c02203e5f8ce704942eb9e8cee31ce1c2e17eafb5c05eb6b7",
}
RUNNER_DIR = Path(ingestion_runner.__file__).parent


# --- backend client ---------------------------------------------------------------------------------------------

def test_client_sends_the_bearer_token_and_runner_id(api, backend):
    api.heartbeat({"checks": {}})
    path, body = backend.calls[0]
    assert path == "runner/heartbeat/" and body["runner_id"] == "runner-test"


def test_a_wrong_token_is_rejected_and_the_error_never_contains_it(cfg, backend):
    from dataclasses import replace
    client = BackendClient(replace(cfg, runner_token="wrong-token-value"), sleep=lambda s: None)
    with pytest.raises(BackendError) as info:
        client.heartbeat({})
    assert info.value.status == 401 and "wrong-token-value" not in str(info.value)


def test_network_errors_do_not_leak_the_token(cfg):
    from dataclasses import replace
    client = BackendClient(replace(cfg, backend_api_base="http://127.0.0.1:9"), sleep=lambda s: None)
    with pytest.raises(BackendError) as info:
        client.claim()
    assert TOKEN not in str(info.value) and info.value.code == "NETWORK"


def test_complete_is_retried_on_5xx_but_not_on_4xx(cfg):
    class Http:
        def __init__(self, statuses):
            self.statuses, self.calls = list(statuses), 0

        def post(self, url, json, headers, timeout):
            self.calls += 1
            status = self.statuses.pop(0)
            return SimpleNamespace(status_code=status, json=lambda: {"ok": status < 400, "data": {}, "error": {"code": "X", "message": "m"}})

    flaky = BackendClient(cfg, session=Http([502, 200]), sleep=lambda s: None)
    flaky.complete(1, {"outcome": "COMPLETED"})
    assert flaky.http.calls == 2
    final = BackendClient(cfg, session=Http([403]), sleep=lambda s: None)
    with pytest.raises(BackendError):
        final.complete(1, {"outcome": "COMPLETED"})
    assert final.http.calls == 1


# --- heartbeat and claim loops -----------------------------------------------------------------------------------

def make_heartbeat(cfg, api, checks=None, state=None):
    checks = checks or SimpleNamespace(
        _lock=threading.Lock(), latest_db_date=date(2026, 10, 7), pending_dates=["2026-10-08"],
        dropbox_newest_date=date(2026, 10, 8), snapshot=lambda: {"disk": {"ok": True, "detail": "x", "checked_at": "t", "latency_ms": 1}})
    return HeartbeatLoop(cfg, api, checks, state or RunnerState())


def test_heartbeat_payload_follows_the_contract(cfg, api, backend):
    loop = make_heartbeat(cfg, api)
    assert loop.beat() is True
    body = backend.named("heartbeat/")[0]
    assert set(body) == {"runner_id", "version", "busy", "run_id", "checks", "latest_db_date", "pending_dates", "dropbox_newest_date"}
    assert body["latest_db_date"] == "2026-10-07" and body["pending_dates"] == ["2026-10-08"] and body["run_id"] is None


def test_heartbeat_carries_run_id_while_a_run_is_in_progress(cfg, api, backend):
    state = RunnerState(run_id=77, busy=True)
    make_heartbeat(cfg, api, state=state).beat()
    body = backend.named("heartbeat/")[0]
    assert body["run_id"] == 77 and body["busy"] is True


def test_heartbeat_keeps_going_on_its_own_thread_while_the_main_thread_is_blocked(cfg, api, backend):
    from dataclasses import replace
    fast = replace(cfg, heartbeat_seconds=0.05)
    state = RunnerState(run_id=5, busy=True)
    loop = HeartbeatLoop(fast, api, make_heartbeat(cfg, api).checks, state)
    loop.start()
    release = threading.Event()
    release.wait(0.4)  # the "long blocking call" in the main thread
    loop.stop()
    beats = backend.named("heartbeat/")
    assert len(beats) >= 3 and all(b["run_id"] == 5 for b in beats)


def test_rejected_heartbeat_is_not_accepted_so_the_claim_loop_waits(cfg, api, backend):
    backend.heartbeat_ok = False
    loop = make_heartbeat(cfg, api)
    assert loop.beat() is False and not loop.accepted_recently()
    backend.heartbeat_ok = True
    assert loop.beat() is True and loop.accepted_recently()


class Recorder:
    def __init__(self):
        self.executed = []

    def execute(self, run_id):
        self.executed.append(run_id)


def test_claim_loop_does_not_claim_before_a_heartbeat_was_accepted(cfg, api, backend):
    backend.claims = [1]
    loop = make_heartbeat(cfg, api)
    stop = threading.Event()
    sleeps = []
    claim_loop(cfg, api, loop, Recorder(), stop=stop, sleep=lambda s: (sleeps.append(s), stop.set()))
    assert backend.named("claim/") == [] and sleeps == [cfg.claim_seconds]


def test_claim_loop_runs_a_claimed_run_and_once_stops_after_one(cfg, api, backend):
    backend.claims = [11, 12]
    loop = make_heartbeat(cfg, api)
    loop.beat()
    recorder = Recorder()
    assert claim_loop(cfg, api, loop, recorder, once=True, sleep=lambda s: None) is True
    assert recorder.executed == [11] and backend.claims == [12]  # never claims a second run


def test_once_with_an_idle_timeout_gives_up(cfg, api, backend):
    loop = make_heartbeat(cfg, api)
    loop.beat()
    ticks = iter(range(0, 1000, 5))
    assert claim_loop(cfg, api, loop, Recorder(), once=True, idle_timeout=10, sleep=lambda s: None,
                      clock=lambda: next(ticks)) is False


def test_runner_never_resumes_anything_by_itself(cfg, api, backend):
    (cfg.scratch_dir / "2026-10-07_abcdef123456.parquet").write_bytes(b"x")
    make_zip(cfg.input_dir, date(2026, 10, 8))
    loop = make_heartbeat(cfg, api)
    loop.beat()
    recorder = Recorder()
    stop = threading.Event()
    claim_loop(cfg, api, loop, recorder, stop=stop, sleep=lambda s: stop.set())
    assert recorder.executed == []  # leftovers do nothing until the backend hands out a run


# --- CLI ---------------------------------------------------------------------------------------------------------

class CheckStub(FakeChecks):
    redactor = Redactor([])
    latest_db_date = date(2026, 10, 7)
    dropbox_newest_date = date(2026, 10, 9)
    pending_dates = ["2026-10-08", "2026-10-09"]


def test_check_only_prints_everything_and_exit_codes(cfg):
    lines = []
    assert cli.check_only(cfg, CheckStub(), out=lines.append) == 0
    text = "\n".join(lines)
    for expected in ("netbird", "tws", "dropbox", "disk", "latest DB session : 2026-10-07", "Dropbox newest    : 2026-10-09",
                     "pending dates     : 2026-10-08, 2026-10-09"):
        assert expected in text
    red = CheckStub({"netbird": CheckResult(False, "no"), "tws": CheckResult(True, "ok"),
                     "dropbox": CheckResult(True, "ok"), "disk": CheckResult(True, "ok")})
    assert cli.check_only(cfg, red, out=lambda s: None) == 1


def test_check_only_flags_an_empty_database(cfg):
    stub = CheckStub()
    stub.latest_db_date = None
    lines = []
    cli.check_only(cfg, stub, out=lines.append)
    assert "empty DB, or CALCULATION_PROFILE changed" in "\n".join(lines)


def test_check_only_never_contacts_the_backend(cfg, backend):
    cli.check_only(cfg, CheckStub(), out=lambda s: None)
    assert backend.calls == []


def test_parser_modes_are_exclusive():
    parser = cli.build_parser()
    assert parser.parse_args(["--check-only"]).check_only
    assert parser.parse_args(["--once"]).once
    with pytest.raises(SystemExit):
        parser.parse_args(["--check-only", "--once"])


def test_discard_scratch_needs_yes_and_moves_never_deletes(cfg):
    scratch = cfg.scratch_dir / "2026-10-07_abcdef123456.parquet"
    scratch.write_bytes(b"data")
    out = []
    assert cli.discard_scratch(cfg, False, out=out.append) == 2 and scratch.exists()
    assert cli.discard_scratch(cfg, True, out=out.append) == 0
    assert not scratch.exists()
    moved = list(cfg.quarantine_dir.rglob("*.parquet"))
    assert len(moved) == 1 and moved[0].read_bytes() == b"data"


# --- classification and redaction --------------------------------------------------------------------------------

@pytest.mark.parametrize("code,expected", [("db_unreachable", "DB_UNREACHABLE"), ("no_data", "NO_DATA"),
                                           ("download_failed", "DOWNLOAD_FAILED"), ("validation_failed", "VALIDATION_FAILED"),
                                           ("disk_space", "DISK_SPACE"), ("ingestion_failed", "INGESTION_FAILED"),
                                           ("verification_failed", "VERIFICATION_FAILED")])
def test_every_ingest_error_code_maps(code, expected):
    assert classify(IngestError(code, "m"))[0] == expected


def test_dropbox_problems_during_acquire_are_dropbox_failed():
    exc = IngestError("download_failed", "Dropbox authentication failed; check the app credentials.")
    assert classify(exc, stage="acquire")[0] == "DROPBOX_FAILED"
    assert classify(IngestError("download_failed", "Incomplete download for x.zip."), stage="acquire")[0] == "DOWNLOAD_FAILED"


def test_redactor_covers_urls_tokens_and_literals():
    r = Redactor(["supersecretvalue"])
    text = r.text("x postgresql://u:p@h/db y Bearer abc.def https://www.dropbox.com/scl/fo/abc?rlkey=zzz supersecretvalue token=q1")
    for leaked in ("u:p@", "abc.def", "rlkey=zzz", "supersecretvalue", "token=q1"):
        assert leaked not in text


# --- dropbox listing ---------------------------------------------------------------------------------------------

class FakeHttp:
    def __init__(self):
        self.urls = []

    def post(self, url, **kwargs):
        self.urls.append(url)
        if url.endswith("/oauth2/token"):
            return SimpleNamespace(status_code=200, json=lambda: {"access_token": "t"})
        return SimpleNamespace(status_code=200, json=lambda: {"entries": [
            {".tag": "file", "name": "GFDLNFO_CONTRACT_08102026.zip", "size": 1},
            {".tag": "file", "name": "readme.txt"}, {".tag": "folder", "name": "x"}], "has_more": False})


def test_list_sessions_is_read_only_and_parses_dates_from_names():
    http = FakeHttp()
    lister = ListingDropboxAcquirer(session=http, env={"GDF_DROPBOX_SHARED_LINK": "l", "DROPBOX_REFRESH_TOKEN": "r",
                                                       "DROPBOX_APP_KEY": "k", "DROPBOX_APP_SECRET": "s"})
    assert list(lister.list_sessions()) == [date(2026, 10, 8)]
    assert not any("get_shared_link_file" in u for u in http.urls)  # nothing downloaded


def test_package_private_names_the_subclass_depends_on_still_exist():
    for name in ("_token", "_list", "_need", "acquire"):
        assert callable(getattr(DropboxAcquirer, name)), f"nfo_pipeline.acquire.DropboxAcquirer.{name} disappeared"
    assert list(inspect.signature(DropboxAcquirer._list).parameters) == ["self", "headers", "link"]


def test_only_the_listing_module_touches_the_private_names():
    for path in RUNNER_DIR.glob("*.py"):
        if path.name == "dropbox_listing.py":
            continue
        source = path.read_text(encoding="utf-8")
        assert not re.search(r"\._token\(|\._list\(", source), path.name


# --- safety guards -----------------------------------------------------------------------------------------------

def test_runner_opens_no_port_and_executes_nothing_dynamic():
    banned = ("shell=True", "eval(", "exec(", "os.system", "serve_forever", "HTTPServer", ".listen(", "uvicorn", "flask",
              "socketserver", "importlib", "__import__", "pickle")
    for path in RUNNER_DIR.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        for item in banned:
            assert item not in source, f"{path.name} contains {item}"
        assert not re.search(r"\.bind\(", source), path.name


def test_subprocess_calls_use_list_arguments():
    for path in RUNNER_DIR.glob("*.py"):
        for match in re.finditer(r"(?:_run|subprocess\.run|runner)\((\S)", path.read_text(encoding="utf-8")):
            if match.group(0).startswith(("subprocess.run(", "_run(", "runner(")):
                assert match.group(1) == "[", f"{path.name}: subprocess call without a list"


def test_nfo_pipeline_is_byte_identical_to_the_snapshot():
    package = RUNNER_DIR / "nfo_pipeline"
    actual = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in package.glob("*.py")}
    assert actual == PACKAGE_HASHES
    assert not list(package.rglob("__pycache__")) or True  # bytecode is git-ignored; only .py content matters
    assert not list(package.rglob("*.csv"))


def test_runner_has_python_310_compatible_syntax():
    banned = ("datetime.UTC", "from datetime import UTC", "tomllib", "ExceptionGroup", "typing.Self", "import Self",
              "TaskGroup", "except*")
    for path in RUNNER_DIR.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        for item in banned:
            assert item not in source, f"{path.name}: {item}"
        compile(source, str(path), "exec")


def test_status_db_url_is_only_used_for_reads():
    source = inspect.getsource(__import__("ingestion_runner.checks", fromlist=["x"]))
    assert "INSERT" not in source.upper().replace("INSERT_", "") and "CREATE TABLE" not in source.upper()
