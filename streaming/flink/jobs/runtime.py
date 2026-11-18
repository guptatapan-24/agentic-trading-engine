import logging
import os
from pyflink.common import SimpleStringSchema
from pyflink.datastream import StreamExecutionEnvironment
from pyflink.datastream.connectors.kafka import (
    KafkaOffsetResetStrategy,
    KafkaOffsetsInitializer,
    KafkaSink,
    KafkaSource,
)
from pyflink.datastream.connectors.kafka import KafkaRecordSerializationSchema

from jobs.identity import starting_offset_policy
from jobs.python_worker import ARCHIVE_MODE, WorkerPythonConfig, safe_path_for_log


LOGGER = logging.getLogger("pyflink-job-runtime")


def configure_worker_python(env, job_name, environ=None):
    """Embed and select the worker-side Python runtime for a submitted graph."""
    config = WorkerPythonConfig.from_environment(environ)
    config.validate()
    if config.runtime_mode == ARCHIVE_MODE:
        env.add_python_archive(str(config.archive_path), config.archive_target)
    env.set_python_executable(config.executable)
    LOGGER.info(
        "Configured worker Python for job '%s': mode=%s executable=%s "
        "archive_configured=%s archive_target=%s",
        job_name,
        config.runtime_mode,
        safe_path_for_log(config.executable),
        config.archive_configured,
        safe_path_for_log(config.archive_target)
        if config.archive_configured
        else None,
    )
    return config


def _offset_initializer(policy):
    if policy == "earliest":
        return KafkaOffsetsInitializer.earliest()
    if policy == "latest":
        return KafkaOffsetsInitializer.latest()
    return KafkaOffsetsInitializer.committed_offsets(KafkaOffsetResetStrategy.LATEST)


def checkpoint_settings(environ=None):
    """Job-level checkpoint and restart settings, from the environment.

    * A few failed checkpoints are tolerated (Flink's default is zero: one
      failed save restarts the whole job and replays from the last good one).
    * Restarts back off exponentially instead of looping every few seconds.
    * When ``FLINK_CHECKPOINT_DIR`` is set (a folder mounted into both the
      JobManager and the TaskManager), checkpoints are written there and kept
      on cancellation, so a resubmission resumes from the latest one instead of
      starting empty. Unset, checkpoints stay in JobManager memory as before.
    """
    environ = os.environ if environ is None else environ
    settings = {
        "interval_ms": int(environ.get("FLINK_CHECKPOINT_INTERVAL_MS", "30000")),
        "timeout_ms": int(environ.get("FLINK_CHECKPOINT_TIMEOUT_MS", "120000")),
        "tolerable_failures": int(environ.get("FLINK_TOLERABLE_CHECKPOINT_FAILURES", "3")),
        "checkpoint_dir": str(environ.get("FLINK_CHECKPOINT_DIR", "") or "").strip() or None,
        "configuration": {
            # Records handed to the Python worker per bundle. Flink's default
            # (100000) lets a catch-up burst -- every restart replays the
            # registry topics from the earliest offset -- pile up in the Beam
            # gRPC buffers, which live in the TaskManager's small direct-memory
            # pool. On 18 Nov that ran out ("OutOfMemoryError: Direct buffer
            # memory") and the job restart-looped. Small bundles cap that.
            "python.fn-execution.bundle.size": environ.get("FLINK_PYTHON_BUNDLE_SIZE", "1000"),
            "python.fn-execution.bundle.time": environ.get("FLINK_PYTHON_BUNDLE_TIME_MS", "1000"),
            "restart-strategy.type": "exponential-delay",
            "restart-strategy.exponential-delay.initial-backoff": environ.get(
                "FLINK_RESTART_INITIAL_BACKOFF", "10s"),
            "restart-strategy.exponential-delay.max-backoff": environ.get(
                "FLINK_RESTART_MAX_BACKOFF", "5min"),
            "restart-strategy.exponential-delay.backoff-multiplier": "2.0",
            "restart-strategy.exponential-delay.reset-backoff-threshold": "1h",
            "restart-strategy.exponential-delay.jitter-factor": "0.1",
        },
    }
    if settings["checkpoint_dir"] and not settings["checkpoint_dir"].startswith(("file:/", "s3:", "hdfs:")):
        settings["checkpoint_dir"] = "file://" + settings["checkpoint_dir"]
    return settings


def environment(job_name):
    from pyflink.common import Configuration
    from pyflink.datastream import ExternalizedCheckpointCleanup

    env = StreamExecutionEnvironment.get_execution_environment()
    configure_worker_python(env, job_name)
    settings = checkpoint_settings()
    configuration = Configuration()
    for key, value in settings["configuration"].items():
        configuration.set_string(key, value)
    env.configure(configuration)
    env.enable_checkpointing(settings["interval_ms"])
    checkpoints = env.get_checkpoint_config()
    checkpoints.set_checkpoint_timeout(settings["timeout_ms"])
    checkpoints.set_tolerable_checkpoint_failure_number(settings["tolerable_failures"])
    if settings["checkpoint_dir"]:
        checkpoints.set_checkpoint_storage_dir(settings["checkpoint_dir"])
        # set_externalized_checkpoint_retention is broken in PyFlink 1.20.1
        # (it names a JVM class that does not exist); the cleanup variant
        # sets the same retention.
        checkpoints.set_externalized_checkpoint_cleanup(
            ExternalizedCheckpointCleanup.RETAIN_ON_CANCELLATION)
    LOGGER.info(
        "Checkpoints for job '%s': interval=%sms tolerable_failures=%s storage=%s",
        job_name, settings["interval_ms"], settings["tolerable_failures"],
        settings["checkpoint_dir"] or "jobmanager-memory",
    )
    env.set_parallelism(int(os.getenv("FLINK_PARALLELISM", "1")))
    return env


def kafka_fetch_properties(environ=None):
    """Upper bounds on one Kafka fetch, per source.

    The job has eight Kafka sources, each with its own fetcher thread. The JDK
    keeps a per-thread direct buffer as large as the biggest socket read, and
    the client default allows a 50MB fetch, so a backlog makes every fetcher
    pin tens of MB of the TaskManager's direct memory. These caps keep a fetch
    at most ~1MB; steady-state traffic is far below that.
    """
    environ = os.environ if environ is None else environ
    return {
        "fetch.max.bytes": str(environ.get("FLINK_KAFKA_FETCH_MAX_BYTES", "1048576")),
        "max.partition.fetch.bytes": str(environ.get("FLINK_KAFKA_MAX_PARTITION_FETCH_BYTES", "262144")),
    }


def source(env, topic, group, starting_offsets=None):
    policy = starting_offset_policy(group, starting_offsets, os.environ)
    builder = KafkaSource.builder().set_bootstrap_servers(
        os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")).set_topics(topic).set_group_id(group).set_starting_offsets(
        _offset_initializer(policy)).set_value_only_deserializer(SimpleStringSchema())
    for key, value in kafka_fetch_properties().items():
        builder = builder.set_property(key, value)
    return env.from_source(builder.build(),
        __import__("pyflink.common", fromlist=["WatermarkStrategy"]).WatermarkStrategy.no_watermarks(), group + "-source").uid(group + "-source-v1")


def sink(stream, topic, uid):
    target = KafkaSink.builder().set_bootstrap_servers(os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")).set_record_serializer(
        KafkaRecordSerializationSchema.builder().set_topic(topic).set_value_serialization_schema(SimpleStringSchema()).build()).build()
    stream.sink_to(target).uid(uid)
