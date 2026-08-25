#!/bin/sh
set -eu

export PORT="${PORT:-8000}"
export FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-*}"
export RESEARCH_MAX_PARALLEL_DATA_TASKS="${RESEARCH_MAX_PARALLEL_DATA_TASKS:-8}"
export RESEARCH_MAX_PARALLEL_BACKTEST_TASKS="${RESEARCH_MAX_PARALLEL_BACKTEST_TASKS:-8}"

echo "Checking PostgreSQL connectivity..."
python scripts/ensure_database.py

echo "Running Django migrations..."
python manage.py migrate --noinput

cleanup_database_on_start="$(python -c 'import os; from dotenv import load_dotenv; load_dotenv("/app/.env", override=False); print(os.getenv("CLEANUP_DATABASE_ON_START", "false").strip().lower())')"
echo "CLEANUP_DATABASE_ON_START=${cleanup_database_on_start}"
if [ "${cleanup_database_on_start}" = "true" ]; then
  echo "CLEANUP_DATABASE_ON_START=true: canceling required Flink jobs before cleanup..."
  python -u scripts/ensure_flink_jobs.py --cancel-required
  echo "CLEANUP_DATABASE_ON_START=true: flushing existing required Kafka topic records..."
  python -u scripts/ensure_kafka_topics.py --flush-existing
  echo "CLEANUP_DATABASE_ON_START=true: deleting all database rows..."
  python manage.py flush --noinput
  echo "Re-seeding built-in strategy definitions and default policies..."
  python manage.py shell -c 'from importlib import import_module; from django.apps import apps; import_module("apps.strategies.migrations.0002_orderpolicy_strategydefinition_strategyriskpolicy_and_more").seed_plugins(apps, None)'
  echo "Database and streaming-state reset completed; the next Backend restart will repeat this cleanup while CLEANUP_DATABASE_ON_START=true."
fi

echo "Checking required Kafka topics..."
python scripts/ensure_kafka_topics.py

echo "Checking required Flink jobs..."
if python -u scripts/ensure_flink_jobs.py; then
  echo "Flink job bootstrap finished."
else
  bootstrap_status=$?
  echo "Flink job bootstrap failed with status ${bootstrap_status}; continuing so Backend diagnostics remain available." >&2
fi

echo "Starting Backend services..."
exec supervisord -c /app/supervisord.conf
