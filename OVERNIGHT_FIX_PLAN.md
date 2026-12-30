# Fix plan: running the engine overnight and across trading days

Date: 21 Dec 2026. Branch `zerodha_backend` at `ec82cfc`.

This file has two parts:

1. **Findings**: what goes wrong when the system runs unattended overnight, holds positions into the next session, or crosses a day boundary (open, close, expiry, holiday, missed login). Each finding gives the file and line, what goes wrong, the fix and the tests.
2. **Fix plan**: phases in order of urgency, each with a checklist. Do the phases in order. Do not start a phase before the previous one is merged.

Facts this plan is built on (confirmed by the owner, 21 Dec 2026):

- **NSE closes at 15:30 IST.** Any 15:40 close in the code is a bug.
- **Zerodha (through the FinFlock broker child) is the only broker in use.** IBKR code and names still exist, but no IBKR session trades. Do not design fixes or tests around IBKR sessions.
- Missed-login and stopped-data warnings are shown **in the terminal only** (a red banner). Nothing is sent outside the app.
- The daily-bar fix goes in the **entry check only**. Flink bar boundaries do not change.
- An option entry still waiting for quotes is **dropped at the 15:30 close, and also after a maximum number of bars** (default 2).
- The board engine (`apps/strategy_engine`) **is in scope**.

Scope reviewed:

- Main engine: `apps/strategies` (evaluation jobs, option execution, plugins), `apps/market_streams`, `apps/rebalancing`, `apps/execution`, `apps/oms`.
- Board engine: `apps/strategy_engine` (service, tasks, core execution, data hub, exit gate adapter, calendar).
- Broker: `gateway/finflock_broker` (paper executor, market calendar, adapter, worker) and `apps/broker_gateway` (client, services, sync).

Related plans:

- `BROKER_AND_OMS_REVIEW.md` (18 Dec) has open findings that touch the same code. They are **not repeated here**:
  - K1, K2 and K5: Kite session and ticker.
  - L4: a PLACE is sent whatever the order state; BROKER_BLOCKED cannot be cancelled.
  - M1: the paper broker uses a REST quote whatever its age.
  - H1: expiry settlement price.
- Where a finding here depends on one of those, it says so.
- The open 2027 holiday item in `docs/audit/weekly_CAGR_and_broker_fix_plan.md` is covered by O12.

Line numbers are for commit `ec82cfc`. If a line has moved, search for the quoted code.

---

## Part 1: Findings

### Findings at a glance

| Id | Severity | Area | Summary |
|---|---|---|---|
| O1 | High | Main engine | Daily-timeframe option strategies can never enter: the entry window is checked against a 05:30 IST bar end |
| O2 | High | Main engine | An option entry left waiting at the close fires at the next open with yesterday's strikes |
| O3 | High | Alerts | A missed morning Zerodha login is silent; positions held overnight sit unmanaged |
| O4 | High | All | The market closes at 15:30, but the board engine and the scorecard use 15:40 from 3 Aug 2026 |
| O5 | Medium | Broker | Quote `observed_at` is the time of the request, so quote-age checks can never fail |
| O6 | Medium | Board engine | The board engine uses its own 2-date holiday list; 25 Dec counts as a trading day |
| O7 | Medium | Board engine | Exits have no market-hours check; an expired contract gets a market exit every hour, forever |
| O8 | Medium | Main engine | A held option instance goes to ERROR when it is evaluated while the session waits for login |
| O9 | Medium | Main engine | Re-enabling an instance after ERROR or BLOCKED forgets that it holds a position |
| O10 | Medium | OMS | An order in BROKER_BLOCKED is never timed out by the rebalance and can go out the next day |
| O11 | Medium | Broker | The broker child's event table grows by about 97k rows a day when it runs 24/7 |
| O12 | Medium | Broker | The broker child reads its holiday list only when its container is created; no 2027 dates exist |

How the findings were checked:

- O1, O2, O3, O4, O6, O7, O8, O9 and O10: confirmed by reading the full code path.
- O5, O11 and O12: the code is confirmed. How much they matter on real data is to be measured in Phase 0.

---

### O1 (High): daily-timeframe option strategies can never enter

- **Where:**
  - `streaming/flink/jobs/bar_state.py:226`: `start = stamp - stamp % seconds`. Daily buckets start at 00:00 UTC, which is 05:30 IST, so a daily bar's `window_end` is 05:30 IST on the next day.
  - `apps/strategies/option_execution.py:676-695` (`_entry_window_open`), called at `:784-789`:
    ```python
    local = event_stamp.astimezone(zone)
    opens = local.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
    ...
    return local >= opens + delay
    ```
- **What goes wrong:**
  - `event_stamp` is the bar's `window_end`, which is 05:30 IST. `opens` is 09:15 on that same date. Since 05:30 < 09:15, the check always refuses with ENTRY_WINDOW_CLOSED.
  - The docstring says "At a daily timeframe the bar lands after the close and this always passes". That is not true with UTC-midnight buckets.
  - Intraday timeframes are not affected.
- **Fix (entry check only; owner decision):**
  1. Give `_entry_window_open` the same `intraday` flag that `_entry_cutoff_passed` already takes (`option_execution.py:698`). Pass the same value at the call site.
  2. When `intraday` is false, return `True`. A daily bar is decided after the session it covers, and the entry delay is only meant for intraday bars.
  3. Fix the docstring to say why.
  4. Do not touch Flink, bar ids or indicator code.
- **Phase 0 check first:** list enabled option instances with a daily timeframe, and count their ledger rows with ENTRY_WINDOW_CLOSED. If there are none, the fix is still made, but no replay is needed for O1.
- **Tests (first, failing):** in the option execution tests:
  - Daily bar with `window_end` = 2026-12-22 00:00 UTC, entry delay 15 min: the window is open. Today this fails.
  - Intraday bar ending 09:20 IST with a 15-minute delay: closed. Bar ending 09:35 IST: open. These pass today and must still pass.

### O2 (High): an option entry left waiting at the close fires at the next open with yesterday's strikes

- **Where:**
  - `apps/strategies/evaluation_jobs.py:405-432` (`resume_option_quote_evaluation_jobs`) moves every `WAITING_FOR_INPUT` / `OPTION_QUOTES` job back to PENDING once its legs are fresh. It has no age limit, and nothing else expires a waiting job.
  - The stale check at `evaluation_jobs.py:119-138` only fails a job when an **older** bar arrives. A newer bar creates a new job and leaves the old one waiting.
  - `apps/strategies/option_execution.py:779-781`: an existing selection snapshot is reused as READY.
  - `apps/rebalancing/coordinator.py:544` skips the stale-target check for option targets: `if age > max_age and not target.metadata.get("lifecycle_locked")`.
- **What goes wrong:**
  - The 15:10 bar picks a condor, but the leg quotes are not fresh, so the job waits.
  - The leg leases last a day, so the subscriptions stay alive overnight.
  - At 09:15 the next morning the first fresh quote resumes the job. It enters a structure chosen from yesterday's spot, scores and strikes, into the gap.
  - The same happens within a day after any long wait.
