# Weekly CAGR, NIFTY 50 comparison and alpha

Asked for by the desk (9 Dec 2026): "for each strategy we should have weekly CAGR measures", compared with NIFTY 50, plus
alpha. Reference: the analyst's sheet `Strategy vs NIFTY CAGR (1).xlsx` (8 Dec 2026). This page keeps the analyst's
CAGR formula and fixes what the sheet had to approximate by hand.

Screen: sidebar **TRADING → Weekly CAGR** (`/weekly-cagr`). One row per strategy and mode; click a row for its
week-by-week table and a strategy-vs-NIFTY chart. Each row has a **Recompute** button (the per-strategy trigger).

## 1. What the sheet did, and what the engine does instead

| Sheet | Problem | Engine |
|---|---|---|
| Starting capital ₹5,00,000 "placeholder" | Every CAGR scales with an invented number | The strategy's capital history from the scorecard (`sc_capital_history`: set in Scorecard → Admin, or `allocated_capital`). No capital → "Capital not configured", nothing is computed |
| One-week P&L = all P&L since the first fill | Right only because the strategy started inside the week | The week's own return from the time-weighted NAV: NAV at this week's last close ÷ NAV at the previous week's last close − 1. Capital added or withdrawn is a cash flow, not a return (scorecard C4) |
| NIFTY start = spot at 09:50 on the first fill day, end = close | Compares an intraday point with a close | NIFTY 50 close to close on exactly the same dates as the strategy NAV |
| Open legs marked at prices flagged "not fresh" | Stale marks | The scorecard's close snapshots: open legs at the executable bid / ask, stale marks counted in data quality |
| "Strategy CAGR minus NIFTY CAGR" | This is an excess return, not alpha | Shown as **CAGR difference**; **alpha** is Jensen's alpha (section 3) |
| Annualises 1.3 days (67% vs 435%) | Meaningless | Weeks run close to close (normally 7 calendar days); every annualised figure sits next to the plain return |

## 2. Weekly figures (per strategy, per mode, per NSE week)

A week is an ISO week (Monday to Sunday). Its **end** is the last trading day of the week in the scorecard's equity
series. Every row covers a full week; a part-week is never annualised on its own (fix of 9 Dec 2026: the first version
used the strategy's own starting point as the reference, so a strategy that began on a Tuesday was annualised over
2 days and showed 410.80% for a 0.90% gain):

* **Complete week:** reference = the last NSE close before the week's Monday (normally the previous Friday), so 7
  calendar days, fewer only around exchange holidays.
* **Week to date:** the sheet's one-week window, the **7 calendar days ending on the last scored day** (`window` =
  "Last 7 days").
* Before the strategy's starting point its value is its capital and its P&L 0 (no position yet), exactly as the sheet's
  one-week column. NIFTY uses its last close on or before each edge (a close more than 7 days old counts as missing).

