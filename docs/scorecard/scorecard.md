# scorecard.md — Strategy Scorecard (build spec for Claude Code)

> **Who this is for:** Claude Code, working inside the existing FinFlock Execution Terminal repository.
> **What to build:** a new **Strategy Scorecard** screen in the side menu.
> - Every strategy **instance** the terminal runs (PAPER and LIVE, every strategy, every instance) records its real P&L, fills and positions **while it trades**.
> - After the NSE close, a backend job scores every instance on CAGR, Calmar, drawdown, Sharpe, Sortino, volatility, CVaR, profit factor, win rate, expectancy and cost drag.
> - The screen shows the results with a data-sufficiency status and a rating for each measure.
>
> **Reference input:** `strategy_risk_scorecard.ipynb` from the analyst (put it at `docs/scorecard/reference/`). It defines **what** to measure and **how each measure is rated**. It is a prototype that reads CSV exports and can generate synthetic data. **Do not deploy the notebook.** Implement the logic properly in the backend, fed by the engine's own records.
> **Related spec:** `strategyengine.md` (the Strategy Engine). Its `positions`, `orders` and `fills` tables are one of the sources here (§3).

---

## 0. Ground rules

1. **True engine values only.** Every number comes from what the terminal actually did: its own orders, IBKR executions and commissions, its position records, and marks taken from live IBKR quotes. There is no example data, no synthetic series, no random numbers, no default P&L, and no "fill the gap" estimate.
   - The notebook's `RUN_EXAMPLE` / `build_example()` (a random weekly condor) **must not exist in production code**.
   - If data is missing, the measure says **Insufficient data** or the instance shows an error. It never shows a made-up number.
2. **Record first, score later.** The scorecard is only as good as the recording. Recording runs continuously during market hours for every instance. Scoring runs once after the close, and can be re-run for any past date.
3. **Port the maths exactly, then fix what is wrong deliberately.** The formulas, thresholds, status rules and rating rules in §5–§6 are the spec. Where this document says to change something (§7), do it and record it in `docs/scorecard/CHANGES.md`. Anything else that looks wrong is flagged to the user, not silently changed.
4. **Reuse the terminal.** Use its database and migrations, job scheduler, IBKR connection, auth, design system, chart library and nav. Do not add papermill, a CSV export pipeline or a second IBKR client.
5. **PAPER and LIVE are never mixed.** They are scored separately and labelled everywhere.

---

## 1. Phase 0: Discover (write `docs/scorecard/INTEGRATION_NOTES.md` before coding)

Answer these questions from the code:

**Instances**
- Where are strategy instances defined (e.g. "RPS Test Instance", `iron_condor_test`, and the 14 Strategy Engine strategies)?
- What is the stable ID of each instance, and what are its name, strategy type, account, mode (PAPER or LIVE), start date and status?
- Is there an allocated **capital** per instance? If not, where should it live? (Add it to the instance config; see §4.4.)

**Trades**
- How does each instance place orders, and how are fills and commissions linked back to the instance (order ref, orderRef prefix, instance ID column)?
- Can every IBKR execution be attributed to exactly one instance?

**P&L**
- Where does the terminal currently compute an instance's running, realised and unrealised P&L (the "P&L panel" the analyst took screenshots of)?
- How often is it computed, and from which prices (bid/ask, mid, last)?

**Existing exports**
- Do ledger exports (`Bar, Decision, RPS, IV score, TQS, Spot, ATR band, Why, Orders`) or past fills already exist? They are only for backfilling history (§3.4).

**Platform**
- The scheduler and job runner; how the sidebar is defined; the chart library; and the auth roles that may see LIVE results.

Summarise for the user and wait for a reply if anything contradicts this spec.

---

## 2. What the screen is

- **Sidebar:** a new item, **Strategy Scorecard**. Put it under TRADING after Portfolio, or under OPERATIONS if the user prefers (ask). Route: e.g. `/trading/scorecard`.
- **It is a separate screen.** It does not change other screens. The Strategy Engine screen may link to an instance's scorecard.
- **The measures are official once a day**, as of the last completed session's close. The screen may also show a clearly separated "Today so far" strip with intraday running P&L, but measures are never computed from partial days.

---

## 3. Recording (runs during the session, for every instance)

