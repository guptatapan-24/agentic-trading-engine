#!/bin/sh
set -eu
umask 077

python /app/runtime_config.py
export FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-*}"
export GATEWAY_DB_PATH="${GATEWAY_DB_PATH:-/data/finflock.sqlite3}"
export FINFLOCK_CACHE_DIR="${FINFLOCK_CACHE_DIR:-/data/kite}"

if [ "${1:-}" = "--validate-only" ]; then
  exit 0
fi

mkdir -p /data "$FINFLOCK_CACHE_DIR"
chown -R finflock:finflock /data

envsubst '${PORT}' < /app/nginx.conf.template > /etc/nginx/nginx.conf
# Waits for the PostgreSQL database (no-op without FINFLOCK_POSTGRES_HOST), then migrates. Nothing is created
# but this session's own prefixed tables: the platform refuses new databases and schemas, and the paper account
# must outlive the container (errorfixx.md F1, F13). A failure stops the container; it never starts with an empty account.
su -s /bin/sh finflock -c "cd /app && python ensure_database.py"
su -s /bin/sh finflock -c 'cd /app && python manage.py migrate --noinput'

exec /usr/bin/supervisord -c /app/supervisord.conf
