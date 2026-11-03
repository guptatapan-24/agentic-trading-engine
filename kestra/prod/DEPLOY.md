# Production deployment (QFS / QCH sub-container)

The nightly ingestion runs as **one self-contained container** `nfo-kestra` (Kestra + worker + `nfo_pipeline`), created through the
same QCH sub-container API the Backend already uses for IB Gateway children. Nothing runs on anyone's laptop.
QCH takes only `name`, `image`, `env`, `network` (and optionally `command`): no volumes, ports or Docker socket, so everything is baked
into the image and configured by environment variables. State is ephemeral by design: the ledger in the remote TimescaleDB is the
record of what was ingested (the app's "Options data ingestion" panel and the missed-night alert read it), and a restarted container
re-evaluates its schedule and re-downloads only what is newer than the ledger.

**How it reaches IBKR (decided, see `ingestionclaude.md` section 16):** it never opens an IBKR API connection. It asks the Backend's read-only
relay `POST /api/v1/data-providers/nfo-ingestion/spot-bars/`, which asks the paper gateway's HTTP history endpoint, only 16:30-08:30 IST.

## 0. Gates: do them in this order, each must pass before the next
| Gate | Action |
|---|---|
| G0 | `nfo_pipeline/acquire.py` + `service.py` committed in options-dashboard; the Backend/Frontend changes committed. (Pushing may trigger a production deploy: your call.) |
| G1 | Equivalence test, no writes, **after 16:30 IST** with the paper gateway logged in: `python kestra/tools/equivalence_check.py --sessions 2026-11-02,2026-10-30` (needs `GATEWAY_URL`, `GATEWAY_SERVICE_TOKEN`, `TIMESCALE_DB_URL` in the environment). Any mismatch: stop and report. |
| G2 | Dry run in the production container (`dry_run=true`). |
| G3 | One real session by hand, in the evening idle window (`session=YYYY-MM-DD`), with `ENV_SCHEDULE_ENABLED=false`. |
| G4 | Re-run that session; the ledger must skip it. |
| G5 | Set `ENV_SCHEDULE_ENABLED=true` (recreate the container) and watch the first two nights. |
Until G5 the 22:00 trigger exists but does nothing.

## 1. Backend (production) - new settings, all opt-in
Add to the Backend's environment (names only here; `.env.example` lists them):
- `NFO_SPOT_PROXY_TOKEN` - the shared secret for the relay (generate with `python kestra/make_secrets.py --new-spot-token`; the SAME value goes into the ingestion container). **Empty = relay disabled.**
- `NFO_SPOT_GATEWAY_MODE=PAPER` (default) and optionally `NFO_SPOT_GATEWAY_SESSION_ID=<BrokerGatewaySession uuid>` to pin the session (otherwise the single connected paper session is used).
- Optional tuning: `NFO_SPOT_MIN_INTERVAL_SECONDS=5`, `NFO_SPOT_DAILY_REQUEST_LIMIT=20`, `NFO_SPOT_COMMAND_TIMEOUT_SECONDS=45`.
- Missed-night alert: `NFO_FRESHNESS_ALERT_TO=you@example.com`, `NFO_HOLIDAYS=2026-11-12,...` (exchange holidays), and the SMTP settings `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL`.
- `REMOTE_FEATURE_DB_URL` (already used for RPS features) is also what the status panel and the alert read.
The relay needs Redis (already used by the Backend) and a CONNECTED paper gateway session. It writes nothing to the database.

## 2. Commit the pipeline files
In `options-dashboard`, `nfo_pipeline/acquire.py` and `nfo_pipeline/service.py` must be tracked (branch `feature/ingest-latest-button`) so the image is reproducible.
`build_image.py` warns and tags the image `-dirty` otherwise.

## 3. Build and publish the image
```
python kestra/prod/build_image.py                                       # local build, nothing published
python kestra/prod/build_image.py --push docker.io/<user>/<repo>:<tag>  # publishes; prints the immutable digest
```
QCH needs the immutable form `docker.io/<user>/<repo>@sha256:<digest>`. A private repo needs registry credentials configured on the QCH host.
The image is ~1.5 GB and uses ~0.8-1.3 GB RAM (JVM `-Xmx1g`, override with `JAVA_OPTS`); confirm the QCH limits allow that.

## 4. Secrets
Fill `kestra/secrets.plain.env` (templates and Dropbox/SMTP steps in `kestra/README.md`), then
```
python kestra/make_secrets.py --new-spot-token --import-env "<options-dashboard>/.env" --qch-json kestra/qch-env.json
```
`qch-env.json` holds the base64 `SECRET_*` entries (git-ignored). Delete `secrets.plain.env` afterwards. Remember to set the printed relay token in the Backend too.

## 5. Create the child through QCH - automatically (default)
The Backend already holds the QCH credentials, so it creates and keeps the container itself (`apps/market_data/nfo_container.py`):
set these on the Backend, then within 10 minutes the beat task `nfo-ingestion-container` creates `finflock-nfo-ingestion` if QCH lists it as absent
(or run `python manage.py nfo_ingestion_container ensure` to do it now, `... status` to look).
- `NFO_INGEST_CONTAINER_IMAGE=docker.io/<user>/<repo>@sha256:<digest>` (from step 3). Empty = the feature is off.
- `NFO_INGEST_CHILD_ENV_JSON=<the contents of kestra/qch-env.json>` (it holds the secrets; paste it as one value).
- `NFO_SPOT_PROXY_TOKEN=<the same token as SECRET_NFO_SPOT_PROXY_TOKEN decodes to>` (`make_secrets.py --new-spot-token` prints which file holds it).
- Optional: `NFO_INGEST_SPOT_PROXY_URL` (defaults to `PUBLIC_BASE_URL` + the relay path), `NFO_INGEST_CONTAINER_NAME`, `QCH_SUBCONTAINER_NETWORK` (already used for the gateways).
- Go-live gate G5: set `NFO_INGEST_SCHEDULE_ENABLED=true`, then `python manage.py nfo_ingestion_container recreate --yes` (the container reads it at start).
Rules: it creates only when absent, never replaces a healthy container by itself, recreates a dead one at most once an hour, refuses an unsafe image
(latest tag, non-Docker-Hub, placeholder) or an env missing the relay token / DB URL / UI password, and does nothing if QCH does not answer.
To roll out a new image: build and push, change `NFO_INGEST_CONTAINER_IMAGE`, run `... recreate --yes`. To stop it: `... delete --yes` and clear the image setting.

### Manual alternative (no Backend involved)
Same call the Backend makes (`apps/broker_gateway/qch.py`); the service token and app id are the Backend's `QCH_SERVICE_TOKEN` / `QCH_APP_ID`.
```
POST {QCH_API_HOST}/api/apps/{QCH_APP_ID}/containers
Authorization: Bearer {QCH_SERVICE_TOKEN}
Content-Type: application/json

{
  "name": "finflock-nfo-ingestion",
  "image": "docker.io/<user>/<repo>@sha256:<digest>",
  "network": "<same value as QCH_SUBCONTAINER_NETWORK, omit if blank>",
  "env": {
    "KESTRA_UI_PASSWORD": "<min 8 chars>",
    "KESTRA_URL": "<URL of this container's UI, used in e-mail links>",
    "ENV_SPOT_PROXY_URL": "<Backend URL>/api/v1/data-providers/nfo-ingestion/spot-bars/",
    "ENV_SCHEDULE_ENABLED": "false",
    "SECRET_NFO_SPOT_PROXY_TOKEN": "...", "SECRET_TIMESCALE_DB_URL": "...", "SECRET_DROPBOX_APP_KEY": "...",
    "SECRET_DROPBOX_APP_SECRET": "...", "SECRET_DROPBOX_REFRESH_TOKEN": "...", "SECRET_GDF_DROPBOX_SHARED_LINK": "...",
    "SECRET_SMTP_HOST": "...", "SECRET_SMTP_PORT": "...", "SECRET_SMTP_TRANSPORT": "...", "SECRET_SMTP_USERNAME": "...",
    "SECRET_SMTP_PASSWORD": "...", "SECRET_SMTP_FROM": "...", "SECRET_ALERT_TO": "..."
  }
}
```
(`SECRET_*` values come from `qch-env.json`.) Defaults baked in: `ENV_MIN_SESSION_DATE=2026-11-03`, `ENV_MAX_SESSIONS_PER_RUN=2` (the worker clamps to 2 in
gateway mode anyway), `ENV_RUN_DEADLINE_IST=01:30`, `JAVA_OPTS`. QCH may echo a container's `env` when listing, so treat the QCH API as a secret store.

## 6. Verify (G2 onward)
1. `GET .../containers` shows it running; the log prints a NOTICE that the schedule is off and no `WARNING: SECRET_... is not set`.
2. Run the flow with `dry_run=true`: expect the latest COMPLETE session, the Dropbox listing, the plan; no writes, no relay call.
3. System page shows the "Options data ingestion" panel.
4. G3/G4: `session=<date>` run by hand in the evening window, then again. G5: `ENV_SCHEDULE_ENABLED=true`.

## 7. Update / roll back
Update: build a new image, delete the child (`DELETE .../containers/finflock-nfo-ingestion`) and create it again with the new digest (no state to migrate).
Roll back: delete the child, or set `NFO_SPOT_PROXY_TOKEN` empty on the Backend to close the relay at once. The manual command keeps working.
Do not run the manual ingest command or "Ingest Latest Data" between 22:00 and 01:30 IST while this is running (it uses clientId 9241 and the strategy's gateway).

## Local rehearsal of exactly this container
```
docker run --rm -p 127.0.0.1:18091:8080 -e KESTRA_UI_PASSWORD=... -e ENV_SPOT_PROXY_URL=https://example.invalid/ -e SECRET_TIMESCALE_DB_URL=... nfo-kestra:prod
```
(environment variables only, no mounts, no socket: the same contract QCH provides.)
