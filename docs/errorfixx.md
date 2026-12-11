# errorfixx.md — Paper account wipe, stuck exit and multi-strategy fixes

Status: BUILT, TESTED AND PUSHED 11 Dec 2026 (backend `9bf7b07` on `zerodha_backend`, frontend `f8dc228` on
`zerodha_frontend`, broker image v4 on Docker Hub). NOT yet redeployed. Strategies stay paused until the steps in
section 8 are done. A new chat picking this up: read section 9 first.

## 1. What happened (plain version)

The platform and the paper broker each keep their own record of trades. A redeploy deleted the broker's
container, and the paper account lived in a SQLite file inside it (`/data/finflock.sqlite3`, chosen in commit
4eae22f because no broker database existed; the commit itself says "reset if the child restarts"). The platform
rebuilt the container automatically (`_handle_missing_child`, `apps/broker_gateway/services.py`), and it came
back as a brand-new ₹10,00,000 account with order numbers restarting at 1.

The platform was not told. Its strategies still believed they held the 8-9 Dec option legs. Then:

1. Orders are planned as "what the broker holds" plus "each strategy's own change"
   (`coordinator.build_portfolio_target_snapshot`: net target = projected broker quantity + the strategies'
   `strategy_trade_delta`). The put credit spread's stop-loss fired at 10:35 and bought back its short 25900 PE,
   which the broker no longer had: the BUY 65 (order ee3db0cb, broker #1, 10:36, filled at ₹277.00) opened a new
   long put instead of closing anything. (An earlier reading of this, "a strategy's stale +65 was restored", was
   wrong; corrected while writing the F5 tests.)
2. The broker's fill came back with execution id `FFP-100000000001-001`, the same id as a fill from before the
   wipe. The platform matched it to the old fill, so the new order never got it: it stayed at 0/65.
3. After 300 s the rebalance timeout asked to cancel it. The broker cannot cancel a filled order, so it sits in
   CANCEL_PENDING, and the portfolio sends nothing new ("No order yet" on every ledger row).
4. Strategy screens (P&L, legs) are computed on positions the broker no longer has, so they are not real.

The 6 AM Kite logout did not cause this (it only stops prices until the next login). The "Reset account" button
did not either (it refuses while positions are open, and the ledger has no RESET entry).

## 2. Principle of the fix

Remove each cause at its source so the error cannot occur; keep one safety check that should never fire.
The invariant that makes every order correct by construction:

> For every contract in a portfolio: broker quantity = sum of the quantities each strategy believes it holds.

Strategy logic is not changed: entries, exits, RPS/IV/TQS gates, strike choice, sizing, risk checks, hedge-first
staging and the order formula (broker quantity plus each strategy's change) stay as they are. The fixes are in storage, fill matching
and the checks between a decision and the broker.

## 3. The fixes

### F1. The paper account survives every redeploy (root cause)
- The FinFlock Broker child keeps its account in its own Postgres database on the platform's Postgres server,
  one database per broker session (`FINFLOCK_BROKER_POSTGRES_*`, already supported by
  `finflock_database_environment` and `gateway/finflock_broker/ensure_database.py`, never switched on).
- Not inside the platform's own database: `CLEANUP_DATABASE_ON_START` would flush it there.
- If the database cannot be reached or created, the child refuses to start with a clear error. It never silently
  creates a fresh ₹10 lakh account. A new account is created only for a brand-new session.
- Connection cap for the child (it adds about 5 connections per session; commit 78c570b already hit
  "too many connections").
- Result: a reset happens only through the "Reset account" button (which already refuses with open positions)
  or by deleting the session.

### F2. Fills always reach the order they belong to
- Executions are matched first by the platform's own order id (`internal_id`, a UUID that never repeats; the
  paper broker already sends it). Broker order id is the fallback only for orders placed by hand at the broker,
  and then only among orders created before the execution time.
- A repeated execution id is treated as a duplicate only if it belongs to the same order; otherwise it is
  recorded as an error, never silently dropped.
- Applies to IBKR as well; both brokers get tests.
- "NIFTY50" on the Broker Console fill is display only: option rows are IBKR-shaped (`symbol` = underlying,
  `local_symbol` = the option) and the platform matches the contract by conid. Not a cause; unchanged.

### F3. A broker "Filled" during CANCEL_PENDING settles the order
- When the broker reports Filled for an order the platform still shows as open or cancel-pending, the platform
  fetches the executions for that order and applies them. The order ends FILLED, the rebalance continues.

### F4. Fills split across strategies always add up to what the broker did
- When the risk check resizes a netted order, each strategy's share is scaled to the quantity actually sent, so
  the split never credits more than the broker filled (today `allocated_quantity * fill/order` can drift after a
  resize).

### F5. Safety check before sending (the seatbelt)
- Before an order is sent, the invariant in section 2 is checked for the contracts it touches only. If it does
  not hold, that order is held with a clear reason (which contract, broker quantity, strategies' quantities).
  Nothing else stops. With F1-F4 in place this should never fire; if it does, something outside the platform
  happened (for example a manual trade at the broker).
- A blunt "exit orders may only reduce" rule was rejected: with several strategies on one portfolio, one
  strategy's exit and another's entry are legitimately netted into one order, and that rule would block real trades.

### F6. Two strategies on one portfolio (see section 4)

### F7. Small fixes
- "Exit in progress: Exit in progress: ..." text: the stored exit reason is no longer re-prefixed every bar
  (`apps/strategies/plugins/options.py`).
- Session selector: a page refresh keeps the chosen Zerodha session instead of jumping to IBKR
  (`Frontend/src/stores/useSelection.ts`).

### F8. One-time clean-up after the redeploy
- A management command (dry-run by default) that closes the platform's leftover positions from before the wipe,
  with a record per position marked "voided: broker account was reset". Real fills are never edited.
- After it: platform and broker both hold nothing and show ₹10,00,000.
- The stuck order ee3db0cb is closed with the same reason.
- Scorecard / Weekly CAGR: voided trades stay visible, flagged, and are left out of CAGR, alpha and the other
  measures, so each strategy's numbers count from the clean restart.

## 4. Two iron condors on the same NIFTY 50 portfolio

Supported by design: targets of all strategies are added per contract, one net order goes to the broker, and
each fill is split back by each strategy's own trade (`apps/oms/services.py`). Checked cases:

| Case | Today |
|---|---|
| Different strikes | Independent orders, correct. |
| Same contract, opposite trades on the same bar, exact cancel (A buys 65, B sells 65) | No broker order; both credited at the reference price (`StrategyInternalCross`). Correct. |
| Same contract, opposite trades, partial (A +65, B -130 -> order -65) | Each strategy gets its own trade at the fill price; total equals the order. Correct. |
| Same contract, trades on different bars | Separate orders. Correct. |
| Risk check resizes a netted order | Can drift. Fixed by F4. |
| One condor's hedge is the other's short on the same contract, same bar | The net order takes the earliest stage of the two (`_option_execution_stage`, `min`), so a net SHORT can go out in the hedge stage before the other hedges fill. Fixed by F6. |
| One condor exits while the other holds the same contract | Netted, correct if the books are right (F1/F2). |

F6: stage the net order by its own direction and the strategies' roles: a net sell that opens or adds to a short
goes in the shorts stage, after the hedges reached the fill ratio; a net buy that covers a short goes first on exit.

Tests to add for exactly your setup: two iron condors, same NIFTY expiry, overlapping strikes (the 8 Dec strikes:
25850/25900/26100/26150 and 25900/25950/26150/26200), entries on the same bar and on different bars, one exits
while the other holds, partial fills, a resized order, expiry. Each test checks the invariant after every step.

Until those tests pass: run one option strategy per portfolio, or the second condor on a second paper session
(each Zerodha session is its own paper account).

### F9. Expired options leave the books automatically
- Today the platform header still lists 8 Dec contracts three days after expiry: nothing settles an expired
  contract on the platform side. After expiry (NSE options are cash-settled), each held leg is closed in the
  platform books and per strategy at its settlement value (intrinsic value at the expiry close), and the paper
  broker does the same for its account, so both agree without an order.

### F10. Prices stale or Zerodha logged out (06:00 IST token expiry)
- Confirm, and test, that no order is planned or sent on stale prices: strategies wait, exits included, and the
  screen says "Zerodha login needed". Exits resume on the first fresh quote after login.

### F11. Every strategy, not only iron condors
Each strategy plugin is reviewed and tested for the same family of failures:
iron condor, iron butterfly, put credit spread, call credit spread, RPS auto selector, and the stock strategies.
For each: restart in the middle of a trade, fills arriving partly / twice / late / under another id, a leg missing
at the broker, expiry while paused, prices stale at exit time, two strategies on one portfolio. Each case gets a
test that checks the invariant in section 2 after every step. Findings are fixed or listed here.

### F13. The platform refuses new databases and schemas (found at the v4 redeploy, 11 Dec)

Broker image v4 stopped at start: `QFS DB: role app_zerodha_trading_engine_backend may not create schemas`
(`qfs_guard.no_new_schema()`), after CREATE DATABASE was refused too. The container exited, so Zerodha could not
connect. Nothing was lost: the broker never got as far as writing an account.

Fix (image v5, `docker.io/finflock/zerodha-finflock-broker:v5`, digest
`sha256:d2b3ab931bb48344968fbf004d69cd8ff029f8c1f61ec87fd7cb1dc07fe3f4e5`, pinned in `.env.example`): nothing is created. The child uses the database the Backend sends (its own, the platform's), in
the schema the Backend's tables live in. That schema also holds the IB Gateway child's tables, which have the same
names (`gateway_service_*`, `django_migrations`, `django_content_type`), so every table, index, constraint and
the migration history of a Zerodha session carry the prefix `ffb_<12 hex of the session id>_`
(`FINFLOCK_POSTGRES_TABLE_PREFIX`). Same session, same prefix: every redeploy finds the same account. The
Backend's `manage.py flush` only truncates Backend models, so it never touches these tables.

Verified locally on PostgreSQL 16 with the same guard (event trigger refusing CREATE SCHEMA, role NOCREATEDB) and
the IB child's tables and migration rows already in `public`: two sessions start side by side; nothing unprefixed
is created; the IB child's rows and the shared `django_migrations` are untouched; an account (cash 987,654.32,
next order 42) is unchanged after the container is deleted and recreated ("No migrations to apply").

### F12. Works on redeploy with no manual setup
- The broker database settings default to the platform's own Postgres server (separate database per session),
  so a redeploy needs nothing configured. With neither available the child refuses to start; it never falls back
  to a file inside the container on a hosted deployment.

## 4b. Junior's commits (pulled 11 Dec)
c28166d, 64edb43, d205d3a, 717559a (backend), 6d3f39d, 439fefb, bf17597 (frontend): Weekly CAGR only, plus an
optional `idempotency_key` on `GatewayClient.historical_bars` (default unchanged, trading unaffected). Tests:
scorecard 105/105, frontend benchmark 6/6. Note: after the close, when today's NIFTY close is not published yet,
the 30-minute beat asks the gateway again each time overnight; harmless, left as is.

## 5. What a redeploy does after this

| | The redeploy that installs this | Every redeploy after |
|---|---|---|
| Strategies, settings, ledgers, orders, fills, scorecard | Kept | Kept |
| Paper account | Resets to ₹10,00,000 one last time (it still lives in the container until this lands) | Kept |
| "Reset account" button | Only way to reset | Only way to reset |
| IBKR session | Asks for login again (IBKR design) | Same |

Server check: `CLEANUP_DATABASE_ON_START` must not be true.

## 6. Verification before re-enabling strategies

1. Full backend and frontend test suites green; before/after test that strategy decisions are identical on the same data.
2. After the redeploy: the next redeploy is the persistence proof (a reconnect does not restart the child); cash,
   positions and order numbers must be unchanged.
3. Run the clean-up (Strategies page, **Clean up books**: preview, then confirm); platform and broker both flat at
   ₹10,00,000.
4. Log in to Zerodha (token expires 06:00 IST daily); prices live.
5. Enable one strategy, watch one full entry; then the rest.

## 7. Order of work

F1+F12, F2, F3 first (they stop the error), then F4, F6, F5, F9, F10, F11, F8, F7. Every step with tests.
The "Reset account" button stays (manual only, refuses while positions are open). Every git push and Docker Hub
push needs the owner's explicit approval (the 11 Dec pushes were approved).

## 8. What was built (11 Dec 2026)

| Fix | Change | Tests |
|---|---|---|
| F13 | Supersedes the storage choice in the F1 row: the child creates nothing and uses the Backend's database and schema with the per-session prefix `ffb_<12 hex>_` (`FINFLOCK_POSTGRES_TABLE_PREFIX`) on tables, indexes, constraints and migration history. Broker image v5. | `tests/test_zerodha_broker_sessions.py` (prefix per session), `gateway/finflock_broker/tests/test_container.py` (creates nothing, bad prefix refused, names prefixed, migration-added names prefixed) |
| F1, F12 | (storage choice superseded by F13) `broker_gateway/services.finflock_database_environment`: a managed Zerodha child always gets PostgreSQL (explicit `FINFLOCK_BROKER_POSTGRES_*`, else the platform's own server), database `<DB>_<session hex>`; refuses a loopback host. Child `ensure_database.py`: sticky choice (existing database > existing schema > CREATE DATABASE > schema in the platform database when CREATE DATABASE is refused), written for `entrypoint.sh`; any failure stops the container. `config/settings.py`: `search_path` for the schema case. | `tests/test_zerodha_broker_sessions.py` (3 new), `gateway/finflock_broker/tests/test_container.py` (7 new) |
| F2 | `broker_gateway/sync.py`: executions and order rows matched by our `internal_id` first; two different internal ids are never one order; newest order first on a broker number; a reused execution id of another order is recorded under its own id (logged). Broker imports keyed by internal id when present. | `tests/test_broker_sync.py` (2 new: the exact 11 Dec case, newest-order fallback) |
| F3 | Same as F2: the snapshot re-sends recent executions, the fill now reaches the order, CANCEL_PENDING -> FILLED. | the 11 Dec test starts from CANCEL_PENDING |
| F4 | `oms/services.attribution_base_quantity`: a fill is split as a fraction of the planned net, in the books and in `reporting.attributed_fills` alike. Unchanged without a resize. | `tests/test_strategy_reporting.py` (resize and no-resize) |
| F5 | `rebalancing/services.strategy_claims_without_broker_position` + planner hold `STRATEGY_BOOKS_DO_NOT_MATCH_BROKER` (audit event `rebalance.books_mismatch`). Fires only on a proven mismatch: two broker snapshots agree, books unchanged since. | `tests/test_multi_strategy_fixes.py` (found / 5 never-fire cases / planner hold) |
| F6 | `_option_execution_stage`: the netted order is staged by its own direction (buy first, sell after). | 7 cases + an end-to-end two-condor test |
| F7 | Option plugin stores the original exit reason; ledger says "Exit in progress" once (repairs stored text). Frontend `useSelection`: nothing saved is changed before the data has loaded; default prefers a Zerodha session. | `tests/test_exit_gate_wiring.py`, `Frontend/tests/zerodha.test.tsx` (2 new) |
| F8 | `manage.py void_stale_strategy_positions --portfolio ID [--apply] [--measured-from DATE]`: voids claims the broker lacks at their own cost (`StrategySettlement` VOIDED), closes open orders as CANCELLED, sets Scorecard `measured_from`. Dry run by default; refuses while a strategy is enabled or broker positions are older than 15 min. Scorecard `_measured_from` rebases P&L to zero at the restart. The same logic (`apps/strategies/books_cleanup.py`) is behind the **Clean up books** button on the Strategies page (`GET/POST /api/v1/portfolios/<id>/books-cleanup/`): preview first, then confirm; the confirm carries the preview's fingerprint and is refused if anything changed. No roles (owner decision). | `tests/test_void_stale_strategy_positions.py` (6), `Frontend/tests/booksCleanup.test.tsx` (2), `tests/scorecard/test_measured_from.py` (2) |
| F9 | New model `allocation.StrategySettlement` (migration 0017). A broker EXPIRY execution closes every strategy claim at the settlement price (`oms/services.settle_strategy_claims`); P&L reads it; the Scorecard drops its own estimate for a leg the broker settled. | `tests/test_broker_sync.py` (expiry, replay) |
| F10 | Verified: only FRESH, LIVE prices within their age plan orders, entries and exits alike. | `tests/test_multi_strategy_fixes.py` (stale vs fresh control) |
| F11 | Shared layers (F1-F6, F9, F10) cover every strategy. Option plugin: after an expiry or void, an empty book with an old exit request resets the state; a new entry is still refused for an expiry already entered. Two iron condors with the 8 Dec strikes: both enter whole, overlaps settle internally, books equal the broker on every contract. | `tests/test_two_condors_one_portfolio.py` |

Not changed: Strategy-only-on-Zerodha (owner decision, 11 Dec: leave as is). Weekly CAGR overnight retries (harmless).

Broker image (F1 child changes): built from `gateway/finflock_broker` with
`docker buildx build --platform linux/amd64 --load -t docker.io/finflock/zerodha-finflock-broker:v4 .`, pushed
11 Dec, and pinned in `.env.example` (the Backend Dockerfile copies `.env.example` to `/app/.env`, so the pin is what
the server uses):
`FINFLOCK_BROKER_IMAGE=docker.io/finflock/zerodha-finflock-broker@sha256:db650bc4c4a9525a96cc4bfd046bf723c268ef3cea9b6fb5c3fe3fc953a95a50`
(linux/amd64). Checked locally before the push with a real `postgres:16`: a paper account survived deleting and
recreating the container, both with its own database and in the schema fallback (a role without CREATEDB); the
platform's `public` tables were untouched.

After the deploy, in order:
1. Zerodha session connected; wait one minute for a position snapshot.
2. Strategies page, **Clean up books**: read the preview, then **Confirm clean-up** (no server command needed;
   `manage.py void_stale_strategy_positions` does the same for whoever has a shell).
3. The proof of persistence is the next redeploy (a reconnect does not restart the child): cash, positions and
   order numbers must be unchanged. The account belongs to the Zerodha session: never delete the session and
   create a new one, that gives a new empty account. Only the Reset button resets it.
4. Enable one strategy, watch a full entry, then the rest.

## 9. Handover (for a new chat)

**Where things are (11 Dec 2026)**

| What | State |
|---|---|
| Backend | branch `zerodha_backend`, pushed: `8188195` (all F1-F12 + clean-up API), `9bf7b07` (pins broker image v4) |
| Frontend | branch `zerodha_frontend`, pushed: `f8dc228` (Clean up books button, session selection fix) |
| Remote | Bitbucket `finflocksystems/trading-engine` (one repo, separate backend and frontend branches) |
| Broker image | `docker.io/finflock/zerodha-finflock-broker:v4`, digest above (section 8) |
| Server | not redeployed yet; the owner redeploys through the platform and has NO shell on the server |
| Strategies | all paused by the owner; must stay paused until the clean-up is confirmed |
| `CLEANUP_DATABASE_ON_START` | `false` in `.env.example` (checked by the owner); must never be true |

**Where the code is**

| Topic | Files |
|---|---|
| Durable broker account (F1/F12/F13) | `apps/broker_gateway/services.py` (`finflock_database_environment`, `finflock_table_prefix`, `_platform_postgres`); `gateway/finflock_broker/ensure_database.py` (waits, creates nothing), `entrypoint.sh` (must stay LF), `config/table_prefix.py`, `config/prefixed_postgresql/base.py`, `config/settings.py` |
| Order and fill matching (F2/F3) | `apps/broker_gateway/sync.py` (`_matching_order`, `_by_broker_numbers`, `_sync_execution_row`) |
| Fill split (F4), expiry/void settlement (F9) | `apps/oms/services.py` (`attribution_base_quantity`, `settle_strategy_claims`); `apps/allocation/models.py` `StrategySettlement` + migration `0017_strategy_settlements`; `apps/strategies/reporting.py` |
| Seatbelt (F5), hedge-first staging (F6) | `apps/rebalancing/services.py` (`strategy_claims_without_broker_position`, `_option_execution_stage`) |
| Exit reason (F7) | `apps/strategies/plugins/options.py` (`EXIT_IN_PROGRESS`) |
| Clean-up (F8) | `apps/strategies/books_cleanup.py` (shared logic), `apps/strategies/views.py` `books_cleanup`, route in `config/urls.py`, `apps/strategies/management/commands/void_stale_strategy_positions.py`; frontend `src/features/strategies/BooksCleanupDialog.tsx`, button in `StrategiesPage.tsx` |
| Scorecard restart date | `apps/scorecard/scoring.py` `_measured_from`, `instances.py` (`measured_from` setting), `recorder.py` |
| Session selection | Frontend `src/stores/useSelection.ts` |

**How to run the tests**

- Backend: from `Backend/`, `python -m pytest` (settings `config.test_settings` from `pytest.ini`, SQLite in
  memory). Python 3.12 with `requirements.txt` installed; the 11 Dec run used a throwaway venv, so create your own.
- Broker child: from `Backend/gateway/finflock_broker/`, `python -m pytest tests` (its own `pytest.ini`). Do not run it
  in the same command as the backend suite (different Django settings).
- Frontend: from `Frontend/`, `npx vitest run`; type check `npx tsc --noEmit -p .`.
- Results on 11 Dec: backend 1,795 passed / 19 failed; frontend 168 passed / 15 failed. All failures existed before
  these changes and are unrelated: `test_full_recommendation_system.py` and `test_research.py` (research bundle
  byte counts), `test_env_example_platform.py` (2), one sometimes-failing execution readiness throttle test;
  frontend `app.test.tsx`, `BrokerInstrumentSearch.test.tsx`, `intelligenceEpisodes/Live` non-staff tests, one
  `zerodha.test.tsx` page test. Compare against this list, not against zero.
- Windows: Python writes in text mode create CRLF; `entrypoint.sh` must stay LF (`test_shell_scripts_use_lf`).

**What is left (owner's steps after the redeploy)**

1. Confirm every strategy is still paused (a redeploy does not change `enabled`).
2. Connect the Zerodha session; the paper account starts at ₹10,00,000 this one last time.
3. Wait about a minute for a fresh broker position snapshot (the clean-up refuses positions older than 15 minutes).
4. Strategies page, **Clean up books**: read the preview, **Confirm clean-up**.
5. Enable one strategy, watch one full entry, then the rest.
6. At the next redeploy: broker cash and positions must be unchanged (persistence proof).

**If something goes wrong**

- Zerodha container EXITED with a database error in its log: read the first lines (`Paper account tables: ...`
  names the database, schema and prefix). The child creates no database or schema (F13); it needs only the right
  to create tables in the Backend's own schema, which the Backend itself has. The child never falls back to
  container storage on purpose.
- Clean-up says "not fresh": the Zerodha session is not connected or no snapshot arrived yet; wait and reopen.
- Clean-up says "changed since the preview": reopen it and confirm the new preview.
- Never delete the Zerodha session to "fix" anything: a new session gets a new, empty account (the table prefix
  comes from the session id).

**Decided by the owner (do not reopen)**

- No admin or role checks for now: everything is open to the one user.
- Strategies are not limited to Zerodha only (11 Dec: leave as is).
- Reset of the paper account happens only through the manual Reset button.
- Every git push and Docker Hub push needs explicit approval each time.