| Field | Formula |
|---|---|
| Weekly return | r_w = NAV(end) / NAV(ref) − 1 |
| Weekly P&L (₹) | cumulative P&L(end) − cumulative P&L(ref) |
| Days | calendar days from ref to end: 7 (fewer only when a holiday moves the previous week's last close) |
| Weekly CAGR | (1 + r_w)^(365 / days) − 1: the analyst's CAGR (365-day year, `m_cagr`) applied to one week |
| NIFTY weekly return | r_n = close(end) / close(ref) − 1 |
| NIFTY weekly CAGR | (1 + r_n)^(365 / days) − 1 |
| Excess return | r_w − r_n |
| CAGR difference | Weekly CAGR − NIFTY weekly CAGR (the sheet's "Strategy CAGR minus NIFTY CAGR") |
| Weekly alpha (beta-adjusted) | r_w − [rf_w + β · (r_n − rf_w)], β = the strategy's beta since inception, rf_w = (1 + rf_daily)^(NSE trading days in the window) − 1. In a week that starts before the strategy's starting point, the risk-free days are counted from the starting point only (before it the value is just the capital, so no risk-free charge); the return and NIFTY windows are unchanged |
| Monday to date (`monday_to_date`) | The current ISO week from the previous week's last close to the last scored day. Not annualised (CAGR, NIFTY CAGR and the difference are empty). Complete weeks plus this row add up to the cumulative P&L; the rolling "Last 7 days" row overlaps the previous week, so the page shows it apart. Absent when the latest week is complete |
| Beta status (`alpha_status`) | Every weekly row, and the Monday-to-date row, carries the data status of the since-inception beta that drives its alpha, so a weekly alpha built on a beta from a few days can be marked |
| State | "Complete" when the week's last NSE trading day is on or before the as-of date, otherwise "Week to date" |

Check against the sheet (unit tests): ₹932.20 on ₹5,00,000 over 7 days → weekly CAGR 10.20%; NIFTY 25,893.25 →
25,935.35 over 7 days → 8.84%; difference +1.36 pp. These are the sheet's own figures (cells C20, C24, C25), and
`test_week_to_date_reproduces_the_sheet_one_week_column` gets them from a strategy that started on 7 Dec.

**Since inception** below `min_days_any` (90 days) annualises a few days: it is returned with
`indicative_only: true` and must be shown greyed, never as the headline.

**Reading weekly CAGR.** One week annualised swings hard: +0.19% in a week is +10% a year, −1% is about −41%. The
plain weekly return and NIFTY's are always shown next to it.

## 3. Alpha and beta (Jensen)

Daily regression of the strategy's excess return on NIFTY's excess return:

    (r_s,t − rf_d) = α_d + β · (r_n,t − rf_d) + ε_t

* r_s,t = the scorecard's time-weighted daily return (`sc_daily_equity.daily_return`), r_n,t = NIFTY close-to-close on
  the same dates; rf_d = (1 + rf)^(1/252) − 1 with the scorecard's risk-free rate (INR 5.3%), as for Sharpe.
* β = cov(x, y) / var(x) (sample, ddof = 1); α_d = mean(y) − β · mean(x); **annual alpha = α_d × 252** (the
  scorecard's 252-period convention). Also reported: R², the alpha t-statistic (OLS standard error) and n.
* Windows: **since inception** and the **last 60 trading days (about 12 weeks)**.
* Status from the scorecard thresholds: n ≥ `min_returns` (60) "OK", n ≥ 20 "Low data: indicative only", otherwise
  "Insufficient data" (the value is still shown, greyed with *). An alpha from a few days is noise.
* Days missing a NIFTY close are left out of the regression and counted.
* Carried-forward days (no snapshot was recorded, so the P&L was carried flat as a 0% day) are left out of the regression too, and the page notes how many there are.
* For option-selling strategies β is close to 0, so alpha is close to the return above the risk-free rate. That is the
  correct reading for a market-neutral book, not an error.
* Weekly alpha uses the since-inception β for every week (one consistent β; it is re-estimated on every run).

## 4. Since inception

From the scorecard's starting point to the as-of date: return, CAGR (`m_cagr`, identical to the Scorecard's CAGR),
NIFTY return and CAGR over the same dates, excess return, CAGR difference. The CAGR status follows the scorecard:
fewer than `min_days_any` (90) days "Insufficient data", fewer than `min_days_cagr` (350) "Low data: annualised from
< 1 year".

The NIFTY level at the starting point is the last close on or before it, at most 7 days old (the same rule as the weekly rows), so a starting point without its own close does not blank the NIFTY return, CAGR, CAGR difference or the chart line. The chart's NIFTY base uses the same close.

## 4b. The rest of the sheet

The sheet is the desk's statement of what it wants to see; every part of it is on the strategy's page:

| Sheet | Screen |
|---|---|
| CAGR tab, "Since first fill" and "One-week window" columns (window start / end, days, years, return, CAGR, NIFTY start / end level, NIFTY return and CAGR, difference) | **Strategy vs NIFTY 50** table, same rows, columns "Since first fill" and "Latest week" |
| Running P&L = realised (net of fees) + open legs marked to market | **Running P&L and legs**: running P&L of the latest recorded snapshot = realised net + unrealised |
| Legs tab (leg, expiry, strike, type, qty, avg price, mark, status, unrealised, realised net, totals) | Same table from the strategy's own attributed fills (the P&L panel's books); realised net = realised − the leg's commissions; open legs at the snapshot's executable bid / ask; closed legs show the last fill price |
| "One-week CAGR by starting capital" (1L / 2.5L / 5L / 10L / 25L) and "beats NIFTY up to about ₹5.7 lakh" | **CAGR by starting capital (what-if)** for the latest week and since the first fill: CAGR = (1 + P&L / C)^(365 / days) − 1 on the strategy's real P&L, plus the configured capital, and the break-even capital P&L / NIFTY return (a window with P&L of exactly 0 has none: it beats NIFTY at any capital when NIFTY fell, does not when NIFTY rose, ties when flat). Labelled what-if: only the configured capital is real |
| First fill, last update, "marks flagged not fresh" | First fill time, as-of close and marks time with their quality (FRESH / STALE); a stale leg is starred |

Per-leg marks: the recorder already quotes every open leg every 5 minutes; it now also keeps each leg's mark in the
snapshot's `detail` JSON (`legs`). Totals, mark quality and the stale rule are unchanged (tested). Snapshots taken
before this change have no per-leg marks; the page says so and still shows the total.

## 5. NIFTY 50 data (no simulation, no estimate)

* Daily closes of the **NIFTY 50 price index** (no dividends), stored in `sc_benchmark_closes` (symbol, date, close,
  source).
* Fetched through the strategies' own broker gateway session, one daily-bars request: Zerodha sessions ask Kite for
  `NSE:NIFTY 50` (the gateway's stable contract id for it); IBKR sessions ask for the pinned NIFTY 50 index contract
  51497778 (the same one the NFO ingestion uses). A fetch covers one year until about a year of closes (200 in the last 365 days) is stored, then one month, unless a trading day since the earliest strategy start (less its 21-day weekly window) has no stored close and is more than 28 days old: then the request reaches back far enough to cover the oldest such day (whole months, at most `1 Y`). The request carries no `asset_class`: the conid is enough, and older deployed IBKR gateways reject that field.
* When: in the end-of-day scorecard job (after the close, outside the strategy window), before every manual
  run / Recompute, on "Fetch NIFTY closes", and every 30 minutes from beat (`scorecard-benchmark-sync`) which sends
  a request only when the last completed session's close is missing, so a fresh deployment fills itself in. Today's bar is kept only after the session close.
* A reply is accepted only from a CONNECTED session and only if every close is a plausible index level (above 1,000):
  both gateways have a mock adapter that answers with prices near 100, which must never become the benchmark.
* If no session can serve it, the screen says "NIFTY close not available for <date>"; nothing is filled in.
* Every attempt uses a new gateway Idempotency-Key (`scorecard-nifty:<broker>:<session>:<payload>:<time>`). The
  gateway replays the stored command for a reused key, and the request carries no end date, so the old
  payload-hash key returned the first reply (a failure, or stale bars) on every later press: "no error, no update".
* Today's close after the market close: the Zerodha gateway publishes a daily candle only once its UTC day has
  ended (05:30 IST next morning; `finflock/market.py` drops "a candle still forming"). So after the close, when
  the first session's reply has no bar for today, the next connected session (IBKR) is asked for today's close
  only; the first session's other bars are kept. Without such a session the attempt is OK with a note ("today's
  close is not available yet") and the 30-minute check fills it after 05:30 IST. Nothing is filled in.
* Every attempt is recorded in `sc_benchmark_syncs` (trigger, RUNNING/OK/FAILED, closes stored, date range, or the
  gateway's error, or for an OK attempt its note) and returned as `benchmark.last_sync`; the Weekly CAGR page shows it under the buttons.
* Non-INR (IBKR US) strategies get no NIFTY comparison: "No benchmark for USD".

## 6. Where it lives (nothing in execution changes)

* `apps/scorecard/core/benchmark.py`: pure maths (weekly table, since inception, alpha / beta). Tested against the sheet.
* `apps/scorecard/benchmark.py`: NIFTY sync and the report from the latest scorecard results.
* `apps/scorecard/models.py`: `ScBenchmarkClose` (migration 0002). No change to existing tables.
* `apps/scorecard/recorder.py`: per-leg marks into the existing `detail` JSON of each snapshot (additive).
* `apps/scorecard/tasks.py`: NIFTY sync before the end-of-day run and before every manual run; task `benchmark_sync`.
* Tests: `tests/scorecard/test_benchmark.py` (the sheet's own cell values, OLS, weeks, capital flows, sync guards,
  legs, API, and that the 13 measures do not change), `Frontend/tests/benchmark.test.tsx`.
* API under `/api/v1/scorecard/benchmark/`: `GET summary/`, `GET instance/<key>/`, `POST sync/` (Idempotency-Key).
  Recompute uses the existing `POST /api/v1/scorecard/run/` with `{"instance": key}`.
* Frontend: `src/features/benchmark/` and the sidebar entry.
* Reads only scorecard tables and one historical-bars request; no orders, subscriptions or strategy state are touched.
  The analyst's 13 measures are unchanged.

## 7. Operating it

1. Set every strategy's capital in Strategy Scorecard → Admin → Capital per strategy (from its start date).
2. Open Weekly CAGR and press Recompute on a row (or wait for the end-of-day run).
3. If the NIFTY column says not available, press "Fetch NIFTY closes" (the broker session must be logged in) and
   read the "Last NIFTY fetch" line: it gives the closes stored or the broker's reason. If it stays "waiting for the
   scorecard worker", the `celery-scorecard` worker is not consuming the `scorecard` queue.
