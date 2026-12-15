# Backtest and nightly replay: plan

Status: approved to build, 14 December 2026.
Scope, the first two pieces of the backtest work:

1. **Backtest in the engine.** Replay any option strategy version over past dates, exactly as that strategy is configured, with the same decision logic it trades with live, real Zerodha charges and realistic fills.
2. **Nightly replay.** Every night, after the day's data is ingested, replay that day for every strategy that traded, and compare it with what really happened.

Out of scope for now: the shared scoreboard, Promote, the intelligence explanations, stock strategies and the IBKR Strategy Engine. The design leaves room for all of them.

## Ground rules (from the owner)

- **The existing trading logic and the ingestion are not modified.** The backtest is a separate thing. It lives in its own app (`apps/backtest`), and it only **calls** existing decision functions; it never edits them.
- **History:** about two years in TimescaleDB, extended every day after the market closes by the existing nightly ingestion.
- **A backtest runs the strategy as it is configured:** its own immutable version, its own parameters. Nothing is retuned for the backtest.
- **Frontend:** one **Backtest** tab inside the strategy page. No sidebar entry, no new page. The layout is calm, readable and spacious, never crowded. The app's existing Inter font and design tokens are used.

---

## 1. What already exists (checked in the code)

| Piece | Where | What it gives us |
|---|---|---|
| Read-only TimescaleDB connection | `REMOTE_FEATURE_DB_URL` (`app_ro` role), [remote_features.py](../../apps/market_data/remote_features.py) | Live already reads `index_underlying_candle` and `index_chain_feature` through `RemoteFeatureProvider`. The backtest reuses that connection. No new credentials. |
| Ingestion ledger | `nfo_ingestion_batch`, read by [ingestion_status.py](../../apps/market_data/ingestion_status.py) | Says when a session is fully loaded. The run starts 22:00 IST and stops waiting at 01:30 IST. |
| Historical option candles | `index_option_candle` | Per-minute OHLC, volume, OI, matched spot, derived IV and Greeks, DTE and lot multiplier, per contract. No bid/ask. |
| Per-session chain features | `index_chain_feature` | ATM IV, IV rank/percentile, term structure, skew, OI walls, liquidity score. |
| Zerodha charges | [charges.py](../../gateway/finflock_broker/broker/finflock/charges.py) | Per-fill charges. A pure file: the backtest loads it unchanged. |
| Decision functions the backtest calls unchanged | `option_execution._entry_window_open`, `option_execution.select_template_legs`, `option_analytics.rps.daily_features` / `build_observation`, `option_analytics.runtime.rank_candidates` (entry gate, POP/EV, hard gates, TQS, ranking), `option_analytics.gate_runtime` + `finflock_options.ExitGate` (intraday exits), `option_analytics.exit_policy.DynamicExitController` (daily soft exits), `option_templates.OPTION_TEMPLATES` | The same code live uses to decide. Live and backtest therefore decide identically when they see the same inputs. |
| Live decision records | `OptionSelectionSnapshot`, `StrategySignal`, `Fill` | The nightly comparison has the live side recorded: RPS, IV score, TQS, chosen legs, fills and charges. |
| Deterministic Monte-Carlo | `entry_signal._terminal_prices` | Seeded from its inputs, so equal inputs give equal breach probabilities. |

---

## 2. Design

The live decision functions above are pure or nearly pure: they take parameters, quotes, spot and times, and return a decision. The database, broker and clock work happens in the code *around* them (`prepare_option_context`, `_exit_gate_context`, the plugin, the order path).

The backtest keeps the decision functions and replaces only that surrounding code with replay versions:

| Live surroundings | Backtest replacement |
|---|---|
| Market streams build the bar | `ReplayBars`: bars at the strategy's timeframe, from 1-minute candles, released only after they close |
| Broker option chain (Kite / IBKR) | `ReplayChain`: the same row shape (strike, right, price, bid, ask, iv, delta, oi, volume, lot size) as of the bar time, from `index_option_candle` |
| `prepare_option_context` / plugin state | `ReplayStrategy`: the same steps in the same order (entry window → expiry window → one entry per expiry → chain → RPS gate → template legs → `rank_candidates` → winner), with the strategy's state kept in memory |
| `_exit_gate_context` / soft exits | The same `gate_runtime` and `ExitGate` calls (intraday), or `DynamicExitController` (daily), fed from `ReplayChain` |
| Order path and broker | `ReplayBroker`: hedge legs first on entry, shorts first on exit, fill at the executable side, charges from `charges.py` at the rate in force on the date, expiry settlement |
| System clock | The bar time, passed explicitly into every call |

