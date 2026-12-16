# Audit: Weekly CAGR and the FinFlock simulated broker

Date: 16 Dec 2026. Branch `zerodha_backend` at `3fea140` (in sync with `origin`). Read-only audit: no repo code was changed and nothing was committed.

Scope:
1. **Weekly CAGR**: `apps/scorecard/core/benchmark.py`, `apps/scorecard/benchmark.py`, the inputs it reads from `apps/scorecard/scoring.py` / `core/metrics.py` / `calendar_service.py`, the API in `apps/scorecard/views.py`, and the page `src/features/benchmark/BenchmarkPage.tsx` (on `origin/zerodha_frontend`). Spec: `docs/scorecard/WEEKLY_CAGR_ALPHA.md`.
2. **FinFlock simulated broker**: everything under `gateway/finflock_broker/`, plus the engine side that reads its numbers.

---

## 1. Verdict

| Area | Verdict |
|---|---|
| Weekly CAGR maths | **Correct for the cases the spec covers.** All 107 scorecard tests pass, including the ones that assert the analyst's sheet cells exactly (10.20% vs 8.84%, the what-if table, the ₹5.7 lakh break-even). The problems are at the edges: holidays, gaps in NIFTY data, zero-P&L weeks and how the page presents overlapping windows. |
| FinFlock broker | **Works on the happy path** (128 tests pass, 2 skipped). **14 bugs reproduced**, 2 of them High: it fills orders on NSE holidays, and AvailableFunds ignores mark-to-market losses, so the engine's margin gate can keep opening positions on an account that is under water. |
| Shared root cause | `NSE_TRADING_HOLIDAYS` defaults to only `2026-11-10,2026-11-24` (`config/settings.py:634-635`) and `.env.example` does not set it. The same list feeds the broker (`apps/broker_gateway/services.py:190-202`), the options exit gate (`apps/strategies/option_analytics/gate_runtime.py:70-75`), the strategy engine (`apps/strategy_engine/service.py:123`) and the scorecard calendar (`apps/scorecard/calendar_service.py:34`). **Friday 25 Dec 2026 (Christmas, an NSE holiday) is 9 days away and is treated as a trading day.** |

---

## 2. How this was tested

No containers or project images existed, and the deployed backend answers `401` without a login. So the checks ran in throwaway containers, against the code and reproduction scripts, **not against live data**. Phase 0 of the [fix plan](weekly_CAGR_and_broker_fix_plan.md) lists the real-data checks to run before any fix (per the rule "confirm the root cause against real data before fixing").

