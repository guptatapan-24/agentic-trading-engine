# Review and fix plan: Zerodha broker and order management

Date: 18 Dec 2026. Branch `zerodha_backend` at `a003497`.

Updated 22 Dec 2026: findings E1 to E9 and Phase 6 added. They come from the first stress test on the Kite simulator (`KITE_SIMULATOR_PLAN.md`, Phase 1). Their line numbers are for branch `rachit-20261222-sim-phase1-stress-test` at `7523cd9`.

This file has two parts:

1. **Findings**: the mistakes found in the Zerodha broker code and the order management system (OMS), with file and line references, what goes wrong, how to fix it, and how to test it.
2. **Fix plan**: phases, in order of urgency, each with a checklist. Do the phases in order. Do not start a phase before the previous one is merged.

Scope reviewed:

- FinFlock simulated broker that trades on live Kite data: `gateway/finflock_broker/` (paper broker, Kite client, ticker, quotes, bars, worker, HTTP API, config).
- Backend side of the broker: `apps/broker_gateway/` (client, services, views, Zerodha login, sync, crypto).
- Order management and dispatch: `apps/oms/`, `apps/execution/dispatch.py`, `apps/risk/services.py`, `apps/strategy_engine/core/execution.py`, `apps/strategy_engine/broker_adapter.py`.

Earlier findings B1 to B14, S1 to S5 and C1 to C8 are in `docs/audit/broker_and_CAGR_Audit.md` and are tracked in `docs/audit/weekly_CAGR_and_broker_fix_plan.md`. They are not repeated here, with two exceptions where this review found that an earlier fix is incomplete (M1 extends B1, M2 extends B2). The earlier plan's open Phase 6 items (B9, B12, B13, B14, S3) stay in that plan.

Line numbers are for commit `a003497`. If a line has moved, find the quoted code by searching for it.

---

## Part 1: Findings

### Findings at a glance

| Id | Severity | Area | Summary |
|---|---|---|---|
| A1 | High | Security | Encryption master key and Kite API key and secret are committed in `.env.example` and baked into the image |
| A2 | High | Security | Any logged-in user can control every broker session; sign-up is open to anyone |
| A3 | Medium | Kite login | The Kite callback overwrites a valid token before checking which Zerodha user logged in |
| K1 | High | Kite session | After the broker child is recreated, the backend never re-sends the Kite token; the session stays disconnected |
| K2 | High | Kite session | A reconnect drops every market-data subscription and the backend is never told to resubscribe |
| K3 | Medium | Kite session | Any HTTP 403 from Kite is treated as an expired token and logs the session out |
| K4 | Low-Medium | Ticker | Ticker reconnect wait never resets; after a few drops every reconnect waits 30 s |
| K5 | Low | Ticker | A dead ticker is never reported; health stays "connected" with no ticks |
| L1 | High | OMS | Option order failures are never matched to their broker command; the order is stuck in BROKER_BLOCKED |
| L2 | High | OMS | An order whose gateway command failed stays UNKNOWN forever |
| L3 | High | OMS | An order rejected by the gateway keeps its cash reservation forever |
| L4 | Medium-High | OMS | A PLACE is sent whatever state its order is in; RETRY never expires; BROKER_BLOCKED cannot be cancelled |
| L5 | High | Paper broker | After a worker restart, resting limit orders and untriggered stops stop working |
| L6 | Medium-High | Strategy engine | Orders left in SUBMITTING after a crash are never reconciled |
| L7 | Medium | Strategy engine | An order is declared NOT_SUBMITTED while its gateway command may still run: duplicate exits |
| L8 | Low | OMS | A second cancel with the same key does nothing after the first cancel failed |
| M1 | Medium-High | Paper broker | A REST quote is used whatever its age (the B1 staleness fix is bypassed) |
| M2 | High | Paper broker | Buying back a losing short option is rejected for insufficient funds (B2 fix incomplete) |
| M3 | Medium | Paper broker | Incremental F&O margin can mix a cached fallback figure with a live Kite figure |
| M4 | High | OMS risk | Sell orders in BROKER_BLOCKED are not counted as reserved: oversell or naked short possible |
| M5 | Medium | OMS risk | A buy that closes a short gets the same cash check as an opening buy and can be held |
| M6 | Low | Paper broker | What-if margin is 0 for an MIS short with no price |
| H1 | Medium (unverified) | Paper broker | Expiry-day settlement may use a still-forming day candle or the last tick |
| H2 | Medium | Backend sessions | A health check running during a delete can bring a deleted session (and its container) back |
| H3 | Low | Backend sessions | Stale-CREATING recovery can queue two provision tasks |
| H4 | Low | OMS | A fill for an order the OMS marked REJECTED or EXPIRED can never be booked |
| H5 | Low | OMS sync | Two portfolios for the same account and session can be created; positions are then doubled |
| H6 | Low | Bars | An out-of-order tick lowers the volume baseline; volume is counted twice |
| H7 | Low | Paper broker | What-if without legs accepts a negative quantity |
| E1 | High | Board engine | The board engine treats only `DU...` accounts as paper, so it cannot paper-trade on a Zerodha (`FFP-...`) session. **Fixed on the Phase 6 branch** |
| E2 | Medium | Board engine / broker | The board engine asks for the front-month future as `CONTFUT`; the FinFlock broker refused it. **Fixed on the Phase 6 branch** |
| E3 | Medium | Strategy enable | Enabling a strategy is refused while any other strategy has no data yet (warming up, or market closed). **Fixed on the Phase 6 branch** |
| E4 | Low | Broker history | A day candle counts as still forming until 05:30 IST the next morning. **Fixed on the Phase 6 branch** |
| E5 | Medium | Operator alerts | A strategy refused at enable stays BLOCKED and disabled; nothing retries it and no alert fires. **Alert added on the Phase 6 branch** |
| E6 | High | Rebalancing | A steady target is rejected as `STALE_TARGET` after 15 minutes although the strategy re-confirms it every bar; its instrument is then frozen for every strategy |
| E7 | Medium | Rebalancing | A strategy whose target weight is below the instrument drift threshold (default 1%) can never open a position, and nothing says so |
| E8 | Medium (unverified) | Strategy warm-up | Three strategies were blocked by a warm-up timeout during the stress test; cause not confirmed |
| E9 | Info | Strategy risk policy | `STRATEGY_MAXIMUM_NOTIONAL` rejections in the stress test come from the test setup, not a defect |

---

### A. Security and Kite login

#### A1 (High): encryption master key and Kite API key and secret are committed

- **Where:** `.env.example:352` (`BROKER_SESSION_ENCRYPTION_KEY=` with a real key), `.env.example:372` (`KITE_API_KEY`), `.env.example:374` (`KITE_API_SECRET`). `Dockerfile:52` copies `.env.example` to `.env`, so the values are inside every image. `config/settings.py` loads `.env` with `override=False`, so they are used unless the platform's secret store sets the same names.
- **What goes wrong:** `apps/broker_gateway/crypto.py` derives everything from `BROKER_SESSION_ENCRYPTION_KEY`:
  - the Fernet key that encrypts every stored Kite access token, gateway bearer token, noVNC password and the IBKR username and password (`encrypted_*` fields in `apps/broker_gateway/models.py:58,59,76,131,132`);
  - the HMAC key for noVNC access tokens (`crypto.py:63-65`).

  Anyone with the repository or the image can therefore decrypt those secrets if they get database read access. They can also mint a valid noVNC token for any session id and open the IBKR desktop: `/novnc/` is routed before the login middleware, and the only check is `validate_novnc_access_token`. The Kite key and secret were committed on purpose on 2 Dec 2026, with a note to rotate them. They have not been rotated. The encryption key has no such note.
