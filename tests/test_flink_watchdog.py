import json
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
from confluent_kafka import KafkaError
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.event_bus.models import StreamHealthMetric
from apps.event_bus.views import flink_jobs_healthy
from apps.execution.flink_watchdog import run_flink_watchdog, stale_jobs
from apps.market_streams.management.commands.consume_market_streams import superseded_quality


pytestmark = pytest.mark.django_db


def diagnostics(now, *, age=None, start_offset=3600, state="RUNNING"):
    return {
        "reachable": True,
        "summary": {"probable_cause": "CHECKPOINT_FAILURE"},
        "jobs": [{
            "name": "market-pipeline-v1", "job_id": "abc", "state": state, "required": True,
            "start_time": (now - timedelta(seconds=start_offset)).isoformat(),
            "checkpoint_age_seconds": age, "root_exception": "Exceeded checkpoint tolerable failure threshold.",
            "checkpoint_failure_reason": "Asynchronous task checkpoint failed.", "restart_count": 12,
            "failing_vertex": "Source: market-normalization-v2-source",
        }],
    }


def test_fresh_and_warming_jobs_are_not_stale():
    now = timezone.now()
    assert stale_jobs(diagnostics(now, age=40), now=now, stale_seconds=600) == []
    # No checkpoint yet, but started 2 minutes ago: still warming up.
    assert stale_jobs(diagnostics(now, age=None, start_offset=120), now=now, stale_seconds=600) == []
    assert stale_jobs(diagnostics(now, age=None, start_offset=900), now=now, stale_seconds=600)


def test_restart_loop_is_stale_after_the_limit_unless_a_running_copy_exists():
    now = timezone.now()
    # Restarting for 2 minutes since submission: give it time.
    assert stale_jobs(diagnostics(now, state="RESTARTING", start_offset=120), now=now, stale_seconds=600) == []
    looping = diagnostics(now, state="RESTARTING", start_offset=900)
    assert [job["name"] for job in stale_jobs(looping, now=now, stale_seconds=600)] == ["market-pipeline-v1"]
    # Old cancelled copies are ignored; a RUNNING copy of the same job means no restart loop.
    looping["jobs"].append({**looping["jobs"][0], "job_id": "old", "state": "CANCELED"})
    assert len(stale_jobs(looping, now=now, stale_seconds=600)) == 1
    looping["jobs"].append({**looping["jobs"][0], "job_id": "new", "state": "RUNNING", "checkpoint_age_seconds": 20})
    assert stale_jobs(looping, now=now, stale_seconds=600) == []


def test_stale_job_records_evidence_and_starts_one_repair_per_cooldown(capsys):
    now = timezone.now()
    started = []
    logs = [{"taskmanager": "tm-1", "log_tail": "java.lang.OutOfMemoryError: Java heap space"}]
    result = run_flink_watchdog(now=now, collect=lambda now: diagnostics(now, age=900),
                                fetch_logs=lambda: logs, start_repair=lambda: started.append(1) or 4242)
    assert result["repair"] == {"started": True, "pid": 4242}
    incident = StreamHealthMetric.objects.get(component="flink-watchdog", metric="last_incident").value
    assert incident["jobs"][0]["checkpoint_failure_reason"] == "Asynchronous task checkpoint failed."
    assert "OutOfMemoryError" in incident["taskmanager_logs"][0]["log_tail"]
    assert "OutOfMemoryError" in capsys.readouterr().out
    # Still stale a minute later: evidence refreshed, no second repair inside the cooldown.
    result = run_flink_watchdog(now=now + timedelta(minutes=1), collect=lambda now: diagnostics(now, age=960),
                                fetch_logs=lambda: logs, start_repair=lambda: started.append(1) or 4243)
    assert result["repair"] == {"started": False, "reason": "cooldown"}
    assert started == [1]


def test_healthy_job_clears_the_watchdog_state():
    now = timezone.now()
    run_flink_watchdog(now=now, collect=lambda now: diagnostics(now, age=900),
                       fetch_logs=lambda: [], start_repair=lambda: 1)
    assert run_flink_watchdog(now=now, collect=lambda now: diagnostics(now, age=20),
                              fetch_logs=lambda: [], start_repair=lambda: 1) == {"status": "HEALTHY"}
    state = StreamHealthMetric.objects.get(component="flink-watchdog", metric="checkpoints")
    assert state.status == "HEALTHY" and state.value["stale_jobs"] == []


@override_settings(FLINK_WATCHDOG_AUTO_REPAIR=False)
def test_auto_repair_can_be_switched_off():
    now = timezone.now()
    result = run_flink_watchdog(now=now, collect=lambda now: diagnostics(now, age=900),
                                fetch_logs=lambda: [], start_repair=lambda: pytest.fail("must not repair"))
    assert result["repair"] == {"started": False, "reason": "auto repair disabled"}