- **Fix (owner decision: drop at the close, and after a maximum number of bars):**
  1. New setting `OPTION_ENTRY_MAX_WAIT_BARS`, default `2`, documented next to the other option settings in `config/settings.py` and `.env.example`.
  2. New helper `option_entry_job_expired(job, now)` in `evaluation_jobs.py`. For an **intraday** bar, the job has expired when either is true:
     - `now` is at or after 15:30 IST on the bar's session date, using the shared market calendar from `config/nse_holidays.py`;
     - `now - bar.window_end > OPTION_ENTRY_MAX_WAIT_BARS × timeframe`.

     For a **daily** bar, which is finalised by the next morning's first tick by design, the job has expired at or after 15:30 IST on the first trading day after the bar's session date. The session date is the IST date of `window_start`.
  3. Use the helper in two places:
     - In `resume_option_quote_evaluation_jobs`, before promoting a job.
     - In the claim path, before an option entry job runs.

     An expired job becomes FAILED with `error_code="STALE_INPUT"` and `error_details.reason="OPTION_ENTRY_WAIT_EXPIRED"`. STALE_INPUT is not one of the codes that set the instance to ERROR (`evaluation_jobs.py:494-499`), so the instance stays healthy.
  4. When the expired job has a locked selection and no order was ever created for it (no OrderIntent for that snapshot), clear `state_data["selection_snapshot_id"]` and `state_data["legs"]` in the same transaction, so the next bar selects again. If an order exists, leave the lock: the entry is in progress and the order lifecycle (L4) owns it.
  5. Add a sweep step to the existing `recover_strategy_evaluation_jobs` beat task. It applies the same rule to waiting jobs every run, so a job no new quote touches is still expired at 15:30.
  6. In the coordinator, add one condition before the `lifecycle_locked` skip (`coordinator.py:544`): reject a lifecycle-locked **entry** target whose strategy run came from an expired job's bar, with reason `STALE_TARGET_PREVIOUS_SESSION`. Exit targets are never rejected by this rule.
  7. The held-position path is not touched. `prepare_option_context` returns through `prepare_exit_context` before any selection logic (`option_execution.py:759-761`), so exits are not affected.
- **This tightens an entry gate, so these are required before merging:**
  - A before/after replay on real data: trade count, entries dropped by this rule, net P&L, max drawdown.
  - If entries drop sharply, stop and report.
- **Tests (first, failing):**
  - Job waiting from the 15:10 bar, quotes fresh at 09:16 the next day: not resumed; FAILED / STALE_INPUT; selection lock cleared.
  - Job waiting 3 bars on a 5-minute timeframe: expired. After 1 bar: resumed.
  - Daily bar of Mon, resumed Tue 10:00: runs. Resumed Wed 10:00: expired.
  - Sweep at 15:31 expires a job that no quote touched.
  - A held instance's exit evaluation is never expired by this rule.
  - Coordinator rejects a lifecycle-locked entry target from the previous session, and keeps an exit target.

### O3 (High): a missed morning Zerodha login is silent

- **Where:**
  - At about 06:00 IST the child expires the Kite token by time. The backend moves the session to WAITING_FOR_LOGIN with `commands_enabled=False`. That part works.
  - `apps/broker_gateway/services.py:829-836` reads child events only `if synchronize and connected:`, so the 06:00 disconnect event is not read until the next login.
  - `apps/broker_gateway/sync.py:639` handles only `active_provider="IBKR"` subscriptions on a disconnect. Zerodha subscriptions are `KITE`, so they stay ACTIVE while no data arrives.
  - `apps/core/analytics.py:92-93`: the dashboard's only signal is "IBKR Gateway is disconnected". The label is wrong (Zerodha is the broker) and it appears only on the dashboard.
  - Board engine: `apps/strategy_engine/service.py:85` skips reconcile and exits when not connected, and `:104` skips the monitor. Neither raises an alert.
- **What goes wrong:** if nobody logs in by 09:15:
  - subscriptions look healthy, but no bars arrive;
  - options and stocks held overnight are not managed (no stop, no expiry-day exit);
  - nothing on screen says so, except a session status on the sessions page.
- **Fix (owner decision: terminal banner only):**
  1. **Backend endpoint** `GET /api/v1/system/operator-alerts/`. It is read-only, follows the usual envelope `{ok,data,error,meta}`, and needs the same login as the rest of the terminal. It returns a list of `{code, severity, title, detail, since, links}` computed on each request from the DB only (no gateway calls). Rules:
     - `BROKER_LOGIN_REQUIRED` (CRITICAL): a Zerodha session used by any portfolio is WAITING_FOR_LOGIN or DISCONNECTED, and either an instance is enabled or a portfolio position is non-zero. Detail: "Log in to Zerodha. N strategies and M open positions are not managed."
     - `MARKET_DATA_STALLED` (CRITICAL during the session, not shown outside it): there is an active KITE subscription with consumers, and its latest data is older than `MARKET_DATA_STALL_SECONDS` (default 180) between 09:20 and 15:30 IST on a trading day. Use the instrument's latest bar or market-state update time; resolve the exact field in Phase 0 and list it in the results.
     - `HELD_STRATEGY_NOT_MANAGED` (CRITICAL): an instance in ERROR, BLOCKED or PAUSED has a non-zero attributed position.
     - `BOARD_ENGINE_DISCONNECTED_WITH_POSITIONS` (CRITICAL): the board engine has OPEN or PENDING positions and its last run was DISCONNECTED. Read this from the `se_*` tables.
     - `BROKER_HOLIDAYS_OUT_OF_DATE` (WARNING): from O12.
  2. **Board engine:**
     - In `run_cycle`, when not connected and the engine has OPEN or PENDING positions, raise the RED alert `engine:disconnected` with the count.
     - In `run_monitor`, when `last_ms` is not connected and positions exist, raise the same alert instead of returning silently.
     - Clear the alert on the next connected cycle.
  3. **Dashboard label:** change "IBKR Gateway is disconnected" to "Broker is disconnected" (`apps/core/analytics.py:93`).
  4. Do not change the disconnect handling in `sync.py`. Marking KITE subscriptions failed there would BLOCK strategies, and re-enabling them would hit O9. The banner reports the problem without blocking anything.
  5. **Frontend** (separate phase, `zerodha_frontend`): `AppShell.tsx` shows a red banner above `<main>` on every page while the list has CRITICAL items, and an amber one for WARNING items. It polls every 60 s, links to the Broker Sessions page for login items, and has no dismiss button for CRITICAL items.
- **Tests (first, failing):** each rule on and off, including:
  - login required with and without open positions;
  - stalled data at 10:00 (shown) and at 20:00 (not shown);
  - a held instance in ERROR;
  - board-engine positions while disconnected;
  - no gateway HTTP call made by the endpoint (assert with a client mock that fails if called);
  - board engine: `run_cycle` while disconnected with an OPEN position raises `engine:disconnected`, and the next connected cycle clears it.

### O4 (High): the market closes at 15:30, but some code uses 15:40

- **Where:**
  - `apps/strategy_engine/core/calendar.py:25,48-50`:
    ```python
    CLOSE_CHANGE_DATE = date(2026, 8, 3)
    return time(15, 40) if d >= CLOSE_CHANGE_DATE else time(15, 30)
    ```
    It is used by `SessionCalendar.is_open` (`:90`), option time-to-expiry (`core/strategies/options.py:47`) and `core/legacy_board.py:414`.
  - `apps/strategy_engine/core/registry.json`: `market.session_close_from_2026_08_03 = 15:40`.
  - `apps/scorecard/calendar_service.py:19-23` (`rule_close`). The value is also **stored** in `nse_trading_calendar.session_close` for every day the calendar sync wrote (`calendar_service.py:162`). `apps/scorecard/tasks.py:30` uses it.
  - Already correct (15:30): the broker child (`market_calendar.py:9`), the options exit gate (`finflock_options.py:43,392`) and the backtest.
- **What goes wrong:**
  - Between 15:30 and 15:40 the board engine thinks the market is open, while the broker rejects every order (`paper.py:379`). Board-engine exits sent then are rejected, and the position stays open overnight.
  - The scorecard scores the day 10 minutes late, and its calendar rows show a wrong close.
- **Fix:**
  1. `core/calendar.py`: `session_close_for` returns `time(15, 30)` for every date. Delete `CLOSE_CHANGE_DATE`. Keep the function, because callers use it.
  2. `registry.json`: remove `session_close_from_2026_08_03` and keep a single `market.session_close = 15:30`. Before editing, search for readers of both keys.
  3. `scorecard/calendar_service.py`: `rule_close` returns `time(15, 30)`. Delete `CLOSE_CHANGE`.
  4. Data fix, as a data migration in `apps/scorecard`: set `session_close = 15:30` on rows from 2026-08-03 onward that hold 15:40 **and were not edited by an admin**. Manual edits are never overwritten; check the row's source/kind field and resolve its name in Phase 0.
  5. Docs: change every 15:40 rule to 15:30 in the files that mention it. Phase 0 lists the exact lines: `docs/strategy-engine/QUANT_CHANGES.md`, `strategyengine.md`, `reference/README.md`, `docs/scorecard/scorecard.md` and `CHANGES.md`.
