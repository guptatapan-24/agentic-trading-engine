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
* Section 8: `apps/scorecard/core/compare.py` and `core/passive_index.py` (pure maths), `apps/scorecard/passive.py`
  (bhavcopy, indices, TRI import), `apps/scorecard/peers.py` (peer registry), migration 0004, task `passive_index_sync`.
  Tests: `tests/scorecard/test_cagr_benchmarks.py` with real NSE bhavcopy rows (8 to 15 Dec 2026) in
  `tests/scorecard/fixtures/bhavcopy/`.

## 7. Operating it

1. Set every strategy's capital in Strategy Scorecard → Admin → Capital per strategy (from its start date).
2. Open Weekly CAGR and press Recompute on a row (or wait for the end-of-day run).
3. If the NIFTY column says not available, press "Fetch NIFTY closes" (the broker session must be logged in) and
   read the "Last NIFTY fetch" line: it gives the closes stored or the broker's reason. If it stays "waiting for the
   scorecard worker", the `celery-scorecard` worker is not consuming the `scorecard` queue.
4. Passive indices (section 8.3) fill themselves outside market hours, 40 files a run; the first backfill from
   2 Sep 2025 takes a few nights. `GET benchmark/indices/` shows the days stored, missing and not yet published.
   Without access to NSE's archive: `manage.py scorecard import-bhavcopy --file <file>` for each day.
5. NIFTY TRI (section 8.2): download the NIFTY 50 Total Returns Index history from niftyindices.com and import it
   (`POST benchmark/tri/` or `manage.py scorecard import-tri --file <csv>`), then Recompute. On the site: Reports →
   Historical Data → "Total returns Index Values", Equity → Broad Market Indices → NIFTY 50, at most one year a request,
   then "csv format". The file (columns IndexName, Date, Total Returns Index, Net Total Return Index) is read as it is:
   the Total Returns column is stored, the Net one ignored.
6. Peers (section 8.4): ThetaRules, Quantsapp and CRISIL are re-read every day after 16:10 IST (section 8.6; the
   "Refresh peers now" button runs it at once). A row whose read failed, or that was not read for 3 days, is flagged
   STALE. Rows entered by hand (fetch `manual`) are re-checked by staff within their review interval
   (`POST benchmark/peers/`). Set `FINFLOCK_BENCH_ALERT_WEBHOOK` to be told when a source fails.

## 8. Benchmarks beyond NIFTY (from the benchmark notebook)

Source: `Finflock_Weekly_CAGR_Benchmarks.ipynb` (16 Dec 2026). Decision (16 Dec 2026): the rules in sections 2 to 4
stay as they are (alpha = daily alpha × 252, the price index is the headline NIFTY, weekly CAGR over the real days,
risk-free from the starting point, carried-forward days out of the regression). The notebook's measures are added
next to them, under new keys; no existing field changes (tested). Decision (17 Dec 2026): everything else in the
notebook is in the backend and on the page too (sections 8.6 to 8.9), including the daily refresh of the published
figures from their source pages; the three formulas below stay the Scorecard's. Its other formulas are not used: it compounds the
daily alpha, measures since-inception NIFTY on the TRI, annualises every week over 7 days, charges 7/365 of the
risk-free rate a week and counts no carried-forward days.

### 8.1 Risk (`report.risk`)

The Scorecard's own stored measures for the strategy, with their status and rating, unchanged: CAGR (rated against
the risk-free rate, the notebook's `rating_cagr`), absolute return, Calmar, maximum drawdown, longest time under water, Sharpe, Sortino, volatility, weekly CVaR 95%. Added from the complete weekly rows
(`window` = "Week", both returns present): **up capture** = mean strategy return ÷ mean NIFTY return over weeks NIFTY
rose, **down capture** the same over weeks it fell, **winning weeks** = share of weeks with a positive return. Status:
`min_weeks_tail` (40) weeks "OK", 20 "Low data", fewer "Insufficient data".

### 8.2 NIFTY 50 TRI (`since_inception.nifty_tri_*`)

