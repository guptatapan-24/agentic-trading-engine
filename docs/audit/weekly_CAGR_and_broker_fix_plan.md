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

- [ ] `nse_trading_calendar`: is there a HOLIDAY row for 2026-12-25? Are any 2027 holidays present? (The Scorecard calendar page has a "next year missing" reminder.)
- [ ] Value of `NSE_TRADING_HOLIDAYS` in the deployed backend env, and in the env the broker child receives.
- [ ] `sc_benchmark_closes`: list the NSE trading days with no close since the earliest strategy start (C4). Count rows in `sc_benchmark_syncs` with a "not available" note (C3).
- [ ] `sc_daily_equity`: count `carried_forward = true` days per strategy (C8).
- [ ] Weekly CAGR API: find weeks where `pnl == 0` (C1), and rows where `nifty_return` is null although closes exist (C2b).
- [ ] FinFlock paper DB:
  - [ ] Any MIS position open after 15:20 (B4)?
  - [ ] Any expiry settlement whose `executed_at` date is after the contract's expiry (B3)?
  - [ ] Any `SQUARE_OFF` origin with fill kind `TRADE` (B12)?
- [ ] Engine logs: any fill event without a matching broker execution (B7)? Any `FFP_NO_HOLDINGS` rejections (B9)? Any `FFP_INSUFFICIENT_FUNDS` on hedged structures while margin source was `fallback` (B8)?
- [x] Charges: check current STT rates (S1). Confirmed from press; see Phase 0 results.
- [x] Write the results into this file under a "Phase 0 results" heading (partly: see below).

### Phase 0 results

Access tried on 16 Dec 2026 (all read-only): the deployed Zerodha backend answers `/healthz` with 200 but every data route (`/api/v1/system/`, `scorecard/*`, `strategy-instances/`, `execution/readiness/`) with 401 `AUTHENTICATION_REQUIRED`; no database URL or login is in the repo's env files; the Chrome extension was not connected, so no signed-in browser session could be used. No credentials were requested or bypassed.

