# Fix plan: Weekly CAGR and the FinFlock simulated broker

Date: 16 Dec 2026. Branch `zerodha_backend` at `3fea140`.

This file holds the fix plan. The findings, with file:line evidence and reproduction output, are in [broker_and_CAGR_Audit.md](broker_and_CAGR_Audit.md). The finding ids below (C*, B*, S*) refer to that file.

## Findings at a glance

| Id | Severity | Area | Summary |
|---|---|---|---|
| B1 | High | Broker | Orders fill on NSE holidays (2-date default holiday list; quote staleness measured from receipt time) |
| B2 | High | Broker | AvailableFunds / BuyingPower ignore mark-to-market losses; the engine's margin gate trusts them |
| B3 | Medium-High | Broker | A missed expiry settles at a later day's price |
| B4 | Medium | Broker | MIS orders placed after 15:20 are never squared off |
| B5 | Medium | Broker | What-if margin returns 0 when there is no quote |
| B6 | Medium | Broker | A triggered, unfilled stop-limit cannot be modified |
| B7 | Medium | Broker | A rolled-back fill still publishes its order event |
| B8 | Medium | Broker | The fallback margin gives no credit for hedges |
| B9 | Medium | Broker | Stock short sells are always rejected (global CNC product) |
| B10 | Low | Broker | DailyPnL counts deposits and withdrawals as profit |
| B11 | Low | Broker | A latency fill can use the quote seen at submission |
| B12 | Low | Broker | Square-off fills are labelled TRADE |
| B13 | Low | Broker | The kill switch lives only in memory |
| B14 | Low | Broker | Stock F&O expiry is cash-settled instead of physically delivered |
| S1 | Medium (unverified) | Broker | FUT and option-exercise STT rates may not reflect the 1 Apr 2026 change |
| S2 | Low-Medium (suspected) | Broker | Expiry settles on the last tick, not the official close |
| S3 | Low (suspected) | Broker | DP charges missing; BFO uses NSE exchange rates |
| S4 | Low (suspected) | Broker | Late ticks can be dropped from 5-second bars |
| S5 | Low (suspected) | Broker | Same order id with a different body returns the old order |
| S6 | Low | Broker | NSE options exchange charge is 0.03503% in the code; Zerodha lists 0.03553% |
| C2 | Medium, urgent | Weekly CAGR | Holidays missing from the calendar distort the week of 25 Dec |
| C2b | Low-Medium | Weekly CAGR | Since-inception NIFTY figures and chart line go blank if the start point has no close |
| C3 | Low-Medium | Weekly CAGR | The 30-minute beat keeps asking the gateway for a holiday's close |
| C4 | Medium | Weekly CAGR | An old gap in NIFTY closes is never backfilled |
| C1 | Low | Weekly CAGR | What-if table text is wrong when the window's P&L is exactly 0 |
| C5 | Low | Weekly CAGR | Weekly alpha charges the risk-free rate for days before the strategy existed |
| C6 | Low | Weekly CAGR (page) | "Latest week" overlaps the previous complete week; the P&L column double-counts |
| C7 | Low | Weekly CAGR (page) | Weekly alpha is shown with no data-status marker |
| C8 | Low | Weekly CAGR | Carried-forward days are invisible on the page and enter the alpha regression |

## Rules for every phase

- **One branch per phase**, named `[author]-[YYYYMMDD]-[task]` (see the README, "Contributing"). Fix and test on that branch, then `git merge --no-ff` it into `zerodha_backend`. Phase 5 uses `zerodha_frontend`.
- Tick this phase's checkboxes and write its results into this file on the phase branch, before the merge.
- Each fix starts from its reproduction script, which becomes a regression test that fails before the fix and passes after. The scripts are listed in section 2 of the audit file.
- One logical commit per fix (backend, broker, frontend and docs kept apart).
- Run the full suites in Docker before calling a phase done.
- B2, B5 and B8 change a margin gate: run a before/after paper replay with trade count, P&L and drawdown before merging them. If trades drop sharply, stop and review.

## Phase 0: Confirm on real data (read-only, before any code)

Goal: know which findings are live in the deployed database, so fixes are ranked by real impact.

- [x] `nse_trading_calendar`: 25 Dec 2026 **is** a HOLIDAY row ("Christmas", source `finnhub NS`). 2027 has **no** holiday rows (0 of 365). Via `GET scorecard/calendar/?year=`.
- [ ] Value of `NSE_TRADING_HOLIDAYS` in the deployed backend env and in the broker child. Inferred only (see results); needs `printenv`.
- [ ] `sc_benchmark_closes` gaps (C4) and `sc_benchmark_syncs` "not available" count (C3). The API shows only the count (253 closes) and the latest sync (OK, stored 21, 2026-11-16 to 2026-12-15); the per-day list needs the SQL.
- [x] `sc_daily_equity`: no strategy has any equity rows, so zero carried-forward days (C8). Not observable yet (see results).
- [x] Weekly CAGR API: none of the 12 strategies has weekly figures, so no `pnl == 0` week (C1) and no null `nifty_return` row (C2b) exists. Not observable yet (see results).
- [ ] FinFlock paper DB:
  - [ ] Any MIS position open after 15:20 (B4)? The product is not exposed by the API; needs the SQL.
  - [x] Any expiry settlement whose `executed_at` date is after the contract's expiry (B3)? None among the 72 engine-visible executions; no open position on an expired contract.
  - [ ] Any `SQUARE_OFF` origin with fill kind `TRADE` (B12)? Not exposed by the API; needs the SQL.
