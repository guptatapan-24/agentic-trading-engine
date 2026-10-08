# NFO ingestion: backend <-> runner contract

The backend (`apps/ingestion/`) holds job state and a status API. The runner (`ingestion_runner/`) is a separate
process on the machine that has NetBird, TWS and the Python venv. It makes **outbound HTTPS calls only**, polls for a
requested run and performs it. The backend never touches the remote DB, TWS, NetBird or Dropbox. Nothing here feeds
execution readiness or can block trading.

Base path: `/api/v1/ingestion/`. Every response uses the repo envelope
`{"ok": bool, "data": ..., "error": {"code", "message", "details"} | null, "meta": {}}`.

## Switches and settings

| Setting | Default | Meaning |
|---|---|---|
| `INGESTION_ENABLED` | `false` | When false, **every** endpoint (operator and runner) returns `503 INGESTION_DISABLED`. |
| `INGESTION_REQUIRE_STAFF` | `true` | Staff login for operator endpoints. `.env.example` sets `false` for an open deployment. |
| `INGESTION_RUNNER_TOKEN` | empty | Bearer token for runner endpoints. Empty rejects every runner request. |
| `INGESTION_HEARTBEAT_MAX_AGE_SECONDS` | 30 | A heartbeat older than this means the runner is offline. |
| `INGESTION_LEASE_SECONDS` | 120 | Lease granted on claim and renewed by events and heartbeats. |
| `INGESTION_MAX_ATTEMPTS` | 3 | Claims before a repeatedly lost run becomes `FAILED RUNNER_LOST`. |
| `INGESTION_PENDING_TIMEOUT_SECONDS` | 600 | An unclaimed `PENDING` run becomes `FAILED RUNNER_OFFLINE`. |

## Authentication

* **Operator endpoints**: with `INGESTION_REQUIRE_STAFF=true` (the code default) a Django session of an active staff user.
  With `INGESTION_REQUIRE_STAFF=false` (the `.env.example` value) they are open like the rest of the API; runner endpoints are unaffected.
  Staff mode: `401 AUTHENTICATION_REQUIRED` when not signed in,
  `403 ADMIN_REQUIRED` for non-staff. POSTs are CSRF-protected like the other staff endpoints (the UI already sends
  the CSRF token).
* **Runner endpoints**: `Authorization: Bearer <INGESTION_RUNNER_TOKEN>`, compared in constant time. Anything else is
  `401 RUNNER_UNAUTHORIZED`. They are CSRF-exempt and do not accept a session. The token is never logged, stored or
  returned.

## Statuses

`PENDING, CLAIMED, PREFLIGHT, DOWNLOADING, INGESTING, VERIFYING` are non-terminal; `COMPLETED, NOTHING_TO_DO, FAILED,
UNCERTAIN` are terminal. A partial unique constraint (`ingestion_single_active_run`) allows only one non-terminal run.
Progress phases are stored as **free text**; clients must show unknown phases as given.

## Error codes

Run `error_code` values: `DB_UNREACHABLE, NETBIRD_DOWN, TWS_UNAVAILABLE, DROPBOX_FAILED, NO_DATA, DOWNLOAD_FAILED,
VALIDATION_FAILED, DISK_SPACE, INGESTION_FAILED, VERIFICATION_FAILED, STABILITY_WINDOW, RUNNER_PREFLIGHT_FAILED,
RUNNER_LOST, RUNNER_OFFLINE, RUNNER_MISMATCH`.
HTTP error codes: `INGESTION_DISABLED (503), PREFLIGHT_NOT_GREEN (422), RUN_ALREADY_ACTIVE (409),
IDEMPOTENCY_KEY_REQUIRED (400), IDEMPOTENCY_CONFLICT (409), RUNNER_MISMATCH (403), RUN_NOT_FOUND (404),
RUN_NOT_ACTIVE (409), RUN_ALREADY_FINISHED (409), INVALID_TRANSITION (409), INVALID_REQUEST (400)`.

## Runner -> backend