**Trade-off:** the orchestration (the order of steps around the decision functions) exists twice, once live and once in `ReplayStrategy`. That is the price of not touching live code. It is controlled in two ways:
- `ReplayStrategy` follows `prepare_option_context` and `OptionStrategyPlugin.evaluate` step by step, with a comment pointing to each live line it mirrors.
- The nightly replay compares the two every day, so any drift shows up as a mismatch within one session.

**Runs** go to a new Celery queue `backtest`, consumed by a new supervisor program `celery-backtest` (concurrency 1). This keeps backtests away from the trading queues. Results go to new tables in the engine's database (`backtest_*`). The replay never writes to strategy, OMS, execution or ledger tables, and never calls a broker.

---

## 3. Flow: on-demand backtest

1. **Start.** On the strategy page, Backtest tab: pick a version (default: current), a date range inside the available history, charges ×1 or ×2, and starting capital. The API creates a `BacktestRun` (status `QUEUED`) and sends it to the `backtest` queue.
2. **Load features once.** Underlying candles from 500 sessions before the start to the end, and chain features per session, through the existing `RemoteFeatureProvider`. Daily features are computed once; `build_observation` only ever uses rows before the decision session, as live does.
3. **For each session in the range:**
   1. Skip sessions with no completed ingestion batch, recorded as a warning.
   2. Load that session's option candles for the expiries inside the strategy's DTE window.