### 3.1 Fills: the source of truth for trades
- Record every IBKR execution that belongs to an instance: exec_id, order_ref, instance_id, time (IST), symbol and con_id, sec_type, expiry, strike, right, side (BUY/SELL), quantity in **units**, price, commission (from IBKR's commission report), and account.
- Expiry or settlement of an option leg that was not closed is recorded as an `EXPIRE` event. Its price is the settlement value (0 if it expired worthless, otherwise intrinsic value at the exchange settlement price, taken from IBKR or the exchange). Do not assume 0 for ITM legs.
- If an execution cannot be attributed to an instance, it goes to an `unattributed_fills` list, which is shown on the screen as a data-quality problem. It is never silently dropped or guessed.
- If the Strategy Engine's `fills` table already holds this data, reuse it. Do not double-record.

### 3.2 Trades (round trips)
- **Primary source:** the engine's own position records. One position (entry → exit) is one trade, with entry and exit time, structure, legs, gross P&L, fees, net P&L, the credit or debit at entry, the exit reason, and status (open or closed).
- **Cross-check:** rebuild trades from fills flat-to-flat per instance (the notebook's `trades_from_fills`). If the two disagree, flag it in data quality; do not pick one silently.
- An instance can hold more than one position at once (the Strategy Engine allows up to 3). In that case flat-to-flat merges overlapping positions into one "trade". **Use position-level trades for the trade measures**, and keep the flat-to-flat rebuild as a check only.

### 3.3 P&L series (equity marks)
For each instance, record a P&L snapshot:
- every **5 minutes** during market hours, on the bar grid;
- at every fill;
- at the **session close**.

Each snapshot stores: `instance_id, ts, running_pnl (= realised_net + unrealised), realised_gross, realised_net, unrealised, commissions_cum, fills_cum, open_positions, mark_source, quote_age_max_s`.

- **Unrealised P&L** is the cost to close every open leg at the executable price: buy back shorts at the ask, sell longs at the bid. These are the same marks the Strategy Engine uses for exits.
- If any leg has no fresh two-sided quote, the snapshot is stored with `mark_quality = STALE` and the last good unrealised value, marked as carried. It is never estimated from a model.
- **The close snapshot is the one that counts for scoring.** Take it at the session close (15:30, or 15:40 from 3 Aug 2026; use the shared session calendar). If there are no fresh quotes at the close, retry until N minutes after the close, then use the official settlement or close prices from IBKR for the open legs, with `mark_source = SETTLEMENT`.
- An instance with no open positions still gets a snapshot at the close (P&L unchanged), so every trading day has a value.

### 3.4 Backfill (one-off, optional)
History from before recording started can be imported from the analyst's formats:
- `<slug>__pnl_series.csv`
- `<slug>__fills.csv`
- `<slug>__ledger*.csv` + `screen_snapshots.csv`

Imported data is tagged with its source and its **data tier** (§5.1). The UI always shows that a period was backfilled. Only real exported data may be imported; the synthetic example files are rejected.

---

## 4. Calendar, holidays, capital

### 4.1 NSE trading calendar (shared with the Strategy Engine)
- Add an `nse_trading_calendar` table: `date, is_trading_day, session_open, session_close, kind (NORMAL / HOLIDAY / SPECIAL e.g. Muhurat), source, updated_at`.
- **Seed it from the official NSE holiday list** (the NSE circular for the year, equity and equity-derivatives segment) for the current and next year. If Claude Code cannot fetch the circular, **ask the user for it**. Do not type dates from memory. 2026-11-10 and 2026-11-24 are already known holidays (both specs use them).
- Merge it with IBKR's trading-hours data. If the two disagree, raise a data-quality alert, and use the NSE circular unless the user says otherwise.
- Session close is 15:30 before 2026-08-03 and 15:40 from 2026-08-03.
- Add an admin view to see and edit the calendar.
- Add a yearly reminder job: in December, if next year's calendar is missing, show a banner on the Scorecard and Strategy Engine screens.
- All "trading days" logic in this spec uses this calendar. **Remove the notebook's hard-coded `NSE_HOLIDAYS` string.**

### 4.2 Session-day mapping
A timestamp on a weekend or holiday belongs to the previous trading session (the notebook's `session_day`). Recorded snapshots should not produce such timestamps, but backfilled data might.

### 4.3 Time zone
Store timestamps in IST, or in UTC with explicit conversion. Pick one and use it everywhere. The date of a P&L point is its IST session date.

### 4.4 Capital per instance
- Capital is the denominator of every return-based measure, so it must be explicit.
- Add `allocated_capital` to each instance's config, with a history table (`instance_id, effective_from, capital, set_by`), so a change does not rewrite past returns.
- The notebook defaults to ₹2,00,000 when capital is missing. **Do not do that.** If capital is not set, return-based measures (CAGR, absolute return, Calmar, drawdown %, Sharpe, Sortino, volatility, CVaR) are not computed. Show "Capital not configured". Trade measures in ₹ (profit factor, win rate, expectancy, cost drag) still compute.
- For Strategy Engine strategies, suggest a default of the engine's budget, min(NLV, ₹6 lakh), and **ask the user** to confirm per instance.
- A mid-period capital change is a cash flow, not a return. Implement time-weighted returns: daily return r_t = ΔP&L_t / capital in force at the start of day t. With constant capital this is identical to the notebook. See §7.4.

### 4.5 Risk-free rate
- `risk_free_annual` is a setting, default **0.053** (the analyst's 91-day T-bill figure).
- Show it on the screen, with "as of" and who set it. Each daily run stores the value it used.

---

## 5. Building equity and returns (per instance, per mode)

### 5.1 Data tier (always shown)
- **Tier 1:** a recorded P&L series marked to market every day. This is the normal case once recording is live.
- **Tier 2:** closed-trade equity only (fills, no marks). Drawdown and volatility are understated.
- **Tier 3:** sparse snapshots (backfilled ledger + screen snapshots).

### 5.2 Daily equity
1. Take the **last** P&L snapshot per session (close snapshot) → `pnl_d`.
2. Reindex to every trading day from the first day to the as-of day, carrying forward over gaps. **Count and report every carried-forward day.**
3. Equity_d = capital + pnl_d, with a starting point equal to capital on the trading day before the first day (the notebook's `_with_start`).
4. Daily returns r = equity.pct_change().
5. Weekly returns = the last equity of each week (W-FRI) → pct_change.

Holidays are not rows. A week that ends on a Friday holiday uses its last trading day.

### 5.3 Trades for trade measures
Closed position-level trades (§3.2): `pnl_net = pnl_gross − fees`.

---

## 6. Measures, status and rating (port exactly)

### 6.1 Formulas (PERIODS = 252)

| Key | Measure | Formula |
|---|---|---|
| `cagr` | CAGR | (E_last / E_first)^(365 / calendar_days) − 1; NaN if days ≤ 0 |
| `absolute_return` | Absolute return | E_last / E_first − 1 |
| `calmar` | Calmar ratio | CAGR / \|max drawdown\|; NaN if there is no drawdown |
| `max_drawdown` | Maximum drawdown | min(E / cummax(E) − 1); also report the peak, trough and recovery dates (or "not recovered") |
| `longest_underwater` | Longest time under water | the longest run of consecutive daily points with drawdown < 0, in trading days |
| `sharpe` | Sharpe ratio | mean(r − rf_d) / std(r, ddof=1) × √252, where rf_d = (1 + rf)^(1/252) − 1 |
| `sortino` | Sortino ratio | mean(ex) / √mean(min(ex, 0)²) × √252, where ex = r − rf_d |
| `volatility` | Annualised volatility | std(r, ddof=1) × √252 |
| `cvar_95_weekly` | CVaR 95% (weekly) | mean of the weekly returns ≤ their 5th percentile; NaN if there are fewer than 5 weeks |
| `profit_factor` | Profit factor | Σ net wins / −Σ net losses (a loss is net ≤ 0); ∞ if there are no losses and at least one win |
| `win_rate` | Win rate | number of net wins / closed trades |
| `expectancy` | Expectancy per trade | mean net P&L per closed trade (INR) |
| `cost_drag` | Cost drag | Σ fees / Σ gross P&L; NaN unless gross > 0 |

### 6.2 Status (is there enough data?)
Thresholds are settings with these defaults: `MIN_DAYS_CAGR` 350, `MIN_DAYS_ANY` 90, `MIN_RETURNS` 60, `MIN_WEEKS_TAIL` 40, `MIN_TRADES` 20.

`status(n, ok, low)` = `OK` if n ≥ ok, else `Low data: indicative only` if n ≥ low, else `Insufficient data`.

| Measure | Status rule |
|---|---|
| CAGR | days < 90 → Insufficient; days < 350 → "Low data: annualised from < 1 year"; else OK |
| Absolute return | always OK |
| Sharpe, Sortino, volatility | tier 3 → Insufficient; else status(daily returns, 60, 20) |
| Max drawdown, longest under water | tier 1 → status(daily returns, 60, 20); tier 2 → "Understated: closed trades only"; tier 3 → Insufficient |
| CVaR | tier 3 → Insufficient; else status(weeks, 40, 20) |
| Profit factor, win rate, expectancy, cost drag | status(closed trades, 20, 5) |
| Calmar | the CAGR status if the drawdown status is OK; else Insufficient if CAGR is Insufficient; else the drawdown status |

### 6.3 Rating (only when the status is OK; otherwise `n/a`; unrated measures are `null`)

| Measure | Healthy | Look closer | Red flag |
|---|---|---|---|
| CAGR | > risk-free | — | ≤ risk-free |
| Calmar | > 2 | 1–2 | < 1 |
| Sharpe | 0.8–2 | > 2 (too good: check) or 0.3–0.8 | < 0.3 |
| Sortino | k = Sortino / Sharpe > 1.3 | 1 ≤ k ≤ 1.3 | k < 1; if Sharpe ≤ 0: Red flag when Sortino < 0, else n/a |
| CVaR 95% | k = \|CVaR\| / avg weekly return < 3 | 3–6 | > 6, or avg weekly return ≤ 0 |
| Profit factor | > 1.5 | 1.2–1.5 | < 1.2 |
| Cost drag | < 20% | 20–35% | > 35% |

Not rated: absolute return, max drawdown, longest under water, volatility, win rate, expectancy.

**Display rule:** show the value; grey it out unless the status is OK; colour it by rating. The status and the rating rule appear in a tooltip.

### 6.4 Data quality (per instance, per run)
- **Bar coverage:** evaluated bars / expected bars.
  - Expected bars per session must come from the calendar: the number of 5-minute bars between open and close (75 for 09:15–15:30, 77 for 09:15–15:40). The notebook hard-codes 76; fix this (§7.1).
- Not-evaluated bars, duplicate rows.
- Carried-forward days and STALE marks.
- Unattributed fills.
- Trade-source mismatch (positions vs fills rebuild).
- Daily reconciliation: the scorecard's realised net vs the engine's P&L panel and IBKR's realised P&L for the instance, within ₹1. A mismatch is a red data-quality flag, and the instance's measures for that run are marked "Unreconciled".

---

## 7. Deliberate changes from the notebook (record each in CHANGES.md, with a test)

1. **Expected bars per session** come from the calendar, not the constant 76.
2. **No synthetic or example data path.** `RUN_EXAMPLE` and `build_example` are removed. A CI guard fails the build if production code contains random data generators or reads from test fixtures.
3. **Holidays** come from the calendar table, not a parameter string.
4. **Capital:** no silent ₹2 lakh default; capital history; time-weighted daily returns (§4.4). Results are identical to the notebook when capital is constant (test it).
5. **Trades** are position-level from the engine, with the flat-to-flat rebuild as a cross-check (§3.2).
6. **EXPIRE price** is the real settlement value, not an assumed 0 (§3.1).
7. **PAPER and LIVE** are scored separately.
8. **Reconciliation** against the engine and IBKR is part of every run (§6.4).

Flag these to the user and do **not** change them without approval:
- The Sharpe "> 2 → Look closer" rule.
- Rating Sortino relative to Sharpe.
- CVaR relative to the average week.
- The 365-day convention in CAGR vs 252-day annualisation elsewhere (it matches common practice; keep it).
- Counting flat days, with no position open, as 0% return days. This is correct for allocated capital, but it lowers volatility and raises Sharpe for strategies that are rarely in a trade.

---

## 8. The end-of-day job

- **Schedule:** every NSE trading day, 30 minutes after the session close (≈16:00 IST before 3 Aug 2026, ≈16:10 IST from then). Use the terminal's scheduler. Skip non-trading days.
- **Steps per instance:**
  1. Confirm the close snapshot exists. If it is missing, retry; if still missing, score with a note.
  2. Reconcile fills against IBKR executions and commissions.
  3. Build trades and the daily equity.
  4. Compute the measures, statuses, ratings and data quality.
  5. Store the result.
- **Idempotent and re-runnable** for any as-of date, from the admin UI or a CLI command `scorecard run --as-of YYYY-MM-DD [--instance ID]`. A re-run replaces that date's results and keeps an audit row.
- **Each run stores:** run_id, as_of, started and finished times, settings used (risk-free rate, thresholds, calendar version), and per-instance result or error. One instance failing never stops the others.
- **Self-test:** port the notebook's `self_test()` as unit tests (drawdown −7.5% with 4 days under water; CAGR on 1.21 over 730 days; Sharpe and Sortino formulas; profit factor 6148/4076 and win rate 4/6; the fills round trip of (100 − 40 − 30) × 65 with fees 108). The job also runs a fast self-check at start and refuses to publish if it fails.

---

## 9. Storage (migrations; prefix `sc_`)

| Table | Contents |
|---|---|
| `sc_instances` (or extend the existing instance table) | id, name, strategy type, mode, account, started_at, status |
| `sc_capital_history` | instance_id, effective_from, capital, set_by, set_at |
| `sc_pnl_snapshots` | per §3.3; indexed on (instance_id, ts) |
| `sc_fills` (reuse the engine's fills if present) | per §3.1 |
| `sc_unattributed_fills` | executions that could not be attributed to an instance |
| `sc_trades` | instance_id, position_id, entry/exit time, structure, status, gross, fees, net, days_held, credit, exit_reason, unrealised_at_last_mark, source, note |
| `sc_daily_equity` | instance_id, mode, date, pnl, equity, carried_forward flag, mark_source |
| `nse_trading_calendar` | per §4.1 (shared) |
| `sc_runs` | run_id, as_of, settings JSON, started, finished, status |
| `sc_results` | run_id, instance_id, mode, data_tier, period, trades counts, drawdown dates, measures JSON, data_quality JSON, notes, error |
| `sc_settings` | risk-free rate, thresholds, with an audit trail |

Keep recorded snapshots for at least 3 years. Daily equity and results are kept indefinitely.

---

## 10. API (the terminal's framework and auth; prefix `/api/scorecard/`)

- `GET summary?as_of=&mode=`: every instance's latest result (measures with value, unit, status and rating), tier, data-quality headline, capital and last run.
- `GET instance/{id}?as_of=&mode=`: the full result, equity and drawdown series, trades, daily P&L, data quality, notes and run history.
- `GET instance/{id}/trades`, `GET instance/{id}/equity` (CSV or JSON download).
- `GET today`: intraday running P&L per instance from the latest snapshots, labelled "intraday, not scored".
- `GET runs`, `GET settings`, `GET calendar?year=`.
- `POST run` (`{as_of, instance?}`), `POST settings`, `POST capital` (`{instance_id, capital, effective_from}`), `POST calendar` (admin). All are authorised and audited.
- `GET scorecard.json?as_of=`: the notebook's output schema (`schema_version`, `generated_at`, `as_of`, `risk_free`, `thresholds`, `strategies[]`), with `example_data` always false. This keeps the analyst's own tooling working.

---

## 11. The screen

**Header**
- An as-of date picker (default: the last completed session).
- A PAPER / LIVE toggle (never both mixed).
- The last run time and status.
- Risk-free rate and thresholds (from settings).
- **Run now / re-run** (authorised).
- Banners:
  - red: run failed, unreconciled instance, close snapshot missing, calendar missing for next year;
  - amber: capital not configured for N instances.

**Overview (all instances)**
- One table: rows are instances (name, strategy type, mode, capital, tier, start date, closed and open trades); columns are the 13 measures.
- Each cell shows its value, greyed if the status is not OK, coloured by rating, with the status and rule in a tooltip.
- Sort, filter by strategy type, rating or data quality; search.
- An "Instances with a Red flag" quick filter.
- A small "Today so far" strip (intraday running P&L per instance), visually separate and labelled not scored.

**Instance detail (click a row)**
- Summary: name, strategy, mode, account, capital (with history), period (first day, last day, calendar days, daily and weekly returns), data tier and trade source.
- **Measure cards:** CAGR, Calmar, max drawdown with peak / trough / recovered dates, longest under water, Sharpe, Sortino, volatility, CVaR 95% weekly, profit factor, win rate, expectancy, cost drag. Each shows value, status, rating and a one-line plain-language explanation of the rule.
- **Charts:** equity curve with the capital line; drawdown (%) underneath; daily P&L bars; weekly return histogram with the CVaR cut-off marked.
- **Trades table:** entry, exit, structure, legs, status, gross, fees, net, days held, credit, exit reason, source, note. Open positions show unrealised P&L at the last mark.
- **Data quality panel:** bar coverage, not-evaluated bars, duplicates, carried-forward days, stale marks, unattributed fills, source mismatch, reconciliation result.
- Notes, run history (the measures over time for this instance), CSV/JSON download.

**Admin (role-gated)**
- Capital per instance (with effective date).
- Risk-free rate and thresholds.
- NSE calendar editor.
- Re-run for a date.

Empty states are explicit: "No trades recorded yet", "Capital not configured", "Insufficient data (needs 60 daily returns; has 12)". **No placeholder numbers.**

---

## 12. Tests

- **Formula unit tests:** the ported `self_test` plus edge cases: no losses (profit factor ∞), no drawdown (Calmar NaN), Sharpe ≤ 0 Sortino rules, < 5 weeks CVaR, capital change mid-period, holidays and Friday-holiday weeks, the 15:30 → 15:40 close change.
- **Status and rating tables:** every boundary value in §6.2 and §6.3.
- **Golden test with real data:** the analyst's RPS Test Instance figures for 6–16 Nov 2026 (5 filled ledger events; snapshots at 2026-11-14 15:34:35 and 2026-11-16 14:54:54) must reproduce realised net −₹111.24, realised gross ₹227.50 and commissions ₹338.74. These are real figures and may live as a fixture **in the test directory only**.
- **Recording tests** (fake broker in tests only):
  - snapshots every 5 minutes and at fills and the close;
  - unrealised P&L at bid/ask;
  - STALE handling;
  - expiry settlement;
  - unattributed fill;
  - PAPER and LIVE kept separate.
- **Job tests:** idempotent re-run, one instance failing does not stop others, skipped on holidays, reconciliation mismatch flags the instance.
- **No-simulation guard** in CI.
- **UI:** overview and detail render real stored results; greyed or coloured logic; empty states.

---

## 13. Checklist (all must be ticked)

- [ ] Strategy Scorecard sidebar item and route; overview + instance detail + admin
- [ ] Recording for **every** instance: fills with commissions, position-level trades, 5-minute + fill + close P&L snapshots, unrealised P&L at bid/ask, STALE handling, expiry settlement
- [ ] NSE trading calendar table seeded from the official circular + IBKR hours; 15:30 → 15:40 close; yearly reminder; shared with the Strategy Engine
- [ ] Capital per instance with history; no silent default
- [ ] EOD job after the close on trading days; re-run for any date; audit; self-check
- [ ] All 13 measures, the status rules and the rating rules exactly as §6; data quality incl. reconciliation
- [ ] §7 changes done and documented; flagged items raised with the user
- [ ] PAPER and LIVE separate everywhere
- [ ] `scorecard.json` compatibility endpoint
- [ ] Tests incl. the golden RPS figures and the no-simulation guard
- [ ] Notes: `INTEGRATION_NOTES.md`, `CHANGES.md`, operator section (settings, calendar upkeep, re-runs, troubleshooting)

---

## 14. Questions to ask the user

1. Sidebar position: TRADING (after Portfolio) or OPERATIONS?
2. The list of instances to include, and the allocated capital for each.
3. The official NSE holiday circular for 2026 and 2027, if it cannot be fetched.
4. Backfill history from existing exports (ledger + screen snapshots), or start from the day recording goes live?
5. Who may see LIVE results, change capital or settings, and re-run?
6. Approval for any of the flagged rating rules in §7, if the desk wants them changed.