- [ ] Engine logs: fill event without a broker execution (B7), `FFP_NO_HOLDINGS` (B9), `FFP_INSUFFICIENT_FUNDS` with fallback margin (B8). Logs are not reachable; needs the greps.
- [x] Charges: check current STT rates (S1). Confirmed from press; see Phase 0 results.
- [x] Write the results into this file under a "Phase 0 results" heading.

### Phase 0 results

**Status 16 Dec 2026: not complete, merged as is.** Merged into `zerodha_backend` on the owner's decision because nobody can reach the database right now. The unticked boxes below stay open and are carried into Phase 1: finish them when database access is back, and re-rank Phases 2-3 then.

**Details:** Nine of the 14 boxes above are done or answered; the rest need the database or container logs, which the web app does not expose. Phase 0 is not merged until they are ticked.

How the data was read: a signed-in Chrome session of the user (the user signed in; no password, token or cookie was given to or used by Claude), read-only `GET` requests to `/qfsplatform/zerodha_trading_engine_backend/api/v1/` (`scorecard/calendar`, `scorecard/benchmark/*`, `scorecard/instance/*/equity`, `scorecard/runs`, `orders`, `executions`, `positions`, `risk`). Nothing was written, no button was pressed, the browser tab was closed afterwards. Outputs are summarised, not pasted. Before the session, the same routes answered 401, and no database URL is in the repo's env files.

