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
# The choice of database (or schema) is sticky and written to a file the processes below source: the paper account
# must outlive the container (errorfixx.md F1). A failure stops the container; it never starts with an empty account.
DB_ENV_FILE=/tmp/finflock-database.env
rm -f "$DB_ENV_FILE"
su -s /bin/sh finflock -c "cd /app && python ensure_database.py --env-file $DB_ENV_FILE"
if [ -f "$DB_ENV_FILE" ]; then
  . "$DB_ENV_FILE"
fi
su -s /bin/sh finflock -c 'cd /app && python manage.py migrate --noinput'

exec /usr/bin/supervisord -c /app/supervisord.conf