The total-return index (dividends reinvested), stored in `sc_benchmark_closes` as `NIFTY50_TRI`. It comes from the
niftyindices.com historical-data export, imported by staff (`POST benchmark/tri/` with `{"csv": ...}`, or
`manage.py scorecard import-tri --file`), or fetched by the daily refresh (section 8.6) from the same site's
historical-data service for the days after the last stored one. The fetch ships switched off (`peer_refresh.tri_fetch`
false): its live answer has not been checked yet; staff turn it on in the settings after one good run of
`fetch_tri`. Both go through the same checks. A value at or below the price index close of
the same day is refused (it is the price series), as is one below 1,000. Shown beside the price figures over the same
dates, with the same start rule (last close on or before the start, at most 7 days old): `nifty_tri_return`,
`nifty_tri_cagr`, `cagr_difference_tri`. The headline NIFTY figures and alpha stay on the price index.

### 8.3 Passive NIFTY weekly indices (`report.vs_index`, `benchmarks`)

NIFTY tells whether a strategy beat the market; it cannot tell whether an iron condor was good as an iron condor. No
NIFTY-weekly equivalent of Cboe's CNDR / BFLY indices is published, so one is built per structure from NSE's public
F&O bhavcopy (UDiFF, `nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_<YYYYMMDD>_F_0000.csv.zip`).