def test_canceled_history_rows_do_not_mark_flink_degraded():
    jobs = [{"name": "market-pipeline-v1", "state": "CANCELED"}, {"name": "market-pipeline-v1", "state": "RUNNING"}]
    assert flink_jobs_healthy(jobs)
    assert not flink_jobs_healthy([{"name": "market-pipeline-v1", "state": "CANCELED"}])
    assert not flink_jobs_healthy(jobs + [{"name": "market-pipeline-v1", "state": "RESTARTING"}])


class Message:
    def __init__(self, offset, topic, payload):
        self._offset, self._topic = offset, topic
        self.payload = json.dumps({"event_id": f"00000000-0000-0000-0000-{offset:012d}", "payload": payload}).encode()

    def value(self): return self.payload
    def error(self): return None
    def topic(self): return self._topic
    def partition(self): return 0
    def offset(self): return self._offset


def quality(offset, instrument_id, status="FRESH"):
    return Message(offset, "market.quality.v1", {"instrument_id": instrument_id, "status": status,
                                                  "processing_mode": "LIVE"})


def test_only_the_newest_quality_per_instrument_is_applied_and_bars_never_skipped():
    batch = [quality(1, 7), Message(2, "market.bars.v1", {"instrument_id": 7}), quality(3, 8), quality(4, 7, "STALE"),
             quality(5, 8)]
    skipped = superseded_quality(batch)
    assert skipped == {id(batch[0]), id(batch[2])}


class QueuedConsumer:
    def __init__(self, messages):
        self.messages = list(messages)
        self.commits = []

    def subscribe(self, topics): pass
    def poll(self, timeout):
        if not self.messages:
            if timeout == 0:
                return None  # like Kafka: a non-blocking poll on an empty queue
            raise KeyboardInterrupt  # end the test at the next blocking poll
        return self.messages.pop(0)
    def commit(self, **kwargs): self.commits.append(kwargs["message"].offset())
    def close(self): pass


@override_settings(KAFKA_ENABLED=True)
def test_consumer_applies_newest_quality_in_order_and_commits_past_skipped(monkeypatch):
    messages = [quality(10, 7), quality(11, 7), Message(12, "market.bars.v1", {"instrument_id": 7}), quality(13, 7)]
    fake = QueuedConsumer(messages)
    monkeypatch.setitem(sys.modules, "confluent_kafka",
                        SimpleNamespace(Consumer=lambda _configuration: fake, KafkaError=KafkaError))
    applied = []
    monkeypatch.setattr("apps.market_streams.management.commands.consume_market_streams.consume_market_event",
                        lambda _name, envelope: applied.append(envelope["event_id"][-2:]))
    with pytest.raises(KeyboardInterrupt):
        call_command("consume_market_streams")
    assert applied == ["12", "13"]
    assert fake.commits == [12, 13]


def load_runtime(monkeypatch):
    import importlib
    import types
    from pathlib import Path

    common = types.ModuleType("pyflink.common")
    common.SimpleStringSchema = object
    datastream = types.ModuleType("pyflink.datastream")
    datastream.StreamExecutionEnvironment = object
    kafka = types.ModuleType("pyflink.datastream.connectors.kafka")
    for name in ("KafkaOffsetResetStrategy", "KafkaOffsetsInitializer", "KafkaSink", "KafkaSource",
                 "KafkaRecordSerializationSchema"):
        setattr(kafka, name, object)
    monkeypatch.setitem(sys.modules, "pyflink", types.ModuleType("pyflink"))
    monkeypatch.setitem(sys.modules, "pyflink.common", common)
    monkeypatch.setitem(sys.modules, "pyflink.datastream", datastream)
    monkeypatch.setitem(sys.modules, "pyflink.datastream.connectors", types.ModuleType("pyflink.datastream.connectors"))
    monkeypatch.setitem(sys.modules, "pyflink.datastream.connectors.kafka", kafka)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "streaming" / "flink"))
    sys.modules.pop("jobs.runtime", None)
    return importlib.import_module("jobs.runtime")


def test_checkpoint_settings_default_to_memory_and_tolerate_failures(monkeypatch):
    runtime = load_runtime(monkeypatch)
    settings = runtime.checkpoint_settings({})
    assert settings["checkpoint_dir"] is None
    assert settings["tolerable_failures"] == 3
    assert settings["configuration"]["restart-strategy.type"] == "exponential-delay"
    assert settings["configuration"]["restart-strategy.exponential-delay.max-backoff"] == "5min"
    # Small Python bundles: the 100000-record default exhausted direct memory on 18 Nov.
    assert settings["configuration"]["python.fn-execution.bundle.size"] == "1000"
    assert runtime.checkpoint_settings({"FLINK_PYTHON_BUNDLE_SIZE": "500"})["configuration"][
        "python.fn-execution.bundle.size"] == "500"
    assert runtime.kafka_fetch_properties({}) == {
        "fetch.max.bytes": "1048576", "max.partition.fetch.bytes": "262144"}
    durable = runtime.checkpoint_settings({"FLINK_CHECKPOINT_DIR": "/flink-checkpoints"})
    assert durable["checkpoint_dir"] == "file:///flink-checkpoints"
