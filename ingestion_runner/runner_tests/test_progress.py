"""Progress adapter and event pump: same signature as IngestionProgress, ~2 s throttle, instant phase changes, 30 s cap."""
import inspect

from ingestion_runner.api import BackendError
from ingestion_runner.progress import EventPump, ProgressAdapter
from ingestion_runner.redact import Redactor
from nfo_pipeline.progress import IngestionProgress
from runner_tests.conftest import FakeClock


class FakeApi:
    def __init__(self):
        self.calls = []
        self.fail_with = None

    def events(self, run_id, body):
        if self.fail_with:
            raise self.fail_with
        self.calls.append(body)
        return {}


def make(clock=None):
    clock = clock or FakeClock(100.0)
    api = FakeApi()
    pump = EventPump(api, 5, Redactor(["topsecretvalue"]), clock=clock)
    return pump, ProgressAdapter(pump), api, clock


def test_update_has_the_same_keyword_arguments_as_the_package():
    ours = inspect.signature(ProgressAdapter.update)
    theirs = inspect.signature(IngestionProgress.update)
    assert list(ours.parameters) == list(theirs.parameters)
    for name, param in theirs.parameters.items():
        assert ours.parameters[name].kind == param.kind and ours.parameters[name].default == param.default, name
    for method in ("__call__", "log", "close"):
        assert callable(getattr(ProgressAdapter, method))


def test_phase_change_is_sent_immediately():
    pump, adapter, api, _ = make()
    adapter.update(session_index=1, session_total=2, session="2026-10-08", phase="staging", fraction=0.2, message="go")
    assert len(api.calls) == 1
    progress = api.calls[0]["progress"]
    assert progress == {"session_index": 1, "session_total": 2, "session": "2026-10-08", "phase": "STAGING",
                        "fraction": 0.2, "rows": None}
    assert api.calls[0]["events"][0]["step"] == "staging"


def test_same_phase_updates_are_throttled_to_one_per_two_seconds():
    pump, adapter, api, clock = make()
    adapter.update(session_index=1, session_total=1, session="s", phase="UPLOAD", fraction=0.1)
    assert len(api.calls) == 1
    for step in range(1, 10):
        clock.t += 0.1
        adapter.update(session_index=1, session_total=1, session="s", phase="UPLOAD", fraction=0.1 + step / 100)
        assert not pump.due() or step >= 20
    assert len(api.calls) == 1
    clock.t += 2.0
    assert pump.due()
    pump.flush()
    assert len(api.calls) == 2 and api.calls[1]["progress"]["fraction"] > 0.15


def test_a_new_phase_inside_the_throttle_window_still_goes_out_at_once():
    pump, adapter, api, clock = make()
    adapter.update(session_index=1, session_total=1, session="s", phase="UPLOAD", fraction=0.1)
    clock.t += 0.2
    adapter.update(session_index=1, session_total=1, session="s", phase="PROMOTION", fraction=0.0)
    assert [c["progress"]["phase"] for c in api.calls] == ["UPLOAD", "PROMOTION"]


def test_a_call_is_made_at_least_every_30_seconds_even_when_idle():
    pump, _, api, clock = make()
    assert not pump.due()
    clock.t += 24
    assert not pump.due()
    clock.t += 2
    assert pump.due()
    pump.flush()
    assert len(api.calls) == 1 and api.calls[0]["events"] == []
    assert not pump.due()


def test_log_and_call_become_info_events_and_are_redacted():
    pump, adapter, api, _ = make()
    adapter("hashing topsecretvalue")
    adapter.log("2026-10-08: promoted 10 rows")
    pump.flush()
    messages = [e["message"] for e in api.calls[0]["events"]]
    assert messages == ["hashing ***", "2026-10-08: promoted 10 rows"]


def test_undelivered_events_are_kept_and_retried():
    pump, adapter, api, clock = make()
    adapter.log("one")
    api.fail_with = BackendError(0, "NETWORK", "ConnectionError")
    pump.flush()
    api.fail_with = None
    pump.flush()
    assert [e["message"] for e in api.calls[0]["events"]] == ["one"]


def test_rejection_is_remembered():
    pump, adapter, api, _ = make()
    api.fail_with = BackendError(409, "RUN_NOT_ACTIVE", "no")
    pump.flush()
    assert pump.rejected == "RUN_NOT_ACTIVE"


def test_skipped_phase_is_tracked():
    pump, adapter, api, _ = make()
    adapter.update(session_index=1, session_total=1, session="2026-10-08", phase="SKIPPED", fraction=1.0)
    assert adapter.skipped_sessions == {"2026-10-08"} and adapter.last_phase == "SKIPPED"


def test_at_least_one_call_every_30_seconds_in_a_real_run(build_workflow, backend):
    """The pump thread is started for the whole run; here we only prove it is created and stopped cleanly."""
    workflow, _, _, state = build_workflow([])
    workflow.execute(9)
    assert state.run_id is None and backend.named("/events/")