- **Weekly CAGR rule (CLAUDE.local):**
  - Recompute one real strategy before and after, and diff every weekly row. Rows should not change (bars stop at 15:30 anyway); if any row changes, stop and report.
  - Update `docs/scorecard/WEEKLY_CAGR_ALPHA.md` only if it states the close time.
- **Tests (first, failing):**
  - `SessionCalendar.is_open` at 2026-12-22 15:35 IST is false.
  - `rule_close(date(2026, 12, 22)) == time(15, 30)`.
  - The data migration changes a synced 15:40 row and leaves a manual row alone.
  - Board-engine option time-to-expiry on an expiry day at 15:00 uses 30 minutes, not 40.

### O5 (Medium): quote `observed_at` is the time of the request

- **Where:**
  - `gateway/finflock_broker/broker/finflock_adapter.py:452` sets `now = self.clock()`, and `:494` writes `"observed_at": now.isoformat(), "market_data_type": 1`.
  - Kite's own quote time is parsed into `Quote.exchange_time` (`broker/finflock/market.py:53`) but never put in the row.
  - Readers: board engine `apps/strategy_engine/broker_adapter.py:287` → `core/execution.py:181`; main engine option quotes through the same field.
- **What goes wrong:**
  - Every quote looks 0 s old, so `max_quote_age_at_submit_seconds` (15 s) and similar checks can never fail. This matters at the open after a night or holiday, and on quiet strikes.
  - `market_data_type` is 1 (live) at all hours.
- **Depends on:** the M1 Phase 0 check in `BROKER_AND_OMS_REVIEW.md`, which finds out whether `exchange_time` comes from Kite's `timestamp` or `last_trade_time`. Run it once for both findings.
- **Fix:**
  1. Add `exchange_time` to the row as `quote_time` (ISO, UTC). Keep `observed_at` as the request time, so nothing that already reads it changes meaning silently.
  2. Board engine (`broker_adapter.py:287`) and the main-engine option quote reader: use `quote_time` when present, otherwise fall back to `observed_at` and add the flag `QUOTE_TIME_FROM_REQUEST`.
  3. `market_data_type`: report `1` only while `market_calendar` says the market is open, and `2` (frozen) otherwise. Before changing it, search every reader of `market_data_type` and list them in the results; only change it if no reader blocks exits on `!= 1` during the session.
- **Stop rule:** if Phase 0 shows that `exchange_time` is `last_trade_time`, and quiet strikes inside the quote universe are routinely older than 15 s during the session, do not switch the engines to it. Report it instead; a different freshness rule is the owner's decision.
- **Tests (first, failing):**
  - In the child: a quote with exchange time 2026-12-24 15:29 read at 2026-12-28 09:16 gives a row with `quote_time` = 24 Dec and `observed_at` = 28 Dec.
  - Board engine: that row makes `_fresh_legs` report the quote as too old.
  - `market_data_type` is 2 at 20:00 IST and 1 at 10:00 IST on a trading day.

### O6 (Medium): the board engine uses its own 2-date holiday list

- **Where:**
  - `apps/strategy_engine/core/data_hub.py:107`: `hol = self.reg["market"]["known_exchange_holidays"]["value"]`. The registry value is `['2026-11-10', '2026-11-24']`.
  - There is no fallback: `TerminalGateway.trading_days_hint` raises because the FinFlock child returns `"trading_hours": ""` (`gateway/finflock_broker/broker/finflock/instruments.py:96`).
  - Only `service.scheduled_cycle_due` (`service.py:123-124`) uses the shared list.
- **What goes wrong:** on Fri 25 Dec 2026 (an NSE holiday) the board engine's calendar treats the day as a trading day:
  - The entry gate does not say "Market closed" during the hourly holiday cycles.
  - The regime counts holiday readings toward confirmation (`core/regime.py:228-230`).
  - The straddle's "exit 2 sessions before expiry" for the Tue 29 Dec expiry counts 25 Dec as a session. It exits on Mon 28 Dec instead of Thu 24 Dec, so the position is held over the long weekend.
- **Fix (at the adapter layer; the ported core stays as it is):**
  1. In `service.build_engine`, after the `Engine` is built, set `engine.registry["market"]["known_exchange_holidays"]["value"]` to the ISO dates from `config.nse_holidays.configured()`. Set `status="TERMINAL_SETTING"` and `source="NSE_TRADING_HOLIDAYS"`, so the board shows where they came from.
  2. Remove the hard-coded dates from `registry.json`, leaving an empty list with a note that the terminal fills it.
  3. Record the change in `docs/strategy-engine/QUANT_CHANGES.md`.
- **Tests (first, failing):**
  - With `NSE_TRADING_HOLIDAYS` containing 2026-12-25, `ms.calendar.is_trading_day(date(2026,12,25))` is false.
  - The straddle with expiry 2026-12-29 and `exit_sessions_before_expiry=2` gets a TIME_EXIT decision on 2026-12-24 at 10:00.
  - A regime observation at 2026-12-25 10:00 does not count.

### O7 (Medium): board engine exits have no market-hours check; expired contracts are retried forever

- **Where:**
  - `apps/strategy_engine/core/execution.py:496-575` (`manage`, `submit_exit`): no session check before `gw.place`. The exit order type is MKT, so `submit_exit` sends even without fresh marks (`:555-560`).
  - `apps/strategy_engine/core/exit_gate.py:84-88` falls back to `gate_runtime.fallback_time_exit_due` (`apps/strategies/option_analytics/gate_runtime.py:396-401`), which has no session guard: `return local.date() > expiry or ...`.
  - `ExecutionEngine.reconcile` checks orders only, never engine positions against broker positions.
- **What goes wrong:**
  - After a contract expires, the broker settles it, but the engine position stays OPEN.
  - Every hourly cycle (all night, weekends included) and every 5-minute cycle in session, the fallback decides EXPIRY_TIME_EXIT and sends a market order for a contract that no longer trades. The order is rejected and the position goes back to OPEN, forever.
  - Debit and futures exits decided between 15:30 and 09:15 are also sent and rejected.
- **Fix:**
  1. **Market-hours guard** in `ExecutionEngine.manage`, before `submit_exit`:
     - If the market is closed (shared calendar from O6, close 15:30 from O4), do not send.
     - Log `EXIT_DUE_MARKET_CLOSED` once per position per closed period (keep a marker in the position detail).
     - Raise the AMBER alert `exit:{position}` reading "Exit due; will be sent at the open".
     - This applies to emergency flatten too: `flatten` returns the list of positions it could not send with the reason "market closed" (the broker would reject them anyway).
  2. **Expired contracts:** in `manage`, before calling the strategy, if every leg's expiry is before today (IST):
     - Read broker positions (`gw.positions()`). If every leg's con_id is flat at the broker, close the engine position with `status="EXPIRED"`, `closed_at` = the expiry date at 15:30, `exit_rule="EXPIRED_SETTLED"`.
     - P&L: if the broker's settlement executions for those con_ids can be read, book them. Otherwise leave `realised_pnl` empty and raise the RED alert `pnl:{position}` reading "Settled by the broker; P&L not booked".
     - If any leg is still held at the broker, raise the RED alert "Expired contract still held at the broker" and send nothing.
     - Add `"EXPIRED"` wherever closed statuses are filtered (`store.realised_pnl_on`, board views). Search for `"CLOSED"` in `apps/strategy_engine` and list each place changed.
  3. Do not change `fallback_time_exit_due` itself; the main engine shares it. The guard sits in the board engine.
- **Tests (first, failing):**
  - Debit position with a TIME_EXIT due at 20:00: nothing sent, one decision row, AMBER alert. At 09:16: sent.
  - Single short put past expiry, broker flat: position EXPIRED, no order. Broker still holding: RED alert, no order.
  - Emergency flatten at 20:00 sends nothing and reports why.

### O8 (Medium): a held option instance goes to ERROR when evaluated while the session waits for login

