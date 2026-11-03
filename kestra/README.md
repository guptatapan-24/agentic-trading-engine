# Nightly NFO ingestion on Kestra

> **Production is `prod/` (one self-contained container hosted as a QCH sub-container). See `prod/DEPLOY.md`.**
> In production the spot bars come through the Backend's read-only relay (`ingestionclaude.md` section 16), never a direct IBKR connection.
> Everything below in this file (`docker-compose.yml`, the Docker-socket flow in `flows/`, `nfo-ingest:local`) is a **local test
> harness** for rehearsing the worker on a developer machine. It is stopped, and nothing in production depends on a laptop.

Every Mon-Fri at **22:00 IST** Kestra starts one short-lived worker container that downloads the provider's new
`GFDLNFO_CONTRACT_DDMMYYYY.zip` from Dropbox, ingests it into the remote TimescaleDB (IBKR index spot bars + IV/Greeks),
verifies it, and e-mails you if anything fails. If the file is late it keeps checking every 20 min until **01:30 IST**.
The System page in the app shows what was ingested (Options data ingestion panel).

All ingestion logic is the existing `nfo_pipeline` from the `options-dashboard` repo, mounted **read-only**. Nothing in it,
the Django apps, the strategy or the IBKR gateway is changed. The manual command still works exactly as before.

```
Docker Desktop (or a server)
├── trading stack (docker-compose.options.yml)      <- not touched
│     paper-ibkr-gateway:4002  (strategy = clientId 91)
└── finflock-ingestion (this folder)                <- restart: unless-stopped
      kestra + kestra-postgres     UI http://127.0.0.1:18090
        22:00 IST -> container nfo-ingest:local on the trading stack's network
                       -> paper-ibkr-gateway:4002   clientId 9241, read-only (historical bars only)
                       -> remote TimescaleDB over the host's NetBird
```

## Rules that keep the strategy safe
- The worker is one extra **read-only** IBKR client with its own **clientId 9241** (strategy uses 91). It only calls
  `reqHistoricalData`; the pipeline audits and blocks every other API call.
- **Never run these while Kestra is enabled, between 22:00 and 01:30 IST:** `manage.py ingest_nfo_index_options`,
  `ingest_latest_nfo`, `nfo_ingest_scheduler`, or the "Ingest Latest Data" button. They also use clientId 9241 and would kick
  each other off IBKR. Outside that window the manual command is fine.
- The worker runs whatever is in the `options-dashboard` **working tree** (including uncommitted edits). Don't leave that
  repo half-edited overnight.
- It never deletes data, ledger rows or scratch files. A failed night is fixed by re-running (the ledger skips finished
  sessions; a crashed one resumes from its scratch file).
- At most 5 sessions per night (IBKR pacing), and only sessions on/after `MIN_SESSION_DATE` (2026-11-04). Older history is
  loaded with the manual command. If the first new session is more than 5 days after the DB's latest one, the run **refuses**
  (exit 20, `backlog_gap`) rather than ingest on top of a hole, because rolling features (IV rank etc.) depend on history.

## One-time setup
1. **Docker Desktop** set to start at login; **NetBird** connected (the DB is NetBird-only); the **trading stack running with
   IB Gateway logged in** (the worker fails closed if the gateway port is closed).
2. Build the worker image: `docker build -t nfo-ingest:local kestra/` (rebuild after changing `run_nightly.py` or `requirements.txt`).
3. `kestra/.env`: copy `.env.example`, set passwords and the two host paths. (Already created on this machine.)
4. **Secrets**: copy `secrets.plain.env.example` to `secrets.plain.env`, fill it in, then
   `python make_secrets.py --import-env "<options-dashboard>/.env"` (takes `TIMESCALE_DB_URL`), then delete `secrets.plain.env`.
   It writes `.env.secrets` (base64 `SECRET_<NAME>` lines, which is the format Kestra OSS reads). It lists what is still missing.
   - Dropbox (the app key/secret/refresh token on this machine lack the `sharing.read` scope, so enable it in the Dropbox app console under Permissions and re-run the token helper): create/open your Dropbox app with scopes `files.metadata.read` + `sharing.read`, then run
     `python dropbox_refresh_token.py` and paste the printed refresh token into the plain file. Also needs the app key, app
     secret and the provider's shared-folder link.
   - E-mail: `SMTP_HOST SMTP_PORT SMTP_TRANSPORT SMTP_USERNAME SMTP_PASSWORD SMTP_FROM ALERT_TO` (Gmail: `smtp.gmail.com`, 587, `SMTP_TLS`, a Google app password).
