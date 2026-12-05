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
# Creates the PostgreSQL database on first start (no-op without FINFLOCK_POSTGRES_HOST), then migrates.
su -s /bin/sh finflock -c 'cd /app && python ensure_database.py && python manage.py migrate --noinput'

exec /usr/bin/supervisord -c /app/supervisord.conf