- **Where:**
  - `apps/strategies/option_execution.py:759-761`: the held path calls `_ensure_option_leases` before `prepare_exit_context`.
  - `_ensure_option_leases` (`:277-290`) → `acquire_consumer_lease` → `apps/market_streams/subscriptions.py:110` `GatewayClient(gateway_session, require_commands=True)`.
  - That raises `GatewaySessionUnavailable` (`apps/broker_gateway/client.py:117-122`), which has `retryable=False`.
  - `apps/strategies/evaluation_jobs.py:543-548` maps it to `InvalidConfigurationError`, and `:494-499` sets `state="ERROR"`.
- **What goes wrong:**
  - Any bar evaluated while the session is not connected and commands-enabled puts the instance into ERROR. Examples: a backlog drained after 06:00, a bar finalised late, or the minutes after a login before the backend marks the session connected.
  - Exit management then stops, including the 14:45 expiry-day exit.
  - The exit gate's own quote fetch handles a gateway error; this earlier lease call does not.
- **Fix:**
  1. In the held path of `prepare_option_context`, wrap `_ensure_option_leases` in `try/except GatewayError`.
     - On error, log `option_exit stage=lease_refresh_failed`, record the reason in the returned context (`lease_refresh_error`), and continue to `prepare_exit_context`.
     - The leases are only a keep-alive; the exit decision must still run, and the gate already holds with an alert when quotes are missing.
  2. Do not change `GatewaySessionUnavailable` or `route_for_session`. Dispatch and other callers rely on them being non-retryable.
- **Tests (first, failing):**
  - Held option instance, session WAITING_FOR_LOGIN: the evaluation completes, the instance stays in its held state (not ERROR), and the context carries `lease_refresh_error`.
  - Same with a connected session: leases are acquired as before.

### O9 (Medium): re-enabling after ERROR or BLOCKED forgets that the instance holds a position

- **Where:**
  - `apps/strategies/framework.py:423-424`: `if not version_needs_activation: locked.enabled=False`.
  - Then `activate_instance` treats it as a first activation (`:451`, `first_activation=not instance.enabled`) and resets warm-up fields.
  - `apps/market_streams/services.py:328-330` moves it to `READY_WAITING_FOR_LIVE_BAR`.
  - The stock plugins decide "held" only from the previous state: `apps/strategies/plugins/builtin.py:39,63,79`, `held=c.previous_state in {"LONG","PARTIALLY_LONG","ENTRY_PENDING"}`.
- **What goes wrong:**
  - An instance that went to ERROR overnight (for example through O8) is re-enabled by the operator in the morning. A stock strategy then believes it is flat: it never exits the open position and can enter again.
  - For options, the plugin's lock in `state_data` decides. Phase 0 checks whether re-activation keeps or clears `state_data`.
- **Fix:**
  1. In the step that sets `READY_WAITING_FOR_LIVE_BAR` after warm-up (`market_streams/services.py:328-330`), read the instance's non-zero `StrategyAttributedPosition` rows (same filter as `option_execution.py:756-758`).
     - If the total is long, set `LONG`; if short, set `SHORT`; otherwise keep the current behaviour.
     - Record `block_reason=""` and an AuditEvent `STRATEGY_RESUMED_HOLDING` with the quantity.
  2. Do not change how `activate_instance` resets warm-up. Only the state after warm-up becomes position-aware.
  3. Phase 0: confirm that `state_data` (option lock, exit gate state) survives re-activation. If it is cleared, stop and report: the options fix then needs its own design.
- **Tests (first, failing):**
  - SMA crossover instance with +50 attributed shares, state ERROR, re-enabled: after warm-up its state is LONG, and an exit cross produces an EXIT decision.
  - The same instance with 0 shares ends in READY_WAITING_FOR_LIVE_BAR as today.

### O10 (Medium): an order in BROKER_BLOCKED is never timed out by the rebalance

- **Where:** `apps/rebalancing/services.py:891`:
  ```python
  CANCELLABLE_ORDER_STATUSES = {"QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "UNKNOWN"}
  ```
  `time_out_stuck_rebalance` (`:913-926`) therefore skips BROKER_BLOCKED, and `apps/oms/services.py:15` allows no cancel from BROKER_BLOCKED.
- **What goes wrong:**
  - A final dispatch at 15:25 is blocked (kill switch, disconnect, not reconciled). The rebalance run stays EXECUTING all night, which keeps the portfolio's coordination frozen.
  - The original order is sent whenever the checks next pass, for example after a late login the next day.
- **Depends on:** L4 in `BROKER_AND_OMS_REVIEW.md` Phase 3. It covers:
  - the local cancel of a never-sent BROKER_BLOCKED order, by adding `CANCELLED` to `ALLOWED["BROKER_BLOCKED"]`;
  - no DAY PLACE sent after the close.

  Do L4 first. This finding adds only the rebalance part.
- **Fix:**
  1. After L4 is merged, add `"BROKER_BLOCKED"` to `CANCELLABLE_ORDER_STATUSES`, so the 300 s rebalance timeout cancels it through `request_order_cancellation` (which L4 makes work locally).
  2. Also make `time_out_stuck_rebalance` end a run at the session close: any automatic execution run still open at 15:30 IST times out its orders and intents, whatever their age.
- **Tests (first, failing):**
  - BROKER_BLOCKED order older than the timeout: cancelled locally, run ends, coordination released.
  - Run still open at 15:31 with a 2-minute-old order: timed out.

### O11 (Medium): the broker child's event table grows without limit

- **Where:**
  - `gateway/finflock_broker/gateway_service/management/commands/broker_worker.py:128` publishes snapshot events every `BROKER_REFRESH_SECONDS=5` (`config/settings.py:77`), whether or not anything changed, day and night.
  - Compaction (`gateway_service/services.py:42-56`) deletes at most `GATEWAY_COMPACTION_BATCH_SIZE=1000` rows per rule per run, once an hour (`GATEWAY_COMPACTION_SECONDS=3600`).
- **What goes wrong:** about 7 events per pass is about 121k rows a day, against a cleanup ceiling of about 24k a day. The table grows by about 97k rows a day, and every snapshot carries 30 days of completed orders and executions.
- **Fix:**
  1. In the worker, publish a snapshot only when its content hash differs from the last published one for that event type. Always publish at least every `BROKER_SNAPSHOT_HEARTBEAT_SECONDS` (default 300), so the backend still sees the child is alive.
  2. Compaction: loop over batches until a rule has nothing left or a time budget (`GATEWAY_COMPACTION_MAX_SECONDS`, default 20) is used, instead of one batch per hour.
  3. Do not change retention days or what the backend acknowledges.
- **Phase 0:** count rows in each child's event table and the rows added per day. If a child already holds millions of rows, the owner decides on a one-off cleanup before this ships. This plan does not delete existing rows.
- **Tests (first, failing):**
  - Two passes with an unchanged account publish one snapshot.
  - A change publishes again.
  - After 300 s with no change, a heartbeat snapshot is published.
  - Compaction with 3,500 old acknowledged rows deletes all of them in one run.

### O12 (Medium): the broker child reads its holiday list only when its container is created

- **Where:**
  - `apps/broker_gateway/services.py:190-201` passes `NSE_TRADING_HOLIDAYS` only when the container is created.
  - The child reads it with `os.getenv` (`gateway/finflock_broker/broker/finflock/market_calendar.py:24`).
- **What goes wrong:**
  - A child created before 25 Dec was added (commit `6c9c9a2`) and not recreated since still has the old 2-date list. It accepts orders and runs the day-end on Christmas.
  - There are no 2027 dates anywhere, so from 1 Jan 2027 every holiday is a trading day for the child, the exit gate and the readiness check. Tue 26 Jan 2027 would be a weekly expiry.
- **Fix:**
  1. The child reports its holiday list in health and diagnostics (`holidays: [...]`, ISO dates).
  2. The backend compares it with `config.nse_holidays.configured()` during the existing session health check. On a mismatch it adds `BROKER_HOLIDAYS_OUT_OF_DATE` to the O3 banner, with the instruction "Recreate this broker session outside market hours, then log in to Zerodha again".
  3. No automatic recreate: a recreate drops the Kite token (K1), and the owner must log in again.
  4. 2027 dates: add them to `.env.example` `NSE_TRADING_HOLIDAYS` **from the NSE 2027 circular, supplied by the owner**. Do not take them from any other source. Then recreate each child once and check them.
