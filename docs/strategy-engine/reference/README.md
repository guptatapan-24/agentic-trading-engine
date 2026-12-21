# FinFlock Market Regime & Strategy Selection Engine (v2.0.0)

This package extends the existing Strategy Selection Board into one engine. The engine:

- classifies the NIFTY market regime;
- evaluates 14 strategies, each with its own logic;
- moves each candidate through the stages
  **Suitability → Signal → Validated → Approved for review → Eligible for execution**;
- when execution is enabled, submits candidates that pass every condition to IBKR automatically, with no Approve click;
- monitors fills, manages exits and logs every decision.

The package contains no sample data:

- no CSVs, option chains, broker responses or seed records ship with it, and there is no fallback data;
- when IBKR is disconnected, the board shows a red warning and empty panels, and nothing is evaluated or traded.

```
finflock_strategy_engine/
  finflock_strategy_engine.py   consolidated backend: regime engine, 14 strategies, risk, execution, API, CLI
  frontend/index.html           board (white-and-blue workspace under TRADING → Strategy Selection)
  frontend/styles.css
  frontend/app.js
  README.md
```

---

## 1. What was implemented

| Area | Implementation |
|---|---|
| Existing board preserved | The deployed board's modules are carried into the single file, renamed but otherwise unchanged: models, config, checks, validation, regime, eligibility, costs, risk, candidates, ranking, audit and shadow. PCS, CCS and Iron Condor still run through the original `market_checks → evaluate_structures → generate → candidate_status → rank` path. A regression test proves the decisions are identical to the deployed board. The one deliberate difference in the analysts' file is a session close of 15:40 from 3 Aug 2026; the terminal does not use it, NSE closes at 15:30 (see QUANT_CHANGES.md item 1). |
| Market Regime Engine | Measures 24 dimensions: trend (SMA20/50, slope, ADX/DI, efficiency ratio, Donchian position), momentum (ROC20, RSI14), volatility (ATR percentile, expansion, realised vol, Bollinger width), shock (gap and range in ATR), intraday position vs session mean, the IV surface (front ATM IV, IV/RV, term structure, IV percentile), liquidity, events, and breadth (reported as unavailable). Classifies into STRONG/WEAK UP/DOWN TREND, RANGE_BOUND, LOW_VOLATILITY, HIGH_VOLATILITY, BREAKOUT_TRANSITION or UNCERTAIN. Each reading carries a confidence (reduced for every conflicting signal), evidence, conflicts, per-input freshness, transitions, and hysteresis: a new regime needs 2 consecutive observations to be confirmed, while UNCERTAIN from missing data applies at once. Every assessment is logged. |
| Strategy-regime matrix | Records, for every strategy: suitable, conditional and unsuitable regimes, what supports entry, what invalidates it, its risk and its data needs. Regime fit is the first filter only. The strategy's own signal, data, cost, risk and capital checks still decide, and the regime never overrides them. Auto-execution requires the fit to be SUITABLE; CONDITIONAL caps a candidate at "Approved for review". |
| 14 strategies | RPS Options Auto Selector, Put Credit Spread, Call Credit Spread, Delta Put Credit Spread, Iron Condor, Iron Butterfly, Cash-Secured Put, Calendar Call, Long ATM Straddle, Donchian Breakout, SMA Crossover, RSI Mean Reversion, Volatility-Target Momentum, Fixed-Weight Rebalance. Each has its own entry logic, parameters (with status and source), checks and exit logic. Run `list-strategies`. |
| Scoring | Uses the existing board's RPS, IV score, TQS, EV, POP and breach logic. RPS, IV score and TQS come from the existing engine through `FINFLOCK_SCORES_URL`. No new formulas were introduced. Where a score source is missing, the rule reports UNAVAILABLE rather than estimating a value. |
| Mapping-document policies | These are enforced as verified policies, not used to drop strategies: ₹6 lakh policy capital (the budget is min(NLV, ₹6 lakh)), at most 3 positions, 1 lot, defined-risk only, close by 15:00 on the session before expiry, 6% loss per position, 20% combined, 18% one-sided, 40% margin and a 3% daily loss limit. A strategy that the policy blocks is still evaluated and shows why it was rejected. For example, futures and the cash-secured put fail "defined-risk only". |
| Data integrity | Lot size and strike increment are read from IBKR contract details, never hard-coded. Session close is 15:30 (the analysts' file says 15:40 from 3 Aug 2026; the terminal uses 15:30). Known holidays are 10 Nov and 24 Nov 2026, merged with IBKR trading hours. Option legs must be quoted within 15 s of each other, quotes must be fresh with two-sided markets, and delayed market data is flagged and blocks execution. |
| Risk framework | Portfolio checks R0–R8: maximum loss known, defined-risk policy, maximum positions, strategy instance flat, combined loss, one-sided loss, daily loss, conflicting contracts, and available funds. They run after strategy validation and before execution. |
| Autonomous execution | Execution modes are DISABLED (the default), PAPER or LIVE. Trades are submitted automatically, with no approval click, when every condition passes. Controls: a kill switch, per-strategy OFF / SHADOW / AUTO, cancel-all, and emergency flatten. Each order has an idempotent reference (`FF-<strategy>-<date>-<legs hash>`), so a duplicate entry is refused. Before every submission the engine re-quotes all legs, checks spread and staleness, refuses a price worse than the evaluated one, and runs an IBKR what-if margin check. Multi-leg orders go as one BAG combo limit order. The engine reconciles fills, partial fills, rejections and cancels; unfilled orders are cancelled after 60 s. An uncertain order state blocks new entries until it is reconciled. It allows one new entry per cycle. Exits are automatic: loss limit, profit target, time exit, thesis break from a regime invalidation, stops, channel or reverse-cross exits, and futures rolls. Every decision is written to the decision log. |
| Board | A. Market Overview (regime central) · B. Strategy Library (5 families) · C. Regime Analysis (dimensions, timeline, matrix) · D. Opportunities (stage, blockers, drawer with every check) · E. Compare (up to 3) · F. Execution & Decisions (automatic execution controls, orders, decision log), which replaces the manual Review/Handoff step · G. Portfolio & History (account, engine and broker positions, results by strategy and mode). |

## 2. Prerequisites

- Python 3.10 or later; tested on 3.15.1.
- `pip install ib_async==2.1.0 numpy`. These are the only third-party packages.
- IBKR TWS or IB Gateway running, with the API enabled ("Enable ActiveX and Socket Clients"), the API port open, and "Read-Only API" unticked if orders are to be placed.
- NSE index-option, index-future and index market-data permissions on the IBKR account. Without them, quotes come back empty and every strategy waits for data.
- For the option strategies' RPS, IV score and TQS gates: the existing Options Lab score endpoint (`FINFLOCK_SCORES_URL`).

## 3. Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `IB_HOST` | `127.0.0.1` | TWS / Gateway host |
| `IB_PORT` | `7497` | 7497 TWS paper, 4002 Gateway paper, 7496 / 4001 live |
| `IB_CLIENT_ID` | `27` | Must be unique among API clients |
| `IB_ACCOUNT` | first managed account | Account to trade; paper accounts start with `DU` |
| `IB_READONLY` | `true` | Must be `false` for PAPER or LIVE order placement |
| `FINFLOCK_EXECUTION_MODE` | (DB setting, `DISABLED`) | `DISABLED` / `PAPER` / `LIVE`; takes precedence over the board control |
| `FINFLOCK_ALLOW_LIVE` | unset | Must be exactly `YES` before LIVE can activate |
| `FINFLOCK_SCORES_URL` | unset | Existing engine: `GET /market?symbol=` → `{rps, iv_score, as_of}`; `POST /tqs` → `{value, coverage}` |
| `FINFLOCK_EVENTS_URL` | unset | Event Risk Engine: `GET` → `{as_of, events:[{date,name,impact}]}` |
| `FINFLOCK_DESK_SETTINGS` | unset | JSON file `{"param.path": value}` for desk-owned values, e.g. `{"strategies.fixed_weight_rebalance.target_weights": {"RELIANCE": 0.5, "HDFCBANK": 0.5}}` |
| `FINFLOCK_UNDERLYING` | `NIFTY50` | IBKR index symbol |
| `FINFLOCK_DB` | `./data/finflock_engine.db` next to the script | SQLite store, created empty on first run |
| `FINFLOCK_HOST` / `FINFLOCK_PORT` | `127.0.0.1` / `8765` | Board and API bind address |
| `FINFLOCK_ADMIN_TOKEN` | unset | If set, every control POST needs the header `X-FinFlock-Token`. If unset, control calls are accepted from localhost only. |
| `FINFLOCK_AUTOCONNECT` / `FINFLOCK_SCHEDULER` | `true` | Connect to IBKR at start, and run the 5-minute cycle with 60 s monitoring |
| `FINFLOCK_LOG_LEVEL` | `INFO` | Logging level |

## 4. Install and start

```bash
cd finflock_strategy_engine
python3 -m pip install ib_async==2.1.0 numpy
python3 finflock_strategy_engine.py list-strategies          # 14 strategies, no IBKR needed
IB_PORT=7497 python3 finflock_strategy_engine.py check-ibkr  # connection + data availability
IB_PORT=7497 python3 finflock_strategy_engine.py serve       # board on http://127.0.0.1:8765/
```

Other commands:

- `evaluate-once` runs one evaluation and prints each strategy's stage. It places no orders.
- `verify-paper` runs the paper order lifecycle check (see §6).

## 5. Connecting to the terminal

The board is a separate page that belongs under **TRADING → Strategy Selection**. Other terminal modules are untouched, and the sidebar entries for them only show a notice. There are two ways to connect it:

- link the terminal's Strategy Selection nav item to `http://<engine-host>:8765/`, or
- reverse-proxy `/strategy-selection/` to the engine.

All API paths are under `/api/`:

- read endpoints: `status`, `regime`, `strategies`, `opportunities`, `execution`, `portfolio`, `config`, `run`;
- control endpoints, all POST: `evaluate`, `cycle`, `ibkr/connect`, `control/kill-switch`, `control/strategy`, `control/execution-mode`, `control/rollout-stage`, `control/cancel-all`, `control/flatten` (needs `{"confirm":"FLATTEN"}`), `control/scheduler`.

If the board is exposed beyond localhost, set `FINFLOCK_ADMIN_TOKEN` and put the terminal's authentication in front of it. The engine has no user login of its own.

## 6. IBKR verification (do this in order)

1. **Connection and data.** Run `check-ibkr`. Expect `connected: true`, the account, a non-null `spot`, `lot` taken from contract details, `quotes` greater than 0, and every input `available: true`. Any input that is unavailable shows the reason.
2. **Read-only evaluation.** Run `evaluate-once` during market hours. Check that the regime and each strategy's stage are plausible against the TWS screen.
3. **Paper order lifecycle.** Run `verify-paper` with `IB_PORT=7497`, `IB_READONLY=false` and a `DU…` account. It places one non-marketable, 1-unit far-OTM put buy at ₹0.05, confirms that IBKR acknowledges it, cancels it, confirms the cancel, and records `paper_lifecycle_verified`.
   - This proves order routing only. It does not prove combo (BAG) fills, NSE quantity units, partial-fill handling or exits.
4. **Paper autonomous run.** Set `FINFLOCK_EXECUTION_MODE=PAPER`, set one strategy to AUTO, and run `serve` through at least one full entry → fill → exit cycle. Check each step against the TWS Orders, Trades and Portfolio windows, and against the board's Execution & Decisions tab.
   - Confirm the combo legs, the quantity in lots versus units, the credit sign on the limit price, the fill price, and that the exit closes exactly the opened legs.
5. **Live.** Only after step 4 has been reviewed. LIVE activates only when **all** of the following hold:
   - `FINFLOCK_EXECUTION_MODE=LIVE`
   - `FINFLOCK_ALLOW_LIVE=YES`
   - `paper_lifecycle_verified` is recorded
   - the account is not a `DU` paper account
   - `IB_READONLY=false`

   Otherwise the board shows why the requested mode is not active. Paper results are labelled PAPER everywhere and are never presented as live verification.

## 7. Confirming the regime engine

- Look at **Market Overview**. It shows the confirmed regime, confidence, evidence, conflicts and the freshness of every input.
- Look at **Regime Analysis**. It lists every dimension with its value and reading. An unavailable dimension, such as breadth, is shown as UNAVAILABLE and is never estimated.
- Disconnect TWS. The next evaluation shows **UNCERTAIN** with "IBKR not connected", and nothing is evaluated.
- Hysteresis: a change shows as "Pending change to …" until it has been observed twice in a row. Confirmed transitions are listed with their timestamps, and history is kept in the `regime_log` table.

## 8. Verifying the 14 strategies

- Run `list-strategies`: it prints 14 lines, each with family, instrument and risk type.
- In **Strategy Library**, each strategy shows its logic, suitable regimes, entry supports and invalidations, parameters (with status and source), signal checks and latest explanation. Set each strategy's mode to OFF, SHADOW or AUTO here. The default is SHADOW, meaning evaluated but never executed.
- In **Opportunities**, open a candidate to see the stage bar, the reason it stopped, the legs with quote age, the exit plan, every enforced check, the portfolio risk checks R0–R8, any shadow flags and the ranking reason.
- Expected logic-driven outcomes under the Phase-1 policy, which are not defects:
  - Futures strategies and the cash-secured put are rejected by "defined-risk only".
  - Volatility-Target Momentum cannot size one NIFTY lot at ₹6 lakh.
  - Fixed-Weight Rebalance stays NOT_CONFIGURED until target weights are set through `FINFLOCK_DESK_SETTINGS`.
  - The option strategies wait for data until `FINFLOCK_SCORES_URL` is configured.

## 9. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Red "IBKR is not connected" banner | TWS / Gateway is not running, the API is disabled, the port is wrong, or the client ID is in use. Check `IB_PORT`, then press **Connect IBKR**. The banner shows the last error. |
| Execution chip shows DISABLED although PAPER was requested | The amber banner lists the reasons, e.g. `IB_READONLY` is not `false`, the account is not `DU…`, or the port is not a paper port. |
| All option strategies "Awaiting data" | `FINFLOCK_SCORES_URL` is unset or failing, or there are no NSE option market-data permissions. |
| "Delayed market data" gate | The account lacks live NSE data. Execution is blocked by design. |
| Entry gate "uncertain order state" | A submission timed out without an IBKR acknowledgement. The engine reconciles it on the next cycle. Check TWS, then use **Cancel all working orders** if needed. |
| Index symbol not found | Set `FINFLOCK_UNDERLYING` to the symbol TWS shows for the NIFTY 50 index. |
| `ImportError: ib_async` | Run `pip install ib_async==2.1.0`. |

## 10. Maintenance

- **Parameters:** each value carries a status (EXISTING_CONFIG, PROPOSAL_FIXED, PROPOSED_TEST_VALUE, IMPLEMENTATION_DEFAULT, DESK_SETTING, UNDEFINED) and a source. You can see them at `GET /api/config` and in the Strategy Library.
  - Change desk values through `FINFLOCK_DESK_SETTINGS`.
  - Change policy values in the `DEFAULT_REGISTRY` block in the script, then raise `config.version`.
- **Rollout stage** (0–3) controls which rules are ENFORCED, SHADOW or RETIRED, exactly as on the original board.
- **Holidays:** update `market.known_exchange_holidays` (in `DEFAULT_REGISTRY` or via desk settings) each year. IBKR trading hours are also used.
- **Logs:** the database holds `decisions`, `orders`, `fills`, `positions`, `regime_log` and `evaluation_runs`. Back up `data/finflock_engine.db` daily.

## 11. Backup and rollback

- The previously deployed board is backed up twice in the `backups/` folder beside this package. Both hold the same source files:
  - `strategy_selection_board_backup_20261117_143157.zip`, the pre-change copy, with a SHA-256 checksum file;
  - `strategy_selection_board_backup_2026-11-17.zip`, the same files without compiled `__pycache__` (145 files).
- To roll back:
  1. Stop this engine (Ctrl-C). Open orders stay at IBKR, so cancel them first with **Cancel all working orders**, or flatten.
  2. Check the backup (`cd backups && shasum -a 256 -c strategy_selection_board_backup_20261117_143157.sha256` should print OK), then unzip it to its original location.
  3. Start the old board as before.
- This engine's own state is the single SQLite file. To restore it, copy back a saved `finflock_engine.db`.

## 12. Test status

- 50 automated tests were run in a separate development folder, which is not packaged: `python3 -m unittest test_engine`. Result: **Ran 50 tests — OK** (0 skipped), on Python 3.15.1 with ib_async 2.1.0.
- They cover:
  - registry and the no-sample-data guard;
  - the regime classes, missing and stale data, and hysteresis;
  - board regression;
  - every strategy's logic;
  - the RPS selector;
  - the execution lifecycle: disabled mode, automatic submit and fill, duplicates, uncertain state, rejection, partial fill and timeout, kill switch, live refused, disconnected, exits and flatten;
  - the API empty state.
- The tests use temporary in-memory fixtures, which are not part of this package. The board was rendered against those fixtures to check every tab, and against this package with IBKR disconnected to check the empty state.

## 13. Integration Reality Check

**Verified**

- Engine start, the CLI, the 14-strategy registry, the API and the board rendering, in this package with IBKR disconnected. Result: empty state, regime UNCERTAIN, nothing evaluated, execution DISABLED.
- Strategy, regime, risk and execution logic, against test fixtures (50 / 50 tests pass).
- **No connection to a real IBKR session was made.** No paper or live order was placed by this build.

**Interfaces used but not yet verified against IBKR**

- `ib_async` calls:
  - `reqContractDetails`, `reqMktData` snapshots (market data type 1), `reqHistoricalData` (daily, 5-minute, `OPTION_IMPLIED_VOLATILITY`), `reqSecDefOptParams`, `ContFuture` / `Future` / `Stock` qualification;
  - `accountSummary`, `positions`, `openTrades`, `trades`, `reqExecutions`, `whatIfOrder`, `placeOrder`, `cancelOrder`.
- The NSE index symbol `NIFTY50`.
- NSE option BAG combo orders: whether IBKR accepts them for NSE, and the quantity units (lots versus contracts).
- The credit limit-price sign convention.
- Partial-fill reporting on combos.
- The futures roll.
- The team reports that IBKR has already been used to enter and exit automated trades. That makes this route realistic, but this engine's own orders still need the paper run in §6, steps 3–4.

**Missing dependencies and their effect**

| Missing | Effect |
|---|---|
| Running TWS / Gateway with credentials | Nothing evaluated; board empty |
| NSE live market-data permissions | Quotes empty, or flagged as delayed → execution blocked |
| `FINFLOCK_SCORES_URL` (existing RPS / IV score / TQS) | RPS Auto Selector and the score-gated option checks report UNAVAILABLE → candidates "Awaiting data" |
| `FINFLOCK_EVENTS_URL` | Event dimension unavailable; event-day checks report UNAVAILABLE |
| Breadth feed | Breadth dimension shown as unavailable; never estimated |
| Fixed-weight target weights | Fixed-Weight Rebalance stays NOT_CONFIGURED |
| Paper lifecycle run (§6, steps 3–4) | LIVE mode cannot activate |
| Terminal authentication / routing | Board reachable only on localhost or with the admin token |