Status 16 Dec 2026: **partly done.** The deployed database and API are not reachable from the development machine (no database URL in the repo's env files; the API needs a login), so the database checks are written as one read-only script, [phase0_checks.sql](phase0_checks.sql), for whoever has deployed access to run. Nothing was guessed.

Checked from the repo and public sources:

| Item | Result |
|---|---|
| Deployed `NSE_TRADING_HOLIDAYS` | **Inferred from `.env.example`, which production copies to `.env`.** The file has no `NSE_TRADING_HOLIDAYS` line (528 lines, checked), and `docker-compose*.yml` and `supervisord.conf` do not set it either. So the backend runs on the code default `2026-11-10,2026-11-24` (`config/settings.py:635-636`), and the FinFlock broker child gets the same two dates (`apps/broker_gateway/services.py:190-202`). **25 Dec 2026 is not a holiday for the broker, the options gate or the strategy engine.** It stays an inference until `printenv` on the running containers confirms the platform's secret store adds nothing. |
| `NFO_HOLIDAYS` | Separate setting, for the NFO ingestion's missed-night email only (`config/settings.py:694`). It is commented out in `.env.example` and does not affect trading or the scorecard. |
| `CLEANUP_DATABASE_ON_START` | `false` in `.env.example` (line 51), so the deployed database persists across deploys and the real-data checks below can see history. |
| S1: STT rates | **Confirmed, needs a fix.** Budget 2026 effective 1 Apr 2026: futures sell 0.02% to **0.05%**, option sell premium 0.10% to 0.15% (already in the code), option exercise to **0.15%** ([Business Standard](https://www.business-standard.com/markets/news/markets-fm-hikes-stt-on-fo-trades-surprise-move-126020100888_1.html), [Angel One](https://www.angelone.in/news/market-updates/budget-2026-stt-hike-here-is-how-trading-will-cost-more-for-retail-investors-now), [ICICI Direct](https://www.icicidirect.com/ilearn/futures-and-options/articles/stt-changes-in-budget-2026-what-f-o-traders-should-know)). The code (`charges_default.json`) still has `FUT.stt_sell_pct = 0.02` and `OPT.stt_exercise_pct = 0.125`. These are press reports, not Zerodha's own page: check it once before Phase 2 changes the rates. |

Still to run with deployed access (tick when done and paste the output below):

- [ ] `psql "$DATABASE_URL" -f docs/audit/phase0_checks.sql`, after replacing `ffb_PREFIX_` (covers calendar, C4, C3, C8, B1, B3, B4, B12 and the margin source for B2/B8).
- [ ] Confirm the inference above: `printenv NSE_TRADING_HOLIDAYS` in the backend container, and in a broker child container (expect empty in the backend and `2026-11-10,2026-11-24` in the child).
- [ ] C1 and C2b: open the Weekly CAGR API response for each live strategy (`GET /api/v1/scorecard/benchmark/instance/<key>/`, logged in) and list weeks with `pnl == 0` and rows with a null `nifty_return` although closes exist.
- [ ] B7, B9, B8 in engine and broker logs: `grep -c FFP_NO_HOLDINGS`, `grep -c FFP_INSUFFICIENT_FUNDS` (with `margin_source` = `fallback` in the same window), and fill events without a matching broker execution.
- [ ] Rank the findings by what these show; reorder Phases 2-3 if some bugs are not live.

## Phase 1: Holiday calendar, the shared root cause (before Fri 25 Dec 2026)

Goal: no trading, scoring or benchmark request treats an NSE holiday as a session. Fixes B1, C2, C3; reduces C2b.

- [ ] Load the official NSE 2026 and 2027 trading holiday lists into `.env.example` as `NSE_TRADING_HOLIDAYS=...` with a comment naming the NSE circular. Production and local both copy this file to `.env`, so this one edit is the deployment change. It must have a value: the platform fails the deploy on a blank `KEY=` line.
- [ ] One source of truth: the backend, the broker child, the options gate, the strategy engine and the scorecard calendar all read the same list (today four places read the setting).
- [ ] Startup or readiness **warning** (not a trading blocker) when the current year has no holidays listed, and in December when next year has none.
- [ ] Broker: measure quote staleness from Kite's `exchange_time` / `last_trade_time` when present, not `received_at` (B1).
- [ ] Broker: no fills, no MIS square-off and no DAY-order cancel run on a holiday.
- [ ] Scorecard: `Calendar().sync()` keeps settings holidays even when Finnhub and IBKR are unavailable; check that 25 Dec shows as HOLIDAY on the Scorecard calendar page.
- [ ] Benchmark beat: back off after N failed attempts for the same date (C3).
- [ ] Tests: `test_audit_holiday.py` (broker) and `test_c2_*` / `test_c3_*` (scorecard) turned into regression tests.
- [ ] Verify: broker suite, scorecard suite, full backend suite in Docker. On 25 Dec, confirm 0 fills and no `sc_results` for that date.

## Phase 2: Broker money correctness (margin, funds, settlement, charges)

Goal: the funds and P&L the engine reads from the paper broker match how Zerodha would behave. Fixes B2, B5, B8, B3, S2, B10, S1.

- [ ] **Baseline first:** replay a fixed window of paper trading (same strategies, same data) on the current code. Record trade count, rejections by reason, net P&L and max drawdown.
- [ ] B2: subtract unrealised losses from AvailableFunds and BuyingPower.
- [ ] B5: what-if with no price returns "margin unknown" instead of 0; the engine skips with a clear reason.
- [ ] B8: hedge-aware fallback margin (defined-risk structures capped at max loss).
- [ ] Re-run the replay. Compare trade count, rejections, P&L and drawdown. **Stop and review if trades drop sharply.**
- [ ] B3 + S2: settle expiries at the official expiry-day close (Kite daily candle) and stamp `executed_at` at that close; wait if it is not available yet.
- [ ] B10: DailyPnL excludes deposits and withdrawals.
- [ ] S1: once the Phase 0 check is done, update the FUT and option-exercise STT rates if needed. Make the rate date-aware (before / from 1 Apr 2026) if any replay covers earlier dates.
- [ ] Tests: `test_audit_repro.py` cases R1, R3, R5, R9, R10, R13 turned into regression tests; charges tests for the new rates.
- [ ] Verify: broker suite and full backend suite in Docker, the replay comparison table, and one live paper session.

## Phase 3: Broker order lifecycle and engine contract

Goal: order states and events the engine sees are always true and actionable. Fixes B7, B4, B6, B11, B9, S5, S4.

- [ ] B7: events published only after commit (`transaction.on_commit`); no event survives a rollback.
- [ ] B4: reject new MIS entries after the square-off time; re-run the square-off while any MIS position is open.
- [ ] B6: modify skips trigger checks once an order has triggered.
- [ ] B11: a latency fill needs a quote newer than the one seen at acceptance.
- [ ] B9: decide with the strategy owners how SHORT stock signals map to a product (MIS sell-to-open or a per-order product), then implement.
- [ ] S5: the same `internal_id` with a different payload returns a conflict error.
- [ ] S4: bar close waits for late ticks (grace period keyed on exchange time), or counts dropped ticks.
- [ ] Tests: `test_audit_phantom.py`, `test_audit_latency.py`, and R2, R4, R8 from `test_audit_repro.py` turned into regression tests.
- [ ] Verify: broker suite, the engine's broker-gateway tests and full backend suite in Docker, plus the `apply_execution` benchmark (nothing in the order path may slow down).

## Phase 4: Weekly CAGR correctness

Goal: no permanent blanks, and correct text for every window. Fixes C4, C2b, C1, C5, C8.

- [ ] C4: NIFTY sync finds missing trading days since the earliest strategy start and requests a duration that covers the oldest gap.
- [ ] C2b: since-inception NIFTY start, and the chart base, use "last close on or before, at most 7 days old", like the weekly rows.
- [ ] C1: `capital_table` handles `pnl == 0` explicitly (beats / does not beat / ties) and never prints a negative break-even.
- [ ] C5: decide and document the risk-free treatment before the start point (from the start point only, or no weekly alpha for `before_first_day` weeks); implement it.
- [ ] C8: add a note with the carried-forward day count; leave carried-forward days out of the alpha regression.
- [ ] Update `docs/scorecard/WEEKLY_CAGR_ALPHA.md` for every rule that changed.
- [ ] Tests: `test_cagr_audit.py` C1, C2b, C4, C5 turned into regression tests. The existing sheet-value tests must stay green unchanged.
- [ ] Verify: scorecard suite and full backend suite in Docker. Recompute one real strategy before and after, and diff every weekly row: only the rows these fixes target may change.

## Phase 5: Weekly CAGR page clarity (frontend, `zerodha_frontend` branch)

Goal: the page cannot be misread. Fixes C6, C7.

- [ ] C6: show the "Last 7 days" (sheet) figure apart from the week-by-week table; give the current ISO week a Monday-to-date row so the table's P&L column adds up to the cumulative P&L.
- [ ] C7: weekly alpha carries the beta's data status (grey or `*` with a tooltip), as the annual alpha does.
- [ ] Show the carried-forward note from C8 and the NIFTY gap count on the strategy page.
- [ ] Tests: `tests/benchmark.test.tsx` cases for the new rows and markers.
- [ ] Verify against the **real** backend API response for a live strategy, not sample data (screenshot before and after).

## Phase 6: Low-priority broker hygiene and documentation

- [ ] B12: square-off fills get kind `SQUARE_OFF`.
- [ ] B13: persist the kill switch; decide whether it cancels working orders and pauses square-off and expiry tasks.
- [ ] B14: refuse stock F&O on the paper broker, or model physical settlement.
- [ ] S3: confirm and model DP charges on CNC sells, and BSE exchange rates for BFO.
- [ ] Correct the README claims listed in section 4.3 of the audit file (or fix the code they describe).
- [ ] Close-out: full broker suite, full backend suite and scorecard suite in Docker; update this file with what was fixed, the test counts and anything that turned out wrong.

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