| Rule | Value (setting `passive_index`) |
|---|---|
| Structures | iron condor (shorts ±2%, 150-pt wings), iron butterfly (ATM, 300-pt wings), put / call credit spread (1.5% OTM, 200-pt wings), short strangle (±2%), short straddle (ATM); mix = equal weight of the four defined-risk ones |
| Strikes | Shorts at the strike step beyond spot × (1 ± x) (ceil for calls, floor for puts), wings at short ± width, nearest listed strike |
| Position | Open at a session's close into the nearest expiry after it; hold to expiry; settle at intrinsic value from the index close on the expiry day (bhavcopy underlying close, else the stored NIFTY close); open the next one on the same close. If no index close exists for an expiry, the index stops there: a later price is never used |
| Marks | Every close: the contract's close if it traded that day, else NSE's settlement price (an untraded contract's close is stale) |
| Size | One lot, lot size from the file (`NewBrdLotQty`) |
| Capital | Rs 1,00,000 a lot (defined risk), Rs 2,50,000 (strangle, straddle): the notebook's values. The index return depends on this choice; it is shown with the figures |
| Costs | The backend's Zerodha charges calculator (`apps.backtest.replay.charges.DatedCharges`, STT by date) for every order, exercise STT on a long in-the-money leg at expiry, plus 40 bps of premium against each leg (`slippage_bps`) |
| Start | 2 Sep 2025 (NIFTY weekly expiry moved to Tuesday); never before 8 Jul 2024 (UDiFF format) |

The equity series starts at the capital on the trading day before the first file. Index CAGR, drawdown, Calmar and
Sharpe use the Scorecard's formulas (`m_cagr`, `m_drawdown`, `m_sharpe`) and its CAGR status: under 90 days
"Insufficient data", under 350 "Low data", marked `indicative_only` (two weeks of an index annualise to thousands of
percent: found on the first live run).

Per strategy, for the passive index of its structure (RPS auto-selector: the mix), over the strategy's own window
(index level on or before each edge, at most 7 days old): `index_return`, `index_cagr`, `index_max_drawdown`,
`excess_cagr` = strategy CAGR − index CAGR, and `alpha_annual` / `beta` from the section 3 regression with the index's
daily returns in place of NIFTY's. Indices are NIFTY only; another underlying gets a note instead. The strategy's
underlying is its instrument's symbol, with `NIFTY50` and `NIFTY 50` (what the strategies trade) read as NIFTY, the name
in NSE's F&O files and the peer table (`UNDERLYING_BY_SYMBOL`).

**Data.** `sc_option_bhav` keeps, per day, the nearest two expiries within ±8% of spot (about 330 rows a day).
`sc_bhav_days` records every day: OK, NOT_YET (not published yet, asked again on the next run) or MISSING (still
absent two days after the session; final). Fetched by `apps.scorecard.tasks.passive_index_sync` every 30 minutes from
beat, never while the market is open or in the hour after the close (the scoring run), at most 40 files a run, one
second apart, with the user agent `FinflockScorecard/1.0 (...)`. The indices are rebuilt in full after new files
(`sc_passive_index_days`, `sc_passive_index_trades`). Fallback without network: `manage.py scorecard import-bhavcopy
--file <csv or zip>`.

### 8.4 Peers (`report.vs_peers`, `peers`)

Published figures in `sc_peers`, one row per source and structure, each with provider, data kind (live / paper /
backtest / aggregate / index), verification, source and URL, as-of date, `checked_on`, `review_days` and `fetch`
(`scrape`: read from its source page every day, section 8.6; `csv_url` / `json_url`: a series feed, section 8.7;
`manual`: staff only). Staff can enter or correct any row (`POST benchmark/peers/`). Values outside the notebook's
ranges are refused (fractions: 0.85, not 85; a drawdown is never positive). A fetched row is `stale` when its last
read failed or is older than 3 days (`peer_refresh.stale_days`); a manual row when not re-checked within its review
interval. Rows are disabled, never deleted.

Seed (16 Dec 2026, from the notebook; the daily refresh then replaces the figures with the source pages'): ThetaRules NIFTY backtests per
structure (iron condor +10.8% a year, max drawdown −14.4%, and five more), four Quantsapp NIFTY weekly iron condor
backtests (rupee P&L for one lot, Oct 2025 to Sep 2026), CRISIL AIF Cat III 10-year 12.7% (30 Sep 2025), and two
disabled templates (Nifty AIF benchmark, PaRRVA).

Per strategy, structure against structure (RPS auto-selector: iron condor peers), NIFTY peers only for NIFTY strategies:

| Block | Comparison |
|---|---|
| `thetarules` | CAGR gap, Calmar gap (peer Calmar = CAGR / max drawdown when not given), this-year gap when the peer's YTD is for the current year (ours: from the last NAV of last year, or partial from the start) |
| `quantsapp` | Rupees per lot per year: peer P&L (after costs when given) × 365 / its period days / its lots; positional weekly backtests only; ours = since-inception P&L a year ÷ lots per position. Lots per position = median over the strategy's round trips of its largest leg ÷ the bhavcopy lot size; unknown (engine strategies) → no comparison |
| `crisil_cat3` | CAGR gap to the CRISIL Cat III index |
| `live_peers` | Rank among live or paper peers only |
| `published_backtests` | Rank among backtests of the same structure, never mixed with live |

A ThetaRules figure covers 2020 onwards; a strategy CAGR from a few months is not like for like until both cover
similar periods. Every gap and rank uses the strategy's since-inception CAGR, so `vs_peers` carries its CAGR status
(`cagr_status`, the rule of section 8.3: under 90 days "Insufficient data", under 350 "Low data") and `indicative_only` when it
is not "OK", exactly as `vs_index` does. The figures are still given; the page marks them indicative.

### 8.5 API

`GET benchmark/summary/` adds `benchmarks` (indices with status, chain coverage, settings, and `market`: NIFTY 50
price and TRI, section 8.8), `peers` (enabled, with `stale`, the derived figures and `metrics_source`),
`peer_refresh` (the last daily refresh) and `context` (section 8.9); each row's report adds `structure`, `underlying`,
`risk`, `vs_index`, `vs_peers`. `GET benchmark/indices/` (`?key=` adds that index's positions),
`POST benchmark/indices/sync/`, `GET|POST benchmark/peers/`, `POST benchmark/peers/refresh/` (run the daily refresh
now), `GET benchmark/peers/history/?peer_id=`, `GET|POST benchmark/peers/series/` (`{"peer_id", "csv"}`),
`POST benchmark/tri/`. Every POST needs an Idempotency-Key. If these blocks fail, the report keeps its own figures and
says `benchmarks_error`.

### 8.6 Daily refresh of the published figures (`apps/scorecard/peer_refresh.py`)

The notebook's section 8b, run by the scorecard worker (`benchmark_refresh`, checked every 30 minutes from beat) once
a day after 16:10 IST, weekends included; at most 3 attempts a day when it fails. Settings `peer_refresh`.

| Source | Read | Stored |
|---|---|---|
| ThetaRules `thetarules.com/in/strategies/` | The NIFTY grid | Per structure: CAGR, max drawdown, every year's return (`yearly_returns`), this year's YTD, the worst full year. A new row in their table becomes a new peer |
| Quantsapp `quantsapp.com/backtesting/strategies` | The listing, then every enabled Quantsapp page | New condor / fly / butterfly / credit-spread backtests are added (monthly ones disabled). Per page: period, trades, P&L before and after costs, win rate, drawdown in rupees, profit factor, positional or intraday, weekly or monthly |
| CRISIL AIF benchmarks | The Category III (INR) row | 10-year return as the CAGR, the other periods in the notes, the "values as on" date |
| Peer feeds (`fetch` = `csv_url` / `json_url`) | `fetch_url` | The peer's series (section 8.7) |
| niftyindices.com (only with `tri_fetch` on; off by default) | NIFTY 50 TRI after the last stored day | Through the TRI checks of section 8.2 |

The parsers are the notebook's, unchanged, tested on saved copies of the real pages (the ThetaRules one from 17 Dec
2026). Safeguards: robots.txt honoured (read once per site and run); one request per page, 2 seconds apart; an honest
user agent (`FinflockBenchmarks/1.0`); every number through the peer sanity ranges before it replaces the stored one;
a value missing from the page keeps the stored one; a failed read keeps every stored value and marks the row
`failed: <reason>` (stale at once), a refused value marks it `partial`; every value read is added to
`sc_peer_history` (`source` = scrape, staff or feed), with `last_changed` on the row; failed rows are posted to
`FINFLOCK_BENCH_ALERT_WEBHOOK` when set. Each run is recorded in `sc_benchmark_refreshes` (status OK, PARTIAL or
FAILED, what was added and what failed) and shown on the page.

### 8.7 Peer series

A peer that shares its own NAV or returns (`date` + `nav`, or `date` + `ret` as decimals), weekly or daily, through a
file (`POST benchmark/peers/series/`) or a feed, is scored with the Scorecard's formulas instead of its reported
figures: CAGR (365-day year), maximum drawdown, Calmar, Sharpe, and Jensen's alpha and beta against the NIFTY 50 price
index on the series' own dates. A series with a median gap of 4 days or more is weekly (52 periods a year), otherwise
daily (252); alpha is the per-period alpha × periods, the Scorecard's rule (the notebook compounds it). A return series
starts at 1.0 one period before its first date. The row then says `metrics_source` "recomputed from series" and these
figures are used in every gap and rank of section 8.4.

### 8.8 NIFTY 50 benchmark rows (`benchmarks.market`)

The price index and the TRI over their whole stored history, with the passive indices' formulas and CAGR status:
CAGR, maximum drawdown, Calmar, Sharpe. NSE's daily index file (`ind_close_all_<DDMMYYYY>.csv`, the notebook's
top-up) fills NIFTY 50 closes no broker session gave for the last 10 days, stored with the source
"NSE ind_close_all"; a broker close is never replaced by it, and a later broker sync replaces it
(`SCORECARD_NSE_CLOSE_FALLBACK`, on by default).

### 8.9 Derived peer figures and context

Every peer row carries the notebook's derived figures: `calmar_calc` (the reported Calmar, else CAGR / |max drawdown|),
`pnl_inr_per_lot_year` and `pnl_basis` (rupee P&L after costs when given × 365 / period days / lots). The summary's
`context` carries SEBI's FY26 finding (87.7% of individual equity-derivatives traders made net losses; study of
Aug 2026) with its source. The page also offers the notebook's outputs: the risk / return chart (CAGR against maximum
drawdown with the Calmar 1 and 2 lines), CSV downloads of the strategy table, the benchmark and peer table and every
passive-index position, and the JSON payload.