### `POST runner/heartbeat/` -> 200 `{server_time}`
```json
{"runner_id": "str", "version": "str", "busy": false, "run_id": null,
 "checks": {"netbird|tws|dropbox|disk": {"ok": true, "detail": "str", "checked_at": "iso", "latency_ms": 5}},
 "latest_db_date": "YYYY-MM-DD|null", "pending_dates": ["YYYY-MM-DD"], "dropbox_newest_date": "YYYY-MM-DD|null"}
```
A `run_id` owned by `runner_id` also renews that run's lease (+120 s). Lease recovery runs on every heartbeat.

### `POST runner/claim/` `{runner_id}` -> 200 `{run: null}` or `{run: {id, created_at, lease_expires_at}}`
Atomic conditional update: `PENDING -> CLAIMED`, lease 120 s, attempt count +1.

### `POST runner/runs/<id>/events/` -> 200 `{lease_expires_at}`
```json
{"runner_id": "REQUIRED", "status": "PREFLIGHT|DOWNLOADING|INGESTING|VERIFYING",
 "events": [{"level": "INFO|WARN|ERROR", "step": "str", "message": "str", "data": {}, "ts": "iso"}],
 "progress": {"session_index": 1, "session_total": 1, "session": "YYYY-MM-DD", "phase": "free text", "fraction": 0.5, "rows": null}}
```
Every call renews the lease (+120 s). `runner_id` different from the run's `claimed_by` -> `403 RUNNER_MISMATCH`.
`status` may only move forward. At most 200 events per call. The runner sends at least one call every 30 s.

### `POST runner/runs/<id>/complete/` -> 200 `{run}`
```json
{"runner_id": "REQUIRED", "outcome": "COMPLETED|NOTHING_TO_DO|FAILED|UNCERTAIN", "error_code": "optional", "message": "str",
 "summary": {"dates_ingested": [], "dates_skipped": [], "rows_by_date": {}, "db_latest_after": "YYYY-MM-DD"}}
```
Idempotent for a repeat of the same outcome. `FAILED` without `error_code` is stored as `INGESTION_FAILED`.
**Late completion**: a `complete` from the same `claimed_by` on an `UNCERTAIN` run is accepted, sets the reported
outcome, flags the run `late_completion=true` and writes an `ingestion.run.late_completion` AuditEvent.

## Operator

* `GET status/` -> `{enabled, runner: {online, last_heartbeat_at, runner_id, version}, checks, latest_db_date,
  pending_dates, dropbox_newest_date, can_start, blocked_reasons: [str], active_run, last_run}`.
* `POST runs/` (requires an `Idempotency-Key` header, 1-150 chars) -> `202 {run}`.
  * `409 RUN_ALREADY_ACTIVE` when a non-terminal run exists.
  * `422 PREFLIGHT_NOT_GREEN` with `details.reasons` when the last heartbeat is older than 30 s or any of netbird,
    tws, dropbox or disk is not ok. An empty `pending_dates` does **not** block (the run ends `NOTHING_TO_DO`).
  * The same key with the same body replays the same run, even after it finished. The same key with a different body is
    `409 IDEMPOTENCY_CONFLICT`. A blocked request does not consume the key.
* `GET runs/` -> `{runs: [run]}` newest first. `GET runs/<id>/` -> `{run}` including `progress` and the last 200 `events`.

Run object: `{id, status, requested_by, claimed_by, attempt_count, lease_expires_at, progress, summary, error_code,
message, late_completion, created_at, claimed_at, finished_at, updated_at}`; the detail adds
`events: [{seq, level, step, message, data, ts}]`.

## Lazy lease recovery (no beat task)

Runs on status, heartbeat, claim and `POST runs/`:

* `CLAIMED / PREFLIGHT / DOWNLOADING` with an expired lease -> `PENDING` (attempt count kept); after 3 attempts
  -> `FAILED RUNNER_LOST`.
* `INGESTING / VERIFYING` with an expired lease -> `UNCERTAIN`. Never restarted automatically; the operator re-runs,
  which is safe because the remote ledger skips sessions already complete.
* `PENDING` unclaimed for 600 s -> `FAILED RUNNER_OFFLINE`.

## Redaction

Messages, step data, summaries and check details have database URLs, bearer tokens and `token=`/`password=`-style
values replaced with `***` before they are stored. Every operator action and every system transition writes an
`AuditEvent` (`ingestion.run.requested|requeued|uncertain|failed|completed|late_completion`) with a unique key.