- **Already failing test:** `tests/test_env_example_platform.py` fails on `KITE_API_SECRET` (one of the 2 known failures in the full backend suite). It is guarding exactly this.
- **Fix:**
  1. Owner actions (outside the code, done first): regenerate the Kite API secret in the Kite developer console. Generate a new Fernet key (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`). Put `KITE_API_KEY`, `KITE_API_SECRET`, the new `BROKER_SESSION_ENCRYPTION_KEY`, the old key as `BROKER_SESSION_ENCRYPTION_KEY_PREVIOUS`, and a real `DJANGO_SECRET_KEY` into the platform's secret store.
  2. Code: `crypto.py` `_fernet()` returns a `MultiFernet` built from the current key followed by every key in `BROKER_SESSION_ENCRYPTION_KEY_PREVIOUS` (comma-separated, optional). Encrypt with the current key only; decrypt with any. Reuse the existing `Fernet(raw)` / sha256 fallback for each key. The noVNC HMAC keeps using the current key only (its tokens live 300 s).
  3. Code: new management command `apps/broker_gateway/management/commands/rotate_broker_secrets.py`. It re-encrypts each non-empty `encrypted_*` field listed above with `MultiFernet.rotate`, saves only changed rows, and prints counts only (never a value). Running it twice changes nothing the second time.
  4. Code: `apps/broker_gateway/configuration.py` refuses the leaked key the same way it refuses the example keys. Compare by SHA-256 of the key; do not write the leaked key itself into the code again.
  5. `.env.example`: replace the three lines with commented lines that say the value comes from the platform secret store, for example `# KITE_API_SECRET= (set in the platform secret store)`. Do not leave a blank `KEY=` line: the platform fails the deploy on it. Add `# BROKER_SESSION_ENCRYPTION_KEY_PREVIOUS=` as a commented line with a one-line explanation.
- **Tests (write first, they must fail first):** `tests/test_broker_secret_rotation.py`: a value encrypted with key X decrypts after the current key becomes Y and X is listed as previous; the command re-encrypts it so it decrypts with Y alone; a second run reports 0 changed; the leaked key (by hash) is reported invalid by the configuration check. `tests/test_env_example_platform.py` must then pass on `KITE_API_KEY` and `KITE_API_SECRET`.
- **Note:** the old values stay in git history. Rotation is what makes them useless; rewriting history is not needed and is not part of this plan.

#### A2 (High): any logged-in user can control every broker session; sign-up is open

- **Where:** `apps/core/views.py:144` (`auth_signup`: "Open sign-up: every account gets the same access"). `apps/broker_gateway/views.py:288-292` lists `BrokerGatewaySession.objects.all()`, and `serialize_session` (around line 240) adds a freshly minted `novnc_url` to every row. No view in `apps/broker_gateway/views.py` checks `is_staff` or any owner; `BrokerGatewaySession` has no owner field.
- **What goes wrong:** anyone who signs up can list every session and get a live noVNC link to every IBKR Gateway. They can also delete any session (kill switches, paused strategies, container removed), replace IBKR credentials, reset or change capital on any paper account, and start the Kite login on any Zerodha session.
- **Decision needed from the owner before coding.** Recommended, and the default for this plan:
  1. Sign-up off unless turned on: new setting `AUTH_SIGNUP_ENABLED` (env, default `false`). When off, `auth_signup` answers 403 with code `SIGNUP_DISABLED`. Add `AUTH_SIGNUP_ENABLED=false` to `.env.example` (with a value, not blank).
  2. Staff only for broker-session changes: one helper in `apps/broker_gateway/views.py` that returns 403 `{"code":"FORBIDDEN"}` unless `request.user.is_staff`. Use it on every state-changing broker-session endpoint (create, delete, credentials, reconnect, capital/reset/deposit, Zerodha login URL). `novnc_url` is only included in `serialize_session` for staff users. Plain GET of the session list stays open to logged-in users, without `novnc_url`.
  3. Before deploying, the owner marks the operator accounts as staff (`is_staff=True`).

  If the owner chooses differently, write the decision under the Phase 1 results and implement that instead.
- **Tests (first, failing):** `tests/test_broker_session_permissions.py`: a non-staff user gets 403 on each state-changing endpoint and no `novnc_url` in the list; a staff user gets the current behaviour; sign-up returns 403 when the setting is off and works when it is on. Existing tests that call these endpoints with a non-staff user must be updated to use a staff user. List them in the results.
- **Out of scope:** the frontend may need to hide buttons for non-staff users; CSRF (`csrf_exempt` with SameSite=Lax cookies) is not changed here.

#### A3 (Medium): the Kite callback overwrites a valid token before checking which Zerodha user logged in

- **Where:** `apps/broker_gateway/views.py:514-527`.
  ```python
  session = store_kite_token(session.pk, user_id=result["user_id"], access_token=result["access_token"])
  ...
  if exc.code == "KITE_USER_MISMATCH":
      BrokerGatewaySession.objects.filter(pk=session.pk).update(
          encrypted_kite_access_token="", zerodha_token_expires_at=None, updated_at=timezone.now())
  ```
- **What goes wrong:** the session holds user A's valid token. Someone logs in as user B. B's token replaces A's at once, with no check. The child refuses B, and the callback then blanks the token completely, leaving `zerodha_user_id = B`. A's valid token is lost. If the child is unreachable during the callback, B's token stays stored for the wrong user.
- **Fix:** in the callback, before `store_kite_token`: if `session.zerodha_user_id` is not empty and differs from `result["user_id"]`, do not store anything and redirect with `reason="KITE_USER_MISMATCH"` (status 409). Also keep the previous `encrypted_kite_access_token`, `zerodha_user_id` and `zerodha_token_expires_at` before storing; when the child still answers `KITE_USER_MISMATCH`, restore those three values instead of blanking them. A first login on a session with no `zerodha_user_id` works as today.
- **Tests (first, failing):** in `tests/test_zerodha_broker_sessions.py`: (1) session with user A and a valid token, callback for user B → A's token and user id unchanged, redirect reason `KITE_USER_MISMATCH`; (2) child answers 409 `KITE_USER_MISMATCH` → previous values restored.

---

### K. Kite session and market data (FinFlock broker child)

#### K1 (High): after the broker child is recreated, the backend never re-sends the Kite token

- **Where:** `apps/broker_gateway/zerodha.py:216-239` (`child_waiting_for_login`); child side `gateway/finflock_broker/gateway_service/views.py:28-37` (`readyz`); `apps/broker_gateway/services.py:572-586` (`zerodha_unconnected_status`); `apps/broker_gateway/services.py:195` (a new random `DJANGO_SECRET_KEY` for every child); `gateway/finflock_broker/gateway_service/kite_token.py:23-26,110-117`.
- **What goes wrong:**
  1. Every new child gets a new random `DJANGO_SECRET_KEY`. The child encrypts its stored Kite token with a key derived from `SECRET_KEY`. After the child is recreated (every redeploy), the stored token cannot be decrypted, `load_credential()` returns `None`, and the child waits for a login.
  2. The backend is meant to notice this and push the token again (`zerodha_unconnected_status` → `child_waiting_for_login` → `try_push_kite_token`). But the child's `readyz` answers `{"ok": false, "data": null, "error": {"code": "GATEWAY_NOT_READY", "details": {"status": "waiting_for_login", ...}}}`. `child_waiting_for_login` reads only `body["status"]`, `body["details"]["status"]` and `body["data"]`; it never reads `body["error"]["details"]["status"]`. So it always returns `False`.
  3. The session goes to DISCONNECTED and commands are disabled. The backend still holds a valid token, so the page does not ask for a login. Every order goes to BROKER_BLOCKED until someone logs in to Kite by hand.
  4. The tests do not catch it: `tests/test_zerodha_broker_sessions.py` (around lines 228, 456, 498-499) mock a top-level `{"details": {"status": "waiting_for_login"}}`, which is not what the child sends.
- **Fix:** in `child_waiting_for_login`, also check `body.get("error", {}).get("details")` (guard each level with `isinstance(..., dict)`). Change the test mocks to the real `readyz` shape. Do not change the child's response.
- **Tests (first, failing):** a test that serves the exact `readyz` body above and expects `child_waiting_for_login` to be `True`, and `zerodha_unconnected_status` to push the token and return STARTING. Build the body by calling the child's own `response(...)` shape as written above, not a hand-made shortcut.

#### K2 (High): a reconnect drops every market-data subscription and the backend is never told

- **Where:** `gateway/finflock_broker/gateway_service/services.py:378-383` (RECONNECT command), `gateway/finflock_broker/broker/finflock_adapter.py:100-102` (`connect()` clears subscriptions), `gateway/finflock_broker/gateway_service/management/commands/broker_worker.py:110-126` (the only place that changes `connection_generation` and sends `session.connected`). Backend side: `apps/market_streams/subscriptions.py:133,239` resubscribes only when `connection_generation` changes.
- **What goes wrong:**
  - The RECONNECT command calls `adapter.connect()`, which clears every subscription, but it does not change `connection_generation` and sends no `session.connected` event. The backend does not resubscribe. Every strategy's 5-second bars stop, with no error anywhere.
  - Second trigger: in the worker's connect block, if anything fails after `adapter.connect()` and before line 120 (for example a database error in `refresh_state` or `publish_snapshot`), the next loop finds `adapter.is_connected()` already true and skips the block for good. The result is the same, and `token_version` stays stale.
  - Triggered by the Reconnect button (`apps/broker_gateway/views.py:344`, `apps/core/views.py:355`).
- **Fix:**
  1. Move the "connected bookkeeping" (lines 118-123: set a new `connection_generation` and `token_version`, `publish_snapshot(state)`, persist `session.connected`) into one function in `gateway_service/services.py`. Call it from the worker block and from the RECONNECT branch after `adapter.connect()` succeeds.
  2. In the worker block, if any step after `adapter.connect()` raises, call `adapter.disconnect()` before re-raising, so the next loop connects again and runs the bookkeeping.
- **Tests (first, failing):** in `gateway/finflock_broker/tests/test_worker.py`, using the real adapter with the fake Kite already used there: (1) a RECONNECT command changes `connection_generation` and persists one more `session.connected` event; (2) a `DatabaseError` raised from the first `refresh_state` after connect leads, on the next loop, to a new generation and a `session.connected` event.

#### K3 (Medium): any HTTP 403 from Kite is treated as an expired token

- **Where:** `gateway/finflock_broker/broker/finflock/kite_client.py:83-85`; then `broker_worker.py:159-164` marks the token expired and disconnects.
  ```python
  if status == 403 or body.get("error_type") == "TokenException":
      raise KiteTokenError(..., error_type="TokenException")
  ```
- **What goes wrong:** Kite also answers 403 with other error types (for example `PermissionException`, for a call the app is not entitled to). Those become `KiteTokenError`. Expiry settlement calls `underlying_close` (historical candles) every second after the close, so one such 403 logs the whole session out. It happens again after every new login while that position is unsettled.
- **Fix:** raise `KiteTokenError` when `body.get("error_type") == "TokenException"`, or when the status is 403 and the body has no `error_type` (empty or not JSON). A 403 with any other `error_type` raises `KiteError` with that `error_type` and status.
- **Tests (first, failing):** in `gateway/finflock_broker/tests/test_kite_adapter.py`: 403 with `{"error_type": "PermissionException"}` raises `KiteError` (not `KiteTokenError`); 403 with `TokenException` raises `KiteTokenError`; 403 with an empty body raises `KiteTokenError`.

#### K4 (Low-Medium): ticker reconnect wait never resets

- **Where:** `gateway/finflock_broker/broker/finflock/ticker.py:200-212` and `_on_open` at lines 214-220.
- **What goes wrong:** `backoff` doubles after every drop and is never reset after a successful connection. After the fifth drop of the day, every drop waits 30 s (about six missing 5-second bars each time).
- **Fix:** in `_on_open`, set a flag (for example `self._opened = True`). In `_run`, after `run_forever` returns, if the flag is set, reset `backoff = 1` and clear the flag, before waiting.
- **Test (first, failing):** fake socket that opens and then drops, seven times. Expected waits: `[1, 1, 1, 1, 1, 1, 1]`. Today it gives `[1, 2, 4, 8, 16, 30, 30]`.

#### K5 (Low): a dead ticker is never reported

- **Where:** `gateway/finflock_broker/broker/finflock_adapter.py:151-156` (`is_connected` checks only that the ticker thread runs); `ticker.py:180-182` writes `connected`, `last_error`, `last_message_at`, but nothing reads them.
- **What goes wrong:** if the WebSocket keeps failing for any reason other than a 403 (DNS, 429, network), no ticks arrive, while health and readiness say "connected".
- **Fix:** report, do not block. Add `ticker: {"connected", "last_message_at", "last_error"}` to the child's `health` and `diagnostics` answers. When the market is open (use the existing market calendar) and the ticker has not been connected, or has had no message, for more than 60 s, add a warning to the diagnostics. Do not change `is_connected()`.
- **Test (first, failing):** health includes the `ticker` block; diagnostics include the warning when the fake ticker is disconnected during market hours, and not outside market hours.

---

### L. Order lifecycle: stuck, lost or duplicate orders

#### L1 (High): option order failures are never matched to their broker command

- **Where:** `apps/execution/dispatch.py:35-39` (`GATEWAY_TYPES`), `apps/execution/dispatch.py:610-613` (`_matching_gateway_command`), `apps/execution/dispatch.py:1184-1191` (`_command_for_gateway_event`). Fallback: `apps/broker_gateway/sync.py:442-455`.
- **What goes wrong:** OPT orders are sent with `client.place_option_order` (`dispatch.py:471-472`). The child stores them as `PLACE_OPTION_ORDER` (`gateway_service/views.py:321`) and reports `command.failed` / `command.place_option_order.completed` with that type. The backend lookup only knows `PLACE_ORDER`, `MODIFY_ORDER`, `CANCEL_ORDER`, so it returns `None`. The fallback in `sync.record_gateway_command_failure` then forces the order to BROKER_BLOCKED, retryable or not. The BrokerCommand stays ACKNOWLEDGED, so nothing retries it. BROKER_BLOCKED is not terminal, so the cash reservation is never released, and the order cannot be cancelled. A margin rejection, which should give REJECTED, also ends up here. Uncertain-command recovery never matches option command rows either.
- **Fix:** in both lookups, treat `PLACE_OPTION_ORDER` as a PLACE. In `_command_for_gateway_event`, add `"PLACE_OPTION_ORDER": BrokerCommand.CommandType.PLACE`. In `_matching_gateway_command`, for a PLACE command accept rows whose `command_type` is `PLACE_ORDER` or `PLACE_OPTION_ORDER`. Combo orders are sent by the strategy engine directly, not through BrokerCommand, so they are out of scope here.
- **Tests (first, failing):** in `tests/test_broker_command_dispatch.py`: an OPT order whose child reports `command.failed` with `command_type=PLACE_OPTION_ORDER`, `retryable=false` → command FAILED, order REJECTED; with `retryable=true` → command UNCERTAIN (then see L2); `command.place_option_order.completed` → command ACKNOWLEDGED.

#### L2 (High): an order whose gateway command failed stays UNKNOWN forever

- **Where:** `apps/execution/dispatch.py:1224-1225` (retryable failure → `_mark_uncertain`), `apps/execution/dispatch.py:628-668` (`reconcile_uncertain_command`), child `gateway/finflock_broker/gateway_service/views.py:145` (`non_submission_established`).
  ```python
  "non_submission_established": not commands and reference is None and broker_order is None
  ```
- **What goes wrong:** a retryable `command.failed` (for example "Kite is not connected") makes the command UNCERTAIN and the order UNKNOWN. Recovery asks the child for the order's state. Because a FAILED command row exists, `non_submission_established` is false, and FAILED is not in `ACTIVE_GATEWAY_COMMAND_STATUSES`. So the command goes back to UNCERTAIN every time, for ever. Effects:
  - the order's quantity stays reserved in `_reserved_sell_quantity`, so later exits of that instrument are rejected;
  - readiness raises `UNRESOLVED_UNCERTAIN_ORDER`, which blocks activating any strategy.
- **Fix (backend side, in `reconcile_uncertain_command`):** after the existing `broker_order` / `reference` check and the "active command" check, add a branch. When the matched gateway command has `status == "FAILED"` and there is no `broker_order` and no reference broker id, the child has established that nothing reached the broker. Call `_mark_failed(command.pk, matched.get("last_error") or "Gateway command failed before submission", matched)`.
  - In `apps/oms/services.py` `ALLOWED`, add `"REJECTED"` to the set for `"UNKNOWN"` (this one edge only), so `_mark_failed` can move the order out of UNKNOWN.
  - Before coding, confirm in `gateway/finflock_broker/broker/finflock/paper.py` that a failed PLACE leaves no `PaperOrder` row: `place` must run in one `transaction.atomic` that rolls back on the exception. If a failed PLACE can leave a broker order behind, stop and report instead of applying this fix.
- **Tests (first, failing):** in `tests/test_broker_command_dispatch.py`: an UNCERTAIN PLACE whose `order_state` returns one FAILED command, no reference and no broker order → command FAILED, order REJECTED, reservation released (see L3). With a broker order present → ACKNOWLEDGED, as today.

#### L3 (High): an order rejected by the gateway keeps its cash reservation forever

- **Where:** `apps/execution/dispatch.py:342-374` (`_mark_failed`). The reservation is created ACTIVE in `apps/risk/services.py:641-648`. Only `apps/oms/services.py:284-286` (FILLED), `apps/broker_gateway/sync.py:404-406` (broker terminal status) and `apps/strategies/books_cleanup.py:143-146` call `settle_order_reservation`. `sync_account_summary` only releases CONSUMED reservations (`sync.py:111`).
- **What goes wrong:** when a PLACE fails at the gateway, `_mark_failed` moves the order to REJECTED but never calls `settle_order_reservation`. The ACTIVE reservation keeps counting against available cash in every later BUY check (`risk/services.py:617-618`). Each rejected buy lowers usable cash for good.
- **Fix:** in `_mark_failed`, after the order is moved to REJECTED, call `settle_order_reservation(order, "REJECTED")` (import from `apps.risk.services`, as `sync.py` does). Only when the transition to REJECTED actually happened.
- **Tests (first, failing):** a BUY intent with an ACTIVE reservation whose PLACE fails with a non-retryable error → reservation RELEASED with `released_at` set; a second BUY's cash check no longer counts it.
- **Phase 0 check:** count ACTIVE reservations whose order is REJECTED on the deployed DB (query in Phase 0).

#### L4 (Medium-High): a PLACE is sent whatever state its order is in; RETRY never expires; BROKER_BLOCKED cannot be cancelled

- **Where:** `apps/execution/dispatch.py:489-509` (`_begin_sending`), `apps/execution/dispatch.py:427-465` (`_final_dispatch_checks`), `apps/execution/dispatch.py:43-46` (`_backoff`), `apps/execution/dispatch.py:232-243` (cancel states), `apps/strategies/books_cleanup.py:131-136`.
- **What goes wrong:**
  - Neither `_begin_sending` nor `_final_dispatch_checks` checks whether the order is CANCEL_PENDING, CANCELLED or REJECTED. A timed-out rebalance cancels a QUEUED order while its PLACE is still pending; the PLACE is claimed first and sent anyway, and a market order fills before the cancel arrives. `books_cleanup` marks orders CANCELLED without touching their BrokerCommand, so a pending PLACE still goes out, and the platform shows CANCELLED while the order is live at the broker.
  - A PLACE in RETRY is retried every 300 s at most, with no time limit, so a DAY order blocked by a kill switch can go out hours later or the next morning.
  - BROKER_BLOCKED is not in the cancellable states, so such an order cannot be cancelled at all.
- **Fix:**
  1. In `_begin_sending`, for a PLACE: if the order status is CANCEL_PENDING, CANCELLED, REJECTED, EXPIRED or FILLED, do not send. Mark the command FAILED with reason `ORDER_NOT_SENDABLE` (set fields as `_mark_failed` does, without changing the order). If the order is CANCEL_PENDING, move it to CANCELLED with event key `broker-command:{command.pk}:not-sent`, and release its reservation with `settle_order_reservation(order, "CANCELLED")`. Return `False`.
  2. RETRY expiry: in the place where RETRY commands are claimed, a PLACE whose order has `time_in_force == "DAY"` and whose command was created before today's session close (IST, use the market calendar) is not sent after the close. Mark it FAILED with reason `DAY_ORDER_EXPIRED_BEFORE_SEND`, move the order to EXPIRED if `ALLOWED` permits it, else REJECTED, and release the reservation.
  3. Cancel of a BROKER_BLOCKED order: in `request_order_cancellation`, if the order is BROKER_BLOCKED and its PLACE command was never acknowledged by the gateway (no `gateway_command_id` and no `broker_order_id`), cancel it locally. Mark the PLACE command FAILED (`CANCELLED_BEFORE_SEND`), move the order to CANCELLED (add `"CANCELLED"` to `ALLOWED["BROKER_BLOCKED"]`), and release the reservation. Otherwise keep the current behaviour.
- **Tests (first, failing):** (1) order CANCEL_PENDING with a PENDING PLACE → nothing sent, command FAILED, order CANCELLED; (2) order CANCELLED by `books_cleanup` with a PENDING PLACE → nothing sent; (3) DAY PLACE in RETRY claimed after 15:30 IST → not sent, order EXPIRED or REJECTED; (4) BROKER_BLOCKED order never sent → cancel succeeds locally.

#### L5 (High): after a worker restart, resting limit orders and untriggered stops stop working

- **Where:** `gateway/finflock_broker/broker/finflock/quotes.py:9-13` (`_SEQUENCE = itertools.count(1)`), `gateway/finflock_broker/gateway_service/models.py:159` (`last_quote_sequence` stored in the DB), `gateway/finflock_broker/broker/finflock/paper.py:750-752` (`_rest`) and `paper.py:786-794` (untriggered stop).
- **What goes wrong:** the quote sequence restarts at 1 in every new process, but `PaperOrder.last_quote_sequence` is kept in the database. Both paths skip any quote whose sequence is not larger than the stored one. After a restart (deploy or crash), an order that had stored, say, 500,000 ignores every quote until the new counter passes 500,000, which is usually the rest of the day. Stop-losses do not trigger and limits do not fill.
- **Fix:** start the counter from the wall clock in microseconds: `_SEQUENCE = itertools.count(int(time.time() * 1_000_000))`. It keeps increasing across restarts and fits the `BigIntegerField`. Before changing it, grep for `sequence` in `gateway/finflock_broker` and confirm nothing assumes small values (for example a test that expects 1, or a comparison against a constant). Note any test you change in the results.
- **Tests (first, failing):** in `gateway/finflock_broker/tests/test_paper_executor.py`: a working BUY LMT with `last_quote_sequence = 500000`; after `quotes._SEQUENCE` is re-created as a fresh process would create it, a quote with ask below the limit fills it. Same for an untriggered SELL stop with LTP below the stop. Write the test so it re-creates the counter the way module import does, not by setting a small number by hand.

#### L6 (High): strategy-engine orders left in SUBMITTING after a crash are never reconciled

- **Where:** `apps/strategy_engine/core/execution.py:40-41`, `:264`, `:561-566`, `:305`, `:579`.
  ```python
  OPEN_ORDER_STATES = ("SUBMITTING", "SUBMITTED", "PARTIAL", "UNCERTAIN", "CANCEL_REQUESTED")
  ACTIVE_ORDER_STATES = ("SUBMITTED", "PARTIAL", "UNCERTAIN", "CANCEL_REQUESTED")
  ```
- **What goes wrong:** the engine writes the order as SUBMITTING and the position as PENDING_ENTRY or PENDING_EXIT, then calls `gw.place()`, which can block for up to 20 s. If the worker is killed in that window (deploy, out of memory), the row stays SUBMITTING. `reconcile()` reads only `ACTIVE_ORDER_STATES`, and nothing reads `OPEN_ORDER_STATES`. If the order reached the broker and filled, the P&L is never booked. If not, a short option is never exited and never managed again; an entry blocks the strategy for good.
- **Fix:** at the start of `reconcile()` (line 305) and in the loop at line 579, move SUBMITTING rows older than `execution.order_timeout_seconds` to UNCERTAIN (detail: "Left in SUBMITTING; worker stopped during submit"). The existing UNCERTAIN handling then asks the gateway and resolves them. Do not touch SUBMITTING rows younger than that; they may still be in `gw.place()`.
- **Tests (first, failing):** in `tests/strategy_engine/test_execution.py`: an order row SUBMITTING with timestamp older than the timeout and a fake gateway that reports it filled → reconcile books the fill and the position becomes OPEN (or closed for an exit). A SUBMITTING row 1 s old is left alone.

#### L7 (Medium, plausible): an order is declared NOT_SUBMITTED while its gateway command may still run

- **Where:** `apps/strategy_engine/broker_adapter.py:446-459` (`order_status`) and `apps/strategy_engine/core/execution.py:310-323`.
- **What goes wrong:** `order_status` returns `None` whenever there is no broker order and no FAILED command, including when the gateway command is still PENDING or PROCESSING. After 3 × 60 s the engine marks the order NOT_SUBMITTED and drops the pending position. For an exit, the position goes back to OPEN and a second exit is sent. If the first command then runs, both fill and the position flips.
- **Fix:** in `order_status`, when any command for the ref has a status other than FAILED and other than COMPLETED (for example PENDING, PROCESSING, UNKNOWN), return `{"status": "PendingSubmit", "filled": 0.0, "remaining": 0.0, "avg_fill_price": 0.0, "order_id": None, "perm_id": None, "log": ["Gateway command still pending"]}`. Check that `execution.py` treats `PendingSubmit` as "still open" (it maps IBKR status names). If it does not, stop and report rather than adding a new mapping.
- **Tests (first, failing):** `order_state` returning one PROCESSING command and no broker order → not NOT_SUBMITTED after the timeout, and no second exit sent.

#### L8 (Low): a second cancel with the same key does nothing after the first cancel failed

- **Where:** `apps/execution/dispatch.py:244-262`, `apps/rebalancing/services.py:917-921` (constant key `"rebalance-timeout"`).
- **What goes wrong:** after a failed CANCEL, `_mark_failed` puts the order back to its prior status. The next timeout pass uses the same event key and the same command key. `transition` finds the history row and returns without change, and `enqueue_broker_command` returns the old FAILED command. Nothing is sent again, so a resting order whose first cancel failed is never cancelled.
- **Fix:** in `rebalancing/services.py`, make the key unique per attempt: append the number of earlier FAILED CANCEL commands for that order (for example `f"rebalance-timeout:{failed_cancels}"`). Do not change `request_order_cancellation`.
- **Test (first, failing):** first rebalance-timeout cancel fails; the second pass creates a new CANCEL command and the order becomes CANCEL_PENDING.

---

### M. Margin, funds and price gates

These change what the broker or the risk checks accept. Per the project rules they need a before/after replay (Phase 4).

#### M1 (Medium-High): a REST quote is used whatever its age (B1 fix bypassed)

- **Where:** `gateway/finflock_broker/broker/finflock/market.py:132-143`.
  ```python
  if cached is not None and cached.age_seconds(now) <= max_age and circuits_known:
      return cached
  fresh = self.refresh([instrument]).get(instrument.token)
  ...
  if fresh is not None:
      return fresh            # age never checked
  ```
- **What goes wrong:** B1 made `Quote.age_seconds` use the exchange time. But when the cached quote is stale, `KiteMarket.quote` fetches a REST quote and returns it without checking its age. On a closed day, or for a halted stock, Kite returns yesterday's book with yesterday's timestamp. `paper.place` only checks for `None`, so the order is accepted and then fills against yesterday's book. The B1 test passes because it uses the fake market in `gateway/finflock_broker/tests/conftest.py:77`, not `KiteMarket`.
- **Fix:** return `fresh` only if `fresh.age_seconds(now) <= max_age`; otherwise fall through to the existing last line (which returns `None` for a stale cache).
- **Phase 0 check first:** on a normal trading day, read Kite's REST quote for a far out-of-the-money NIFTY option strike and compare its `timestamp` and `last_trade_time` with the current time. Find out which of the two `Quote.exchange_time` is built from (`gateway/finflock_broker/broker/finflock/quotes.py` and `kite_client.py`). If it is `last_trade_time` and quiet strikes are minutes old, this fix would reject orders on quiet strikes: stop and report before coding.
- **Tests (first, failing):** in `gateway/finflock_broker/tests/test_kite_adapter.py`, using the real `KiteMarket` with a fake client: at 25 Dec 2026 10:00 IST, a REST quote stamped 24 Dec → `quote()` returns `None`. A REST quote stamped 2 s ago → returned.

#### M2 (High): buying back a losing short option is rejected for insufficient funds (B2 fix incomplete)

- **Where:** `gateway/finflock_broker/broker/finflock/paper.py:488-497` (`_requirement`, F&O branch), used at `paper.py:526`.
  ```python
  margin = max(ZERO, after - before)
  if kind == "OPT" and side == "BUY":
      cash_needed = reference * quantity
  return cash_needed + margin + estimate, (cash_needed + margin) > 0
  ```
- **What goes wrong:** a BUY that closes a short option still has `cash_needed = premium × qty`, so `adds_risk` is true, so the unrealised loss stays blocked. The margin the exit frees (`after - before < 0`) is clamped to 0 and never credited. Example: ₹10 L capital, short 225 NIFTY 26000 CE at 100, option at 400; buy-to-close at 400.05 → `FFP_INSUFFICIENT_FUNDS Required 90074.86, available 77410.85`. The function's own docstring says exits are never refused because of the loss they close. The B2 test only covers futures.
- **Fix:** in the F&O branch, read the held quantity the same way the EQ branch does (`PaperPosition` for `account`, `inst.conid`, `product`). If the order only reduces the position (held < 0 and side BUY, or held > 0 and side SELL, and `quantity <= abs(held)`), return `(max(ZERO, cash_needed + (after - before)) + estimate, False)`. Leave every other case as it is.
- **Tests (first, failing):** in `gateway/finflock_broker/tests/test_audit_money.py`: the example above is accepted; a buy larger than the short (a flip) is still checked as today; a naked buy is unchanged.

#### M3 (Medium): incremental F&O margin can mix a cached fallback figure with a live Kite figure

- **Where:** `gateway/finflock_broker/broker/finflock/paper.py:196-216` (`_risk_margin`, 30 s cache keyed by legs only), used at `paper.py:489-492` and in `what_if` (`paper.py:1018-1019`).
- **What goes wrong:** `before` and `after` are cached separately. After a short Kite basket-margin outage, `before` can be the cached fallback (often about twice Kite's SPAN) while `after` is a live Kite figure. `after - before` is negative, clamped to 0, `adds_risk` becomes false, and a new naked short is admitted with almost no margin: reproduced as requirement 50.88 for a new naked short of 150 PE. The opposite mix rejects valid orders.
- **Fix:** in `_requirement` and in `what_if`, keep the source returned by `_risk_margin` for `before` and for `after`. If the two sources differ, recompute both with `self._fallback_margin(...)` on the same legs and use those two figures.
- **Tests (first, failing):** cache `before` as fallback, make the fake Kite basket margin return a figure for `after`; a new naked short's requirement uses fallback for both and `adds_risk` is true.

#### M4 (High): sell orders in BROKER_BLOCKED are not counted as reserved

- **Where:** `apps/risk/services.py:18-25` (`ACTIVE_ORDER_STATUSES` has no BROKER_BLOCKED), `apps/risk/services.py:67-75` (`_reserved_sell_quantity`). Retry path: `apps/execution/dispatch.py:409-418`, `:495-505`.
- **What goes wrong:** a SELL whose final dispatch check failed goes to BROKER_BLOCKED with its command in RETRY, and is later sent automatically. While it is BROKER_BLOCKED its quantity is not reserved. A second SELL of the same instrument is approved, both are sent, and the account sells twice what it held: a stock short or a naked option short, even though short selling is disabled.
- **Fix:** add `RESERVED_SELL_ORDER_STATUSES = ACTIVE_ORDER_STATUSES | {"BROKER_BLOCKED"}` and use it only in `_reserved_sell_quantity`. Do not change `ACTIVE_ORDER_STATUSES`; it is used elsewhere.
- **Tests (first, failing):** long 50; SELL 50 order in BROKER_BLOCKED; a second SELL 50 is rejected with the existing "exceeds available unreserved long position" check.

#### M5 (Medium, plausible): a buy that closes a short gets the same cash check as an opening buy

- **Where:** `apps/risk/services.py:614-640`.
- **What goes wrong:** a BUY that closes an existing short option or stock position is cash-checked like an opening BUY. `available_cash` is the broker's AvailableFunds, already net of margin (`apps/broker_gateway/sync.py:106`). When the short is losing, funds shrink exactly when the buy-back is needed, so the stop or exit is HELD and keeps re-queuing.
- **Fix:** before the cash check, read the portfolio's position in the instrument (`PortfolioPosition` for `intent.portfolio`, `intent.instrument`). If it is short and `approved <= abs(quantity)`, skip the `available_cash` HELD decision for this intent. Still create the reservation as today. If `approved` is larger than the short, keep the check unchanged. Kill-switch behaviour is documented as deliberate (`risk/services.py:318-320`) and is not changed.
- **Tests (first, failing):** short 2 lots of an option, `available_cash` below the buy-back notional → a BUY of 2 lots is APPROVED; a BUY of 3 lots is HELD as today.

#### M6 (Low): what-if margin is 0 for an MIS short with no price

- **Where:** `gateway/finflock_broker/broker/finflock/paper.py:1002-1003, 1012-1013`.
- **What goes wrong:** a leg is marked unpriced only for OPT BUY and EQ BUY. An MIS SELL with no price gets `price = 0` and margin 0, so the engine's margin gate passes. Only matters when `FINFLOCK_EQUITY_PRODUCT=MIS`.
- **Fix:** change the condition so an EQ leg with product MIS and no price is unpriced on either side: `kind == "EQ" and (product == "MIS" or (product == "CNC" and side == "BUY"))`.
- **Test (first, failing):** with the equity product MIS, what-if for SELL 1000 of a stock with no quote returns `init_margin_change` `None` and `margin_source` `unknown`.

---

### H. Lower priority

#### H1 (Medium, unverified): expiry-day settlement may use a forming day candle or the last tick

- **Where:** `gateway/finflock_broker/broker/finflock/paper.py:914, 925-927`, `gateway/finflock_broker/broker/finflock/market.py:156-174`.
- **What may go wrong:** settlement runs at the first pass at or after 15:30:00 IST. `underlying_close` reads Kite's day candle for today. At 15:30:01 that candle is likely still forming, so its close is the last tick, not NSE's official close. If it is missing, the last tick is used directly. Either way the normal expiry day is settled as before the S2 fix.
- **Verify first (Phase 0):** on an expiry day, read the NIFTY day candle from Kite at about 15:31, 15:40 and 16:00 IST and compare each close with NSE's official closing value. Only if the 15:31 value differs from the official close, implement the fix below.
- **Fix (only if verified):** new config value `FINFLOCK_EXPIRY_SETTLE_AFTER` (default `15:45` IST). On the expiry day, do not settle before that time. Between that time and 16:30 use `underlying_close` only. After 16:30, fall back to the last price as today, with a warning log.
- **Test:** at 15:31 on expiry day nothing settles; at 15:46 it settles at the day candle's close; at 16:31 with no candle it settles at the last price.

#### H2 (Medium, plausible): a health check during a delete can bring a deleted session back

- **Where:** `apps/broker_gateway/services.py:785-864` (`inspect_gateway_session` writes status), `services.py:633-636` (`_handle_missing_child`), `services.py:952` (`_provision_finflock_session`), `apps/broker_gateway/tasks.py:88-95, 124-143`.
- **What goes wrong:** `delete_session` sets STOPPING, calls the container delete (up to 10 s), then sets DELETED. A health check running at the same time takes the row lock for its final write but does not check for STOPPING or DELETED. It can write DISCONNECTED over DELETED. The next pass sees no container and re-provisions it, so the session reappears with a new container. The `except` branches in `tasks.py` that write ERROR have no status filter either.
- **Fix:** in every final status write in `inspect_gateway_session` and in the `tasks.py` error writes, skip the write when the locked row's status is STOPPING or DELETED, or `deleted_at` is set. In `_handle_missing_child` and `_provision_finflock_session`, return without action when `deleted_at` is set.
- **Test (first, failing):** a session marked DELETED while an inspect is in flight (simulate by setting DELETED between the inspect's read and its final write) stays DELETED, and no provision task is queued.

#### H3 (Low): stale-CREATING recovery can queue two provision tasks

- **Where:** `apps/broker_gateway/tasks.py:70-84`.
- **Fix:** in the conditional update that claims a stale CREATING session, also filter on `last_checked_at__lt=stale_before`, and only call `provision_broker_session.delay` when the update count is 1.
- **Test:** two overlapping runs over the same stale session queue one provision.

#### H4 (Low): a fill for an order marked REJECTED or EXPIRED can never be booked

- **Where:** `apps/oms/services.py:13-22` (`ALLOWED` has no entry for REJECTED or EXPIRED), `apps/oms/services.py:245-249`; caller `apps/broker_gateway/sync.py:503-505, 524`.
- **What goes wrong:** if a fill arrives for an order the OMS has marked REJECTED or EXPIRED (for example after the L2 or L4 fixes mark an order REJECTED or EXPIRED that the broker did execute), `transition` raises "Invalid order transition". The execution row fails on every snapshot and stays an EXECUTION reconciliation break, which blocks trading on the account. The real position and cash are never booked in the OMS.
- **Fix:** in `_sync_execution_row`, extend the existing "move to ACKNOWLEDGED before applying" set at line 503 to include REJECTED and EXPIRED, with a history row whose reason says the broker reported an execution for an order marked rejected or expired, and a `logger.error` line. The fill is then booked like any other.
- **Test (first, failing):** order REJECTED, execution row arrives → fill booked, order FILLED, error logged.

#### H5 (Low, plausible): two portfolios for the same account and session double the positions

- **Where:** `apps/broker_gateway/sync.py:52-56` (`ensure_account`, check then create, no lock), `apps/broker_gateway/services.py:349-352` (same under a different lock), `apps/broker_gateway/sync.py:185-195` (writes the broker's full quantity into every portfolio of the account and session). No unique constraint on `TradingPortfolio(account, gateway_session)`.
- **Fix:** first run the Phase 0 query for duplicates. If there are none, add a `UniqueConstraint(fields=["account", "gateway_session"], condition=Q(gateway_session__isnull=False), name="unique_portfolio_per_account_session")` with a migration, and change both creation sites to `get_or_create`. If duplicates exist, stop and report: merging them is a data decision for the owner.
- **Test:** calling `ensure_account` twice for the same account and session returns the same portfolio; creating a second one raises `IntegrityError`.

#### H6 (Low): an out-of-order tick makes volume count twice

- **Where:** `gateway/finflock_broker/broker/finflock/bars.py:78-88`. `last_volume` is updated before the check that drops a tick older than the open bar.
- **Fix:** move the late-tick check (lines 86-88) above the `last_volume` update, so a dropped tick does not change the baseline.
- **Test (first, failing):** ticks with cumulative volume 1000, 1100 (late, previous window), 1150 → the bar's volume is 150, not 200.

#### H7 (Low): what-if without legs accepts a negative quantity

- **Where:** `gateway/finflock_broker/gateway_service/views.py:364-366`, `gateway/finflock_broker/broker/finflock_adapter.py:435-436`.
- **Fix:** validate `quantity` there the same way the order endpoint does (positive Decimal); answer 400 `INVALID_REQUEST` otherwise.
- **Test:** quantity `-5` → 400.

---

### E. Engine findings from the Kite simulator stress test (22 Dec 2026)

Found by running the whole stack on the Kite simulator (`docker-compose.sim.yml`) during market hours on 22 Dec 2026, from 14:05 IST, with 25 strategies on 1-minute bars: 22 stock strategies on five plugins, and NIFTY RPS, iron condor and put credit spread. Everything except the Kite connection is the real code, so these findings also apply with real Zerodha. Findings about the simulator itself stay in `KITE_SIMULATOR_PLAN.md`. E1 to E5 are F1 to F5 in that file.

#### E1 (High): the board engine cannot paper-trade on a Zerodha session

- **Where:** `apps/strategy_engine/broker_adapter.py:140` (`status()`, `paper_account`), `apps/strategy_engine/core/execution.py:78-79` (`mode()`).
- **What goes wrong:** an account counts as paper only if it starts with `DU` (IBKR's paper prefix). The FinFlock broker child names its paper account `FFP-<user id>` (`gateway/finflock_broker/broker/finflock_adapter.py:123`). A PAPER request on Zerodha therefore becomes DISABLED with "PAPER mode requires a paper account (DU...)".
- **Fix (done):** `_paper_prefix(session)` at `broker_adapter.py:65`: `FFP-` for ZERODHA sessions, `DU` for IBKR. Live Kite user ids look like `AB1234` and can never start with `FFP-`. The `mode()` message names both prefixes.
- **Test:** `tests/strategy_engine/test_paper_account.py`. Zerodha `FFP-SIM001` on a paper session counts as paper; Zerodha live `AB1234`, IBKR live `U...`, and `FFP-...` on an IBKR session do not; the board engine reaches effective PAPER on a FinFlock paper session. Committed failing (2 of 6), then passing.

#### E2 (Medium): the board engine cannot get the front-month future from the FinFlock broker

- **Where:** engine side `apps/strategy_engine/broker_adapter.py` (`future_front()` qualifies `CONTFUT`; `daily_bars("future")` asks for 2 years of `CONTFUT` daily history). Broker side `gateway/finflock_broker/broker/finflock/instruments.py:299` (`qualify`), `gateway/finflock_broker/broker/finflock_adapter.py:274` (`historical_bars`).
- **What goes wrong:** the broker answered "Unsupported asset_class CONTFUT" and refused continuous history. The board engine's `future` and `future_daily` inputs were missing, so the four futures strategies could not run.
- **Fix (done, in the broker):** `CONTFUT` resolves to the nearest NFO future whose expiry close (15:30 IST) is still ahead, so it rolls after the close on expiry day. `CONTFUT` history is the front month's day candles with Kite's `continuous=1`. Intraday `CONTFUT` history is refused: Kite documents continuous candles for day bars only (marked TODO-verify in the code). **Why the broker:** the board engine speaks the IBKR-shaped gateway API, and mapping that API onto Kite is the broker's job. Resolving it in the engine would need a futures-list call the API does not have, and would make the engine broker-specific.
- **Test:** `gateway/finflock_broker/tests/test_kite_adapter.py`: `CONTFUT` qualifies as `NIFTY26DECFUT` and rolls to `NIFTY27JANFUT` at 15:30 IST on 29 Dec; daily history sends `continuous=1` to Kite for the front-month token; 5-minute `CONTFUT` history is refused. Committed failing, then passing.

#### E3 (Medium): enabling a strategy is refused while another strategy cannot have data yet

- **Where:** `apps/strategies/framework.py:287` (`_excused_activation_blocker`) and `:327` (`_validate_activation`); readiness `apps/execution/readiness.py` (`_execution_scope`, `MARKET_DATA_STALE`, `MARKET_RAW_PRODUCER_HEARTBEAT_STALE`).
- **What goes wrong:** the enable preflight excused only the enabling strategy's own missing data. Any other enabled strategy without fresh data blocked every further enable.
  - In market hours, a strategy still warming up blocked all others. In the stress test, enabling 25 strategies took 10 retry rounds, about 9.5 minutes, and every refusal was `MARKET_DATA_STALE`.
  - After the close, the block never clears, because no ticks arrive. Only one strategy could be enabled. The raw-producer heartbeat is also written only when a market event arrives (`apps/market_data/fallback.py`).
- **Owner decision (22 Dec 2026):** for the enable preflight only, another strategy's missing data is excused if that strategy is still warming up (ACTIVATING, SUBSCRIBING, WARMING_UP) or its NSE/BSE session is closed. The raw-producer heartbeat is excused under the same rule. A running strategy without data on an open market still blocks, and so does a market without a calendar here (for example IBKR `SMART`). The readiness report itself is unchanged.
- **Why it is safe:** an enable only subscribes and warms up; no order is sent until a live bar arrives. Readiness is read only by the enable preflight, the readiness view and the assistant, not by order dispatch. Market hours come from the shared NSE calendar (`apps/scorecard/calendar_service.py`, which includes holidays).
- **Fix (done):** `_excused_activation_blocker(blocker, instance, peers, now)` replaces the filter in `_validate_activation`. `_own_market_data_staleness` and its tests are unchanged.
- **Test:** `tests/test_activation_recovery.py` covers:
  - after the close and on a holiday, a running NSE strategy does not block;
  - in session, warming-up strategies do not block;
  - in session, a running strategy without data still blocks;
  - a `SMART` strategy after the close still blocks;
  - no other blocker is excused.
  
  Committed failing, then passing (13 passed).

#### E4 (Low): a day candle counts as still forming until 05:30 IST the next morning

- **Where:** `gateway/finflock_broker/broker/finflock/market.py:86` (`fetch_candles`).
- **What goes wrong:** a day candle is stamped 00:00 UTC of its IST date and was treated as forming until that stamp plus 24 hours, which is 05:30 IST the next day. Between 15:30 and 05:30 the newest daily bar was missing, so the board engine's regime read UNCERTAIN every night ("Daily history ends 2026-12-18, previous session is 2026-12-21").
- **Fix (done):** a day candle is closed at 15:30 IST of its date (`session_bounds`). The stamps are unchanged.
- **Test:** `test_kite_adapter.py`. The 21 Dec candle is present at 20:00 IST on 21 Dec and at 02:00 IST on 22 Dec. The 22 Dec candle is absent at 15:29 and present at 15:30. Committed failing, then passing.

#### E5 (Medium): a strategy refused at enable stays BLOCKED and nobody is told

- **Where:** `apps/strategies/framework.py:246` (`_activation_failure` sets `enabled=False, state=BLOCKED`), `apps/market_streams/services.py:325` (only warm-up and live-bar blocks auto-recover), `apps/core/operator_alerts.py`.
- **What goes wrong:** a strategy refused for a reason that can clear (a retryable refusal, for example readiness) is saved disabled and BLOCKED. Nothing re-enables it, and `compute_alerts` had no alert for it. In the 02:20 IST snapshot of 22 Dec, 24 strategies were BLOCKED and `operator_alerts` was empty.
- **Owner decision (22 Dec 2026):** an operator alert, no auto-recovery. A person enables the strategy again; nothing starts trading on its own.
- **Fix (done):** `_enable_refused()` at `operator_alerts.py:116`. It raises a WARNING `STRATEGY_ENABLE_REFUSED` for every strategy that is BLOCKED and disabled and whose latest enable action FAILED with `retryable=True`. It reads the stored flag, not the reason text.
- **Test:** `tests/test_operator_alerts.py`. The alert names the strategy and the reason. There is no alert for a permanent refusal (instrument without a qualified contract) or once the strategy runs again. Committed failing, then passing (22 passed).

#### E6 (High): a steady target goes `STALE_TARGET` after 15 minutes and freezes its instrument

- **Where:**
  - `apps/strategies/framework.py:601` (`_target_changed`) and `:677`: a new `StrategyTarget` is written only when type, weight or quantity changes.
  - `apps/rebalancing/coordinator.py:79-83` (`_target_freshness_time` = `target.run.completed_at`): the age is measured from the run that first created the target.
  - `coordinator.py:573`: rejection after `PORTFOLIO_TARGET_MAX_AGE_SECONDS` (900).
  - `coordinator.py:732` (`_isolate_rejections`): the rejected target's instrument is frozen.
- **What goes wrong:** a strategy evaluates every bar and re-confirms an unchanged target, but no new target row is written. The coordinator therefore sees the target as 15+ minutes old and rejects it. The isolation step then drops that instrument from the snapshot for **every** strategy on it.
  - Nothing is force-sold.
  - An entry not filled within 15 minutes is never retried until the signal changes.
  - A held position cannot be resized.
  - Another strategy on the same instrument cannot trade it.
- **Evidence (sim stack, 22 Dec 2026, 15:20 IST):**
  - Strategies #4, #5, #8, #14 and #15 had evaluated 18 seconds earlier, and had re-confirmed the same target 20 to 41 times. Their targets were rejected as 1,216 to 2,478 seconds old.
  - Over the session: 200 `STALE_TARGET` rejections across 17 strategies, and 17 instruments frozen at times.
  - RELIANCE was frozen in 15 snapshots because #1's steady target went stale, which also blocked #21 (RSI on the same stock).
  - On the 16 Nov 2026 IBKR stack this rejected the whole snapshot. Today the snapshot stays READY and only the instrument is frozen.
- **Fix options (owner decision needed):**
  - **(a) Recommended.** Record the latest confirming run on the target: a new nullable field, for example `confirmed_at`, set on the existing active target whenever an evaluation re-confirms it unchanged. `_target_freshness_time` uses it when set. Needs a migration.
  - **(b)** No migration: in the coordinator, measure age from the strategy's latest COMPLETED run after the target. A run that returned no targets must not count as a confirmation, which is the risk of this option.
- **Gate change:** this loosens the target freshness check. It needs the before/after replay from rule 9 (trade count, rejections by reason, net P&L, max drawdown). If trades change sharply, stop and report.
- **Test (first, failing):** a strategy with a WEIGHT target re-confirmed by a run 20 minutes later is accepted, not rejected as `STALE_TARGET`. A strategy whose last completed run is 20 minutes old is still rejected. An option target with `lifecycle_locked` is unchanged.

#### E7 (Medium): a target weight below the drift threshold can never open a position, and nothing says so

- **Where:** `apps/rebalancing/services.py:497` (`BELOW_DRIFT_THRESHOLD` when `abs(drift) < policy.instrument_drift_threshold`, except MANUAL, SCHEDULED, DEPOSIT, WITHDRAWAL); `apps/allocation/models.py:66` (default `instrument_drift_threshold` 0.01). Strategy creation accepts any target weight.
- **What goes wrong:** from flat, the drift equals the full target weight. A strategy whose target weight is below the threshold can therefore never trade on an automatic rebalance. The rebalance completes with no order, and nothing warns at creation or later.
- **Evidence (sim stack, 22 Dec 2026):**
  - The 22 stock strategies used a target weight of 0.8%, below the 1% threshold.
  - 294 trades were suppressed as `BELOW_DRIFT_THRESHOLD`.
  - Only RELIANCE and HDFCBANK traded (9 orders); each has two strategies, so 1.6% net.
  - ICICIBANK (#5) stayed LONG with a 0.8% target for 15 minutes; every rebalance completed with `trade_quantity` 0, then the target went stale (E6).
  - The test setup's weight was the trigger, but any user can create such a strategy.
- **Fix options (owner decision needed):**
  - **(a)** At strategy create and update, warn, or refuse, when the target weight is below the portfolio's `instrument_drift_threshold`.
  - **(b)** In the rebalance, do not suppress an entry from zero (current quantity 0, target not 0) for drift; it is a new position, not drift.
  
  (b) changes a trading gate and needs the replay.
- **Test (first, failing):** for (a), creating a strategy with a target weight of 0.008 against a threshold of 0.01 returns the warning or refusal. For (b), a rebalance from zero to 0.8% gives a non-zero trade.

#### E8 (Medium, unverified): warm-up timeout for three strategies

- **Where:** `apps/market_streams/tasks.py:59` ("Warm-up timeout: warm-up progress did not reach the current strategy requirements").
- **Seen:** #3 HDFCBANK SMA, #20 TATASTEEL fixed weight and #21 RELIANCE RSI became BLOCKED between 14:25 and 14:35 IST, after being enabled at 14:06 to 14:15.
  - #3 and #21 share instrument and timeframe with strategies already running (#22, #1).
  - Possible cause, from an earlier IBKR stack: enabling again reuses the ACTIVE subscription and fetches no new history, and warm-up counts only WARMUP bars.
  - Not confirmed here. #20 has no such twin, so there may be a second cause.
- **Verify first:** for each of the three, compare the required warm-up bars with the WARMUP bars stored for its subscription, and check whether its subscription was new or reused at enable. Only then write a test and a fix.

#### E9 (Info): `STRATEGY_MAXIMUM_NOTIONAL` in the stress test is the test setup

- **Where:** `apps/rebalancing/coordinator.py:262-283` (`_strategy_limit_error`).
- **Seen:** the volatility-target strategies #17 to #19 (target up to 2%) were rejected 105 times. Risk policy 1 allows a maximum notional of ₹1,00,000. With ₹1 crore NAV and capital share 1, a 2% target is ₹2,00,000. The 0.8% strategies (₹80,000) pass.
- **Action:** none in code. Size the stress-test strategies within the policy, or give them their own policy.

---

## Part 2: Fix plan

### Rules for every phase

Follow these exactly. They come from the project's working rules.

1. **Start from an up-to-date `zerodha_backend`.** `git fetch`, then check `git status -sb` shows `zerodha_backend` in sync with `origin/zerodha_backend`. If it is not, stop and ask.
2. **One branch per phase**, named `<author>-<YYYYMMDD>-<task>`, date = the day the branch is created. Examples are given in each phase. Never two phases on one branch.
3. **Record a baseline before any change** on the phase branch: run the two suites below and write the pass, fail and skip counts in the phase results. Known before this plan: full backend 1995 passed, 6 skipped, 2 failed (`tests/test_env_example_platform.py`, on `KITE_API_SECRET` and `FINFLOCK_BROKER_POSTGRES_HOST`). Last recorded broker count: 162 passed, 2 skipped (it may have grown since; use your baseline).
4. **For each finding:** reproduce first. Write the test named in the finding, run it, and see it fail for the reason the finding gives (not an import error). Commit the failing test on its own. Then fix, see it pass, and commit the fix on its own.
5. **Fix only what the finding says, at the layer it names.** No refactors, no renames, no "while I'm here" changes. If a fix needs something the finding does not describe, stop and write it down under the phase results as an open question.
6. **Commits:** one short line, plain words, say what changed. No body, no finding ids, no AI attribution of any kind. Keep kinds apart: `Broker: ...` for `gateway/finflock_broker`, `Backend: ...` for `apps/` and `config/`, `Tests: ...` for tests, `Docs: ...` for this file. Example: `Tests: option order failure should reach its broker command`, then `Backend: match option order failures to their broker command`.
7. **Suites in Docker** before calling a phase done, from the repository root:
   ```bash
   # Full backend (includes the scorecard tests)
   docker run --rm -v "$PWD":/app -w /app python:3.12-slim-bookworm \
     sh -c "pip install -q -r requirements.txt && pytest -q -p no:cacheprovider"
   # FinFlock broker
   docker run --rm -v "$PWD/gateway/finflock_broker":/app -w /app python:3.12-slim \
     sh -c "pip install -q -r requirements.txt -r requirements-dev.txt && pytest -q -p no:cacheprovider"
   ```
   Report the real counts. Any failure that is not in the baseline must be fixed or explained before the merge.
8. **Order-path timing:** for phases that change `apps/oms`, `apps/execution/dispatch.py` or `apps/broker_gateway/sync.py`, compare timings before and after with `pytest tests/test_broker_command_dispatch.py tests/test_broker_sync.py -q --durations=15` (in the same container). No benchmark script for `apply_execution` exists in the repository. Nothing in the order path may get slower beyond noise; write both lists in the results.
9. **Gate changes (Phase 4)** need the before/after replay described in that phase. If trades drop sharply, stop and report; do not merge.
10. **Real data:** if a step needs the deployed database, Kite, or logs and they cannot be reached, do not guess. Leave the box unticked, write "Open: needs real data" with the exact command for the owner, and continue with the rest.
11. **Close the phase:** tick only the boxes that were actually done and verified. Leave any other box unticked with the reason beside it. Write a "Phase N results" section under the phase (tests added, failing-then-passing counts, suite counts, timings, decisions, deviations). Commit that on the phase branch. A phase with unticked boxes is not merged unless the owner accepts the open items in writing (note it in the results).
12. **Merge:** `git checkout zerodha_backend && git merge --no-ff <branch>`, then `git branch -d <branch>`. Delete the remote branch only if it was pushed. Never push and never open a pull request unless asked. Never delete `zerodha_backend`, `zerodha_frontend` or `main`.
13. **Production config:** production and local both copy `.env.example` to `.env`. Any environment change is an edit to `.env.example`. Never leave a blank `KEY=` line: give a value or comment the line out.

---

### Phase 0: Confirm on real data (read-only, no code)

No branch. Results go into this file on the Phase 1 branch, under "Phase 0 results". Run only SELECT statements. Replace nothing in the database.

- [ ] Secrets: owner confirms which of `KITE_API_KEY`, `KITE_API_SECRET`, `BROKER_SESSION_ENCRYPTION_KEY`, `DJANGO_SECRET_KEY` the platform secret store sets in production. Check that the deployed `DJANGO_SECRET_KEY` is not the placeholder without printing it: `python -c "import os; print(os.environ.get('DJANGO_SECRET_KEY','') == 'replace-with-a-long-random-secret')"` in the backend container (expect `False`).
- [ ] Stuck orders and held reservations (L1, L2, L3, M4), on the platform DB:
  ```sql
  SELECT status, COUNT(*) FROM oms_order WHERE status IN ('UNKNOWN','BROKER_BLOCKED') GROUP BY 1;
  SELECT c.command_type, c.status, o.status AS order_status, COUNT(*)
    FROM execution_brokercommand c JOIN oms_order o ON o.id = c.order_id
   WHERE o.status IN ('UNKNOWN','BROKER_BLOCKED') GROUP BY 1, 2, 3;
  SELECT COUNT(*), COALESCE(SUM(r.amount), 0)
    FROM risk_capitalreservation r JOIN oms_orderintent i ON i.id = r.order_intent_id
    JOIN oms_order o ON o.intent_id = i.id
   WHERE r.status = 'ACTIVE' AND o.status IN ('REJECTED','CANCELLED','EXPIRED');
  ```
- [ ] Duplicate portfolios (H5):
  ```sql
  SELECT account_id, gateway_session_id, COUNT(*) FROM portfolios_tradingportfolio
   WHERE gateway_session_id IS NOT NULL GROUP BY 1, 2 HAVING COUNT(*) > 1;
  ```
- [ ] K1 evidence: in the backend logs since the last redeploy, count `zerodha_login stage=token_push_failed` and Zerodha sessions that went DISCONNECTED right after a child restart while holding an unexpired token.
- [ ] M1 input: on a trading day during market hours, read Kite's REST quote for a far out-of-the-money NIFTY strike (owner runs it with their own access token; never paste the token here). Record the gap between now and both `timestamp` and `last_trade_time`. Record which field `Quote.exchange_time` is built from (read `quotes.py` and `kite_client.py`).
- [ ] H1 input: on the next NIFTY expiry day, read the NIFTY 50 day candle (instrument token 256265) from Kite at about 15:31, 15:40 and 16:00 IST, and NSE's official close. Record all four numbers.
- [ ] Replay baseline for Phase 4: run `docs/audit/phase2_replay_baseline.sql` on the deployed DB (replace `ffb_PREFIX_` with the session's prefix) and save the output. It gives orders by outcome and reason, fills and net P&L by day, and max drawdown.

---

### Phase 1: Security and Kite login (A1, A2, A3)

Branch example: `rachit-20261218-phase1-broker-security`.

- [ ] Baseline suite counts recorded.
- [ ] A1 owner steps done before merge: Kite secret regenerated; new Fernet key generated; the store holds `KITE_API_KEY`, `KITE_API_SECRET`, new `BROKER_SESSION_ENCRYPTION_KEY`, old key as `BROKER_SESSION_ENCRYPTION_KEY_PREVIOUS`, real `DJANGO_SECRET_KEY`.
- [ ] A1 test `tests/test_broker_secret_rotation.py` committed failing, then passing.
- [ ] A1 `MultiFernet` in `crypto.py`; `rotate_broker_secrets` command; leaked key refused by hash in `configuration.py`.
- [ ] A1 `.env.example`: the three values replaced by commented lines; `BROKER_SESSION_ENCRYPTION_KEY_PREVIOUS` documented as a commented line; no blank `KEY=` line.
- [ ] A1 `tests/test_env_example_platform.py` passes on `KITE_API_KEY` and `KITE_API_SECRET`.
- [ ] A2 owner decision recorded in the results (recommended: sign-up off by default, staff only for broker-session changes and noVNC links).
- [ ] A2 test `tests/test_broker_session_permissions.py` committed failing, then passing; existing tests switched to a staff user where needed, listed in the results.
- [ ] A2 `AUTH_SIGNUP_ENABLED=false` in `.env.example`; staff check on every state-changing broker-session endpoint; `novnc_url` for staff only.
- [ ] A2 owner has marked the operator accounts as staff before deploy.
- [ ] A3 tests committed failing, then passing; callback refuses a different Zerodha user and restores the previous token on `KITE_USER_MISMATCH`.
- [ ] Both suites in Docker, counts recorded. Expected change from the baseline: the `KITE_API_SECRET` failure is gone.
- [ ] After deploy: owner runs `python manage.py rotate_broker_secrets` once, checks a Zerodha session still connects, then removes `BROKER_SESSION_ENCRYPTION_KEY_PREVIOUS` from the store.
- [ ] Results written, boxes ticked, merged with `--no-ff`, branch deleted.

### Phase 2: Kite session and market data (K1 to K5)

Branch example: `rachit-20261219-phase2-kite-session`.

- [ ] Baseline suite counts recorded.
- [ ] K1 test with the real `readyz` body committed failing, then passing; `child_waiting_for_login` reads `error.details`; old test mocks changed to the real shape.
- [ ] K2 tests (RECONNECT bumps the generation; a failure after connect leads to a new generation next loop) committed failing, then passing; one shared "connected bookkeeping" function used by the worker and by RECONNECT; disconnect on failure after connect.
- [ ] K3 tests committed failing, then passing; only `TokenException` (or a 403 with no `error_type`) logs the session out.
- [ ] K4 test committed failing, then passing; backoff resets after a successful open.
- [ ] K5 test committed failing, then passing; `ticker` block in health and diagnostics, warning during market hours only; `is_connected()` unchanged.
- [ ] Both suites in Docker, counts recorded.
- [ ] Live check after deploy (owner, during market hours): redeploy, confirm the Zerodha session returns to CONNECTED without a manual Kite login, and that 5-second bars keep arriving after pressing Reconnect. If not reachable, leave unticked with "Open: needs deployed check".
- [ ] Results written, boxes ticked, merged with `--no-ff`, branch deleted.

### Phase 3: Order lifecycle (L1 to L8)

Branch example: `rachit-20261221-phase3-order-lifecycle`.

Do them in this order: L1, L3, L2 (L2's test checks the reservation release from L3), L4, L5, L6, L7, L8.

- [ ] Baseline suite counts and order-path timings recorded.
- [ ] L1 tests committed failing, then passing; `PLACE_OPTION_ORDER` treated as PLACE in both lookups.
- [ ] L3 test committed failing, then passing; `_mark_failed` releases the reservation when the order becomes REJECTED.
- [ ] L2: `paper.place` checked to leave no order row on failure (write what you found). Test committed failing, then passing. FAILED gateway command with no broker trace → command FAILED, order REJECTED. `ALLOWED["UNKNOWN"]` gains `REJECTED` only.
- [ ] L4 tests (four cases) committed failing, then passing; PLACE not sent for a cancelled or terminal order; DAY PLACE not sent after the close; BROKER_BLOCKED never sent can be cancelled locally; `ALLOWED["BROKER_BLOCKED"]` gains `CANCELLED` only.
- [ ] L5: grep for sequence assumptions done (write what you found). Test committed failing, then passing; counter starts from wall-clock microseconds.
- [ ] L6 test committed failing, then passing; old SUBMITTING rows become UNCERTAIN in `reconcile()`.
- [ ] L7: checked that `PendingSubmit` is treated as open (write what you found). Test committed failing, then passing.
- [ ] L8 test committed failing, then passing; rebalance-timeout cancel key unique per attempt.
- [ ] Both suites in Docker, counts recorded; order-path timings before and after recorded, no slowdown beyond noise.
- [ ] Phase 0 counts of stuck UNKNOWN / BROKER_BLOCKED orders and held reservations written in the results. If any exist on the deployed DB, write the owner's decision on how to clear them (this phase does not change existing rows).
- [ ] Results written, boxes ticked, merged with `--no-ff`, branch deleted.

### Phase 4: Margin, funds and price gates (M1 to M6)

Branch example: `rachit-20261222-phase4-margin-gates`.

M1, M3, M4 and M6 tighten a gate; M2 and M5 loosen one. All need the replay.

- [ ] Baseline suite counts recorded.
- [ ] Phase 0 M1 input available. If `Quote.exchange_time` comes from `last_trade_time` and quiet strikes are minutes old, M1 is stopped and reported (write it in the results) and the rest of the phase continues.
- [ ] M1 test with the real `KiteMarket` committed failing, then passing; a stale REST quote is not returned.
- [ ] M2 tests committed failing, then passing; a reducing F&O order credits released margin and does not add risk.
- [ ] M3 test committed failing, then passing; mixed sources recomputed with the fallback on both sides.
- [ ] M4 test committed failing, then passing; BROKER_BLOCKED sells reserved; `ACTIVE_ORDER_STATUSES` unchanged.
- [ ] M5 tests committed failing, then passing; a buy within an existing short skips the cash HELD decision.
- [ ] M6 test committed failing, then passing.
- [ ] Both suites in Docker, counts recorded; order-path timings before and after recorded (M4 and M5 are in `apps/risk`).
- [ ] Replay after: deploy to paper only after the owner agrees; run `docs/audit/phase2_replay_baseline.sql` again over a comparable window. Table in the results: trade count, rejections by reason (especially `FFP_INSUFFICIENT_FUNDS`, `FFP_NO_QUOTE` or the stale-quote reason, and the backend's HELD and REJECTED counts), net P&L, max drawdown, before and after. **If trades drop sharply, stop and report; do not merge.** If the replay cannot be run, leave this box unticked with "Open: needs deployed DB" and do not merge without the owner's written OK.
- [ ] Results written, boxes ticked, merged with `--no-ff`, branch deleted.

### Phase 5: Lower priority (H1 to H7)

Branch example: `rachit-20261223-phase5-broker-hygiene`.

- [ ] Baseline suite counts recorded.
- [ ] H1: Phase 0 expiry-day numbers available. If Kite's 15:31 close equals NSE's official close, write "not a defect" and close H1 without code. Otherwise test committed failing, then passing, and the settle-after time added (documented in the broker README).
- [ ] H2 test committed failing, then passing; no status write over STOPPING or DELETED; no provision for a deleted session.
- [ ] H3 test committed failing, then passing.
- [ ] H4 test committed failing, then passing.
- [ ] H5: Phase 0 duplicate query result written. If no duplicates: constraint, migration and `get_or_create` done, test passing. If duplicates: stopped and reported.
- [ ] H6 test committed failing, then passing.
- [ ] H7 test committed failing, then passing.
- [ ] Both suites in Docker, counts recorded; order-path timings for H4 and H5.
- [ ] Results written, boxes ticked, merged with `--no-ff`, branch deleted.

### Phase 6: Engine findings from the Kite simulator stress test (E1 to E9)

Started 22 Dec 2026 on branch `rachit-20261222-sim-phase1-stress-test`, as Phase 1 of `KITE_SIMULATOR_PLAN.md`. This is an exception to "do the phases in order": Phases 1 to 5 are not merged yet. Base and target are still `zerodha_backend`.

- [x] Branch created from `zerodha_backend` in sync with `origin/zerodha_backend` (`f1608d9`).
- [ ] Baseline suite counts recorded. Not done before the first change. Last recorded before this branch: broker 171 passed, 2 skipped (`KITE_SIMULATOR_PLAN.md`).
- [x] Simulator kept out of the broker image:
  - test committed failing, then passing;
  - `broker/finflock/simulator.py` added to `gateway/finflock_broker/.dockerignore`;
  - the broker refuses to start with the simulator switched on and the file missing;
  - only `docker-compose.sim.yml` mounts the file, read-only;
  - image rebuilt and checked: the file is not in it.
- [x] E1 test committed failing, then passing; `_paper_prefix` fix.
- [ ] E1 on the sim stack: board engine reaches effective PAPER with `FFP-SIM001`. Open: needs the image rebuild after the 22 Dec run.
- [x] E2 tests committed failing, then passing; broker `CONTFUT` front month and continuous day history; the reason for fixing in the broker is written in E2.
- [ ] E2 on the sim stack: board engine `future` and `future_daily` inputs available. Open: needs the rebuild.
- [x] E3 owner decision recorded; tests committed failing, then passing; `_excused_activation_blocker` fix.
- [ ] E3 on the sim stack: enable all 25 strategies after the close, and again in session; compare with the 22 Dec before-run (10 retry rounds, about 9.5 min). Open: needs the rebuild.
- [x] E4 test committed failing, then passing; day candle closes at 15:30 IST.
- [ ] E4 on the sim stack: board engine regime has yesterday's daily bar at 20:00 IST. Open: needs the rebuild.
- [x] E5 owner decision recorded; tests committed failing, then passing; `STRATEGY_ENABLE_REFUSED` alert.
- [ ] E5 on the sim stack: the alert shows for a strategy refused at enable, and that strategy is still BLOCKED after the next 09:15 open. The code says it does not recover; this has not been observed. Open: needs the 23 Dec session.
- [ ] E6 owner decision (a or b). Then: failing test committed; fix; before/after replay (trade count, rejections by reason, net P&L, max drawdown). Stop if trades change sharply. Open: waiting for the owner.
- [ ] E7 owner decision (a or b). Then: failing test committed; fix; replay if (b). Open: waiting for the owner.
- [ ] E8 cause confirmed on the sim data (written in E8). Then test and fix if it is an engine defect. Open.
- [x] E9 explained by the test setup (risk policy 1 maximum notional ₹1,00,000); no code change.
- [ ] Full suites in Docker, counts recorded. So far: broker 175 passed, 2 skipped. Backend run so far only for the touched files: `tests/strategy_engine` 115 passed, `tests/test_activation_recovery.py` 13 passed, `tests/test_operator_alerts.py` 22 passed. Full backend not run yet.
- [ ] Results written, boxes ticked, merged with `--no-ff`, branch deleted.

#### Phase 6 results so far (22 Dec 2026, 15:25 IST)

- **Commits on the branch:** each finding's test first, then its fix.
  - Tests: simulator out of the image, FFP accounts as paper, daily candle at 15:30, CONTFUT front month, enable not waiting on strategies without data, alert for refused enables.
  - Broker: simulator out of the image, daily candle close, CONTFUT front month with continuous history, simulator accepts the continuous flag.
  - Backend: FFP accounts as paper, enable rule, enable-refused alert.
  - Stack: mount the simulator into the sim broker; equity product setting for the sim broker.
- **Before-run on the old code** (sim stack, real clock, from 14:05 IST, 25 strategies, 1-minute bars; snapshots every 5 minutes):
  - All 25 enabled after 10 rounds (E3).
  - No job errors, and no risk or sizing rejections.
  - Orders: 9, all on RELIANCE and HDFCBANK (E7).
  - Rebalances: 67+ completed.
  - Snapshot rejections: `STALE_TARGET` 200 (E6), `STRATEGY_MAXIMUM_NOTIONAL` 105 (E9), `ISOLATED` 69.
  - BLOCKED by warm-up timeout: 3 (E8).
  - Operator alerts: none.
  - Final numbers after 15:50 IST to be added.
- **MIS square-off:** not checked. The sim broker trades stocks as CNC, so no MIS positions existed. `FINFLOCK_EQUITY_PRODUCT` can now be set for the next run.

### Close-out

- [ ] Every phase merged, or its open items accepted by the owner in writing.
- [ ] Final suite counts on `zerodha_backend` after the last merge, in Docker.
- [ ] Short summary at the top of this file: what was fixed, what is still open and why.

---

## What was checked and found correct

So the same ground is not covered twice:

- **Gateway HTTP client:** every request has a timeout. Retries happen only on GET or on calls with an idempotency key. Place, modify and cancel use `retries=0` and a session-scoped key; the child's enqueue is idempotent by key plus request hash. A transport error or 5xx after send is marked UNCERTAIN, never a rejection.
- **Dispatch:** intents and broker commands are claimed with `select_for_update(skip_locked)` and re-checked under the lock; no double send. `create_order` is idempotent per intent. The PAPER/LIVE mode chain and `ALLOW_LIVE_TRADING` fail closed; kill switch and reconciliation gates fail closed on errors.
- **Kite login:** checksum `sha256(api_key + request_token + api_secret)`, signed and time-limited `state` compared in constant time, fixed redirect, API secret never sent to a child, token expiry at 06:00 IST.
- **Child API:** service token required, non-empty, compared with `compare_digest`; every `/api/v1` route protected.
- **Ticker and quotes:** Kite binary packet parsing (all packet sizes, depth order, segment price divisors), resubscription on WebSocket reconnect, thread safety of the quote book and bar aggregator.
- **Paper broker money:** average price on add, reduce, flip and close; realised P&L signs; option premium and CNC cash flows; NLV; proportional release of blocked funds on partial fills; no overfill; no fill after cancel; stop trigger direction; tick and lot checks; charges and brokerage cap; IST day boundaries; lock order.
- **OMS:** `_apply_weighted_average_fill` (average cost, realised P&L with multiplier, flips); attribution split across strategies adds up to the fill; duplicate execution ids with a different payload are refused; late commission corrections adjust cash and attributions once.
- **Table prefix isolation** for broker sessions, including indexes, constraints and the migration table.