- **Tests (first, failing):**
  - Health includes `holidays`.
  - A backend health check with a different list produces the warning; with an equal list it does not.

---

## Part 2: Fix plan

### How every phase is run

These rules come from `CLAUDE.local.md`:

- **Branch:** start from an up-to-date `zerodha_backend` (`git fetch`, in sync with `origin`). Create `rachit-<YYYYMMDD>-<task>` for the phase, with one phase per branch. The frontend phase uses `zerodha_frontend` as base and target.
- **Tests first:** write the regression test, run it to show it fails, and commit it as "(failing)". Then commit the fix.
- **Commits:** one line each, split by kind (backend, broker, frontend, tests, docs). No AI attribution.
- **Before merging:**
  - Run the full suites in Docker: scorecard, `gateway/finflock_broker` and the full backend. Write the real pass/fail counts in the phase results.
  - Any change in `apps/` that touches the order path also needs the `apply_execution` benchmark before and after.
  - Any change that can change trades (O1, O2, O7, O10) needs a before/after replay: trade count, rejections by reason, net P&L, max drawdown. **If trades drop sharply, stop and report.**
- **Plan file:** tick only boxes that were verified, and leave a reason beside any unticked box. Write the results under the phase in this file, on the same branch, before the merge. A phase with unticked boxes is not merged.
- **Merge:** `git checkout zerodha_backend && git merge --no-ff <branch>`, then delete the branch locally (and remotely only if it was pushed).
- **Never** push or open a PR unless asked.

### Phase 0: confirm on real data (read-only, no code). Deadline: Thu 24 Dec 2026

Run these against the deployed system through the owner's session, or through a SQL file the owner runs (`docs/audit/overnight_phase0_checks.sql`, to be written in this phase). If something cannot be reached from here, write the exact command for the owner instead of guessing.

- [ ] **O12, urgent:** inside every running Zerodha broker child, `printenv NSE_TRADING_HOLIDAYS`. Every child must include `2026-12-25`. Any child without it: the owner recreates it outside market hours **before 25 Dec** and logs in again. Write the result per session.
- [ ] O1: list enabled option instances with a daily timeframe, and count their ledger rows with ENTRY_WINDOW_CLOSED in the last 30 days.
- [ ] O2: count option evaluation jobs in WAITING_FOR_INPUT (`input_kind=OPTION_QUOTES`) whose bar is from an earlier session than today. Count entries in the last 30 days whose strategy run came from a bar of the previous session.
- [x] O3: name the field that gives "latest data time" per KITE subscription (latest bar `window_end`, or the market-state update time), with file:line evidence.
- [ ] O4: count `nse_trading_calendar` rows with `session_close = 15:40`, split by source (synced vs manual). Waiting for the owner to run the SQL.
- [x] O4: name the source field (`NseTradingDay.source`) and list every 15:40 line in the code and `docs/` (see results).
- [ ] O5: shared with the M1 Phase 0 check in `BROKER_AND_OMS_REVIEW.md`. During market hours, read Kite's REST quote for an ATM and a far OTM NIFTY strike, and write `timestamp`, `last_trade_time` and the current time. Waiting for the owner (market hours, Kite client).
- [x] O5: write which field `Quote.exchange_time` is built from (`timestamp`), and list every reader of `market_data_type` (file:line) (see results).
- [ ] O8/O9: count instances in ERROR or BLOCKED with a non-zero attributed position. Waiting for the owner to run the SQL.
- [x] O8/O9: check in code whether re-activation keeps `state_data` (it does; `framework.py:451-476`).
- [ ] O10: count orders in BROKER_BLOCKED and automatic rebalance runs still EXECUTING from an earlier day.
- [ ] O11: row count of each child's event table, and rows added in the last 24 hours.
- [ ] Replay baseline for O2 and O7: save trade count, rejections by reason, net P&L and max drawdown for the last 30 days. Reuse `docs/audit/phase2_replay_baseline.sql` where it fits.

**Phase 0 results (21 Dec 2026, branch `rachit-20261221-overnight-phase0-checks`):**