| Item | Result |
|---|---|
| Deployed `NSE_TRADING_HOLIDAYS` | **Inferred from `.env.example`, which production copies to `.env`.** The file has no such line (528 lines, checked), and `docker-compose*.yml` and `supervisord.conf` do not set it. So the backend runs on the code default `2026-11-10,2026-11-24` (`config/settings.py:635-636`) and the FinFlock broker child gets the same two dates (`apps/broker_gateway/services.py:190-202`). Until `printenv` confirms it, treat as likely. |
| Scorecard calendar (C2) | **Partly mitigated.** The scorecard's own calendar already has 25 Dec 2026 as a HOLIDAY from Finnhub (15 holidays for 2026, all `finnhub NS`), so scoring skips that day. The broker, options gate and strategy engine read the two-date setting above instead. 2027 has no holidays until Finnhub or the setting supplies them. |
| Data window | The earliest scorecard run is 2 Dec 2026 and the first execution 7 Dec 2026. No NSE holiday fell in that window, so **B1 cannot show up in the data yet; it will be tested on Fri 25 Dec.** 0 of 72 executions are on a non-trading day. |
| Strategies scored | 12 strategies. 9 are "Not scored" (no P&L snapshots or closed trades), 3 (`legacy:22`, `:23`, `:26`) say "Capital not configured". **None has weekly figures or equity rows**, so C1, C2b, C5, C8 and the Phase 4 before/after diff have no real strategy to run on until a capital is set (Scorecard, Admin). |
| Benchmark | 253 closes, last close 25,900.60 on 2026-12-15; the last sync was OK (21 stored, source "KITE via ZERODHA session"). 235 NSE trading days of 2026 are in the calendar up to 15 Dec, so 18 closes are from before 2026. Whether a day is missing (C4) needs the SQL. |
| Orders and fills | 73 orders, all option LIMIT orders from the rebalancer (71 FILLED, 2 CANCELLED), no stock orders, so **B9 (stock shorts) is not exercised**. 72 executions on 5 days (7, 8, 14, 15, 16 Dec) for expiries 8, 15 and 22 Dec. **0 executions after a contract's expiry date and 0 open positions on an expired contract (B3 not observed).** |
| B4 | 6 executions on 15 Dec at 15:21 and 15:26 IST (expiry-day exits). Whether the product was MIS is not exposed by the API. |
| Risk decisions | 101 decisions: 93 APPROVED, 8 REJECTED, all 8 with "SELL quantity exceeds the available unreserved long position; short selling is disabled" (an engine check, not a broker `FFP_*` code). Broker rejections (`FFP_INSUFFICIENT_FUNDS`, B8) are not visible here. |
| `NFO_HOLIDAYS`, `CLEANUP_DATABASE_ON_START` | `NFO_HOLIDAYS` only affects the NFO ingestion's missed-night email. `CLEANUP_DATABASE_ON_START=false` in `.env.example`, so the database persists across deploys. |
| S1: STT rates | **Confirmed in press, needs a fix, no impact yet.** From 1 Apr 2026 futures sell 0.02% to **0.05%**, option sell premium 0.10% to 0.15% (already in the code), option exercise to **0.15%** ([Business Standard](https://www.business-standard.com/markets/news/markets-fm-hikes-stt-on-fo-trades-surprise-move-126020100888_1.html), [Angel One](https://www.angelone.in/news/market-updates/budget-2026-stt-hike-here-is-how-trading-will-cost-more-for-retail-investors-now), [ICICI Direct](https://www.icicidirect.com/ilearn/futures-and-options/articles/stt-changes-in-budget-2026-what-f-o-traders-should-know)). `charges_default.json` still has `FUT.stt_sell_pct = 0.02` and `OPT.stt_exercise_pct = 0.125`. Today's trades are options closed by orders before expiry, so neither rate has been charged yet. Check Zerodha's own page once before Phase 2 changes the rates. |

Ranking so far (to reorder Phases 2-3 once the rest is in):
1. **Live, deadline 25 Dec:** B1 and the engine/options-gate half of C2 (the setting), Phase 1 unchanged and still first.
2. **Latent until a strategy is scored:** C1, C2b, C4, C5, C8 (Phases 4-5). Phase 4's verification step needs a scored strategy first.
3. **Latent until a futures or exercised-option trade happens:** S1 (the FUT and exercise STT rates).
4. **Not yet determinable:** B2, B8, B4, B7, B12 (need the SQL and logs). B3 and B9 were not seen in the current data.

Still to run by someone with database and container access (tick when done and paste the output, no secrets):

- [ ] `psql "$DATABASE_URL" -f docs/audit/phase0_checks.sql`, after replacing `ffb_PREFIX_` (covers C4, C3, B4, B12 and the margin source for B2/B8; its calendar, C8 and B3 queries can now be skipped).
- [ ] `printenv NSE_TRADING_HOLIDAYS` in the backend container and in a broker child (expect empty and `2026-11-10,2026-11-24`).
- [ ] B7, B8, B9 in the logs: `grep -c FFP_NO_HOLDINGS`, `grep -c FFP_INSUFFICIENT_FUNDS` (with `margin_source` = `fallback` in the same window), and fill events without a matching broker execution.
- [ ] Re-rank Phases 2-3 with those results.

## Phase 1: Holiday calendar, the shared root cause (before Fri 25 Dec 2026)

**Status 16 Dec 2026: not complete, merged as is** on the owner's decision. Open and carried forward: the 2027 holiday dates (NSE has not published them), the 25 Dec check after deploy (HOLIDAY on the Scorecard calendar, 0 fills, no `sc_results`), and the full-suite box (2 failures in `test_env_example_platform.py` that exist on `zerodha_backend` too).

Goal: no trading, scoring or benchmark request treats an NSE holiday as a session. Fixes B1, C2, C3; reduces C2b.

- [x] Load the official NSE 2026 and 2027 trading holiday lists into `.env.example` as `NSE_TRADING_HOLIDAYS=...` with a comment naming the NSE circular. Production and local both copy this file to `.env`, so this one edit is the deployment change. It must have a value: the platform fails the deploy on a blank `KEY=` line. Done: the 2026 list (16 weekday dates) is in `.env.example`, read on 16 Dec from NSE's own holiday feed (`nseindia.in/api/holiday-master?type=trading`, segments CM and FO, which agree). It includes 15 Jan, which the first draft missed. The 2027 list (10 weekday dates) was added on 28 Dec 2026 from NSE circular NSE/CMTR/78111; the feed with `&year=2027` agrees.
- [x] One source of truth: the backend, the broker child, the options gate, the strategy engine and the scorecard calendar all read the same list (today four places read the setting). Done: `config/nse_holidays.py`; the options gate, strategy engine, scorecard calendar and the broker child env all use it, and the gate no longer adds its own two dates.
- [x] Startup or readiness **warning** (not a trading blocker) when the current year has no holidays listed, and in December when next year has none. Done as a readiness warning (`warnings` in the execution readiness result), tested; no startup log line.
- [x] Broker: measure quote staleness from Kite's `exchange_time` / `last_trade_time` when present, not `received_at` (B1). Done: `Quote.age_seconds` uses the exchange time.
- [x] Broker: no fills, no MIS square-off and no DAY-order cancel run on a holiday. Done: no DAY cancel on a holiday; the square-off was already gated; the market-closed check was already right once the list is complete.
- [ ] Scorecard: `Calendar().sync()` keeps settings holidays even when Finnhub and IBKR are unavailable; check that 25 Dec shows as HOLIDAY on the Scorecard calendar page. Sync is tested with no Finnhub or IBKR. **Open:** the 25 Dec row on the live Scorecard calendar page is to be checked after deploy.
- [x] Benchmark beat: back off after N failed attempts for the same date (C3). Done: stops after 6 scheduled tries per missing close.
- [x] Tests: `test_audit_holiday.py` (broker) and `test_c2_*` / `test_c3_*` (scorecard) turned into regression tests. Done: `test_audit_holiday.py` (broker), `test_nse_holidays.py`, and `test_c2_*` / `test_c3_*` in `tests/scorecard/test_benchmark.py`.
- [ ] Verify: broker suite, scorecard suite, full backend suite in Docker. On 25 Dec, confirm 0 fills and no `sc_results` for that date. **Open.** Docker run on 16 Dec: broker 133 passed, 2 skipped; scorecard 110 passed; full backend 1921 passed, 6 skipped, 2 failed. The 2 failures are in `test_env_example_platform.py` (`KITE_API_KEY` has a value in `.env.example`) and fail on `zerodha_backend` too. Still to do: the 25 Dec check (0 fills, no `sc_results`).

## Phase 2: Broker money correctness (margin, funds, settlement, charges)

**Status 16 Dec 2026: code and tests done on branch `rachit-20261216-phase2-broker-money`, not merged.** Open: the real-data baseline and re-run (needs deployed DB access, queries in `docs/audit/phase2_replay_baseline.sql`) and one live paper session. Both are gates for B2, B5 and B8, which tighten the margin check.

Goal: the funds and P&L the engine reads from the paper broker match how Zerodha would behave. Fixes B2, B5, B8, B3, S2, B10, S1.

- [ ] **Baseline first:** replay a fixed window of paper trading (same strategies, same data) on the current code. Record trade count, rejections by reason, net P&L and max drawdown. **Open:** no database or fill history is reachable from here, and the broker stores no mark history, so an offline replay would be invented data. Run `phase2_replay_baseline.sql` on the deployed DB before deploying this branch and paste the output.
- [x] B2: subtract unrealised losses from AvailableFunds and BuyingPower. Done in `paper.py` (`mtm_loss`). Counted: futures, short options, MIS stock; gains are not credited; a long option or delivery stock is not charged twice (its premium or cost already left cash). Orders that only reduce risk are checked without this block, so a stop-out is never refused for the loss it closes (test added; the first draft failed it).
- [x] B5: what-if with no price returns "margin unknown" instead of 0. `init_margin_change` is `null`, `margin_source` is `unknown`; the engine already skips on `None` with `MARGIN_UNKNOWN` (`execution.py:259`, unchanged). Only legs that need a price for premium or cost (option buys, CNC/MIS stock buys) trigger it.
- [x] B8: hedge-aware fallback margin. A short option covered by a long of the same underlying, expiry and right is margined at the strike gap (capped at the naked margin). Per-side caps are added up, so a condor is margined at both wings, which is conservative. Partial hedges cover only their quantity.
- [ ] Re-run the replay. Compare trade count, rejections, P&L and drawdown. **Stop and review if trades drop sharply.** **Open:** needs the baseline above.
- [x] B3 + S2: settle at the official expiry-day close (Kite daily candle for the underlying), stamped 15:30 IST of the expiry date. A missed expiry waits for that close and never takes a later price. **Deviation:** on the expiry day itself, if the daily candle is not available yet, the last tick is used as before (so settlement never hangs); only a missed expiry waits. The Kite call (`KiteMarket.underlying_close`) has unit tests only through the fake market; it has not been run against Kite.
- [x] B10: DailyPnL excludes deposits and withdrawals.
- [x] S1: Zerodha's charges page (fetched 16 Dec 2026) lists futures sell 0.05%, option sell premium 0.15%, option exercise 0.15%. Updated futures 0.02 to 0.05 and exercise 0.125 to 0.15 in `charges_default.json` and the vendored backtest copy (kept identical, a test enforces it). **Not date-aware:** like the earlier premium change, the new rates apply to every date, so a backtest over dates before 1 Apr 2026 uses the new rates. **Open decision:** add a date switch if old-period backtests must stay exact.
- [x] Tests: `tests/test_audit_money.py` (16 cases for B2, B3, B5, B8, B10, S1, S2) written first and failing (12 failed), then passing. The old repro file's R1, R3, R5, R9, R10 map to these; R13 (what-if with no quote) is the B5 test. Existing charge tests updated to the new rates.
- [ ] Verify: broker suite and full backend suite in Docker, the replay comparison table, and one live paper session. Done: broker 149 passed, 2 skipped (was 133 passed, 2 skipped); full backend 1920 passed, 6 skipped, 3 failed on the first run: 2 are the known `test_env_example_platform.py` failures that also fail on `zerodha_backend`, 1 was the vendored charges copy, fixed after (`tests/backtest` 30 passed; the full suite was not re-run end to end after that fix). **Open:** the replay table and the live paper session.

## Phase 3: Broker order lifecycle and engine contract

Goal: order states and events the engine sees are always true and actionable. Fixes B7, B4, B6, B11, B9, S5, S4.

**Status 16 Dec 2026: code and tests done for all findings except B9, on branch `rachit-20261216-phase3-order-lifecycle`, not merged.** Open: the B9 decision with the strategy owners, and the `apply_execution` benchmark (see below).

- [x] B7: events published only after commit (`transaction.on_commit`); no event survives a rollback. Done in `paper.py`: `_emit` and the "fill happened" flag are deferred to commit. A rolled-back fill now leaves no event and `fills_since_drain()` stays false.
- [x] B4: reject new MIS entries after the square-off time; re-run the square-off while any MIS position is open. Done: `FFP_MIS_CUTOFF` from 15:20 IST (MIS stock only; CNC and F&O are not affected); the square-off also runs again while a MIS position or working MIS order exists.
- [x] B6: modify skips trigger checks once an order has triggered. An order that has not triggered still gets the check.
- [x] B11: a latency fill needs a quote newer than the one seen at acceptance. **Deviation:** the rule is "quote received at or after the order's eligible time" (the audit's second option), not a sequence number: the sequence counter restarts with the worker, so a stored sequence could block fills after a restart. Effect: in a quiet market an order waits for the next tick instead of filling on the old quote. README updated.
- [ ] B9: decide with the strategy owners how SHORT stock signals map to a product (MIS sell-to-open or a per-order product), then implement. **Open:** this is a contract decision, not a code fix; no code changed. Options: send MIS for a sell-to-open, or let the order carry its product.
- [x] S5: the same `internal_id` with a different payload returns a conflict error. Same payload still returns the existing order. Compared: instrument, side, quantity, order type, limit, trigger, time in force. Note: a retry of the original place after a modify (changed quantity or price) now conflicts instead of silently returning the order.
- [x] S4: bar close waits for late ticks (grace period keyed on exchange time), or counts dropped ticks. Done the second way: dropped late ticks are counted (`late_ticks`, per token) and logged. The grace period itself is unchanged (1 s).
- [x] Tests: `tests/test_audit_lifecycle.py` (13 cases for B4, B6, B7, B11, S4, S5), written first and failing (7 failed), then passing. **Deviation:** `test_audit_phantom.py`, `test_audit_latency.py` and `test_audit_repro.py` (R2, R4, R8) are not in the repository, so the cases were written from the audit's repro output. `tests/conftest.py` runs the on-commit callbacks when events are read, because a pytest-django test never commits.
- [ ] Verify: broker suite, the engine's broker-gateway tests and full backend suite in Docker, plus the `apply_execution` benchmark (nothing in the order path may slow down). Done: broker 162 passed, 2 skipped (was 149 passed, 2 skipped); full backend 1921 passed, 6 skipped, 2 failed (the 2 known `test_env_example_platform.py` failures, which also fail on `zerodha_backend`; this includes the engine's broker-gateway tests). **Open:** the `apply_execution` benchmark was not run: no benchmark script exists in the repository, and this phase changes nothing under `apps/`.

## Phase 4: Weekly CAGR correctness

Goal: no permanent blanks, and correct text for every window. Fixes C4, C2b, C1, C5, C8.

- [x] C4: NIFTY sync finds missing trading days since the earliest strategy start and requests a duration that covers the oldest gap. Done in `_gap_duration` (`apps/scorecard/benchmark.py`): a gap older than 28 days gives `N M` (whole months plus one, `1 Y` from 12); otherwise `1 M` as before.
- [x] C2b: since-inception NIFTY start, and the chart base, use "last close on or before, at most 7 days old", like the weekly rows.
- [x] C1: `capital_table` handles `pnl == 0` explicitly (beats / does not beat / ties) and never prints a negative break-even.
- [x] C5: decide and document the risk-free treatment before the start point (from the start point only, or no weekly alpha for `before_first_day` weeks); implement it. Decision: risk-free days are counted from the starting point only; the weekly alpha is still shown. Written in `WEEKLY_CAGR_ALPHA.md`.
- [x] C8: add a note with the carried-forward day count; leave carried-forward days out of the alpha regression.
- [x] Update `docs/scorecard/WEEKLY_CAGR_ALPHA.md` for every rule that changed.
- [x] Tests: `test_cagr_audit.py` C1, C2b, C4, C5 turned into regression tests. The existing sheet-value tests must stay green unchanged.
- [ ] Verify: scorecard suite and full backend suite in Docker. Recompute one real strategy before and after, and diff every weekly row: only the rows these fixes target may change. Done: scorecard suite 120 passed (was 111 plus 9 new); full backend 1930 passed, 6 skipped, with the 2 known `test_env_example_platform.py` failures left out (they also fail on `zerodha_backend`). The broker suite was not run: nothing under `gateway/` changed. **Open:** the real-strategy before/after diff. The deployed backend is not reachable from here (needs a login). Run `docs/audit/phase4_weekly_rows_dump.py` on the commit before this phase and on this branch, then diff the two JSON files (command in the script).

### Phase 4 results

- Added for Phase 5 (decided with the user, backend part kept in this phase): `monday_to_date` row, `alpha_status` on every weekly row, `data_quality` (carried-forward days, NIFTY missing days) in the report. Four tests in `test_cagr_audit.py`; scorecard suite is now 124 passed. The existing `weeks` list is unchanged.
- New tests are in `tests/scorecard/test_cagr_audit.py` (9 failed before the fixes, all pass after). The sheet-value tests in `test_benchmark.py` are unchanged and green.
- C5: a test that a full week keeps its risk-free charge (5 days) guards against other rows moving.
- C8 leaves the since-inception alpha `n` lower by exactly the number of carried-forward days (tested).
- Not changed: the next day after a carried-forward gap still carries the whole jump; the plan only asks to drop the carried days.

## Phase 5: Weekly CAGR page clarity (frontend, `zerodha_frontend` branch)

Goal: the page cannot be misread. Fixes C6, C7.

- [x] C6: show the "Last 7 days" (sheet) figure apart from the week-by-week table; give the current ISO week a Monday-to-date row so the table's P&L column adds up to the cumulative P&L.
- [x] C7: weekly alpha carries the beta's data status (grey or `*` with a tooltip), as the annual alpha does.
- [x] Show the carried-forward note from C8 and the NIFTY gap count on the strategy page.
- [x] Tests: `tests/benchmark.test.tsx` cases for the new rows and markers.
- [x] Verify against the **real** backend API response for a live strategy, not sample data (screenshot before and after). Done 17 Dec, see results.

### Phase 5 results (work on branch `rachit-20261216-phase5-cagr-page`, off `zerodha_frontend`)

- Backend fields the page needs (`monday_to_date`, `alpha_status`, `data_quality`) were added on the Phase 4 branch, as agreed.
- Page: the table now holds complete weeks plus the Monday-to-date row (P&L adds up); the rolling Last 7 days figure is a line under it; weekly alpha is grey with `*` and a tooltip when the beta status is not OK, in both the overview and the table; the strategy header shows carried-forward days and missing NIFTY closes. An older backend without the new fields shows the old table.
- Tests: 2 new cases in `tests/benchmark.test.tsx`; 8 pass there. Full vitest: 198 passed, 15 failed; the same 15 fail without these changes (`app`, `BrokerInstrumentSearch`, `intelligence*`, `zerodha` tests). `tsc` is clean.
- Real-backend check (17 Dec): merged `zerodha_backend` (Phases 4 and 7) in Docker with the 5 deployed PAPER strategies' real 14 to 16 Dec P&L (legacy 22, 23, 26, 28, 29, read from the deployed API; Rs 1,00,000 capital as a stand-in, none is set on deployed) and NSE's official NIFTY closes. `origin/zerodha_frontend` (before) and this branch (after) served side by side against it. Before: the table's only row is the rolling Last 7 days (9 to 16 Dec), overlapping the previous week; plain alpha. After: Monday-to-date row 11 to 16 Dec, not annualised, P&L equal to the cumulative P&L; Last 7 days as a line under the table; alpha grey with `*` and the beta status on hover; carried-forward days and missing NIFTY closes in the header. Every figure on all 5 strategies equal to `benchmark/instance/<key>/` (dates, days, P&L, return, NIFTY, excess, alpha, status). No console errors. Screenshots taken (before and after, RPS legacy:26). Only a current week exists in this data (strategies started 14 Dec); complete-week rows are covered by the tests.
- Re-run 17 Dec in Docker: `tsc` clean; `tests/benchmark.test.tsx` 8 passed; full vitest 198 passed, 15 failed, the same 15 tests failing on `origin/zerodha_frontend` (196 passed, 15 failed).

## Phase 6: Low-priority broker hygiene and documentation

- [ ] B12: square-off fills get kind `SQUARE_OFF`.
- [ ] B13: persist the kill switch; decide whether it cancels working orders and pauses square-off and expiry tasks.
- [ ] B14: refuse stock F&O on the paper broker, or model physical settlement.
- [ ] S3: confirm and model DP charges on CNC sells, and BSE exchange rates for BFO.
- [ ] S6: NSE options exchange charge. `OPT.exchange_pct` is 0.03503 in both `charges_default.json` files (gateway and the vendored backtest copy); Zerodha's charges page (fetched 23 Dec 2026) lists "NSE: 0.03553% (on premium)", with no effective date shown. The margin notebook says the rate changed on 1 Apr 2026. Effect: ₹0.0375 + GST per ₹7,500 of premium, small but on every option fill. Found in margin plan Phase M0 (`docs/margin/MARGIN_CALCULATOR_PLAN.md`), not fixed there. Also stale in `apps/risk/models.py:10` (comment) and `tests/test_charges.py:14`.
- [ ] Correct the README claims listed in section 4.3 of the audit file (or fix the code they describe).
- [ ] Close-out: full broker suite, full backend suite and scorecard suite in Docker; update this file with what was fixed, the test counts and anything that turned out wrong.

## Phase 7: Weekly CAGR benchmarks from the benchmark notebook (backend, branch `rachit-20261216-phase7-cagr-benchmarks`)

Source: `Finflock_Weekly_CAGR_Benchmarks.ipynb` (16 Dec 2026). Decided with the user: the Scorecard's tested rules stay (alpha = daily alpha × 252, price index as the headline NIFTY, weekly CAGR over the real days, Phase 4 risk-free and carried-day rules); the notebook's new measures are added on top. Peer figures and NIFTY TRI come in through Admin and file import; the server scrapes nothing. The passive indices use NSE's public F&O bhavcopy, fetched with an honest user agent, with a file import as fallback. Frontend columns are Phase 8 (`zerodha_frontend`).

- [x] Risk block per strategy: the Scorecard's own Calmar, max drawdown, longest under water, Sharpe, Sortino, volatility and weekly CVaR (value, status, rating, from the stored result), plus up/down capture and the share of winning weeks from the complete weekly rows.
- [x] NIFTY 50 TRI: stored next to the price closes (`sc_benchmark_closes`, symbol `NIFTY50_TRI`), imported from the niftyindices.com export (command and POST), refused when not above the price index. Since-inception TRI return, CAGR and CAGR difference shown beside the price figures; the headline and alpha stay on the price index. Checked 17 Dec with a real export (16 Dec 2025 to 16 Dec 2026, downloaded by hand in a browser) through `POST benchmark/tri/`: 248 rows stored, 0 rejected, every stored value equal to the file's Total Returns column (Net column ignored); the price export posted as TRI is refused on all 94 lines.
- [x] Passive NIFTY weekly indices (iron condor, iron fly, put and call credit spreads, short strangle, short straddle, equal-weight mix): bhavcopy sync outside market hours with a per-run cap, trimmed chain stored, indices rebuilt with the backend's Zerodha charges calculator (dated STT) and the notebook's slippage, lot size from the file. Per strategy: index CAGR over the strategy's own window, excess CAGR, alpha and beta against the index (Scorecard alpha formula).
- [x] Peers: `sc_peers` seeded with the notebook's figures (as reported, not re-checked), edited through the API with range checks, flagged STALE when not re-checked within its review interval. Per strategy, same structure only: ThetaRules CAGR, Calmar and this-year gaps; Quantsapp rupees per lot per year when the strategy's lots are known; CRISIL Cat III gap; rank among live peers. Backtests are never ranked with live results.
- [x] API: report blocks `risk`, `vs_index`, `vs_peers` and TRI fields; summary carries `benchmarks` and `peers`; endpoints for peers, TRI import, indices and index sync; beat entry. Existing fields unchanged.
- [x] Tests written first and failing, then passing; the sheet-value tests unchanged and green.
- [x] Update `docs/scorecard/WEEKLY_CAGR_ALPHA.md` (new section 8, steps 4 to 6 in section 7).
- [x] Fix (found 17 Dec on the deployed strategies' shape): the strategies trade the instrument `NIFTY50`, so every real strategy got "Passive indices are NIFTY only" and no same-structure peers; `NIFTY50` / `NIFTY 50` are now read as NIFTY. `vs_peers` now carries the strategy's CAGR status and `indicative_only`, like `vs_index`. Failing tests committed first (3), then the fix; doc sections 8.3 and 8.4 updated.
- [x] Verify: scorecard suite and full backend suite in Docker; one live bhavcopy sync; real-strategy before/after dump of the weekly rows (no existing field may change). Done: after the 17 Dec fix, scorecard 162 passed (159 plus 3 new); full backend 1973 passed, 6 skipped, 2 failed (the known `test_env_example_platform.py` failures, which also fail on `zerodha_backend`); live sync and full backfill done (see results); before/after dump on the deployed strategies' real P&L in a local DB: no existing field changed. Deployed has no scored strategy yet (17 Dec: 7 with no P&L, 5 with 14 to 16 Dec only and no capital set), so the dump on the deployed DB itself has nothing to compare; the local copy of those strategies' real P&L was accepted as the real-strategy check (decision of 17 Dec).

### Phase 7 results

- Tests: `tests/scorecard/test_cagr_benchmarks.py`, 30 cases. Committed first; collection failed with the modules missing, then all pass. `test_benchmark.py` and `test_cagr_audit.py` (sheet values, Phase 4 rules) are unchanged and green. A test checks that every existing report field is identical with and without TRI, indices and peers.
- Real data: bhavcopy fixtures are real NSE files (8 to 15 Dec 2026, trimmed). Live sync from NSE's archive with the honest user agent (1 to 16 Dec 2026, throwaway DB): 11 files stored, 16 Dec `NOT_YET` at 21:00 (not published yet, asked again later), 3,644 option rows. The 8 Dec iron condor (26500/26650 CE, 25400/25250 PE, expiry 15 Dec) has credit Rs 1,869.74 after 40 bps slippage; recomputed by hand from the raw file: identical. NIFTY on 1 Dec (25,893.25) and 8 Dec (25,935.35) in the files match the analyst sheet.
- Found on the live run and fixed: two weeks of index history annualised to 155% to 18,700% CAGR. Index and vs-index CAGRs now carry the Scorecard's CAGR status (`indicative_only` under 350 days), tested.
- Not changed: weekly rows, since-inception price figures, alpha, notes, what-if tables, the 13 measures. The notebook's compounded alpha, TRI headline, fixed 7-day weeks, 7/365 risk-free and carried-day count are not used (decision of 16 Dec, in section 8 of `WEEKLY_CAGR_ALPHA.md`).
- Peer figures are the notebook's, stored as reported with a note; nobody has re-checked them against the source pages. The ThetaRules rows go STALE after 30 days unless re-checked.
- First backfill: about 320 bhavcopy files from 2 Sep 2025 at 40 a run (outside market hours), so a few nights.
- Real-strategy check (open), on the deployed DB after migrating: run `python manage.py shell < docs/audit/phase4_weekly_rows_dump.py > rows_<label>.json` on `zerodha_backend` before this branch and on this branch, then `diff <(jq -S 'map_values(.since_inception |= (if . then del(.nifty_tri_start, .nifty_tri_end, .nifty_tri_return, .nifty_tri_cagr, .cagr_difference_tri) else . end))' rows_before.json) <(jq -S '...same filter...' rows_after.json)`. Expected: no difference.
- Frontend columns and the Admin forms for peers and TRI are Phase 8 (`zerodha_frontend`), not started.
- Check of 17 Dec on real data (local Postgres in Docker, this branch):
  - Full backfill from NSE's archive, 2 Sep 2025 to 16 Dec 2026: 318 files OK, 17 MISSING (NSE holidays the local container's calendar did not list), 0 errors. Indices over 471 days (status OK): short strangle +23.1% CAGR, short straddle -3.5%, call credit spread -18.6%, iron condor -32.0%, put credit spread -37.2%, iron butterfly -46.4% (max drawdown -94.3%), mix -14.0%.
  - All 402 settled index trades (67 per structure) re-derived from the raw NSE files by a separate script sharing no backend code: strikes, lot size, credit, expiry spot and gross P&L identical (largest difference Rs 0.00). The 3 Mar 2026 holiday expiry settled on Mon 2 Mar; every settlement used that day's bhavcopy close, never a later price.
  - Deployed strategies (legacy 22, 23, 26, 28, 29: real 14 to 16 Dec P&L read from the deployed API, same names, definitions and `NIFTY50` instrument, Rs 1,00,000 capital as a stand-in): report on `zerodha_backend` and on this branch from the same DB differs only by the 25 new TRI keys. TRI, index CAGR, excess CAGR, peer gaps, Quantsapp per lot-year and capture recomputed by hand: equal. Capture matches the notebook's `capture_ratios`.
  - Weekly CAGR page (Phase 5 frontend branch) against this backend: renders, no console errors, every value equal to the API.
  - Not Phase 7, seen on deployed: the 16 Dec NIFTY close is stored from IBKR as 25,652.20; NSE's official close is 25,666.70.

## Phase 8: Everything else in the benchmark notebook, backend and page (branches `rachit-20261217-phase8-benchmarks-backend` off `zerodha_backend`, `rachit-20261217-phase8-benchmarks-page` off `zerodha_frontend`)

Decided with the user on 17 Dec: the server now reads the published peers itself once a day (the notebook's section 8b), which replaces the 16 Dec "server scrapes nothing" decision; Admin edits and file imports stay as fallbacks. The Scorecard formulas stay (no compounded alpha, no TRI headline, no 7/365 weekly risk-free).

- [x] Daily refresh (Celery beat, once a day after 16:10 IST): ThetaRules grid, Quantsapp listing and pages, CRISIL Cat III. robots.txt honoured, 2 s between pages, honest user agent, every value through the peer sanity ranges, last good value kept on a failed read, every value read kept in `sc_peer_history`, fetched rows STALE after 3 days without a good read, webhook alert (`FINFLOCK_BENCH_ALERT_WEBHOOK`, commented in `.env.example`) for rows that failed.
- [x] Quantsapp discovery: new condor, fly, butterfly and credit-spread backtests in the listing become peers (monthly ones disabled).
- [x] Peer feeds (`csv_url` / `json_url`) and peer series import: a peer with its own NAV or return series is scored with the Scorecard formulas (CAGR, drawdown, Calmar, Sharpe, alpha, beta). Covered by tests; no real feed exists yet.
- [x] NIFTY 50 TRI fetch from niftyindices.com through the TRI import checks. Built and tested on a response in the notebook's shape; ships switched off (`peer_refresh.tri_fetch` false) because its live answer could not be checked from here. The TRI keeps coming from the file import until staff turn it on.
- [x] NIFTY close fallback: NSE's daily index file (`ind_close_all`) fills a close no broker session gave (missing days only, last 10 days).
- [x] NIFTY 50 price and TRI rows (CAGR, max drawdown, Calmar, Sharpe over their stored history) beside the passive indices.
- [x] Risk block gains CAGR (rated against risk-free) and absolute return; peer rows gain the notebook's derived figures (Calmar, rupees per lot per year); summary gains `market`, `peer_refresh` and the SEBI FY26 context line; endpoints for refresh, history and series.
- [x] Page (`zerodha_frontend`): overview columns for risk, passive index and peers (toggles, grey with `*` when indicative); detail sections Risk, vs passive index, vs peers; TRI rows in the comparison table; "Benchmarks and peers" view (refresh line and button, risk-vs-return chart, NIFTY and passive-index table, index positions with CSV, peer table with data-kind filter, CSV and JSON downloads, SEBI context); Admin view (peer editor that sends only changed fields, series upload, TRI import, index sync, refresh). An older backend keeps the old table.
- [x] Tests written first and failing, then passing; the sheet-value tests unchanged and green.
- [x] Update `docs/scorecard/WEEKLY_CAGR_ALPHA.md` (8 intro, 8.1, 8.2, 8.4, 8.5; new 8.6 to 8.9; section 7 step 6).
- [x] Verify: scorecard and full backend suites in Docker; live refresh against the real sites; real-strategy before/after diff; page against a real backend response.

### Phase 8 results

- Tests: `tests/scorecard/test_cagr_benchmarks_refresh.py`, 20 cases, on saved copies of the real pages (ThetaRules saved live on 17 Dec; Quantsapp and CRISIL from the notebook). Committed first; collection failed with `peer_refresh` missing, then all pass. One more case added later for the TRI fetch default, failing first. Frontend: `tests/benchmarkBlocks.test.tsx`, 6 cases.
- Suites (Docker): scorecard 184 passed. Full backend 1995 passed, 6 skipped, 2 failed: `test_env_example_platform.py` on `KITE_API_SECRET` and `FINFLOCK_BROKER_POSTGRES_HOST`, both lines already on `zerodha_backend`. Frontend: vitest 204 passed, 15 failed, the same 15 as on `zerodha_frontend` (198 plus the 6 new); `tsc` clean.
- Live refresh against the real sites (throwaway DB, TRI fetch off), run three times (twice directly, once from the page's button): status OK, nothing failed or partial. 14 Quantsapp peers added (2 monthly, disabled), 125 history rows, nothing stale. Figures that changed from the notebook's seed: max-pain condor Rs 24,949 before and Rs 18,150 after costs (34 trades); 2-DTE timed condor Rs -19,152 / -29,648; ThetaRules YTDs and worst years filled. The ThetaRules iron butterfly's worst full year is -8.8%; the seed's -10.7% is its 2026 YTD.
- NSE `ind_close_all` live: closes for 7 to 16 Dec; 16 Dec 25,666.70 (NSE official close), 8 Dec 25,935.35 (the analyst sheet's value). The fallback fills missing days only: the deployed 16 Dec close stored from IBKR (25,652.20, Phase 7) is not overwritten.
- Real-strategy check: the 5 deployed PAPER strategies' real 14 to 16 Dec P&L (legacy 22, 23, 26, 28, 29; Rs 1,00,000 capital stand-in) and NSE's NIFTY price and TRI exports, scored on `zerodha_backend` and on this branch, full reports diffed: 10 differences, all the added `risk.cagr` and `risk.absolute_return` (5 strategies x 2). No existing field changed.
- Page against that real backend (local Docker, the same 5 strategies, live refresh, this frontend branch in Chrome): every overview figure equal to the API for all 5 strategies (Calmar, max drawdown, Sharpe, CVaR, ThetaRules CAGR, gap and YTD, Quantsapp rupees per lot per year, CRISIL gap). NIFTY rows equal to a separate recompute from the NSE export files (price 3.24% over 502 days, TRI 0.27% over 365 days). TRI return 11 to 16 Dec -0.984%, equal to the price return to 3 decimals (no ex-dividend day in the window; checked on the export). The refresh button ran the real refresh end to end (POST 202, run OK). No console errors. The passive indices show "Insufficient data" there because that local DB holds no bhavcopy; their figures were checked in Phase 7.
- SEBI context: 87.7% of individual equity F&O traders made net losses in FY26 (90.9% in FY25), from SEBI's August 2026 study.
- Left for whoever deploys: migration `0005_peer_refresh`; outbound HTTPS to thetarules.com, www.quantsapp.com, intelligence.crisil.com, nsearchives.nseindia.com (and www.niftyindices.com once the TRI fetch is on); optional `FINFLOCK_BENCH_ALERT_WEBHOOK`. To turn the TRI fetch on: run `python manage.py shell -c "from datetime import date, timedelta; from apps.scorecard import peer_refresh as R; print(R.fetch_tri(date.today() - timedelta(days=10), date.today()))"` once on deployed; if it stores rows, set `peer_refresh.tri_fetch` to true in the Scorecard settings.

## Order and urgency at a glance

| Phase | Findings | Why this order |
|---|---|---|
| 0 | all | Confirms which bugs are live before touching code |
| 1 | B1, C2, C3 (C2b in part) | Deadline: 25 Dec 2026 is a Friday holiday the system treats as a session |
| 2 | B2, B5, B8, B3, S2, B10, S1 | Money and margin numbers the engine trusts; gate changes need a replay |
| 3 | B7, B4, B6, B11, B9, S5, S4 | Order events and states the engine acts on |
| 4 | C4, C2b, C1, C5, C8 | Weekly CAGR numbers |
| 5 | C6, C7 | Weekly CAGR presentation |
| 6 | B12, B13, B14, S3, README | Hygiene |
| 7 | Notebook benchmarks (backend) | Risk, TRI, passive indices, peers beside the existing Weekly CAGR figures |
| 8 | Rest of the notebook (backend and page) | Daily peer refresh, peer series, NIFTY rows, NSE close fallback, the page for Phases 7 and 8 |
