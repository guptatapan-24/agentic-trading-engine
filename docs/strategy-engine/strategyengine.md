# strategyengine.md — FinFlock Strategy Engine (build spec for Claude Code)

> **Who this is for:** Claude Code, working inside the existing FinFlock Execution Terminal repository.
> **What to build:** a new **Strategy Engine** screen in the terminal's side menu. It is the Market Regime & Strategy Selection Engine v2.0.0: regime classification, 14 strategies, risk checks R0–R8, automatic IBKR execution, a decision log and a portfolio view. It runs on the terminal's **existing, real IBKR connection and market data**.
> **What to remove:** the existing **Strategy Selection** board. It was built by mistake. Remove it from the frontend, the backend, the database, the scheduler, config and tests.
> **Inputs (put these in the repo before starting, e.g. `docs/strategy-engine/`):**
> - `FinFlock_Strategy_Engine_2.zip`: the analysts' reference implementation (`finflock_strategy_engine.py`, about 6,100 lines, plus `frontend/` and `README.md`).
> - `FinFlock_Strategy_Engine_Vision_Board.pdf`: an 8-page vision board and navigation guide. **Its screenshots are test-harness renders with simulated data. They show layout and behaviour only.**

---

## 0. Ground rules (read first, apply throughout)

1. **Nothing simulated, ever.** No sample data, mock quotes, seeded positions, fallback prices, "demo mode", random numbers standing in for market data, or hard-coded spot, lot size or IV. Every number on the screen comes from IBKR (through the terminal's existing connection), from the terminal's existing engines (RPS, IV score, TQS, events), or from the user's own account and orders. If an input is missing, the UI says **UNAVAILABLE** or **Awaiting data** and the engine does not evaluate or trade on it. Test fixtures may exist **only** under the test directory, and runtime code must not be able to import them (see §11.3).
2. **Reuse, don't duplicate.** Use the terminal's existing IBKR connection/session manager, market-data layer, order router, auth, database, scheduler/job runner, logging, design system and navigation. The reference package opens its own `ib_async` client (`IB_CLIENT_ID=27`), its own SQLite file and its own `http.server`. **Do not ship any of those as-is.** Write adapters to what already exists.
3. **Exact quant logic.** The formulas, thresholds, check IDs, stage machine, ranking and exit rules in the reference file are the specification. Port them faithfully. **Do not "improve" or re-tune any formula silently.** The analysts did not know the live engine's internals, so some things may be wired wrongly. Fix wiring and clear bugs, and log every change in `docs/strategy-engine/QUANT_CHANGES.md` (§7). Anything that is a judgement call, not a clear bug, is **flagged to the user, not changed**.
4. **Every feature in this document must exist.** §13 is a checklist. The work is not done until every box is ticked or explicitly waived by the user.
5. **Execution safety.** The default execution mode is DISABLED and the default strategy mode is SHADOW. PAPER first. LIVE only behind every gate in §8.6. Never place an order while testing except through the documented paper verification on a `DU…` paper account.
6. **Ask before destructive or ambiguous steps.** Ask before dropping tables that hold user data, before removing anything that is not clearly part of the old board, and before choosing among the options in §15.

---

## 1. Phase 0: Discover the codebase (do this before writing any code)

Read the repository and write `docs/strategy-engine/INTEGRATION_NOTES.md`. It must answer:

**Architecture**
- The backend language and framework, the frontend framework, state management, the router, the component library and design tokens.
- How the side menu is defined. The vision board shows **TRADING:** Dashboard, Strategies, Portfolio Builder, Portfolio, Strategy Selection; **OPERATIONS:** Orders & Activity, IBKR Sessions, Intelligence, System. Find the real definition.
- The database (engine, ORM, migration tool) and the job scheduler or background workers.
- Auth and roles: who may press the control buttons (kill switch, execution mode, flatten)?

**IBKR layer.** For each capability the engine needs, find the existing function or service. If one is missing, note it.

| Engine needs (reference `BrokerGateway` method) | Existing terminal equivalent |
|---|---|
| `status`, `connect` | connection / session manager |
| `index_quote` (NIFTY index spot, market-data type) | ? |
| `daily_bars("index" / "future" / "stock")` (≈2 Y daily) | ? |
| `intraday_bars` (today's 5-minute index bars) | ? |
| `historical_iv` (`OPTION_IMPLIED_VOLATILITY` daily history) | ? |
| `option_chain` (`reqSecDefOptParams`: expiries, strikes, multiplier, size increment) | ? |
| `option_quotes(expiries, strikes)` (bid/ask/IV/delta/vega + quote timestamp + con_id) | ? |
| `future_front` (front-month NIFTY future quote, multiplier, expiry, con_id) | ? |
| `stock_quotes(symbols)` | ? |
| `account` (NetLiquidation, AvailableFunds, InitMarginReq) | ? |
| `positions`, `open_orders`, `executions` | ? |
| `trading_days_hint` (IBKR trading hours: open/closed days) | ? |
| `what_if(spec)` (initial-margin change) | ? |
| `place(spec)` (single leg, or a **BAG combo** limit order with `orderRef`) | ? |
| `order_status(order_ref)`, `cancel(order_ref)` | ? |

**Existing engines**
- Where RPS, IV score and TQS are computed (the "Options Lab" engine). Can they be called **in-process** instead of through `FINFLOCK_SCORES_URL`?
- The event / Event Risk calendar.
- The lot size and strike step currently used by the live engine, and where they come from.
- How the live engine prices multi-leg orders today: combo or legged, quantity in lots or units, and the sign convention for a credit limit. Has it actually entered and exited automated NSE option trades? (The README says the team reports that it has.) **This is the ground truth for §7 items Q14–Q16.**

**The old Strategy Selection board.** Make a full inventory: frontend routes, pages, components, nav entries, API routes, services, models, migrations and tables, scheduled jobs, config keys, env vars, feature flags, tests and docs. Compare its PCS / CCS / Iron Condor logic with the copied modules in the reference file (§2.2).

Post a short summary of these notes to the user and **wait for confirmation** if anything contradicts this spec.

---

## 2. Phase 1: Remove the old Strategy Selection board

### 2.1 Backup first
- Create a branch or tag such as `pre-strategy-engine-removal`.
- Export any old-board tables that contain data (CSV or a SQL dump) to `backups/strategy_selection_board/`.
- The reference README mentions backups `strategy_selection_board_backup_20261117_143157.zip` and `strategy_selection_board_backup_2026-11-17.zip`. If they exist in the repo or on the server, leave them untouched.

### 2.2 Regression snapshot before deleting
The reference engine **preserves** the old board's PCS / CCS / Iron Condor pipeline. It copies these modules into the single file, renamed:

- models, config, checks, validation, regime (`legacy_classify`), eligibility (`evaluate_structures`, `profile_checks`, `state_checks`, `regime_alignment`)
- costs (`fill_cost`, `price_and_costs`, `economics`), risk (`breach_probabilities`, `payoff_stats`)
- candidates (`legacy_generate_candidates`, `_evaluate`), ranking (`legacy_rank`), audit (`decision_record`) and shadow (`records_from_run`, `evaluate_outcome`)

Before deleting the old board:
1. Diff the old board's source against these copies. List every difference.
2. The analysts stated that the **only** intended difference was a session close of 15:40 from 3 Aug 2026. The owner confirmed on 21 Dec 2026 that NSE closes at 15:30, so the engine uses 15:30 on every date.
3. Record the old board's decisions for a set of captured real inputs, so the regression test in §11.2 can prove that the new engine's PCS / CCS / IC decisions are identical. If you cannot capture real inputs, write the regression test against frozen fixtures **in the test directory only**.

### 2.3 Remove everything
Remove the old board end to end:
- nav item, routes, pages and components
- API endpoints, services, models
- DB tables (through a proper migration, **after the user confirms**)
- scheduled jobs, config keys, env vars, feature flags, tests, docs

The new engine keeps its **own** copy of the needed logic inside the new module. Nothing in the new feature may import from the old board.

### 2.4 Prove it's gone
- `grep -ri` the repo for the old board's identifiers (route paths, component names, table names, `strategy_selection`, `StrategySelection`, `Strategy Selection`, and so on). Only intended hits may remain: the new module's legacy-logic copies, migrations, the changelog and backups.
- The app builds, all existing tests pass, and no dead links remain in the nav.
- List what was removed in `docs/strategy-engine/REMOVAL_REPORT.md`.

---

## 3. Target shape of the new feature

### 3.1 Side menu
- Add **Strategy Engine** under **TRADING**, in the position the old "Strategy Selection" item had (after Portfolio).
- Use the terminal's existing nav component and icon set. Do **not** reuse the reference `index.html` sidebar; it is a mock, and its other items only show a notice.
- Route: e.g. `/trading/strategy-engine`. Tabs are deep-linkable (`?tab=overview|library|regime|opps|compare|exec|portfolio`). Compare selection is also deep-linkable (`?cmp=id1,id2,id3`), as in the reference `app.js`.
- Other terminal modules are not changed.

### 3.2 Backend module layout (suggested; adapt to repo conventions)
Split the 6,100-line reference file into a package. The reference section numbers are in `####` banners in the file.

```
strategy_engine/
  models.py          # Structure, Regime, CheckStatus, RuleMode, DecisionStatus, InstanceState, OptionQuote(X),
                     # ScheduledEvent, MarketSnapshot, OpenPosition, InstanceStatus, CheckResult, Leg, Candidate,
                     # Opportunity, EvalContext, OrderSpec
  config.py          # Param, Config (rollout stage -> ENFORCED / SHADOW / RETIRED), DEFAULT_REGISTRY, desk settings
  registry.json      # DEFAULT_REGISTRY extracted verbatim (every value keeps value / status / source / phase / retire_at_stage)
  calendar.py        # IST, SessionCalendar, session_close_for (15:30 on every date), holidays + IBKR hours
  indicators.py      # sma, atr (Wilder), rsi (Wilder), adx/DI, donchian, realised_vol, bollinger width, efficiency ratio, percentile_rank
  pricing.py         # norm_cdf, bs_delta, bs_price, settlement_grid, payoff stats, breach_probabilities (seeded MC), breakevens
  costs.py           # fill_cost (per-leg statutory), futures_costs, equity costs
  legacy_board/      # preserved PCS / CCS / IC pipeline (market_checks, evaluate_structures, legacy_generate_candidates,
                     # _evaluate, candidate_status, legacy_rank, decision_record, shadow records)
  data_hub.py        # DataHub.collect -> MarketState (inputs with availability / as_of / source / note)
  regime.py          # MarketRegimeEngine (24 dimensions, classification, confidence, conflicts, hysteresis, regime_log)
  matrix.py          # FAMILIES, STRATEGY_MATRIX, regime_fit
  strategies/        # one file per strategy (14) + shared option / futures helpers + manage_credit / manage_debit
  risk.py            # RiskManager R0-R8, stage_of
  engine.py          # Engine.evaluate / _evaluate_strategy, ranking, run payload, decision logging
  execution.py       # ExecutionEngine: mode, entry gates, fresh legs, spec, what-if, submit, reconcile, fills, manage, exits, cancel-all, flatten
  scheduler.py       # 5-minute cycle + 60-second monitor, wired into the terminal's job runner
  broker_adapter.py  # implements the BrokerGateway interface ON TOP OF the terminal's existing IBKR layer
  scores_adapter.py  # RPS / IV score / TQS from the existing engine (in-process if possible, else HTTP as in the reference)
  events_adapter.py  # existing event calendar
  api.py             # endpoints (section 9) in the terminal's web framework, behind the terminal's auth
  store.py           # repository over the terminal's DB (tables in section 10)
```

Keep the `BrokerGateway` abstract interface. Strategies and the execution engine must only talk to that interface, so the tests can inject a fake broker **inside tests only**.

---

## 4. The decision pipeline (authoritative behaviour)

```
IBKR + existing engines ──► DataHub (MarketState; each input: available / as_of / source / note)
        ──► MarketRegimeEngine (24 dims → observed regime → confidence → hysteresis → confirmed regime; logged)
        ──► for each of 14 strategies (RPS Auto Selector last, it consumes peers):
               mode OFF? → skip (log DISABLED)
               IBKR disconnected? → not evaluated
               regime fit UNSUITABLE? → stop (log UNSUITABLE)
               required inputs missing? → stop (log UNAVAILABLE), except Fixed-Weight Rebalance
               strategy.evaluate → signal checks + opportunities (each with its own enforced checks)
               RiskManager R0–R8 per opportunity
               stage_of → stage + blockers; log every decision
        ──► rank execution-eligible candidates (regime-fit score, then net EV / max loss)
        ──► ExecutionEngine (only if no entry gate is closed): at most 1 new entry per cycle
        ──► reconcile orders/fills; manage open positions; automatic exits
```

### 4.1 Stages (`STAGES` list, in order)
`UNSUITABLE → NO_SIGNAL → REJECTED → AWAITING_DATA → VALIDATED → APPROVED_FOR_REVIEW → EXECUTION_ELIGIBLE`

The UI shows the progression as **Suitable → Signal → Validated → Approved for review → Execution eligible**, with the stopping point in red.

`stage_of(opp, fit, risk_checks, strat_mode, exec_gates)`:
1. Own checks REJECTED → `REJECTED` (blockers = the enforced failed checks).
2. Own checks awaiting → `AWAITING_DATA`.
3. Risk R0–R8 rejected or awaiting → `VALIDATED`, shown as "Validated (risk blocked)", with blockers prefixed "Risk:" or "Risk input missing:".
4. Otherwise, collect blockers: fit ≠ SUITABLE ("auto-execution needs SUITABLE"); strategy mode ≠ AUTO; any closed entry gate.
5. No blockers → `EXECUTION_ELIGIBLE`. Otherwise `APPROVED_FOR_REVIEW`.

A **CONDITIONAL** fit can never be auto-executed. **There is no manual Approve button.** "Approved for review" is informational. The manual Review/Handoff step from the old board is replaced by automatic execution.

### 4.2 Check results
Each check carries: `rule_id`, `label`, `group`, `observed`, `threshold`, `comparator`, `status` (PASS / FAIL / UNAVAILABLE), `mode` (ENFORCED / SHADOW / RETIRED / INFO), `source`, `value_status` and `detail`.

- Only ENFORCED checks block.
- SHADOW checks are shown as "shadow flags".
- **Rollout stage 0–3** decides ENFORCED / SHADOW / RETIRED per parameter (`phase`, `retire_at_stage`), exactly as on the old board. Default stage: 1.

### 4.3 Parameter registry
Port `DEFAULT_REGISTRY` verbatim. Every parameter keeps:
- `value`, `unit`
- `status`: EXISTING_CONFIG, PROPOSAL_FIXED, PROPOSED_TEST_VALUE, IMPLEMENTATION_DEFAULT, DESK_SETTING or UNDEFINED
- `source`, `phase`, `retire_at_stage`, `test_values`, `options`

The UI shows status and source next to every parameter. Desk-owned values are loaded from a desk settings JSON (`{"param.path": value}`), are marked DESK_SETTING, and show the settings file name as their source. Policy changes bump `config.version` (currently `ffe-config-2.0.0`).

Key values (the reference file is the source of truth; this list is for orientation):

| Area | Values |
|---|---|
| Capital policy | policy capital ₹6,00,000 (budget = **min(IBKR NLV, ₹6 lakh)**); max 3 positions; 1 lot per position; **defined-risk only**; close expiring positions by **15:00 on the session before expiry**; max loss per position 6% of budget; combined 20%; one-sided 18%; margin use ≤ 40% of NLV; daily loss limit 3% |
| Data | quote age ≤ 300 s at evaluation, ≤ **15 s at submit**; bid-ask ≤ 4% of mid at evaluation, ≤ **5% at submit**; legs quoted within **15 s** of each other; delayed or frozen data (`market_data_type ≠ 1`) blocks execution |
| Market | NSE, INR, Asia/Kolkata; open 09:15; close 15:30; holidays 2026-11-10 and 2026-11-24, merged with IBKR trading hours; ≈2 Y daily history; daily bar ≤ 1 session stale |
| Execution | mode DISABLED by default; 5-minute entry cycle; 60 s monitoring; 1 new entry per cycle; order timeout 60 s; natural limit price; entry window ends **14:30** |
| Regime engine | ADX 14 (strong ≥ 25, none < 18); SMA 20/50; Donchian 20; vol percentile window 252 (high ≥ 0.8, low ≤ 0.2, extreme ≥ 0.9); Bollinger 20 (squeeze ≤ 0.2 pct); efficiency ratio 10 (range ≤ 0.3); RSI 14; ≥ 60 sessions of history; **2 confirmations**; min confidence 0.55; shock > 1.5 ATR; two-session trend threshold 1.25 ATR |
| Old-board structures | target delta 0.20, width 100, 21-strike universe, horizon-scaled strikes at stage 3 (k = 1.0, widths 100/150/200), DTE 1–45 existing / spreads ≥ 2 / IC ≥ 3 / cap 12, breach caps (spread 0.5; IC per-side 0.5, two-sided touch 0.75 / ITM 0.40; existing 0.80 retired at stage 2), POP floors (spread 0.55, IC 0.45), TQS floor 45, credit/width (spread 0.08, IC 0.25), credit/cost ≥ 2, net EV ≥ 0, decision times 09:45 / 11:30 / 13:30 |
| Profiles (existing `risk_profile_presets.json`) | CONSERVATIVE RPS 41 / IV 30 / TQS 39; NEUTRAL 38 / 25 / 37; AGGRESSIVE 35 / 20 / 35. Strategy profiles: RPS selector, PCS and CCS AGGRESSIVE; IC CONSERVATIVE |
| Costs | per-leg statutory: brokerage ₹20 per order, STT 0.15% on sell premium, exchange 0.03503%, SEBI 1e-6, stamp 0.003% on buys, GST 18%; observed cost per fill ₹38.42; exit costs included. Futures and equity rates as in the registry |
| Probability | r = 6.8%, q = 1.2%; flat ATM IV; 10,000 seeded paths; 75 steps per trading day; seed 20261115; breach measure "touch" |

Values marked `UNDEFINED` in the registry stay undefined and their rules report UNAVAILABLE or SHADOW: `regime.iv_jump_threshold`, `regime.iv_rv_min_ratio`, `regime.range_spread_fallback`, `strikes.oi_wall_rule`, `economics.ic_min_side_credit_share`, `economics.min_net_ev_to_max_loss`, `exit_plan.emergency_rule` and `fixed_weight_rebalance.target_weights`. **Do not invent values for them.**

---

## 5. Market Regime Engine (`MarketRegimeEngine.assess`)

### 5.1 Data preconditions
The result is **UNCERTAIN, applied immediately** with the reason (`data_uncertain = true`) if any of these hold:
- IBKR is not connected
- there is no live index price
- there are fewer than 60 completed daily sessions
- daily history ends before the previous trading session

### 5.2 The 24 dimensions
Each dimension reports `value`, `reading`, `available` and `note`. An unavailable dimension is shown as UNAVAILABLE and is **never estimated**.

| # | Dimension | Reading |
|---|---|---|
| 1 | `trend_sma` = (SMA20 − SMA50) / ATR | UP / DOWN |
| 2 | `sma20_slope_atr` (SMA20 now vs 5 sessions ago) / ATR | UP / DOWN |
| 3 | `adx` (14) | STRONG ≥ 25 / WEAK / NONE < 18 |
| 4 | `di_direction` (+DI − −DI) | UP / DOWN |
| 5 | `two_session_move_atr` = (spot − close[−2]) / ATR (old board's Q3 rule) | UP ≥ 1.25 / DOWN ≤ −1.25 / FLAT |
| 6 | `atr_pct_percentile` (ATR% over 252 sessions) | HIGH ≥ 0.8 / LOW ≤ 0.2 / NORMAL |
| 7 | `atr_expanding` (ATR > 1.05 × ATR 5 sessions ago) | EXPANDING / STABLE-CONTRACTING |
| 8 | `realised_vol_20d` | annualised |
| 9 | `momentum_roc20` | UP / DOWN |
| 10 | `rsi14` | OVERBOUGHT ≥ 70 / OVERSOLD ≤ 30 / NEUTRAL |
| 11 | `efficiency_ratio` (10) | RANGE ≤ 0.3 / DIRECTIONAL |
| 12 | `donchian_position` (20) | ABOVE / BELOW / INSIDE |
| 13 | `bollinger_width_pct` | SQUEEZE ≤ 0.2 / NORMAL |
| 14 | `shock_gap_atr` = abs(today's open − last close) / ATR | SHOCK > 1.5 / NORMAL |
| 15 | `shock_range_atr` = today's range / ATR | SHOCK > 1.5 / NORMAL (unavailable before the first 5-minute bar) |
| 16 | `intraday_vs_vwap_proxy` (spot vs mean of today's 5-minute closes; index bars have no volume) | ABOVE / BELOW |
| 17 | `atm_iv_front` | front-expiry ATM IV |
| 18 | `iv_to_rv` = front ATM IV / RV20 | RICH > 1.1 / CHEAP-FAIR |
| 19 | `iv_term_front_next` = front IV / next IV | INVERTED if front > next / NORMAL |
| 20 | `iv_percentile_1y` (IBKR IV history) | HIGH ≥ 0.8 / LOW ≤ 0.2 / NORMAL |
| 21 | `liquidity_two_sided_share` (quotes within ±2% of spot) | OK ≥ 0.8 / THIN |
| 22 | `liquidity_median_spread_pct` | near-the-money |
| 23 | `events_today` (event calendar) | EVENT / NONE |
| 24 | `breadth` | **always UNAVAILABLE** (no feed is configured; never estimated) |

### 5.3 Classification (the first rule that fires wins)
Direction votes (5 each way): trend_sma, sma20 slope, DI direction, ROC20, two-session move. Let `nu` be the number of up votes and `nd` the number of down votes.

1. **Shock** (gap or range > 1.5 ATR, or an event today) → `HIGH_VOLATILITY`
2. **Extreme vol** (ATR% percentile ≥ 0.9 **and** expanding) → `HIGH_VOLATILITY`
3. **Breakout** (spot outside the Donchian channel **and** (ADX rising from below 25 vs 5 sessions ago **or** Bollinger squeeze)) → `BREAKOUT_TRANSITION`
4. ADX ≥ 25 **and** (nu ≥ 4 or nd ≥ 4) → `STRONG_UPTREND` / `STRONG_DOWNTREND`
5. **Range** (ADX < 18 **and** ER ≤ 0.3 **and** |two-session move| < 1.25 ATR) → `LOW_VOLATILITY` if the ATR% percentile ≤ 0.2, else `RANGE_BOUND`
6. nu ≥ 3 and nu > nd → `WEAK_UPTREND`
7. nd ≥ 3 and nd > nu → `WEAK_DOWNTREND`
8. else → `UNCERTAIN`

### 5.4 Conflicts and confidence
**Conflicts** (each lowers confidence by 0.10):
- uptrend with RSI overbought; downtrend with RSI oversold
- uptrend below the intraday average; downtrend above it
- range or low-vol with inverted IV term structure
- range or low-vol with spot outside the channel
- thin near-the-money liquidity

**Confidence** is the share of the label's own supporting signals that agree, minus 0.10 per conflict, clamped to 0–1:
- Trend: max(nu, nd) / 5
- Range / low-vol: five range signals (ADX < 18, ER ≤ 0.3, small move, inside the channel, ATR not expanding)
- Breakout: five signals (always true, ADX rising, ATR expanding, squeeze, ≥ 3 votes on the breakout side)
- High-vol: 1.0 for a shock or event, 0.8 for an extreme percentile

Below 0.55, any label except UNCERTAIN and HIGH_VOLATILITY becomes **UNCERTAIN**. The raw label goes into the evidence and the reason into the conflicts.

### 5.5 Hysteresis
A new observed regime replaces the confirmed one only after **2 consecutive observations**. Until then the UI shows "Pending change to …". Data-driven UNCERTAIN applies at once. Every assessment is written to `regime_log` with its full payload, including `legacy_regime`.

The bridge to the old board's whitelist is kept so PCS / CCS / IC run unchanged: STRONG/WEAK UP → UP_TREND; STRONG/WEAK DOWN → DOWN_TREND; RANGE_BOUND and LOW_VOL → RANGE; HIGH_VOL and BREAKOUT → EXPANSION; UNCERTAIN → UNCLASSIFIED.

**The regime never overrides** a strategy's own checks, the risk framework or the policies. Regime fit is the **first filter only**.

---

## 6. Strategy–regime matrix and the 14 strategies

### 6.1 Matrix (`STRATEGY_MATRIX`)
● suitable (eligible for auto-execution) · ○ conditional (can reach "Approved for review" only) · blank: unsuitable

| Strategy | STRONG UP | WEAK UP | STRONG DN | WEAK DN | RANGE | LOW VOL | HIGH VOL | BREAKOUT | UNCERTAIN |
|---|---|---|---|---|---|---|---|---|---|
| RPS Options Auto Selector | ● | ● | ● | ● | ● | ● | | | |
| Put Credit Spread | ● | ● | | | ○ | ○ | | | |
| Call Credit Spread | | | ● | ● | ○ | ○ | | | |
| Delta Put Credit Spread | ● | ● | | | ○ | | | | |
| Iron Condor | | | | | ● | ● | | | |
| Iron Butterfly | | | | | ● | ● | | | |
| Cash-Secured Put | ● | ● | | | ○ | | | | |
| Calendar Call | | ● | | | ● | ● | | | |
| Long ATM Straddle | | | | | ○ | ● | | ● | |
| Donchian Breakout | ● | ○ | ● | ○ | | | | ● | |
| SMA Crossover | ● | ● | ● | ● | | | | ○ | |
| RSI Mean Reversion | | ● | | ● | ● | ○ | | | |
| Volatility-Target Momentum | ● | ● | ● | ● | | | ○ | ○ | |
| Fixed-Weight Rebalance | ● all regimes | | | | | | | | |

Each matrix entry also carries `supports`, `invalidates`, `risk` and `data` (required inputs). All of them are shown in the Strategy Library.

### 6.2 Families
- **Premium selling:** RPS Auto Selector, PCS, CCS, Delta PCS, Iron Condor, Iron Butterfly, Cash-Secured Put
- **Time spread:** Calendar Call
- **Long volatility:** Long ATM Straddle
- **Futures signal:** Donchian, SMA Crossover, RSI Mean Reversion, Vol-Target Momentum
- **Allocation:** Fixed-Weight Rebalance

### 6.3 Strategy logic (port exactly; the class docstrings are shown in the UI as "logic")

| Strategy | Entry logic | Key checks | Exits |
|---|---|---|---|
| **Put / Call Credit Spread, Iron Condor** (`LegacyBoardStrategy`) | The old board's pipeline, unchanged: `market_checks → evaluate_structures → legacy_generate_candidates → candidate_status → legacy_rank`. \|Δ\| 0.20 short with a 100-pt wing (stage < 3) or horizon-scaled strikes (stage 3); IC built with both sides together | Every old-board rule: D\* freshness, anchor, state machine, profile gates, regime alignment (whitelist), K1 strike universe, T\* DTE, B\* breach caps, P\* POP floor, Q1 shock/event, TQS, E\* net EV / loss budget / credit floors | Credit exits: loss limit at cost-to-close ≥ 2× credit; profit target at cost ≤ 40% of credit (60% target); time exit; thesis break |
| **Delta Put Credit Spread** | Short put at live IBKR \|Δ\| 0.30 ± 0.05, long put at \|Δ\| 0.10, expiry 2–12 trading days | DLT1 delta band; T0/T1/T2 DTE; D7 leg skew ≤ 15 s; E0 credit > 0; B1 short-side breach ≤ 0.5; E1 net EV ≥ 0; E2 max loss ≤ budget; E4 credit/cost ≥ 2; E3 credit/width ≥ 0.20; P3 POP ≥ 0.55 | Credit exits (2× credit, 60%, before expiry, thesis break) |
| **Iron Butterfly** | Short ATM call + put at the strike nearest spot; wings = max(100, ceil(1.0 × ATR × √DTE / step) × step); DTE 3–12 | E0; B0 breach cap **not applied** (INFO); E1/E2/E4; E3 credit/width ≥ 0.35; P3 POP ≥ 0.10; breakevens = centre ± credit | Profit 25%; loss 50% of max loss; before expiry; thesis break |
| **Calendar Call** | Sell the nearest call expiry (≥ 2 trading DTE), buy the next expiry at the same strike (ATM; one strike above in WEAK_UPTREND). Sent as **one combo** (no legging) | CAL1 front IV / back IV ≥ 1.0; D7; E0 debit > 0; EV / POP integrate the BS back-leg value minus front intrinsic over the settlement distribution; P3 POP ≥ 0.35 | +30% of debit; −50% of debit; 15:00 on the session before front expiry; thesis break |
| **Long ATM Straddle** | Buy ATM call + put, 3–12 trading DTE | STR1 ATM IV / RV20 ≤ 1.10 (rich IV is rejected, never assumed favourable); E1 net EV ≥ 0; E2 | +50% / −40% of debit; exit 2 sessions before expiry; thesis break |
| **Cash-Secured Put** | Sell the put at live \|Δ\| 0.20, 2–12 DTE; cash = strike × lot | CSP1 AvailableFunds ≥ cash; P3 POP ≥ 0.55; **open-ended → rejected by R1 under the defined-risk-only policy (expected; still shown in full)** | Credit exits |
| **Donchian Breakout** | Futures. Close beyond the prior 20-session channel by ≥ 0.25 ATR, ADX rising | FD1 futures history current; DC1; DC2; D5a/D5b future quote; E2 loss at stop ≤ budget | False breakout (back inside within 2 sessions); 10-session opposite channel; 2-ATR stop; roll; time exit |
| **SMA Crossover** | Futures. 20/50 cross held 2 closes; ≥ 0.25 ATR separation; with the 200-session trend; no exit in the last 5 sessions | SM1–SM4 | Reverse cross; 2.5-ATR stop; roll |
| **RSI Mean Reversion** | Futures. RSI(14) < 30 on the prior close and turning up, close > prior close, above SMA200 (short is the mirror at > 70) | RS1–RS3 | RSI back to 50; 5-session time stop; 2-ATR stop; roll |
| **Vol-Target Momentum** | Futures. Momentum = return over 126 sessions skipping the latest 21; lots = floor(0.15 / RV20 × budget × 1.0 / (price × mult)), capped at 1 lot | VT1–VT3 (size ≥ 1 lot); **expected: cannot size 1 NIFTY lot at ₹6 lakh** | Momentum flip; 3-ATR stop; roll |
| **Fixed-Weight Rebalance** | NSE cash. Target weights (desk setting; none by default → NOT_CONFIGURED); drift band 5 pts; min trade ₹10,000; max single weight 40% | FW0–FW6 | n/a |
| **RPS Options Auto Selector** | Evaluated **last**, from the peers' candidates (PCS, CCS, IC, IB, Calendar): (1) RPS ≥ profile floor (ENFORCED below stage 2, RETIRED from stage 2) and IV score ≥ threshold; (2) only SUITABLE fits; (3) the candidate's own rules ELIGIBLE; (4) TQS band: < 50 no trade, 50–70 watch, ≥ 70 full (and ≥ profile TQS); (5) IV percentile ≥ 60% prefers condors and butterflies; (6) highest net EV / max loss wins. The explanation names every alternative and why it lost | P1, P2, AS1, AS2 + the chosen candidate's checks | Credit or debit exits by the sign of the entry |

**Shared option checks:** per-leg checks (`leg_checks`), T0 DTE ≥ existing min, T1 structure min, T2 DTE ≤ cap, D7 leg skew ≤ 15 s.
**Shared economics:** E1 net EV after real round-trip costs ≥ 0; E2 max loss ≤ 6% × budget; E4 credit / round-trip cost ≥ 2; E3 credit / width floor; P3 POP floor.
**Lot size and strike step** come from IBKR contract details (multiplier, or size increment), never hard-coded (see Q1).

**Exit management (`manage_credit_position` / `manage_debit_position` / `FuturesStrategy.manage`)** runs every 60 s on fresh marks:
- **Credit:** loss limit (credit multiple, or % of max loss) → profit target → time exit (`_expiry_exit_due`) → thesis break (`_regime_invalidation`: confirmed regime UNSUITABLE, never on data-UNCERTAIN)
- **Debit:** profit target → loss limit → time exit (with optional sessions-before) → thesis break
- **Futures:** stop → strategy exit signal → roll when the front month changes → time exit

### 6.4 Expected outcomes under the Phase-1 policy (these are not defects)
- Futures strategies and the cash-secured put are rejected by R1, "defined-risk only".
- Vol-Target Momentum cannot size 1 lot at ₹6 lakh.
- Fixed-Weight Rebalance stays NOT_CONFIGURED until target weights are set.
- Option strategies show "Awaiting data" until the existing RPS / IV score / TQS source is connected.

---

## 7. Quant and execution review: verify, fix clear bugs, flag the rest

Treat each item below as a hypothesis from reading the reference code. **Verify it against the reference file and against the live engine's real behaviour.**

- If it is a clear bug, fix it and record the fix in `QUANT_CHANGES.md` (location, before, after, why, test).
- If it is a policy or semantics question, **do not change it**. List it in `QUANT_CHANGES.md` under "Open for desk decision" and surface it to the user.

**Data and inputs**
- **Q1 Lot size.** The registry has `lot_size = 65` (EXISTING_CONFIG). `run_legacy_board` overwrites it from IBKR (`multiplier`, or `size_increment`) and **mutates the shared registry** in place. Make the lot size per-run and IBKR-derived. If IBKR returns nothing, every option strategy is AWAITING_DATA. **Never fall back to 65.** Check against the live engine and NSE's current NIFTY lot size.
- **Q2 Units.** `order_units()` assumes multiplier > 1 means the quantity is in lots, else units × size increment. Confirm with how the live engine actually sends NSE option quantities.
- **Q3 IV scale.** `atm_iv` (IBKR model IV) and `realised_vol` (annualised decimal) must be on the same scale for IV/RV, STR1 and the straddle check. Verify the IBKR adapter returns decimals (0.12, not 12).
- **Q4 Strike universe.** `DataHub._strikes_needed` fetches ±8% of spot over the first 4 expiries. Confirm it covers the IB wings and the old board's 21-strike universe without rate-limit problems.

**Regime**
- **Q5 Hysteresis counts evaluations, not time.** Manual "Evaluate now" also writes to `regime_log`, so two quick clicks can confirm a regime change. **Fix:** only scheduled cycles at least `entry_cycle_minutes` apart (or a distinct-cycle flag) count toward confirmation. Manual evaluations are logged but marked `manual` and do not advance hysteresis.
- **Q6 Long ATM Straddle.** WEAK_UP and WEAK_DOWN are listed in neither its suitable nor its unsuitable list, so they fall through to UNSUITABLE. That is probably intended. Flag it for the desk.

**Strategies**
- **Q7 RPS selector coupling.** The selector only sees peers that were evaluated. If PCS, CCS, IC, IB or Calendar is set to **OFF**, its candidates silently vanish from the selector's pool. **Fix:** peers are always evaluated for the selector's benefit, but only executed according to their own mode. Show this in the UI.
- **Q8 Duplicate exposure.** The selector clones a peer candidate. If both the selector and that peer are on AUTO, the same legs can be queued twice. R7 only checks *open* positions, and the order ref differs by strategy prefix. **Fix:** de-duplicate the execution queue by leg set within a cycle, and make R7 also consider candidates already submitted this cycle. Precedence (selector vs peer) is a desk decision: flag it.
- **Q9 Credit loss limit semantics.** `cost_to_close ≥ 2 × credit` means a loss of 1× credit. The registry text says "2x-credit loss limit", which some desks read as *loss* = 2× credit (cost ≥ 3× credit). Match the live engine's existing rule. If it differs, flag it; do not guess.
- **Q10 Fixed-Weight Rebalance.** Each symbol trade becomes a "position" that `manage()` never closes, so R3 ("instance flat") blocks every following trade forever. Rebalance positions should close (or be marked complete) once filled. It is also R1-rejected today. Fix the state handling and flag the policy.

**Risk**
- **Q11 Daily loss limit is realised P&L only** (`day_pnl` sums `realised_pnl` of positions closed today). Open-position MTM is ignored in R6 and in the entry gate. **Fix:** realised + unrealised (from fresh marks). Mark it SHADOW if the desk wants to review first.
- **Q12 One-sided limit (R5)** only counts positions tagged LONG or SHORT. Iron condors and butterflies (NEUTRAL) contribute nothing, even though each side has one-sided risk. Flag for the desk. Do not change it silently.

**Execution**
- **Q13 Exits stop when the mode is DISABLED.** `manage()` logs `EXIT_DUE_NOT_SENT` and does not exit positions opened under PAPER or LIVE. The vision board says the kill switch stops entries **while exits continue**. **Fix:** exits for engine-opened positions continue in the mode they were opened in, unless the user explicitly chooses "pause exits" (a separate, confirmed control). Raise a red alert whenever an exit is due and not sent.
- **Q14 Combo pricing sign.** `_spec` sends every multi-leg order as BAG action BUY with limit = −net (negative for a credit). Verify this against how the live engine's working combo orders are built (leg actions and ratios, sign). Verify that NSE accepts BAG for index options at all; if it does not, the live engine's method is the reference.
- **Q15 Stale quotes block time exits.** If quotes are stale at the 15:00 pre-expiry cut-off, `manage` returns early and the mandatory time exit never fires. **Fix:** a due time exit retries on every monitor tick, and after N ticks raises a red alert ("Time exit due, no fresh quotes"). `exit_plan.emergency_rule` stays UNDEFINED, so do **not** auto-flatten on stale data without the desk's rule.
- **Q16 Exit order chasing.** Exits use a natural limit with a 60 s timeout, then cancel and revert to OPEN, and the next tick retries. Confirm this converges near the close and before expiry, and match the live engine's exit routine.
- **Q17 Futures P&L when multiplier == 1.** In `_on_fill`, the quantity is dropped (`p["quantity"] if mult > 1 else 1`), so P&L is understated. **Fix:** P&L = price diff × units actually filled.
- **Q18 Partial exit fills.** A partially filled exit marks the position PARTIALLY_CLOSED with P&L on the *full* quantity. The remaining legs are then never managed, because `manage` only reads `status='OPEN'`. **Fix:** split the position, keep the remainder OPEN and managed, and book P&L on the filled quantity only.
- **Q19 Time source in monitoring.** The 60 s monitor reuses `last_ms` (up to 5 minutes old), including `as_of` for time exits. Use the current IST time for time-based exits.

For every fix, add a unit test that fails before and passes after.

---

## 8. Execution engine (port, then wire to the existing order router)

### 8.1 Modes
- **DISABLED** (default). Nothing is sent. With Q13 fixed, exits still run for open engine positions.
- **PAPER**: needs a `DU…` account, a paper port or session, and read-only API off.
- **LIVE**: all of the following must hold:
  - mode LIVE requested
  - `FINFLOCK_ALLOW_LIVE=YES` (or the terminal's equivalent admin flag)
  - `paper_lifecycle_verified` recorded
  - a non-`DU` account
  - read-only off

  If the requested mode cannot activate, an **amber banner lists why**. An env var overrides the UI setting, and the UI shows both the "requested" and the "effective" mode. PAPER results are labelled PAPER everywhere and are never presented as live verification.

### 8.2 Entry gates (any one closes all new entries; each is shown in the UI)
- execution DISABLED (with reasons)
- kill switch ON
- IBKR disconnected
- market data not live
- market closed (IST calendar + IBKR hours)
- after the 14:30 entry cut-off
- any order in UNCERTAIN state
- daily loss limit reached

### 8.3 Before every order
1. Idempotent ref `FF-<strategy[:10]>-<YYYYMMDD>-<sha256(con_id:side legs)[:10]>`. Refuse it if the ref exists today, if any `FF-<strategy>` order is working at IBKR, or if the strategy is not flat.
2. **Re-quote every leg**: two-sided, ≤ 15 s old, spread ≤ 5% of mid, every leg re-quoted.
3. Refuse if the executable net is **worse than the evaluated** net.
4. IBKR **what-if**: the margin change must be returned, be ≤ AvailableFunds, and InitMargin + change must be ≤ 40% of NLV.
5. Send **one** combo limit order (multi-leg) or a single-leg limit. Record the order row (SUBMITTING) and a PENDING_ENTRY position, then place it.
6. If submission raises an error, mark the order **UNCERTAIN**. This blocks new entries until it is reconciled.

### 8.4 After submission (`reconcile`, every cycle and every monitor tick)
- Track Filled, Partial, Cancelled, ApiCancelled and Inactive (rejected).
- Cancel the unfilled remainder after 60 s.
- An UNCERTAIN order not found at IBKR, in either orders or executions, after 3× the timeout becomes NOT_SUBMITTED, and its pending position is discarded.
- Executions are stored in `fills` with commission.
- On an entry fill: the position goes OPEN with the actual fill net. On an exit fill: CLOSED with realised P&L net of commissions (see Q17 and Q18).

### 8.5 Controls
- Kill switch (stops new entries only).
- Per-strategy **OFF / SHADOW / AUTO**. Default SHADOW, meaning evaluated and logged, never executed.
- **Cancel all working engine orders.**
- **Emergency flatten.** Requires typing `FLATTEN`. Cancels all orders, closes every open **engine** position and turns the kill switch on.
- Rollout stage 0–3 and a scheduler on/off switch.

All control actions require the terminal's auth (an admin or trader role) and are written to the decision log with the user's name.

### 8.6 Verification commands
Keep these as CLI or management commands:
- `list-strategies` prints 14 lines: family, instrument, risk type.
- `check-ibkr` shows connected, account, spot, lot from contract details, quote count, and every input with available or reason.
- `evaluate-once` runs one evaluation, prints stages and never places orders.
- `verify-paper` places one non-marketable 1-unit far-OTM put buy at ₹0.05 on a `DU` account, confirms the acknowledgement, cancels it, confirms the cancel and records `paper_lifecycle_verified`. It refuses on any non-`DU` account.

---

## 9. API (expose through the terminal's framework and auth)

Read:
- `GET status`: engine version, IBKR status, effective / requested mode plus problems, kill switch, entry gates, scheduler (running, last cycle, last monitor, last error), paper verification, last run, rollout stage, sources configured, data policy
- `GET regime`: current assessment, last 200 history rows, transitions, matrix
- `GET strategies`: families, and per strategy: describe, mode, last fit / signal / explanation / missing inputs, best stage, signal checks, last 20 positions
- `GET opportunities`: run id, as-of, all opportunities, execution queue, entry gates
- `GET execution`: orders (200), decisions (400), fills (200)
- `GET portfolio`: account, broker positions (all, including ones opened elsewhere), engine positions with mode, performance by strategy and mode
- `GET config`: version, rollout stage, all parameters with status and source, profiles
- `GET run`: the latest full payload

Control (POST, authorised, audited):
- `evaluate`, `cycle`, `ibkr/connect`
- `control/kill-switch`, `control/strategy` (`{id, mode}`), `control/execution-mode`, `control/rollout-stage`
- `control/cancel-all`, `control/flatten` (`{"confirm":"FLATTEN"}`), `control/scheduler`

Use a prefix such as `/api/strategy-engine/…` so nothing collides with existing routes.

---

## 10. Persistence (the terminal's DB, through migrations)

Tables, matching the reference `SCHEMA`; prefix them, e.g. `se_`:
- `settings`
- `regime_log`
- `evaluation_runs` (keep the latest 500)
- `decisions`
- `orders`
- `fills`
- `positions`

Store timestamps in IST ISO format, or UTC with explicit conversion, but be consistent. `day_pnl` currently relies on a `LIKE 'YYYY-MM-DD%'` IST prefix. Add indexes on `decisions(run_id)`, `orders(status)` and `positions(status, strategy)`. Back up these tables daily with the terminal's backup job.

---

## 11. Tests

### 11.1 Port the 50 reference tests
They are described in the reference README §12 but were **not shipped**, so rewrite them. They cover:
- the registry and the no-sample-data guard
- the regime classes, missing and stale data, and hysteresis
- board regression
- every strategy's logic
- the RPS selector
- the execution lifecycle: disabled, automatic submit and fill, duplicates, uncertain state, rejection, partial fill and timeout, kill switch, live refused, disconnected, exits, flatten
- the API empty state

Use an in-memory `FakeBroker` that implements `BrokerGateway`, **inside the test directory only**.

### 11.2 Regression
For identical inputs, the new engine's PCS / CCS / IC decisions equal the old board's. The only allowed difference is the session close from 2026-08-03.

### 11.3 No-simulation guard (CI)
A test fails the build if runtime code:
- imports anything from the tests or fixtures directory
- contains random or fake market data generators, or "demo", "mock" or "sample" data paths
- contains a hard-coded spot, IV or lot fallback
- serves non-empty panels when the broker is disconnected

### 11.4 Q-item tests
One test per fix in §7.

### 11.5 UI
- **Disconnected state:** red "IBKR is not connected" banner with the last error; regime UNCERTAIN; empty panels; execution DISABLED; every gate closed.
- **Connected (paper) smoke test:** every tab renders real data.

---

## 12. Frontend: the Strategy Engine screen

Build it with the terminal's own components and theme. The reference is a white-and-blue workspace; match the terminal's existing look. **Every number displayed comes from the API. No placeholders that look like data.** Loading, empty and unavailable states are explicit.

### 12.1 Top bar (always visible)
- IBKR chip: connected, account, PAPER/LIVE
- Effective execution mode chip
- Kill switch chip
- Time of the last evaluation
- **Connect IBKR** and **Evaluate now** buttons
- Alert area:
  - red: IBKR down, with the last error
  - amber: requested mode not active, with reasons
  - red: exit due but not sent (Q13 / Q15)

### 12.2 Tabs (7)

**A · Market Overview (the regime is central)**
1. Confirmed regime as a large label, with a confidence bar and the volatility state. A "Pending change to X (1/2)" note when one applies.
2. Evidence (the exact measurements) and conflicts (each one lowers confidence). Below minimum confidence, the regime shows UNCERTAIN.
3. Data connection and freshness: every input (IBKR connection, index quote, daily bars, 5-minute bars, IV history, account, positions, open orders, front future, futures daily, option chain, option quotes and greeks, event calendar, existing engine RPS / IV score) with source and timestamp. A red dot means unavailable, with the reason.
4. Relevant strategies: only SUITABLE or CONDITIONAL fits, with a badge and a one-line explanation. Clicking one opens it in the Strategy Library.
5. Opportunity landscape: the count per stage in the latest run.
6. Entry gates: everything currently stopping new entries.

**B · Strategy Library (14 strategies, 5 families)**
- **Left:** strategies grouped by family, with regime fit, instrument, risk type (defined or open-ended), mode and best stage reached.
- **Right**, for the selected strategy:
  - logic (the docstring)
  - suitable / conditional / unsuitable regimes
  - what supports and what invalidates entry
  - risk and data required
  - **parameters, each with value, status and source**
  - signal checks
  - latest explanation, missing inputs and recent positions
- **Mode selector OFF / SHADOW / AUTO**, authorised and audited.
- Policy-blocked strategies are still listed and show why they stop.

**C · Regime Analysis**
- Every dimension (24) with value, reading and availability. UNAVAILABLE is shown as such, never estimated.
- Confirmed-regime timeline, recorded transitions with timestamps, and the hysteresis rule.
- **Regime × strategy matrix** (●/○/·) with the current regime's column outlined.

**D · Opportunities**
- Table columns: stage, strategy and instrument, regime fit, net EV after costs, max loss, POP, capital, data freshness, and the reason it stopped.
- Filter by stage, search, and tick up to 3 rows to compare.
- **Candidate drawer:**
  1. Stage bar with the stopping point in red
  2. "Stops here because" in plain language
  3. Key numbers: entry net per unit, max loss, net EV, POP, breach probability, capital
  4. Legs: side, contract, bid, ask, delta, quote age (≤ 15 s apart)
  5. Exit plan the engine will follow
  6. Checks, grouped: failed (enforced), awaiting data, portfolio risk R0–R8, shadow flags, passed. Each shows observed vs threshold, mode, value status and source.
  7. Ranking reason: net EV per rupee of max loss, applied only after the hard checks. Futures and allocation candidates have no model EV and are ordered by regime fit only.

**E · Compare (2–3 candidates side by side)**
Rows: stage, strategy, instrument, regime fit, net EV, max loss, EV per ₹ at risk, POP, capital required, defined risk, failed checks, risk blockers, and what blocks it. Hard checks decide first; ranking only orders the candidates that passed. Includes a "Clear selection" control.

**F · Execution & Decisions (automatic, visible, stoppable)**
- **Automatic execution panel:** effective mode, requested mode, paper lifecycle verified; kill switch button; mode selector + "Request mode"; Cancel all working orders; Emergency flatten (type FLATTEN); entry gates; admin token or role notice.
- **Orders:** time, ref, purpose (ENTRY/EXIT), mode (PAPER/LIVE badge), status, limit, filled.
- **Fills:** time, ref, symbol, side, quantity, price, commission.
- **Decision log:** time, strategy, stage, outcome, reason, covering every step (regime, suitability, signal, checks, risk, submission, fill, exit), with an outcome filter.
- A short "How automatic execution behaves" explainer (the table on vision board page 7).

**G · Portfolio & History**
- IBKR account summary.
- Engine positions, labelled PAPER/LIVE, with status, legs, entry, max loss and realised P&L.
- **All broker positions**, including ones opened elsewhere.
- Closed-trade results by strategy and mode: trades, wins, net P&L. Backtest results are **not** mixed in.

---

## 13. Feature checklist (all must be ticked before "done")

**Removal**
- [ ] Old Strategy Selection board fully removed (frontend, backend, DB, jobs, config, tests); `REMOVAL_REPORT.md` written
- [ ] Old PCS / CCS / IC logic preserved inside the new module; regression test passes

**Integration**
- [ ] "Strategy Engine" in the TRADING side menu; deep-linkable tabs and compare
- [ ] Uses the existing IBKR connection, market data, order router, auth, DB, scheduler; no second IBKR client
- [ ] Existing RPS / IV score / TQS and event calendar wired (in-process or HTTP)
- [ ] Desk settings file supported (DESK_SETTING status)

**Regime**
- [ ] 24 dimensions; breadth always UNAVAILABLE
- [ ] 9 regime labels; classification order; confidence; conflicts; min confidence → UNCERTAIN
- [ ] Hysteresis (2 confirmations, scheduled cycles only, Q5); data-UNCERTAIN immediate; `regime_log`
- [ ] Legacy regime bridge to the old board's whitelist

**Strategies**
- [ ] All 14 strategies with their exact entry logic, checks, parameters (status and source) and exits
- [ ] Strategy–regime matrix with supports / invalidates / risk / data
- [ ] OFF / SHADOW / AUTO per strategy (default SHADOW)
- [ ] RPS selector evaluated last; TQS bands; IV-percentile routing; explanation of alternatives

**Risk and policy**
- [ ] R0–R8; policies (₹6 L budget, 3 positions, 1 lot, defined-risk only, 15:00 pre-expiry close, 6% / 20% / 18% / 40% / 3%)
- [ ] Rollout stage 0–3 → ENFORCED / SHADOW / RETIRED
- [ ] Data integrity: IBKR lot and strike step, 15 s leg skew, freshness, delayed-data block, holidays + IBKR hours, 15:30 close

**Execution**
- [ ] DISABLED / PAPER / LIVE with every LIVE gate; amber banner for an inactive requested mode
- [ ] Entry gates; 1 entry per cycle; 14:30 cut-off
- [ ] Idempotent refs; duplicate refusal; re-quote; price-worse refusal; what-if margin; combo order; UNCERTAIN handling
- [ ] Reconcile: fills, partials, rejections, cancels, 60 s timeout, NOT_SUBMITTED
- [ ] Automatic exits: loss limit, profit target, time exit, thesis break, stops, channel / reverse-cross / RSI / momentum exits, false breakout, futures roll
- [ ] Kill switch, cancel-all, flatten (FLATTEN), scheduler control; all audited
- [ ] `list-strategies`, `check-ibkr`, `evaluate-once`, `verify-paper`

**UI**
- [ ] Top bar + 7 tabs + candidate drawer + compare, exactly as in §12
- [ ] Disconnected state: red banner, empty panels, UNCERTAIN, DISABLED, gates closed

**Quality**
- [ ] §7 items resolved or flagged; `QUANT_CHANGES.md` written
- [ ] 50 ported tests + regression + Q-item tests + no-simulation guard pass
- [ ] `INTEGRATION_NOTES.md`, operator README section (env vars and settings, verification steps, troubleshooting, rollback)

---

## 14. Rollout (do not skip steps)

| # | Step | Done when |
|---|---|---|
| 1 | Connect to the existing IBKR session (paper) | `check-ibkr`: connected, spot, lot from contract details, quotes and account available |
| 2 | Connect the existing scores and event calendar | Inputs panel shows "Existing engine RPS / IV score" and "Event calendar" with fresh timestamps |
| 3 | SHADOW for several sessions | Regime readings and candidate stages match the desk's own reading |
| 4 | Paper order routing | `verify-paper` acknowledges and cancels one non-marketable order and records the verification |
| 5 | Paper autonomous lifecycle | One strategy on AUTO in PAPER: entry → fill → automatic exit, matching the TWS Orders / Trades / Portfolio windows (combo legs, quantity units, credit sign) |
| 6 | Live | Only after step 5 has been reviewed by the user: LIVE + allow-live flag on the live account, starting with **one** strategy on AUTO |

Claude Code completes the build and steps 1–3 tooling. **Steps 4–6 are run by the user on the desk.** Claude Code does not switch on PAPER auto-trading or LIVE by itself.

---

## 15. Questions to ask the user before or while building

1. Confirm the menu label "Strategy Engine" and its position (in place of the old Strategy Selection).
2. Old board tables: OK to export, then drop?
3. Q8: when both the RPS selector and a peer strategy want the same trade, which takes precedence?
4. Q9: the exact credit loss-limit rule used by the live engine today.
5. Q11 / Q12: include unrealised MTM in the daily loss limit, and count neutral structures in the one-sided limit?
6. Q13: confirm that exits must continue when the mode is set to DISABLED, with a separate, confirmed "pause exits" control.
7. Fixed-Weight Rebalance target portfolio: provide one, or leave it NOT_CONFIGURED?
8. Which roles may use the kill switch, the mode change and flatten?

---

## 16. Deliverables
- The new feature: backend package, frontend screen, migrations, jobs, API, CLI commands.
- Old board removed, with `REMOVAL_REPORT.md`.
- `docs/strategy-engine/INTEGRATION_NOTES.md`, `QUANT_CHANGES.md`, and an operator README covering configuration, verification steps 1–6, troubleshooting (reference README §9), maintenance (parameters, rollout stage, holidays each year, log backup) and rollback.
- A green test suite including the no-simulation guard.
- A final summary to the user: what was built, what was removed, every §7 item and its resolution, and everything still awaiting the desk's decision.