5. `docker compose up -d` in this folder, then import the flow (UI: Flows > Create > paste `flows/nfo_nightly_ingest.yml`, or
   `curl -u USER:PASS -X POST http://localhost:18090/api/v1/main/flows -H "Content-Type: application/x-yaml" --data-binary @flows/nfo_nightly_ingest.yml`).
6. After changing `.env.secrets` or `docker-compose.yml`: `docker compose up -d --force-recreate kestra`.

Login for the UI: `KESTRA_UI_USER` / `KESTRA_UI_PASSWORD` from `kestra/.env`.

## Running it by hand (UI: Flows > nfo_nightly_ingest > Execute)
| Input | Effect |
|---|---|
| `dry_run = true` | Reads the ledger and the local folder, lists Dropbox. No download, no DB write, no IBKR connection. Run this first. |
| `session = 2026-11-04` | Exactly that session, ignores the start-date floor and the wait loop. Re-running a finished session is a no-op (ledger skip). |
| `max_sessions` | Lower the per-run cap. |

## What you get when something goes wrong
The worker ends with one line `NFO_INGEST_SUMMARY {...}` and the failure e-mail shows the error code, session and reason.

| Exit | Code(s) | Meaning | What to do |
|---|---|---|---|
| 0 | `before_start_date` or none | done / nothing to do | - |
| 0 (flow) | `no_new_file` | no file by 01:30 (holiday or late upload); logged as WARNING, no e-mail | If it is not a holiday, check Dropbox. The next night picks it up. The app panel shows "Behind". |
| 20 | `db_unreachable` | DB not reachable | Is NetBird connected? |
| 20 | `gateway_unreachable` | gateway port closed | Is the trading stack up and IB Gateway logged in? |
| 20 | `download_failed` | Dropbox auth/network (3 tries) | Check the Dropbox secrets and link. |
| 20 | `backlog_gap`, `no_data`, `disk_space`, `ingestion_failed` | precondition / infra | Read the message in the e-mail. |
| 30 | `validation_failed`, `ingestion_failed` | bad zip or data-quality failure | Look at the file; ledger shows `FAILED_DATA_QUALITY`. |
| 40 | `verification_failed` | rows missing after load | Re-run; investigate if it repeats. |
| 20 | `spot_unavailable` | the Backend relay or the paper gateway did not answer (after one retry), or the gateway session is not connected | Nothing was downloaded or written. Is the paper gateway logged in (weekly re-login)? The next night retries. |
| 30 | `spot_invalid` | the spot bars were empty, for the wrong date or contract, or too few | Nothing was downloaded or written; report it, do not force it. |
| 50 | `outside_window` | a run was attempted during strategy hours (08:30-16:30 IST); the idle window is 16:30-08:30 IST | Nothing was contacted. Run again in the evening window. |
| 0 | `schedule_disabled` | `SCHEDULE_ENABLED` is not true (before gate G5) | Expected until the schedule is switched on. |

A leftover scratch file from a *different* batch makes the pipeline stop and alert; review it and move it yourself, the job never deletes it.

## Moving to a server later
Copy the repo(s), run the same compose file there. The server needs its own **NetBird peer** (the DB is NetBird-only) and must run
the trading stack's gateway on the same Docker host, or set `TWS_HOST`/`TWS_PORT` and `GATEWAY_NETWORK` in `.env` to wherever the
gateway is reachable. Update `NFO_REPO_HOST_PATH` / `NFO_PIPELINE_HOST_PATH` to the server's paths (Linux paths need no quotes
or drive letters). A laptop that is asleep at 22:00 misses the night (Kestra then runs once on wake-up, never more than the latest missed run).

## Switch off / roll back
Kestra UI: the flow's trigger toggle, or `docker compose down` in this folder (data stays in volumes). The manual command is unaffected.

## Tests
`python -m pytest kestra/tests -q` from `trading-engine/` (no network, no ibapi, no Kestra needed), plus
`python -m pytest tests/test_nfo_ingestion_status.py` for the app status endpoint.