| Suite | Command (container, repo mounted read-only and copied in) | Result |
|---|---|---|
| Scorecard (backend) | `python:3.12-slim-bookworm` (the backend Dockerfile's base), `pip install -r requirements.txt`, `pytest tests/scorecard -q` | **107 passed** |
| Weekly CAGR reproductions | same container, `pytest tests/scorecard/test_cagr_audit.py -s` | 7 scripts, all issues reproduced (output in each finding) |
| FinFlock broker | `python:3.12-slim`, `pip install -r requirements.txt -r requirements-dev.txt`, `pytest -q` in `gateway/finflock_broker` | **128 passed, 2 skipped** (`test_black76.py:15`, premium below one tick) |
| Broker reproductions | same container, 4 scripts, `pytest -s` | 13 scripts, all issues reproduced |

The reproduction scripts are not in the repo. They are at:
- `/private/tmp/claude-501/s/620686415903/scratchpad/cagr/test_cagr_audit.py`
- `/private/tmp/claude-501/s/620686415903/scratchpad/broker/test_audit_repro.py`, `test_audit_holiday.py`, `test_audit_latency.py`, `test_audit_phantom.py`

The scratchpad is temporary. Each script is meant to become the regression test for its fix (see the [fix plan](weekly_CAGR_and_broker_fix_plan.md)).

---

## 3. Weekly CAGR

### 3.1 What was checked and is correct

| Item | Where | Status |
|---|---|---|
| CAGR formula `(1 + r)^(365 / days) − 1`, `None` for `r ≤ −1` or `days ≤ 0` | `core/benchmark.py:21-25` | Correct; matches `metrics.m_cagr` and the sheet cells exactly (tests) |
| Complete week: reference = last NSE close before Monday, 7 calendar days | `core/benchmark.py:146-149` | Correct |
| Week to date: rolling 7 calendar days to the last scored day (the sheet's one-week window); no part-week annualised over 2 days | `core/benchmark.py:150-152` | Correct (the 410.80% bug of 9 Dec stays fixed) |
| Time-weighted NAV: capital added or withdrawn is a cash flow, not a return | `core/metrics.py:96-102`, `scoring.py:99-125` | Correct (`test_weekly_return_ignores_added_capital`) |
| Jensen alpha / beta by OLS, alpha standard error and t-statistic | `core/benchmark.py:46-75` | Correct (`test_alpha_beta_matches_ols`) |
| What-if capital table and break-even capital `P&L / NIFTY return` (both signs) | `benchmark.py:211-237` | Correct except when P&L is exactly 0 (C1) |
| NIFTY sync guards: index-level plausibility, fresh idempotency key per attempt, today's bar only after the close | `benchmark.py:116-169` | Correct |

Conventions, documented and consistent with the spec (not bugs): CAGR uses a 365-day year; alpha and the risk-free rate use 252 trading days. One week annualised swings hard (+0.19% a week is about +10% a year), so the page always shows the plain return next to it.

### 3.2 Findings

Severity: **High** = wrong numbers shown as fact or a trading impact; **Medium** = wrong or missing numbers in a common situation; **Low** = edge case or presentation.

#### C2 (Medium, urgent): holidays missing from the calendar distort the week of 25 Dec

- **Where:** `config/settings.py:634-635` (default list), `apps/scorecard/calendar_service.py:40-45` (`is_trading_day` falls back to "weekday and not in the list" when `nse_trading_calendar` has no row for the day).
- **When it happens:** only if `nse_trading_calendar` has no HOLIDAY row for 25 Dec. That row comes from the Finnhub holiday feed (needs `INTELLIGENCE_CONTEXT_ENABLED` and a working Finnhub key) or from IBKR trading hours (IBKR may not be connected on a Zerodha deployment). This was not checked on the real database: see Phase 0 of the fix plan.
- **Reproduced** with an empty calendar table and the default list:
  ```
  is_trading_day(2026-12-25 Fri, Christmas) = True
  last_completed_session(Sat 26 Dec 10:00) = 2026-12-25
  week 2026-W52 Complete end 2026-12-25 return 0.001597 nifty_return None alpha None
  benchmark_missing_dates = [2026-12-25] | alpha n = 9 of 10 daily returns
  zero daily return injected on the holiday: 0.0
  ```
- **Effect:**
  - The whole of week 52 loses its NIFTY return, CAGR difference and alpha.
  - A fake 0% day enters the strategy's daily returns, which feed volatility, Sharpe and the alpha regression.
  - The end-of-day run scores a day on which the market was shut.
- **Fix direction:** load the full NSE 2026 and 2027 holiday list (from the NSE circular) into the calendar, and treat a weekday with no NIFTY close as suspect instead of a trading day. Same fix as B1.

#### C2b (Low-Medium): since-inception NIFTY figures and the chart line go blank if the start point has no close

- **Where:**
  - `core/benchmark.py:190-194`: `since_inception` uses an exact-date lookup (`_ret` / `bench.get(start)`), whereas the weekly rows use "last close on or before".
  - `benchmark.py:341`: the chart's NIFTY base also uses `bench.get(start)`.
- **Reproduced:** a strategy starting Mon 28 Dec gets the start point Fri 25 Dec (a misclassified holiday):
  ```
  start point 2026-12-25 | since-inception nifty_start None nifty_return None
  chart base for the NIFTY line (bench.get(start)) = None
  ```
- **Effect:** since-inception NIFTY return, NIFTY CAGR, CAGR difference and the whole NIFTY chart line stay blank **for the life of the strategy**.
- **Fix direction:** use the same "last close on or before, at most 7 days old" rule as the weekly rows.

#### C3 (Low-Medium): the 30-minute beat keeps asking the gateway for a holiday's close

- **Where:** `apps/scorecard/tasks.py:81-88`. The beat skips only when a close for `last_completed_session` is stored. A misclassified holiday never gets one.
- **Reproduced:**
  ```
  Sunday 27 Dec: last_completed_session=2026-12-25, close stored=False -> beat sends a gateway request every 30 min
  requests until Monday's close is stored: about 144
  ```
- **Effect:** about 144 historical-bar requests through the broker gateway over the long weekend. Each is logged in `sc_benchmark_syncs` with a "not available" note, which buries the real attempts (only the last 200 are kept).
- **Fix direction:** fixed by C2/B1. Also add a back-off: after N attempts for the same missing date, wait until the next session.

#### C4 (Medium): an old gap in NIFTY closes is never backfilled

- **Where:** `apps/scorecard/benchmark.py:125, 131`. Once at least 200 closes exist in the last 365 days, every sync asks only for `"1 M"`.
- **Reproduced:** September 2026 missing (22 sessions, e.g. a gateway outage), 229 closes in the year:
  ```
  closes in last 365 d = 229 (>= 200), September gap = 22 sessions, request duration = '1 M'
  -> the gap is never requested again
  ```
- **Effect:**
  - Every week that touches the gap shows NIFTY "not available" permanently.
  - The alpha regression silently loses those days.
  - The page tells the user to press "Fetch NIFTY closes", which cannot help.
- **Fix direction:** compute the missing trading days between the earliest strategy start and today. If any are older than a month, request a duration that covers the oldest gap (up to `1 Y`).

#### C1 (Low): what-if table text is wrong when the window's P&L is exactly 0

- **Where:** `apps/scorecard/benchmark.py:225-236`.
- **Reproduced:**
  ```
  pnl=0, NIFTY -2%: 'Beats NIFTY only on a starting capital above about -0 (both fell)'  break_even: -0.0
  pnl=0, NIFTY +2%: 'Does not beat NIFTY at any starting capital (the strategy lost money)'
  ```
- **Effect:** an idle week (common for options strategies between expiries) shows a negative-zero break-even, or says the strategy "lost money" when it made nothing.
- **Fix direction:** treat `pnl == 0` as its own case: beats NIFTY at any capital when NIFTY fell, never when NIFTY rose, ties when flat.

#### C5 (Low): weekly alpha charges the risk-free rate for days before the strategy existed

- **Where:** `core/benchmark.py:163-170`. `rf_w` compounds over every trading day of the window, including days before the first day, when the strategy's value is held at its capital.
- **Reproduced:** a strategy live for 2 of 5 trading days with no P&L and beta 0:
  ```
  weekly alpha = -0.102519% (rf charged for 5 days)
  ```
- **Fix direction:** in the first window, count the risk-free days from the start point only. Or blank the weekly alpha for `before_first_day` rows. Pick one and write it in the spec.

#### C6 (Low, presentation): "Latest week" overlaps the previous complete week

- **Where:** `core/benchmark.py:150-152` and the page's "Latest week" column. The week-to-date row is the rolling last 7 days, so it repeats part of the previous ISO week.
- **Reproduced:**
  ```
  2026-W50 Complete     ref 2026-12-04 -> end 2026-12-11 pnl 500.0
  2026-W51 Week to date ref 2026-12-09 -> end 2026-12-16 pnl 500.0
  sum of row P&L = 1000.0 vs cumulative P&L = 800.0
  ```
- **Effect:** the row is labelled with the current ISO week (`2026-W51`) but starts in W50. Anyone who adds up the weekly P&L column double-counts.
- **Fix direction:** keep the sheet's "Last 7 days" figure, but show it apart from the week-by-week table. Give the current ISO week its own Monday-to-date row, so the table rows add up.

#### C7 (Low, presentation): weekly alpha is shown with no data-status marker

- **Where:**
  - `core/benchmark.py:223`: weekly rows use the since-inception beta whatever its status.
  - `BenchmarkPage.tsx:163` (summary "Alpha (wk)") and `:290` (weekly table): plain values, no `*`, no grey. The annual alpha cell at `:166` does carry the status.
- **Effect:** a beta from 5 daily returns ("Insufficient data") drives a weekly alpha that looks as solid as the rest of the row.
- **Fix direction:** carry the beta status into each week (`alpha_status`) and grey or star it like the other indicative figures.

#### C8 (Low, from reading the code, not reproduced): carried-forward days are invisible on the Weekly CAGR page

- **Where:**
  - `scoring.py:99-110`: days with no recorded snapshot carry the P&L flat, giving a 0% daily return.
  - `scoring.py:236`: `data_quality.carried_forward_days` counts them.
  - `benchmark.py:287-356`: `instance_report` never mentions them.
- **Effect:** if the recorder or worker was down, those days enter the alpha regression as fake 0% days, and the next day carries the jump. The Weekly CAGR page gives no hint.
- **Fix direction:** add a note with the count, and leave carried-forward days out of the alpha regression.

---

## 4. FinFlock simulated broker

Paths are relative to `gateway/finflock_broker/` unless they start with `apps/` or `config/`. B1 and B2 were also checked line by line during this audit. The others are from code reading plus the reproduction scripts.

### 4.1 Confirmed

#### B1 (High): orders fill on NSE holidays

- **Where:**
  - `broker/finflock/paper.py:164` and `broker/finflock/market_calendar.py:24, 33`: the market is open on any weekday not in `NSE_TRADING_HOLIDAYS`.
  - `apps/broker_gateway/services.py:190-202`: the backend passes the child the 2-date default list.
  - `broker/finflock/market.py:54`: a REST quote is stamped `received_at = now`, so a quote whose last trade was yesterday passes the 10-second staleness check.
- **Reproduced:**
  ```
  is_market_open on 2026-12-25 with backend default holidays: True
  REST quote exchange_time 2026-12-24 09:59:59+00:00 received_at 2026-12-25 04:30:00+00:00 age 0.0
  place status: Submitted fills: [('BOT', 10, 1500.1000, 2026-12-25 04:30:02+00:00)]
  ```
- **Effect:** on 25 Dec a market order fills against the previous day's book. The 15:20 MIS square-off and the 15:30 DAY-order cancels also run on a closed day.
- **Fix direction:** one complete holiday list for every consumer (section 1). Refuse to start, or raise a readiness warning, when the current year's list is missing. Measure quote age from Kite's `exchange_time` / `last_trade_time` when present.

#### B2 (High): AvailableFunds and BuyingPower ignore mark-to-market losses

- **Where:** `broker/finflock/paper.py:157-158` (`available_funds = cash − position_margin − blocked`) and `paper.py:949-958` (`_summary`).
- **Engine impact:** the engine's margin gate reads this number (`apps/strategy_engine/core/execution.py:258-262`, `chg > avail`).
- **Reproduced:**
  ```
  before:            NLV 999090.32  Avail 879165.32  BuyingPower 879165.32
  after -7.5L MTM:   NLV 249090.32  Avail 879165.32  BuyingPower 879165.32
  short CE x4:       Avail 714958.30 -> 714958.30   NLV 999958.30 -> 977458.30
  ```
- **Effect:** after a ₹7.5 lakh unrealised loss, the account still reports ₹8.79 lakh available and keeps accepting new risk. Zerodha blocks MTM losses from available margin.
- **Fix direction:** subtract unrealised losses (not gains) from available funds and buying power. **This tightens a gate.** Per the project rule, it needs a before/after replay showing trade count, P&L and drawdown first.

#### B3 (Medium-High): a missed expiry settles at a later day's price

- **Where:** `broker/finflock/paper.py:850-867`. If the worker was down at the expiry close, `close_of_day` settles `expiry < today` positions at the underlying's price on the day it comes back.
- **Reproduced:** NIFTY 26000 CE expiring 29 Dec, worker back on 31 Dec with NIFTY at 26400:
  ```
  expiry settled at 400.0000 on 2026-12-31 (expiry was 2026-12-29)
  ```
- **Fix direction:** settle at the underlying's official close on the expiry date (Kite daily candle), stamped at the expiry close. Wait if that close is not yet available. See also S2.

#### B4 (Medium): MIS orders placed after 15:20 are never squared off

- **Where:** `broker/finflock/paper.py:330-340` has no MIS cutoff. At `paper.py:776-777, 832` the square-off marks the day done, so a later MIS fill is carried overnight with intraday leverage.
- **Reproduced:**
  ```
  MIS buy at 15:21 IST status: Submitted
  MIS position after the close: 10.0000
  ```
- **Fix direction:** reject new MIS entries after the square-off time, and re-run the square-off while any MIS position remains.

#### B5 (Medium): what-if margin returns 0 when there is no quote

- **Where:** `broker/finflock/paper.py:924-927`. With no price and no fresh quote, the price becomes `_d(None) = 0`.
- **Reproduced:**
  ```
  what-if long CE with no quote: {'init_margin_change': 0.0, ..., 'commission': 0.0, 'margin_source': 'fallback'}
  ```
- **Effect:** the engine's `chg > avail` check passes on a zero margin.
- **Fix direction:** return an error, or `init_margin_change: null`, so the engine skips with a clear "margin unknown" reason. This tightens a gate, so it needs the same before/after replay as B2.

#### B6 (Medium): a triggered but unfilled stop-limit cannot be modified

- **Where:** `broker/finflock/paper.py:522` → `paper.py:388-393`. `modify` re-runs the trigger-vs-LTP check even when `order.triggered` is already true.
- **Reproduced:**
  ```
  after trigger: status Submitted triggered True filled 0
  modify refused: FFP_TRIGGER_CROSSED: Trigger price for a sell stop must be below the last traded price
  ```
- **Effect:** after a gap through the limit, the trader cannot move the limit to get out.
- **Fix direction:** skip the trigger validation on modify once the order has triggered.

#### B7 (Medium): a rolled-back fill still publishes its order event

- **Where:** `broker/finflock/paper.py:293-309` (`_emit` appends to an in-memory list) and `paper.py:746-750`.
- **Reproduced:** simulated error on the second depth level:
  ```
  DB after rollback: filled 0 fills 0 | pending events: [('Submitted', '5')] fills_since_drain True
  ```
- **Effect:** the engine is told "filled 5" for an execution that does not exist, which causes a position mismatch and reconciliation breaks.
- **Fix direction:** buffer events per transaction and publish them in `transaction.on_commit`.

#### B8 (Medium): the fallback margin gives no credit for hedges

- **Where:** `broker/finflock/paper.py:207-219`. When Kite basket margins are unavailable, each short option is margined at 15% of notional and long legs offset nothing.
- **Reproduced:**
  ```
  fallback margin naked short CE: 292500.00
  bear call spread (max loss 500x75=37500): 292500.00
  ```
- **Effect:** iron condors are rejected with `FFP_INSUFFICIENT_FUNDS` whenever Kite margins are down.
- **Fix direction:** in the fallback, cap a defined-risk structure's margin at its maximum loss.

#### B9 (Medium, contract): stock short sells are always rejected

- **Where:** `broker/finflock/paper.py:429-436`. With the default `FINFLOCK_EQUITY_PRODUCT=CNC`, a SELL without holdings is rejected. The product is one global setting, not chosen per order.
- **Reproduced:**
  ```
  SELL 10 INFY with no holdings (default CNC): Inactive FFP_NO_HOLDINGS
  ```
- **Effect:** engine stock strategies that go SHORT can never trade on Zerodha paper.
- **Fix direction:** route a sell-to-open to MIS, or let the order carry its product. Decide what the engine should send.

#### B10 (Low): DailyPnL counts deposits and withdrawals as profit

- **Where:** `broker/finflock/paper.py:954` and `paper.py:881-893`.
- **Reproduced:**
  ```
  DailyPnL before deposit 0.00 after deposit of 500000: 500000.00
  ```
- **Effect:** the engine stores it as `account.daily_pnl`. Display only today.
- **Fix direction:** shift `day_start_net_liquidation` by the flow.

#### B11 (Low): a latency fill can use the quote seen at submission

- **Where:** `broker/finflock/paper.py:762-772`.
- **Reproduced:**
  ```
  submission quote seq 1 quote used seq 1 status Filled
  ```
- **Effect:** breaks the README promise "never the quote at submission".
- **Fix direction:** require `quote.sequence` to be greater than the sequence at acceptance, or `received_at` to be at or after `eligible_at`.

#### B12 (Low): square-off fills are labelled TRADE

- **Where:** `broker/finflock/paper.py:829` (`_apply_fill(kind="TRADE")`). The model comment at `gateway_service/models.py:174` lists a SQUARE_OFF kind.
- **Reproduced:**
  ```
  (origin, fill kind): [('API','TRADE'), ('SQUARE_OFF','TRADE')]
  ```

#### B13 (Low): the kill switch lives only in memory

- **Where:** `broker/finflock_adapter.py:71, 77-85` and `gateway_service/services.py:418-420`.
- **What is wrong:**
  - The flag is lost on a worker restart.
  - It does not cancel working orders.
  - The square-off and expiry tasks keep running while it is on.
- **Fix direction:** persist the flag and decide the cancel policy.

#### B14 (Low unless stock F&O is traded): stock F&O expiry is cash-settled

- **Where:** `broker/finflock/paper.py:855-878`. Every option and future is cash-settled at expiry, but NSE settles stock F&O by physical delivery.
- **Fix direction:** model delivery, or refuse stock F&O on the paper broker until it is modelled.

### 4.2 Suspected or unverified

#### S1 (Medium): the STT update may be incomplete

- **Where:** `broker/finflock/charges_default.json`. Rates now in use: futures sell 0.02%, option sell premium 0.15%, option exercise 0.125%.
- **What is suspected:** Budget 2026 (effective 1 Apr 2026) is understood to have raised futures to 0.05% and option exercise to 0.15% at the same time as the premium rate. Commit `a4bfa0d` changed only the premium rate.
- **Status: unverified.** Check against Zerodha's charges page or the Finance Act 2026 before changing anything.

#### S2 (Low-Medium): expiry settles on the last tick, not the official close

- **Where:** `broker/finflock/paper.py:857`. Settlement uses the index LTP at the first `periodic` call at or after 15:30.
- **What is suspected:** NSE settles at the official closing value, which can differ from the last tick.

#### S3 (Low): possible missing or wrong charges

- **What is suspected:**
  - DP charges on CNC sells are not modelled.
  - BFO (SENSEX/BANKEX) options use NSE's exchange rate of 0.03503%.

#### S4 (Low): late ticks may be dropped from 5-second bars

- **Where:** `broker/finflock/bars.py:96-101`.
- **What is suspected:** bars close 1 s of wall-clock time after the window ends, but windows are keyed on exchange time. A tick that arrives more than 1 s late is dropped, so the bar's close can be wrong.

#### S5 (Low): replaying an order id with a different body returns the old order

- **Where:** `broker/finflock/paper.py:457-459`.
- **What is suspected:** the call silently returns the old order. The gateway's Idempotency-Key check covers the normal path.

### 4.3 README claims the code does not meet

- "The fill uses the first quote seen after that, never the quote at submission": broken (B11).
- "Orders are accepted only 09:15-15:30 IST on weekdays not in NSE_TRADING_HOLIDAYS": true only if the list is complete (B1). New MIS orders are also accepted after the 15:20 square-off (B4).
- "Broker worker is the only writer of orders/fills": the web process writes the account, positions and ledger directly for `finflock/reset/` and `finflock/capital/` (`gateway_service/views.py:440-446, 535-568`).
- "Missed expiries settle at intrinsic value from the underlying's last price": they get a later day's price (B3).

### 4.4 Checked and correct

- Kite token hygiene: errors are reduced to the exception class name, and the token is never logged.
- Equity STT and stamp duty.
- NSE exchange rates (0.00297 / 0.00173 / 0.03503 %).
- SEBI fee of ₹10 per crore and the GST base.
- The ₹20 per-order brokerage cap across partial fills.

---

## 5. Fix plan

The phase-wise fix plan with checklists is in its own file: [weekly_CAGR_and_broker_fix_plan.md](weekly_CAGR_and_broker_fix_plan.md).