Nothing in this phase could be run against the deployed system from here: the backend needs a login and no DB URL or host access is available. So every box that needs real counts is **left unticked** and has an exact command in `docs/audit/overnight_phase0_checks.sql` (read-only, one section per finding; the O11 sections need the child's `ffb_<prefix>_` set). The code-level questions were answered from the code and are listed below with evidence.

**Waiting for the owner (needs deployed access):**

- O12 (urgent, before 25 Dec): on the host, `docker ps --format '{{.Names}}' | grep -i broker`, then `docker exec <child> printenv NSE_TRADING_HOLIDAYS` for each. Any child without `2026-12-25` is recreated outside market hours and logged in again. Result per session: not yet known.
- O1, O2, O4 (counts), O8/O9 (count), O10, O11, replay baseline: run the matching sections of `overnight_phase0_checks.sql`, plus `phase2_replay_baseline.sql`, and paste the output here.
- O5: the live Kite quote check (ATM and far OTM strike, `timestamp`, `last_trade_time`, now). The command is at the end of the SQL file.

**Answered from code:**

- **O3, latest data time per KITE subscription.** Use `MarketDataSubscription.last_primary_event_at`. It is set for every accepted gateway-provider event (`apps/market_data/fallback.py:386-387`; `last_event_at` is set on the same line and is also set by the Finnhub fallback at `:538`, so it is not provider-specific). The alternative is `InstrumentMarketState.latest_event_at` (`fallback.py:452`, field at `apps/market_streams/models.py:205`), one row per instrument. Filter on `active_provider="KITE"` and `consumer_count > 0` (`market_streams/models.py:10`). Recommendation for Phase 4: `last_primary_event_at`, because it is per subscription and does not depend on the instrument's reference price update.
- **O4, source field.** `NseTradingDay.source` (`apps/scorecard/models.py:18`). Admin edits have `source == "MANUAL"`, and the sync never touches them (`calendar_service.py:~152`). The migration rule is therefore: `session_close = 15:40 AND source <> 'MANUAL' AND date >= 2026-08-03`. Synced rows have a composed source such as `rule`, `rule + IBKR hours` or `IBKR hours`. A row whose close came from IBKR hours is the broker's own reading, not the 15:40 rule; the migration must change only rows whose source is exactly `rule`, and leave `IBKR hours` rows to the next sync. Added to the Phase 2 checklist below.
- **O4, every 15:40 in the repo** (code, excluding tests; there are none in tests):
  - `apps/strategy_engine/core/calendar.py:25,49-50` (and `CLOSE_CHANGE_DATE`)
  - `apps/strategy_engine/core/registry.json:622-630` (two keys: `session_close_before_2026_08_03` and `session_close_from_2026_08_03`; no Python reader of either key was found, so both can be replaced by one `session_close`)
  - `apps/scorecard/calendar_service.py:7,19-23,77` (docstring, `CLOSE_CHANGE`, `rule_close`, and a comment about 78 bars)
  - Docs: `docs/strategy-engine/strategyengine.md:81,118,196,615`; `docs/strategy-engine/QUANT_CHANGES.md:66`; `docs/strategy-engine/reference/README.md:32,38`; `docs/strategy-engine/reference/finflock_strategy_engine.py:1015,2703` (reference copy of the analysts' file; leave it unchanged and say so in `QUANT_CHANGES.md`); `docs/scorecard/scorecard.md:84,103,201,336`; `docs/scorecard/CHANGES.md:19`.
  - Users of `session_close_for`: `core/calendar.py:90`, `core/legacy_board.py:414`, `core/strategies/options.py:47`.
- **O5, which field `Quote.exchange_time` comes from.** `quote_from_rest` (`gateway/finflock_broker/broker/finflock/market.py:46-56`) builds it from the REST field `timestamp`. `last_trade_time` is not read anywhere in the child. Whether Kite's `timestamp` moves on quiet strikes still needs the live check above, so the stop rule is not decided yet.
- **O5, readers of `market_data_type`** (excluding IBKR-only code):
  - Child writes it: `gateway/finflock_broker/broker/finflock_adapter.py:494` (int `1`), and `:204,343` (string `"LIVE"` for bars/health).
  - Board engine: `apps/strategy_engine/broker_adapter.py:137` (session declaration) and `:188,307` (quote rows); `core/data_hub.py:133,191-193` marks the input "Live market data" **not ok** whenever it is not `1` and says "execution blocked"; `core/execution.py:119` adds the entry gate "Market data not live" for any value other than `1`; `core/exit_gate.py:65` treats only `3` as delayed.
  - Main engine: `apps/market_data/ibkr_options.py:49-52,161` **discards every quote row whose `market_data_type` differs from the session's expected tick type**. For a KITE session the expected type is `1` (`LIVE_TICK_TYPE`).
  - **Result:** the planned change (report `2` outside the session) would make the main engine reject all leg quotes outside 09:15-15:30 and would mark the board's input not ok. That includes the pre-open minutes and any exit-gate quote read after the close. The plan's own condition ("only if no reader blocks on `!= 1`") is **not met**. Recommendation: do not change `market_data_type`; ship `quote_time` only. Needs the owner's OK before Phase 8.
- **O8/O9, does re-activation keep `state_data`?** Yes. `activate_instance` (`apps/strategies/framework.py:451-476`) writes `enabled, kill_switch, state, block_reason, effective_*, warmup_*, subscription_ready_at, warmup_completed_at, ready_waiting_since, first_evaluation_completed_at, execution_active_at`. `state_data` is not in the list. Nothing else in `apps/` (outside the intelligence app) resets it; `state_data` is written only by evaluation (`framework.py:589-590,631-637`). So the option lock and exit-gate state survive, and the options part of O9 does not need its own design. The warm-up code that moves to `READY_WAITING_FOR_LIVE_BAR` is `refresh_strategy_warmup_state` (`apps/market_streams/services.py:~309-345`; the plan's `:328-330` still matches).
- **O9, detail the plan should know:** `framework.py:423-424` sets `enabled=False` before re-activation whenever the version does not need activation, so `first_activation` is always true for an ERROR/BLOCKED instance and the warm-up fields are reset (this is the case the fix handles).
- **Table names for the SQL** (resolved from the models): `strategies_strategyinstance`, `..._strategyrun`, `..._strategysignal` (run FK is `run_id`), `..._strategyattributedposition`, `market_streams_strategyevaluationjob`, `..._marketdatasubscription`, `oms_order`, `allocation_rebalancerun` (the model is in `apps/allocation`, not `rebalancing`), `broker_gateway_brokergatewaysession`, `se_positions`, `nse_trading_calendar`. The ENTRY_WINDOW_CLOSED status is stored in `StrategyRun.context_snapshot -> bar -> option_context -> status` (`apps/strategies/reporting.py:305,327`), not in a column.
- **Plan correction for O10:** the rebalance model is `apps/allocation/models.py:143` (`RebalanceRun`); `apps/rebalancing/services.py:891` is still where `CANCELLABLE_ORDER_STATUSES` lives.

**Not done:** the code-evidence boxes (O3, O4 field and lines, O5 field and readers, O8/O9 `state_data`) are ticked. The boxes that need real counts (O12, O1, O2, O4 counts, O5 live quote, O8/O9 count, O10, O11, replay baseline) stay unticked. The phase stays open until the owner's output is pasted above. Because Phase 1 (O6 and the 2027 dates) does not depend on those counts except O12, it can start in parallel once O12 is answered.

### Phase 1: holidays (O6, O12). Deadline: merged by Thu 24 Dec 2026

Small and urgent: 25 Dec is a holiday.

- [x] O6 tests committed failing, then passing: 25 Dec not a trading day in the board engine; straddle exits on 24 Dec; no regime count on 25 Dec.
- [x] O6 fix: `service.build_engine` fills the registry holidays from `config.nse_holidays`; dates removed from `registry.json`; `QUANT_CHANGES.md` updated.
- [x] O12 tests committed failing, then passing: child health reports `holidays`; backend health check flags a mismatch. (The banner itself comes in Phase 4; until then, store the warning on the session state so Phase 4 can read it.)
- [x] O12 fix in the child (health, diagnostics) and the backend (comparison during the session health check).
- [x] 2027 dates: added to `.env.example` and checked against the NSE circular the owner supplied (NSE/CMTR/78111, 22 Dec 2026). Done 28 Dec 2026, see the results below.
- [x] Suites run in Docker (`finflock-backend-test:local`, repo mounted at `/app`): backend 2,464 passed, 8 skipped, 2 failed (both pre-existing, see results); broker child 163 passed, 2 skipped. The scorecard suite is inside the backend run.

**Phase 1 results (21 Dec 2026, branch `rachit-20261221-phase1-holiday-calendar`, NOT merged: two boxes open):**

- **O6:** `tests/strategy_engine/test_holidays.py` (5 tests) committed failing, then passing. `service.build_engine` now fills `registry["market"]["known_exchange_holidays"]` from `config.nse_holidays.configured()` (status `TERMINAL_SETTING`, source `NSE_TRADING_HOLIDAYS`). `registry.json` holds an empty list. `QUANT_CHANGES.md` item 6 updated. The ported core is untouched.
- **O12, child:** `/api/v1/health/` and `/api/v1/diagnostics/` return `holidays` (sorted ISO dates). Child suite: 163 passed, 2 skipped.
- **O12, backend:** `_with_holiday_warning` in `apps/broker_gateway/services.py` compares the child's list with `config.nse_holidays.configured()` during the Zerodha health check and stores `{"code": "BROKER_HOLIDAYS_OUT_OF_DATE", "message": "...Recreate this broker session outside market hours, then log in to Zerodha again"}` in `last_gateway_state["warnings"]` (Phase 4 reads it). Decision to confirm: a child that reports **no** `holidays` key (an image from before this change) is also flagged, since it is exactly the stale case. No automatic recreate.
- **Suites (Docker, `finflock-backend-test:local`):** backend 2,464 passed, 8 skipped, 2 failed; broker child 163 passed, 2 skipped. The 2 failures are `tests/test_env_example_platform.py` (blank `FINFLOCK_BROKER_POSTGRES_HOST` and `FINFLOCK_BROKER_IMAGE` in `.env.example`); they fail identically on `zerodha_backend`, so they are not from this phase. The earlier local-venv failures (TimescaleDB, reportlab) do not occur in Docker.
- **2027 dates (28 Dec 2026, branch `rachit-20261228-nse-holidays-2027`):** 10 weekday holidays added to `.env.example` and `docker-compose.sim.yml`: 26 Jan, 10 Mar, 22 Mar, 26 Mar, 14 Apr, 15 Apr, 19 Apr, 17 May, 16 Jun, 29 Oct. They match the owner's circular NSE/CMTR/78111 (capital market) and NSE's own holiday feed, whose CM and FO lists agree. The settings, options gate, scorecard calendar and broker child all treat them as closed. One weekly expiry moves: Tue 26 Jan to Mon 25 Jan. 29 Oct has a Muhurat session (timings to follow); the app treats the day as closed. Tests: 3 new in `tests/test_nse_holidays.py` (2 failed first; the third checks that the simulator stack keeps the same list). Suites in Docker: backend 2,788 passed, 8 skipped, 3 failed (the same 3 as before); broker child 261 passed, 2 skipped.
- **Open after the 2027 dates:** each running broker child keeps its old list until it is recreated outside market hours, then needs a Zerodha login. Check with `printenv NSE_TRADING_HOLIDAYS`: it must include `2027-01-26`.
- **Open:** still needed from Phase 0: `printenv NSE_TRADING_HOLIDAYS` in every running broker child before 25 Dec (`.env.example` already lists 2026-12-25, but a child created earlier keeps its old list).

### Phase 2: market close 15:30 everywhere (O4)

- [x] Tests committed failing, then passing: board `is_open` false at 15:35; `rule_close` 15:30; option time-to-expiry uses 15:30; the data migration changes synced rows and keeps manual rows.
- [x] Code: `core/calendar.py`, `registry.json` and `scorecard/calendar_service.py` changed; `CLOSE_CHANGE_DATE` and `CLOSE_CHANGE` deleted; no other 15:40 left (`grep -rn "15, 40\|15:40" apps gateway config`).
- [x] Data migration in `apps/scorecard` applied on SQLite and PostgreSQL 16. It changes only rows with `source` exactly `rule` (never `MANUAL`, never rows whose close came from IBKR hours; see Phase 0 results).
- [ ] Weekly CAGR: one real strategy recomputed before and after; weekly rows diffed. Expect no change; any change stops the phase and is reported. `WEEKLY_CAGR_ALPHA.md` updated only if it states the close. **Not done: needs the deployed system (login). It does not state the close, so no edit.** Sheet-value tests in `tests/scorecard` pass unchanged.
- [x] Docs from the Phase 0 list changed to 15:30.
- [x] Suites green in Docker with counts (see results).

**Phase 2 results (21 Dec 2026, branch `rachit-20261221-phase2-close-1530`, NOT merged: weekly CAGR box open):**

- **Tests:** `tests/strategy_engine/test_close_1530.py` (4) and `tests/scorecard/test_close_1530.py` (2) committed failing (6 failed), then passing.
- **Code:** `session_close_for` returns 15:30 for every date; `CLOSE_CHANGE_DATE` and `CLOSE_CHANGE` deleted; `registry.json` has one `session_close` key (no reader of the old two keys existed). `grep` for `15, 40` / `15:40` in `apps gateway config` finds only the migration and explanatory comments.
- **Old tests that encoded 15:40, updated:** `test_calendar_expected_bars_and_sync` (78 -> 76 for 3 Aug 2026); `fakes.py` fake option clock (15:40 -> 15:30); the board-vs-reference regression test now pins the reference module's `CLOSE_CHANGE_DATE` to `date.max` (the reference file stays unchanged, as planned), otherwise time-to-expiry differs by 10 minutes.
- **Migration `0006_session_close_1530`:** changes rows with `source == 'rule'`, close 15:40, date >= 2026-08-03. Checked on SQLite (test) and PostgreSQL 16 (`postgres:16-alpine`, migrate to 0005, insert a `rule`, a `MANUAL` and a `rule + IBKR hours` row at 15:40, migrate): only the `rule` row changed to 15:30. Not reversible (noop).
- **Docs:** `strategyengine.md`, `QUANT_CHANGES.md` (item 1), `reference/README.md`, `scorecard.md`, `CHANGES.md` changed. The reference copy `finflock_strategy_engine.py` is unchanged. `WEEKLY_CAGR_ALPHA.md` does not mention the close.
- **Suites (Docker, `finflock-backend-test:local`):** backend 2,478 passed, 8 skipped, 2 failed. The 2 failures are the same pre-existing `tests/test_env_example_platform.py` ones as Phase 1. Broker child suite not re-run: nothing under `gateway/` changed.
- **Open:** weekly CAGR before/after diff on a real strategy. Command for whoever has deployed access: run the weekly CAGR recompute for one strategy on `zerodha_backend` and on this branch and diff every row; expected identical.

### Phase 3: main engine entries at the day boundary (O1, O2)

- [x] O1 tests committed failing, then passing; the `intraday` flag is passed to `_entry_window_open`; the docstring is fixed.
- [x] O2 tests committed failing, then passing (the six cases in O2, plus holiday/weekend, held instance, lock kept when an order exists).
- [x] O2 fix: `OPTION_ENTRY_MAX_WAIT_BARS` setting (`config/settings.py`, `.env.example` with a value, never a blank line); `option_entry_job_expired` helper; used in resume, in the claim path and in the `recover_strategy_evaluation_jobs` sweep; selection lock cleared only when no order exists; coordinator rule `STALE_TARGET_PREVIOUS_SESSION` for entry targets only.
- [ ] Replay before/after on the Phase 0 baseline: trade count, entries dropped by O2, entries added by O1, net P&L, max drawdown. **Not done: needs the Phase 0 baseline from the deployed DB (`phase2_replay_baseline.sql`), which has not been run.**
- [ ] `apply_execution` benchmark before/after. **Not done: no benchmark script exists in the repo to run. `apply_execution` itself is unchanged; the coordinator change adds one lookup per locked option entry target.**
- [x] Suites green in Docker with counts (see results).

**Phase 3 results (21 Dec 2026, branch `rachit-20261221-phase3-day-boundary-entries`, NOT merged: two boxes open):**

- **O1:** `_entry_window_open(parameters, stamp, *, intraday=True)` returns True for a daily bar. The call site in `option_execution.py` and the backtest replay (`apps/backtest/replay/strategy.py`) pass `intraday`. Intraday behaviour is unchanged (tests: 09:20 closed, 09:35 open with a 15-minute delay).
- **O2:** `option_entry_wait_expired(timeframe, window_start, window_end, now)` in `evaluation_jobs.py`. Intraday: expired at 15:30 IST of the bar's session, or after more than `OPTION_ENTRY_MAX_WAIT_BARS` (default 2) bars. Daily: expired at 15:30 IST of the next trading day (shared holiday list, so 25 Dec and weekends are skipped). An expired job becomes FAILED / `STALE_INPUT` / `reason=OPTION_ENTRY_WAIT_EXPIRED`; the instance does not go to ERROR. The locked selection (`selection_snapshot_id`, `legs`) is cleared only if no OrderIntent exists for those legs since the bar began. A held instance is never expired.
- **Coordinator:** a locked, non-exit target from an expired wait is rejected as `STALE_TARGET_PREVIOUS_SESSION` only when the instance holds no position and has no order for that instrument since the bar. Without that condition the rule would drop the targets of an entry that is legitimately working at 15:31. Exit targets are never rejected.
- **Existing tests changed:** two tests in `tests/test_strategy_evaluation_jobs.py` use a July bar with the real clock; they now switch the expiry check off, since they test quote resume only. The expiry has its own tests in `tests/test_day_boundary_entries.py` (13 tests).
- **Suites (Docker, `finflock-backend-test:local`):** backend 2,491 passed, 8 skipped, 2 failed. The 2 failures are the same pre-existing `tests/test_env_example_platform.py` ones. Broker child suite not re-run: nothing under `gateway/` changed.
- **Open:** (1) replay before/after on real data. This rule tightens an entry gate, so it is required before merging; if entries drop sharply, stop and report. (2) `apply_execution` benchmark: say which script to use, or accept the code-level argument above.

### Phase 4: operator alerts, backend (O3)

- [x] Tests committed failing, then passing for each rule (`BROKER_LOGIN_REQUIRED`, `MARKET_DATA_STALLED` in and out of session, `HELD_STRATEGY_NOT_MANAGED`, `BOARD_ENGINE_DISCONNECTED_WITH_POSITIONS`, `BROKER_HOLIDAYS_OUT_OF_DATE`), and for "the endpoint makes no gateway call".
- [x] `GET /api/v1/system/operator-alerts/` added: envelope, same login as the terminal, DB reads only, with `.only()/values()`.
- [x] `MARKET_DATA_STALL_SECONDS` setting added (`config/settings.py`, `.env.example`).
- [x] Board engine `engine:disconnected` alert in `run_cycle` and `run_monitor`, cleared on reconnect; tests failing, then passing.
- [x] Dashboard label "Broker is disconnected" (`apps/core/analytics.py`).
- [ ] Response checked against the real backend (local stack with a real Zerodha session): **not done: needs a real Zerodha session and a login, which are not reachable from here.** Command for the owner: log out of Zerodha on the local stack, then `GET /api/v1/system/operator-alerts/` while signed in, and expect `BROKER_LOGIN_REQUIRED`.
- [x] Suites green in Docker with counts (see results).

**Phase 4 results (21 Dec 2026, branch `rachit-20261221-phase4-operator-alerts`, NOT merged: one box open):**

- **Tests:** `tests/test_operator_alerts.py` (20) and `tests/strategy_engine/test_operator_alert.py` (3), committed failing, then passing.
- **Endpoint:** `apps/core/operator_alerts.py` (`compute_alerts`) and view `operator_alerts` in `apps/core/views.py`, route `system/operator-alerts/`. GET only. It returns `data` as a list of `{code, severity, title, detail, since, links}` and `meta.count`; CRITICAL first. The login middleware applies (401 when `API_LOGIN_REQUIRED`). A test makes any `GatewayClient` or HTTP call fail, and the endpoint still answers.
- **Rules as built:**
  - `BROKER_LOGIN_REQUIRED`: Zerodha session (not deleted) in WAITING_FOR_LOGIN or DISCONNECTED, with an enabled instance or a non-zero portfolio position on it.
  - `MARKET_DATA_STALLED`: only 09:20-15:30 IST on a trading day (shared holiday list). **Decision to confirm:** it fires when *every* active KITE subscription with consumers is older than `MARKET_DATA_STALL_SECONDS` (default 180), not when one is. Option strikes can be quiet for minutes, so a per-subscription rule would cry wolf. Field used: `last_primary_event_at`, falling back to `updated_at` if it was never set.
  - `HELD_STRATEGY_NOT_MANAGED`: instance in ERROR, BLOCKED or PAUSED with a non-zero attributed position.
  - `BOARD_ENGINE_DISCONNECTED_WITH_POSITIONS`: active `engine:disconnected` row in `se_alerts` and at least one OPEN/PENDING position in `se_positions`.
  - `BROKER_HOLIDAYS_OUT_OF_DATE` (WARNING): read from the session's `last_gateway_state.warnings` written in Phase 1.
- **Board engine:** `run_cycle` raises RED `engine:disconnected` when not connected and positions exist, and clears it on a connected cycle (or when there are no positions). `run_monitor` raises it when the last evaluation was disconnected. If the worker has no evaluation yet (`last_ms` is None) the monitor stays silent, since nothing is known.
- **Not changed:** `sync.py` disconnect handling (as planned). No migration.
- **Suites (Docker, `finflock-backend-test:local`):** backend 2,514 passed, 8 skipped, 2 failed. The 2 failures are the same pre-existing `tests/test_env_example_platform.py` ones (blank `FINFLOCK_BROKER_POSTGRES_HOST` and `FINFLOCK_BROKER_IMAGE` in `.env.example`). Broker child suite not re-run: nothing under `gateway/` changed. No `apply_execution` benchmark needed: the order path is untouched.
- **Open:** the real-backend check above (needs a real Zerodha session and login). Phase 5 (banner) needs the real response from it.

### Phase 5: operator banner, frontend (O3). Branch base and target: `zerodha_frontend`

Work in the `trading-engine-zf` worktree. Its baseline has 25 known failing vitest tests: compare the failing set before and after instead of expecting green.

- [x] Banner in `src/layouts/AppShell.tsx` above `<main>`: red for CRITICAL (no dismiss), amber for WARNING; polls every 60 s; a login item links to Broker Sessions.
- [x] Component tests: no banner for an empty list; red for CRITICAL; amber for WARNING; link present.
- [ ] Checked in the browser against the real backend response from Phase 4 (never sample data), with a session logged out: **not done: the Phase 4 endpoint is not deployed and the local stack needs a real Zerodha session.** Owner: log out of Zerodha on the local stack, open the terminal, expect the red banner with the Broker Sessions link.
- [x] `tsc` and vitest: failing set unchanged apart from the new tests passing.

**Phase 5 results (21 Dec 2026, branch `rachit-20261221-phase5-operator-banner` in the `trading-engine-zf` worktree, NOT merged: one box open):**

- **Tests:** `tests/operatorBanner.test.tsx` (5), committed failing, then passing.
- **Code:** `src/components/OperatorBanner.tsx`, rendered in `AppShell` above `<main>`; `operatorAlerts` query (60 s poll) in `src/api/queries.ts`; `OperatorAlert` type; banner styles in `src/styles/components.css`. CRITICAL has no dismiss button and clears when the backend stops reporting it. The Broker Sessions link is keyed on the `BROKER_LOGIN_REQUIRED` code, because the backend sends an empty `links` list.
- **vitest:** before 26 failed | 251 passed (277); after 26 failed | 256 passed (282). Same failing set (6 files); the baseline is 26, not the 25 noted above.
- **tsc:** same 4 errors before and after.


### Phase 6: keep held positions managed (O8, O9, O10)

- [ ] O8 tests committed failing, then passing; the lease refresh in the held path catches `GatewayError` and continues to the exit gate.
- [ ] O9: Phase 0 answer on `state_data` written. If it is cleared, the options part is stopped and reported, and the stock part continues.
- [ ] O9 tests committed failing, then passing; position-aware state after warm-up; AuditEvent `STRATEGY_RESUMED_HOLDING`.
- [ ] O10: L4 from `BROKER_AND_OMS_REVIEW.md` merged first. If it is not merged, leave O10 unticked with "waiting for L4" and finish the rest of the phase.
- [ ] O10 tests committed failing, then passing; `BROKER_BLOCKED` added to `CANCELLABLE_ORDER_STATUSES`; runs still open at 15:30 are timed out.
- [ ] Replay before/after (O10 can change order outcomes).
- [ ] `apply_execution` benchmark before/after.
- [ ] Suites green in Docker with counts.

**Phase 6 results:** (write here)

### Phase 7: board engine exits (O7)

- [ ] Tests committed failing, then passing: exit due at 20:00 not sent, sent at 09:16; expired single put with the broker flat → EXPIRED; still held → RED alert; flatten at 20:00 reports positions it could not send.
- [ ] Market-hours guard in `ExecutionEngine.manage`; expired-contract handling; `"EXPIRED"` added to every closed-status filter (each place listed in the results).
- [ ] Replay or a paper check of one exit outside hours and one inside hours, written in the results.
- [ ] `QUANT_CHANGES.md` updated.
- [ ] Suites green in Docker with counts.

**Phase 7 results:** (write here)

### Phase 8: broker child data (O5, O11)

- [ ] O5: M1 Phase 0 result available. If `exchange_time` is `last_trade_time` and quiet strikes are routinely older than 15 s, the engine switch is stopped and reported; the child-side `quote_time` field still ships.
- [ ] O5 tests committed failing, then passing; `quote_time` in the row; engines prefer it, with the `QUOTE_TIME_FROM_REQUEST` flag on fallback; `market_data_type` changed only if no reader blocks exits on it (readers listed).
- [ ] O11 tests committed failing, then passing; snapshots only on change, plus a heartbeat; compaction loops within a time budget; new settings added to the child's config and documented in its README.
- [ ] Event-table growth measured on the local stack over one hour before and after, written in the results.
- [ ] Image rebuilt and `IBKR_GATEWAY_IMAGE` digest bumped for the child, if the deploy needs it.
- [ ] Suites green in Docker with counts (broker suite in particular).

**Phase 8 results:** (write here)

---

## Not in this plan (low severity, from the same review)

Kept here so they are not lost. They do not block running overnight.

- The last 5-minute bar may only be finalised by the next morning's first tick (30 s lateness and no ticks after 15:30), so its orders are rejected. Needs a close-time timer in Flink.
- The option plugin's `hold_days` counts calendar days, using the UTC `window_end` (`apps/strategies/plugins/options.py:244`).
- A second flatten on the same version is ignored (fixed key `manual-flatten-{pk}-v{version}`, `apps/strategies/framework.py:670`).
- The board engine's daily loss limit includes the whole unrealised loss of positions opened on earlier days (`apps/strategy_engine/core/engine.py:67-76`).
- Readiness warnings use `timezone.localdate()` with `TIME_ZONE="UTC"` (`apps/execution/readiness.py:950`), so the "next year" warning switches at 05:30 IST.
- The pre-open bar ending at 09:15 passes the exit gate's session guard (`finflock_options.py:475`).
- Weekend special sessions (Muhurat, budget Saturday) are always closed in every calendar.