4. **For each bar of the session** (the strategy's own timeframe), at the bar close:
   - **Flat:** run the entry steps. If a winner is chosen, `ReplayBroker` fills the legs (hedge first) at the next minute's executable price. The trade opens and the expiry is marked as entered.
   - **Holding:** run the exit steps. On EXIT, `ReplayBroker` closes the legs (shorts first).
5. **Expiry:** a leg still held at the expiry close settles at intrinsic value, with exercise STT on in-the-money long legs.
6. **Save:**
   - `BacktestRun`: summary, warnings, versions of the decision models, data window, timing.
   - `BacktestTrade`: one row per structure, entry to final exit, with legs, fills, charges, gross and net.
   - `BacktestEquityPoint`: equity per session.
   - The status becomes `DONE`, or `FAILED` with the reason.

## 4. Flow: nightly replay

1. **Trigger.** A beat task runs every 30 minutes from 01:30 to 06:30 IST. It reads `nfo_ingestion_batch`, and only once the latest session's batch is complete does it replay that session, once (idempotent per instance and session).
2. **Scope.** Every option strategy instance with live decisions on that session, using the version that was live at each decision. Versions are immutable, so this is exact.
3. **Compare entries.** For each bar where live evaluated while flat:
   - Replay the same bar with the same version.
   - Compare the outcome (entered or not, and the refusing gate), RPS, IV score, the chosen structure and strikes, and the winner's TQS.
4. **Compare execution.** For each live fill that session:
   - Compare its price with the replay's executable price for that contract and minute.
   - Compare its charges with `charges.py` applied to the same fill.
5. **Store** a `NightlyReplayCheck` per instance and session: counts, pass or fail per check, and a list of mismatches (bar, field, live value, replay value).
   - Bars where live was holding are counted and reported as "exit replay not compared" until exit comparison is added.

Checks and pass marks:

| Check | Pass |
|---|---|
| Entry decision per bar | ≥ 99% of bars equal |
| RPS / IV score / TQS at entry | Equal within 0.01 |
| Structure and strikes | 100% of matched entries |
| Fill price | Mean absolute error ≤ ₹0.25 per unit, sign reported |
| Charges | Equal to the rupee |

---

## 5. Flaws and risks, with how each is handled

Ordered by how much they can distort results.

| # | Flaw | Effect if ignored | Handling |
|---|---|---|---|
| 1 | **No historical bid/ask.** `rank_candidates` refuses any leg without bid, ask and IV, and it prices at the executable side. | The ranker cannot run, or the replay fills at prices that never existed. | The spread model: bid/ask = close ∓ half-spread. Default ₹0.25 per unit per side, doubled for strikes with under 50 contracts traded so far that session. It is shown on every run. The nightly fill check measures it. |
| 2 | **Volume and OI meaning.** Live filters read day-to-date volume from a quote; a candle holds one minute of volume. | Different strikes pass the filter, so a different structure is chosen. | `ReplayChain` reports session-to-date cumulative volume and the latest OI, the same meaning as live. The nightly structure check proves it. |
| 3 | **IV source.** Live uses broker IV; history has `derived_iv` (Black-Scholes, r = 0.068, q = 0.012). | IV score, POP, EV and TQS drift a little from live. RPS is unaffected. | Use `derived_iv` and report the gap in the nightly check. |
| 4 | **Candle timestamp meaning.** Rows are stamped like `09:38:59`. | If a candle is used before its minute ends, the backtest uses future prices. | A candle is usable only once `observed_at` ≤ bar close. It is enforced in `ReplayChain` and `ReplayBars` only, never in strategy code. |
| 5 | **The orchestration is mirrored, not shared** (section 2). | The replay and live could drift apart over time. | Line-by-line mirroring with references, and the nightly replay catches drift within one session. |
| 6 | **Charges changed on 1 April 2026** (options STT 0.10% → 0.15%). The calculator holds one rate. | Backtests before April overstate costs. | `ReplayBroker` applies the dated rate per fill, overriding only STT on a copy of the rates. Live charges are not touched. |
| 7 | **Lot size changes over time.** | Wrong quantity, P&L and margin for older dates. | Lot size per contract from the candle's `contract_multiplier`, never a constant. |
| 8 | **Sparse strikes.** Illiquid strikes have minutes with no candle. | Stale prices treated as live, or legs filled at old prices. | A candle is usable for up to 5 minutes. After that the strike is unquoted and is rejected exactly as live rejects a missing quote. |
| 9 | **Data is T+1** (ingestion 22:00–01:30). | Today cannot be backtested; the nightly run must wait. | The run form limits the end date to the last ingested session. The nightly run is gated on the batch status. |
| 10 | **Load on the remote database,** which the ingestion writes to every night. | Slower ingestion or slower live feature reads. | Read-only role, statement timeout, one session of option candles in memory at a time, one backtest at a time. |
| 11 | **Capital.** Live sizing reads the account's net liquidation. | Replay sizing would use today's equity. | `ReplayStrategy` passes the simulated account equity, carried through the run. |
| 12 | **Holidays.** | A holiday looks like missing data. | A session without a completed batch is skipped and listed as a warning. |
| 13 | **Empty event-risk table.** | None for parity: live uses the same neutral value. | Shown on the run as "event risk not scored". |
| 14 | **Coverage.** TimescaleDB holds index options only. | Stock strategies can't be replayed from it. | Option strategies on index underlyings first. Other strategies show "backtest not available for this strategy type yet". |
| 15 | **Speed.** About 75 bars × 250 sessions a year, each with a chain build and ranking. | A long run takes minutes. | It runs in the background and the tab shows progress. Measure before optimising. |
| 16 | **Leg rejection.** Live can lose a short leg after the hedge fills. | The backtest never shows that loss. | `ReplayBroker` rejects a leg only for a deterministic reason (no usable candle at fill time). It never invents random failures. |
| 17 | **Credentials.** The Lab's environment uses a read-write user. | A backtest could write to the feed database. | The engine keeps using its read-only `app_ro` URL. The Lab's credentials are not used or stored. |

---

## 6. Frontend

The strategy page tab order becomes: Overview · Ledger · Chart · Activity · **Backtest** · Configuration · Advanced.

The Backtest tab, top to bottom, with generous spacing and one idea per block:

1. **New backtest:** one row with Version, From, To, Charges (×1 / ×2), Capital and a Run button. A short line under it shows the available history (first and last ingested day).
2. **Runs:** a simple list, newest first, with dates, status, trades, net P&L and charges. Selecting a run opens its detail below:
   - four headline figures: net P&L, gross P&L, charges, trades;
   - the equity curve after charges;
   - the trade list, one row per structure;
   - data warnings, if any.
3. **Nightly replay:** the last session's result as five pass/fail lines, mismatches listed under them, and a compact history of recent sessions.

Option strategies only. For other strategy types the tab shows one explanatory line.

---

## 7. Build order

| Step | Work | Done when |
|---|---|---|
| 1 | `apps/backtest`: models, migrations, `backtest` queue, `celery-backtest` program | The app loads, the migration applies, the worker starts |
| 2 | Data: `TimescaleReader` (read-only), `ReplayBars`, `ReplayChain` | Unit tests on point-in-time release, staleness, cumulative volume and the spread model |
| 3 | `ReplayBroker` and dated charges | Charges equal `charges.py` for the same fill; STT dated |
| 4 | `ReplayStrategy` (entry and exit, mirroring live) and the run loop | A run over real dates completes; a unit test drives a full entry → exit cycle on fixture data |
| 5 | API and the Backtest tab | A user can start, follow and read a run from the strategy page |
| 6 | Nightly replay task, comparison and its panel | A replay of a real session produces a check with any mismatches listed |

Live trading code and the ingestion are not changed at any step.

---

## 8. Decisions taken by default (can be changed)

1. **IV:** use `derived_iv` and measure the gap against live.
2. **Spread:** ₹0.25 per unit per side, doubled for thin strikes.
3. **Fill timing:** at the next minute's executable price after the bar that decided.
4. **Starting capital:** the portfolio's current net liquidation, editable on the form.

---

## Build status (2026-12-14, local only, not pushed)

Built:
- `apps/backtest/` — models + migration `0001_initial` (`backtest_run`, `backtest_trade`, `backtest_equity_point`, `backtest_nightly_check`).
- `replay/data.py` (read-only TimescaleDB reader, point-in-time candles), `replay/chain.py` (live-shaped chain, spread model), `replay/charges.py` (dated STT over the vendored gateway calculator), `replay/broker.py` (next-minute fills, expiry settlement), `replay/strategy.py` (live decision functions, unchanged, in the live order), `replay/runner.py` (session loop, summary, assumptions).
- `nightly.py` (per-bar entry comparison, RPS gap, structure/strikes, charges of every live fill), `services.py`, `tasks.py` (queue `backtest`), `views.py` + `urls.py` under `/api/v1/backtest/`.
- Settings: `apps.backtest` in INSTALLED_APPS, `BACKTEST_TASK_ROUTES`, `BACKTEST_*` settings, beat `backtest-nightly-replay` every 30 min (acts only 01:30–07:00 IST), `celery-backtest` supervisor program.
- Frontend: a "Backtest" tab on the strategy page (`Frontend/src/features/backtest/`): run form, past runs, result (headline figures, equity curve, trades with legs, decision funnel, how it was tested), nightly check list.
- Tests: `tests/backtest/` (19 tests).

Engine files touched (registration only): `config/settings.py`, `config/urls.py`, `supervisord.conf`, `Frontend/src/features/strategies/StrategyDetailPage.tsx`. No trading, strategy or ingestion code changed.

Decisions taken while building:
- RPS daily features: one query of per-session OHLCV for the whole run, then the exact calendar-day window live reads for each decision (`DailyFeatureWindow`), so the features equal live's.
- Entries are all-or-nothing; a rejected entry still uses up its expiry, as in live (the plugin records the expiry at decision time).
- Daily strategies decide on the 15:30 close and fill at the next session's open; intraday strategies fill on the next minute.
- Nightly replay seeds `entered_expiries` from the first live run of the day and replays the same bar times live evaluated; bars where either side holds a position are "not compared".

Still to verify against real data (needs the live DB):
- `contract_multiplier` in `index_option_candle` equals the NSE lot size (65 for NIFTY).
- The time a candle is stamped with (start or end of its minute): the point-in-time rule is safe for both, but a first real run should be checked against a few live quotes.
- Speed of a 2-year run on a 1-minute strategy.

### Update 2026-12-14
- Frozen stored spot (about 15:14-15:28 IST, 16 Nov - 4 Dec 2026) is rebuilt from option prices: spot = strike + call - put at the strikes nearest the money of the nearest expiry. Warnings `SESSIONS_WITH_FROZEN_SPOT` and `SPOT_REPAIRED_FROM_OPTIONS_MINUTES` count it on every run.
- Nothing fills after 15:30. An entry decided on the last bar fills at the next session's open.
- Speed: one database connection per thread, a strike band around the day's spot range, and the next session loaded in the background. One month of 5-minute bars now takes about 1 minute.
- Each trade stores why it entered (RPS, POP, TQS, band, credit, max profit and loss, breakevens) and why it exited (rule, spot, stop level, gate metrics).
- `GET runs/<id>/live-comparison/` pairs the run's entries with the strategy's real live or paper entries (OptionSelectionSnapshot + attributed fills) within 30 minutes and compares strikes and net P&L. It is shown in the Backtest tab.
