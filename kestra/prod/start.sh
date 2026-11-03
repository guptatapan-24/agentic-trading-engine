#!/bin/sh
# Container entrypoint: render Kestra's config from environment variables, then start a single-process Kestra
# (embedded database, flows loaded from /opt/nfo/flows). Nothing here is written outside /tmp.
set -eu

: "${KESTRA_UI_PASSWORD:?KESTRA_UI_PASSWORD must be set (min 8 chars)}"
: "${ENV_SPOT_PROXY_URL:?ENV_SPOT_PROXY_URL must be set (the Backend relay URL, .../api/v1/data-providers/nfo-ingestion/spot-bars/)}"
for name in NFO_SPOT_PROXY_TOKEN TIMESCALE_DB_URL DROPBOX_APP_KEY DROPBOX_APP_SECRET DROPBOX_REFRESH_TOKEN GDF_DROPBOX_SHARED_LINK; do
  eval "present=\${SECRET_${name}:-}"
  [ -n "$present" ] || echo "WARNING: SECRET_${name} is not set; the nightly run will fail until it is." >&2
done

if [ "${ENV_SCHEDULE_ENABLED:-false}" != "true" ]; then
  echo "NOTICE: ENV_SCHEDULE_ENABLED is not true, so the 22:00 schedule does nothing; manual and dry runs still work." >&2
fi

mkdir -p /tmp/kestra-wd /tmp/nfo/pipeline /tmp/nfo/scratch
cat > /tmp/kestra-config.yml <<EOF
kestra:
  server:
    basic-auth:
      username: ${KESTRA_UI_USER:-admin@finflock.local}
      password: ${KESTRA_UI_PASSWORD}
  tasks:
    tmp-dir:
      path: /tmp/kestra-wd
  url: ${KESTRA_URL:-http://localhost:8080/}
EOF
chmod 600 /tmp/kestra-config.yml

exec docker-entrypoint.sh server local --no-tutorials -c /tmp/kestra-config.yml -f /opt/nfo/flows
