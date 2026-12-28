# Margin calculator: options backtest and paper trading

Status: draft, 23 December 2026. Source model: `docs/margin/Finflock_Zerodha_Margin_Calculator.ipynb` (scenario SPAN + NSE exposure + Zerodha account rules, within 3% of Zerodha's calculator on 14 baskets checked on 23 Dec 2026, never more than 0.7% below it).

Goal: answer one question everywhere a strategy runs: **how much money must be in the account so this strategy never hits a margin shortfall**, at entry, while held, and on expiry day.

- **Paper and live:** Zerodha's own number (Kite `POST /margins/basket`) stays the authority. The model fills the gaps Kite cannot: fallback when Kite is down, the simulator, the expiry-day add-on, stress, and the recommended deposit.
- **Options backtest:** the model is the only source (Kite cannot margin past dates or expired contracts).

---

## 1. Current state (checked in the code)

### What already reaches the frontend

| Number | Backend source | Shown where |
|---|---|---|
| Account margin used, available funds | Paper broker `account_view()` (`paper.py:1082`) → `/broker-sessions/<id>/finflock/account/` | Broker console: "Available funds", "Margin used" (`BrokerConsolePage.tsx:118-119`) |
| `InitMarginReq`, `AvailableFunds` | Paper broker `_summary()` tags → account sync | Strategy Engine portfolio tab (`PortfolioTab.tsx:6`) |

So Kite's basket margin **is** shown, but only as one account total, refreshed by `refresh_position_margin()` (`paper.py:282`).

### What does not reach the frontend, and why

1. **Whether the number is exact.** `account_view()` returns `margin_source` (`kite` / `fallback`), but the frontend type `FinflockAccount` (`src/api/types.ts:143`) has no such field and nothing renders it. A 15%-of-notional fallback and Zerodha's exact figure look the same.
2. **The breakdown.** `_risk_margin()` (`paper.py:193`) adds `span + exposure + additional` into one number and keeps nothing else. SPAN, exposure and expiry-day ELM are thrown away.
3. **Per strategy.** The broker keeps one `position_margin` per account. Strategies share the account, so no strategy knows its own margin. The backend does know each strategy's legs (`StrategyAttributedPosition`).
4. **Before a trade.** The option strategies (`apps/strategies`) never ask for margin. The only check is inside the broker at `place()` (`paper.py:526`), which rejects with `FFP_INSUFFICIENT_FUNDS`; the user sees a rejected order, not a requirement. The separate IBKR Strategy Engine (`apps/strategy_engine/core/execution.py:254`) does call what-if, but stores the result in `Decision.payload`, which the decisions API does not return (`store.py:83`).
5. **"How much money do I need".** Computed nowhere. Three different notions of "margin" exist and none is Zerodha's: option selection uses `margin = max_loss` for return on margin (`option_analytics/runtime.py:142`); `payoff.portfolio_margin()` exists but nothing calls it; the broker fallback uses 15% of notional capped at the strike gap.

### Options backtest

- No margin at all. `runner.py:185` lists "margin calls and broker-side rejections" under `not_modelled`.
- Lots come from the strategy parameters (`replay/strategy.py:231`). Starting capital only feeds equity and return % (`runner.py:146`).
- The Backtest tab shows net P&L, return % of starting capital, biggest drop and charges (`BacktestTab.tsx:163-170`). Nothing about capital required.

### Constraints for the port

- The gateway image has no numpy, scipy or pandas (`gateway/finflock_broker/requirements.txt`). The model must be pure Python. The gateway already has a pure-Python Black-76 with IV bisection (`broker/finflock/black76.py`), so it is reused, not duplicated.
- The backtest already shares the gateway's charges file by vendoring it unchanged with a byte-parity test (`tests/backtest/test_replay.py:86`). The margin model follows the same pattern: one source file, one vendored copy, one parity test.
- Margin gate changes need a before/after replay (trade count, rejections by reason, net P&L, max drawdown), per `CLAUDE.local.md`.

---

## 2. Decisions (recommended defaults; change before starting if needed)

| # | Question | Recommended |
|---|---|---|
| D1 | Exposure base: 2% of previous close (NSE rule) or Zerodha's public 23,997.35? | **Previous close for now** (decided 23 Dec 2026; Kite was not reachable in M0). It is the safe side: if Kite uses the fixed figure, the model reads about 4–6% high; the other way round it would read about 5% low, below the 1% limit. Settled for good in Phase M4 from Kite's own answers. A change is a setting (`FINFLOCK_MARGIN_EXPOSURE_NOTIONAL`), not code. |
| D2 | Backtest: report the capital needed, or also skip trades the deposit could not fund? | **Report only.** Trades, P&L and every existing number stay identical. Enforcement can be a later toggle, with its own replay. |
| D3 | Paper: add a pre-trade margin skip to the option strategies? | **No, not in this plan.** It tightens a gate. The broker's `FFP_INSUFFICIENT_FUNDS` check stays the only gate. |
| D4 | Replace the paper broker's fallback margin with the model? | Yes, in Phase M4, with the before/after replay. |
| D5 | Exact NSE SPAN files for backtests? | Later (Phase M6). Needs a nightly download of `nsccl.YYYYMMDD.s.zip`. |

---

## 3. Phases

One branch per phase, as in the local workflow. Backend phases from `zerodha_backend`, frontend phases from `zerodha_frontend`.

### Phase M0: Confirm on real data (no code)

The three Kite checks (send 4 baskets to Kite, run them through the model to settle D1, keep the answers as fixtures) **moved to Phase M4** on 23 Dec 2026: no Kite session or deployed access was available, and D1 is a setting with a safe default (see D1).

- [x] Capture and comparison scripts for the Kite check, so it can be run by anyone with a Kite session (`docs/margin/m0/`).
- [x] Source notebook in the repo and its §11 validation reproduced.
- [x] Note only, not fixed here: options `exchange_pct` is 0.03503 in both `charges_default.json` files; the notebook says 0.03553 since 1-Apr-2026. Check Zerodha's charges page and raise it in the broker fix plan if it is wrong.

#### Phase M0 results (branch `rachit-20261223-margin-m0-real-data`)

- **Charges:** wrong in the code. `zerodha.com/charges` (fetched 23 Dec 2026) lists "NSE: 0.03553% (on premium)" for options and states no effective date. Raised as **S6** in `docs/audit/weekly_CAGR_and_broker_fix_plan.md` (Phase 6). Not changed here.
- **Notebook reproduced** in a scratch venv from `docs/margin/Finflock_Zerodha_Margin_Calculator.ipynb` (committed on this branch, unchanged from the user's copy): §11 gives mean |error| 1.24%, worst 2.96%, lowest −0.71%, the same as its saved output.
- **Scripts** (in `docs/margin/m0/`):
  - `kite_basket_check.py`: standard library only. Sends the 4 baskets plus one short futures lot (only to get the price scan range, as §11 did) to `POST /margins/basket?consider_positions=false`, with the same order shape the broker sends (`market.py:basket_margin`). Also records the `NSE:NIFTY 50` quote (spot and previous close) and each leg's last price. Places nothing. Reads `KITE_API_KEY` / `KITE_ACCESS_TOKEN` or asks for them with a hidden prompt, and refuses to write a file that contains either one.
  - `compare_model.py`: runs the notebook's model on the capture with `exposure_notional` set to `prev_close`, `fixed` (23,997.35) and `spot`, and prints the exposure base Kite used per short order (exposure ÷ (rate × qty)). That base settles D1 on its own.
  - Dry run against a fake Kite answering with §11's figures: both scripts work end to end, hedges are sent first, no credential reaches the output, and fixed mode gives the notebook's own errors (+2.56, +0.67, +0.84, +1.94%). This tests the scripts only. **It is not a result.**
  - `kite_basket_check.py --request-token` logs in with a fresh `request_token` instead of an access token and exchanges it in memory (`POST /session/token`, as `apps/broker_gateway/zerodha.py` does). Dry-run tested the same way.
- **Kite not reached.** Claude does not handle Kite credentials, the user could not do the manual Kite login, and the Chrome extension was not connected, so the deployed account could not be read either. The Kite checks moved to M4 and D1 defaults to previous close (see D1). Anyone with a Kite session can still run, at any time:

  ```bash
  python3 docs/margin/m0/kite_basket_check.py [--request-token] --out gateway/finflock_broker/tests/fixtures/kite_margins_basket_<YYYYMMDD>.json
  python3 docs/margin/m0/compare_model.py --capture <that file>
  ```

### Phase M1: Margin model module (backend)

Branch `rachit-YYYYMMDD-margin-m1-model`.

- [x] Tests first (`gateway/finflock_broker/tests/test_margin_model.py`), failing before the module exists:
  - the 14 Zerodha baskets of 23 Dec 2026: total within 3.5%, never more than 1% below Zerodha;
  - exposure matches to the paisa (2% per short lot, 3% beyond 10% OTM);
  - two lots = 2 × one lot; a long option has no SPAN and no exposure;
  - expiry day adds 2% × notional per short option, and expiring legs get no calendar offset;
  - hedge-first entry cash < short-first for every hedged structure;
  - recommended deposit = max(entry cash, stress peak + expiry add-on + charges) × 1.10 (exact form in the results below).
- [x] `gateway/finflock_broker/broker/finflock/margin_model.py`: pure-Python port of the notebook's `MarginConfig`, `ScenarioSpanEngine`, `ExposureEngine`, `entry_paths`, `plan_capital` and the replay planner. Uses `black76.py`. Settings overridable by `FINFLOCK_MARGIN_*` env vars (none needed in `.env.example` while defaults hold).
- [x] Not ported: the notebook's `KiteMarginEngine` (the broker already calls Kite), the SPAN-file engine (Phase M6), plots.
- [x] Vendor into `apps/backtest/zerodha_margin/` unchanged; extend the parity test to cover it.
- [x] Full gateway and backend suites green in Docker.

#### Phase M1 results (branch `rachit-20261223-margin-m1-model`)

- **Tests:** 38 cases in `test_margin_model.py`, committed first; collection failed with the module missing, then all pass. On top of the list above: the notebook's §11 figures pinned (mean |error| 1.24%, worst 2.96%, lowest −0.71%), the §12 recommended deposits pinned, the §13 backtest planner pinned on the notebook's synthetic market (`tests/fixtures/margin_model_notebook_backtest.json`), the planner's funding rules, `FINFLOCK_MARGIN_*` overrides, and aware times read in IST.
- **Recommended deposit, exact form** (as in the notebook): `max(hedge-first entry cash + opening charges, stress peak + expiry add-on + premium paid − premium received + round-trip charges) × 1.10`. The plan's one-line version left out the premium terms and the opening charges.
- **Same numbers as the notebook.** The notebook's own code was run (numpy, scipy, pandas) in a scratch venv, with its charges swapped for the gateway's `ChargesCalculator`, and every output was compared with the port: the 14 baskets, margin and entry paths per basket under both exposure settings, all 20 capital plans, and the backtest planner's 6 strategies row by row. With the same order of legs, the largest difference anywhere is ₹0.01 (exercise STT rounded to the paisa by the calculator).
- **Where the port differs from the notebook, on purpose:**
  - Charges come from the caller (`charges(side, price, quantity, when, exercise=False)`; `calculator_charges()` wraps a `ChargesCalculator`), not from the notebook's own rate table. The charges file stays the only source of rates, so the S6 fix will reach the margin model on its own. The `when` argument lets the backtest pass its dated STT (M2).
  - Lot size comes from the leg (from the instrument), not from a hard-coded table. It is only used for lots and labels; the margin maths is in units.
  - A naive time is read as IST and an aware one is converted to IST. Contracts expire at 15:30 IST.
  - An IV that cannot be solved raises an error; the notebook carried NaN into the margin.
  - An unknown `exposure_notional`, or `fixed` without a value, is refused; the notebook silently used the previous close.
  - The planner refuses futures orders: the notebook books futures cash like option premium, which is wrong. No option strategy trades futures.
  - Inside one basket the planner keeps the input order (buys first). The notebook sorts with pandas' default quicksort, which is not stable and reshuffles legs that share a time. Every planner summary (required deposit, peak, binding moment, P&L, charges) is the same either way; only rows inside a basket differ.
- **One known gap in the planner test, explained in the test:** on the synthetic 1 Feb 2027 exit, a worthless call is priced −0.0 by `black76.py` (erf) and a rounding-level positive by scipy. `ChargesCalculator` charges the ₹20 brokerage only on positive turnover, so the notebook pays ₹23.60 more on that one fill. A real order cannot fill below the ₹0.05 tick.
- **Stress label:** on credit spreads, several stress cases tie at the spread width, so the reported worst case can name a different tied case than the notebook; the stress peak itself is the same.
- **Not ported either** (not needed by M2 or M4): the notebook's strategy builders, Kite tradingsymbol helper, `margin_api` and its own `order_charges`.
- **Suites (Docker, `finflock-backend-test:local`), 23 Dec:** gateway 214 passed, 2 skipped (was 176 passed, 2 skipped on `zerodha_backend`: +38, the new file). Full backend 2,600 passed, 8 skipped, 2 failed (was 2,598 passed, 8 skipped, 2 failed: +2, the parity tests). The 2 failures are the known `tests/test_env_example_platform.py` ones and fail the same on `zerodha_backend`. No `apply_execution` benchmark: nothing in the order path changed (the model is not called by any code yet).
- **Backtest copy:** `apps/backtest/zerodha_margin/` holds byte-identical `margin_model.py` and `black76.py` (relative import, so the copy works unchanged). `tests/backtest/test_replay.py` has two new tests: the files match the gateway's, and the copy prices with the backtest's own `ChargesCalculator`. Both failed before the copy existed.

### Phase M2: Capital needed in the options backtest (backend)

Branch `rachit-YYYYMMDD-margin-m2-backtest`. Report only (D2).

- [x] Test first: a two-trade replay fixture where the required deposit, the binding moment and the per-trade entry margin are known by hand.
- [x] Market inputs per session: spot and previous close from `index_underlying_candle`; daily σ by EWMA (λ 0.995) of index closes, so the scan range widens in volatile periods instead of sitting at the 9.3% floor; ~~leg IV from the candle's derived IV~~ leg IV solved from each mark (changed on 23 Dec 2026, see the results).
- [x] In the replay, at every fill and at every session close, plus 09:15 on expiry days: blocked margin of the open book, entry cash (premium paid first, credit after the fill), expiry-day ELM. Same rules as the notebook's `BacktestCapitalPlanner`.
- [x] Store (additive migration):
  - `BacktestTrade.margin` (JSON): entry SPAN, exposure, blocked, hedge-first entry cash, expiry-day add-on, peak while open;
  - `BacktestEquityPoint.margin_blocked`, `deposit_needed`;
  - `BacktestRun.summary.capital`: required deposit, recommended deposit, binding moment and reason, net P&L as % of recommended deposit, lots that fit the starting capital, and how many sessions the starting capital would have been short.
- [x] Add `margin` to the `assumptions` block, and take "margin calls" out of `not_modelled` only for reporting (rejections are still not modelled).
- [x] API: the fields above on `runs/<id>/`, `runs/<id>/trades/`, `runs/<id>/equity/`. No new route needed.
- [x] Verify on one real strategy: run before and after. Trade list, P&L, charges and equity must be identical; only the new fields appear. Show the diff.
- [x] Full suites green in Docker.

#### Phase M2 results (branch `rachit-20261223-margin-m2-backtest`)

- **How it works:** `apps/backtest/replay/margin.py`. A `MarginTape` watches the replay: after each session it records the market (spot, previous close, EWMA σ) and every open leg's mark at each fill, at 09:15 and at 15:30. After the run it hands the replay's own fills, unchanged, to the margin model's `BacktestCapitalPlanner` (the vendored copy, not edited), so the funding rules are the notebook's and exist once. Only `execute_run` passes a tape; the nightly replay check is unchanged.
- **Marks:** candle close at the event. 09:15 uses the session's first candle and first spot (as the notebook's synthetic market uses the open); 15:30 uses the last candle and last spot, the same marks as the equity curve and the expiry settlement.
- **Changed from the plan: leg IV.** The planner clears each leg's IV and solves it from the mark with the model's own forward, on purpose: an IV from another forward would show a price change in the "no move" scenario. So the candle's derived IV is not used. Using it would mean editing the shared model; not done. Written in the run's `assumptions.margin.iv`.
- **First day of history:** the real data starts on 3 Sep 2025, which has no earlier close, and the first real run refused the whole report on it. That session now uses its first spot as the previous close and the summary counts it (`sessions_without_previous_close`). Found on real data, test first.
- **Never fails a run:** any margin error leaves the trades as they are, adds a `MARGIN_NOT_COMPUTED` warning, stores no `capital`, empty `margin` per trade and null margin per session.
- **Stored and served** (migration `0003_margin`, additive): `BacktestTrade.margin` (source, at, span, exposure, expiry_day_elm, blocked, premium paid and received, entry_cash_hedge_first, expiry_day_addon, peak_blocked_while_open, peak_at); `BacktestEquityPoint.margin_blocked` and `deposit_needed` (the session's highest; deposit never below 0); `summary.capital` (required and recommended deposit, binding_at and binding_reason, peak_blocked, return_on_recommended_pct, starting_capital, lots, lots_fit_starting_capital, sessions_short, planner_net_pnl, sessions_without_previous_close). On the existing `runs/<id>/`, `trades/` and `equity/` routes. `not_modelled` now reads "broker-side rejections, margin shortfalls included: the capital needed is reported, never enforced".
- **Hand-checked fixture** (`tests/backtest/test_replay_margin.py`, 11 cases): two one-lot iron condors on a flat 24,000 market. SPAN 6,498.54 = 65 × 100 discounted; exposure 62,400; peak blocked 131,299.70 on expiry day; required deposit 128,873.20 = 131,299.70 − (₹2,535 credit − ₹108.50 entry charges); binding at 09:15 on the first expiry day, "expiry-day open (ELM +2%)"; 2 sessions short of ₹1,00,000; the planner's cash equals the replay's net P&L to the paisa; trades identical with and without the tape; a margin failure leaves the run DONE.
- **Real strategy, before and after** (deployed instance 26 "RPS Options Auto Selector", 5m, its live parameters; NIFTY 3 Sep 2025 – 22 Dec 2026, 322 sessions, capital ₹1,00,000; `zerodha_backend` vs this branch, same day, read-only DB): summary, all 127 trades, equity, warnings and sessions **identical**. Assumptions: only `margin` added and the `not_modelled` line changed. Replay 336 s before, 308 s after (run at the same time as other jobs, so noise); the report adds 1.0 s.
  - Capital on that run: required ₹1,81,801.62, recommended ₹1,99,981.78, binding 15 Dec 2026 09:15 (expiry-day open), peak blocked ₹1,63,583.65, ₹1,00,000 short on 112 of 322 sessions, 0 lots fit, return on recommended −24.15%. The deposit needed sits above the blocked margin because the run's losses (−₹48,300.74) drain the cash.
  - Planner net −₹45,990.45 vs replay realised −₹48,300.74: the run ends with a position open. The ₹2,310.29 gap is its net credit (₹2,440.75) less its entry charges (₹130.46, exactly the gap between the equity curve's charges and the closed trades').
  - Trade 1 (iron butterfly, 3 Oct 2025, lot 75): exposure ₹74,560.20 = 2% × previous close × 150 short units; trade 3 peaks at ₹1,55,172.73 on its expiry-day open.

- **Suites (Docker, `finflock-backend-test:local`), 23 Dec:** full backend 2,611 passed, 8 skipped, 2 failed (was 2,600 passed, 8 skipped, 2 failed after M1: +11, the new file). The 2 failures are the known `tests/test_env_example_platform.py` ones and fail the same on `zerodha_backend`. Gateway 214 passed, 2 skipped (unchanged; no gateway file changed). Backtest tests 53 passed. No `apply_execution` benchmark: nothing in the order path changed.

### Phase M3: Capital needed on the Backtest tab (frontend)

Branch off `zerodha_frontend`.

- [x] Result section: a "Capital needed" metric (recommended deposit, with required deposit and the binding moment as its note) beside Net P&L; return on that capital next to return on starting capital.
- [x] A clear line when the starting capital was too small: "Your ₹X would have run short on N sessions; the binding moment was 19 Jan 09:15, expiry-day margin."
- [x] Equity chart: deposit needed as a second step line (expiry-day spikes visible).
- [x] Trades table: "Margin at entry" column.
- [x] Verified against a real backend run, not sample data.

#### Phase M3 results (branch `rachit-20261223-margin-m3-backtest-tab`, from `zerodha_frontend`)

- **Where:** `src/features/backtest/BacktestTab.tsx`, `types.ts`, `backtest.css`. No new request: it reads the fields M2 added to `runs/<id>/`, `trades/` and `equity/`.
- **What shows:**
  - "Capital needed" metric beside Net P&L: the recommended deposit, with `needs ₹{required} at the peak, {binding moment}` as its note. Its tooltip says it is a model estimate with a 10% buffer and is never enforced.
  - Net P&L note: return on starting capital, then return on the capital needed.
  - Amber line in the headline when `sessions_short > 0`: "Your ₹1,00,000 would have run short on 112 of 322 sessions; the binding moment was 15 Dec 2026, 09:15, expiry-day margin at the open." Moments are shown in IST whatever the browser's zone. The planner's reasons are put in plain words (expiry-day open, end-of-day margin, end of day with no position open, or `order {label}`).
  - Equity chart: deposit needed as a step line (one flat run per session, the session's highest) on the same rupee scale, with a legend; the tooltip adds deposit needed and margin blocked.
  - Trades table: "Margin at entry" column (blocked margin at entry). The trade's detail has a "Margin" block: blocked at entry, SPAN, exposure, cash to enter (hedge first), extra on expiry day, peak while open and when.
  - "How this was tested" gets a "Capital needed" line: margin model, reported only, buffer %.
  - Older runs, and runs with `MARGIN_NOT_COMPUTED`, have no `summary.capital` and null deposits: nothing new is shown and the page looks as before.
- **Tests:** `tests/backtestCapital.test.tsx`, 7 cases, committed first: 6 failed before the change (the "no capital report" case passes before and after, as it should). All 7 pass after. The fixture uses the served shape (trade margin values are JSON numbers).
- **Real backend run:** `zerodha_backend` (2582f59) in Docker (`finflock-backend-test:local`), throwaway SQLite, read-only market DB, instance 26's live parameters read from the deployed app, NIFTY 3 Sep 2025 – 22 Dec 2026, ₹1,00,000. 309 s, DONE. The capital summary matches M2's recorded run exactly (required ₹1,81,801.62, recommended ₹1,99,981.78, binding 15 Dec 2026 09:15 expiry-day open, 112 of 322 sessions short, −24.15%). The tab was mounted on its own (temporary harness, removed) against that backend's API, opened by `?run=`. Only the run form's defaults were answered in the harness, because the local DB has the run and not the strategy instance. The screen checked against the API:
  - headline, shortfall line and metrics;
  - chart tooltip on 15 Dec 2026: deposit ₹1,81,802 (API 181,801.62);
  - all 127 trades carry margin;
  - trade 1's margin block: ₹82,055 blocked, SPAN ₹7,494, exposure ₹74,560, entry cash ₹89,142, peak ₹82,055 at 3 Oct 2025 15:30, each equal to the API rounded.
  - Found on real data and fixed: the step line ran through the "start ₹1,00,000" label (now drawn on top with a halo), and the longer tooltip line spilled past the card (split into two lines).
- **The deployed backend does not have M2 yet** (its only run, on instance 23, has no margin fields), so a check on the deployed app waits for the M2 deploy.
- **Suites (worktree `trading-engine-zf`, vitest):** branch 262 passed, 27 failed (289). `zerodha_frontend` 255 passed, 27 failed (282). The failing set is identical: the app-shell tests that need the missing `@assistant-ui/react`. One wizard test in `tests/app.test.tsx` is flaky (it passed in one branch run and failed in another). `tsc -b` shows only the 4 known `AssistantPanel.tsx` lines. A production build cannot run here for the same missing package.

### Phase M4: Money needed in paper trading (backend and broker)

Branch `rachit-20261228-margin-m4-paper`.

- [x] Broker keeps the breakdown: `_risk_margin()` stores SPAN, exposure and additional (and the source) instead of only their sum. `account_view()` returns them. No change to the amount used by the funds check.
- [x] Broker read-only endpoint `margins/basket/`: margin of a given set of legs on its own (`consider_positions=false`), Kite first, model when Kite fails, with `source` and the breakdown. Places nothing.
- [x] Backend, per option strategy instance, from its `StrategyAttributedPosition` legs:
  - margin now (Kite, via the new endpoint);
  - margin on expiry day if held (adds 2% ELM per short lot);
  - stress peak (model, scaled to Kite's level as in `plan_capital`);
  - entry cash for the next entry of its structure (hedge first);
  - recommended money for this strategy, and headroom against the account's available funds.
  Route: `strategy-instances/<id>/capital/`. Account roll-up: sum over strategies vs account cash.
- [x] Replace `_fallback_margin` with the model (D4), and make the Kite simulator's `basket_margins` answer from the model instead of failing with 503. Gate change: before/after paper replay with trade count, rejections by reason, net P&L and max drawdown. Stop and report if trades drop sharply.
- [x] Drift log: every Kite basket answer stored next to the model's figure for the same basket; a weekly summary of the gap. Alert if the model goes more than 1% below Kite.
- [ ] Kite checks moved from M0. They use the broker's own Kite session, so nobody handles a token: **Open: needs this branch deployed (the endpoint does not exist on the deployed broker yet); see the results.**
  - send the 4 M0 baskets (naked short CE, bear call spread, iron condor, short strangle; one lot each, nearest monthly, strikes around the money as in the notebook's §11) through the new `margins/basket/` endpoint, plus one short futures lot for the price scan range;
  - settle D1: exposure ÷ (rate × qty) per short order is the base Kite uses (`docs/margin/m0/compare_model.py` does this on a capture); also read it from the first days of the drift log. If it is not the previous close, set `FINFLOCK_MARGIN_EXPOSURE_NOTIONAL` in `.env.example` and update D1;
  - keep the answers as test fixtures; they also confirm the response shape the live code reads (`final.span`, `final.exposure`, `final.additional`).
- [x] Tests first for each item; full suites and the `apply_execution` benchmark (order path) green in Docker.

#### Phase M4 results (branch `rachit-20261228-margin-m4-paper`), merged with one box open

**Merged into `zerodha_backend` on 28 Dec 2026 at the user's request, with the Kite checks box still open.**
Everything else is done and tested. The Kite checks need `margins/basket/` on the deployed broker (it talks to Kite
through the broker's own session; nobody handles a token). Once deployed, run the four M0 baskets through it and read
`margins/drift/` after a few trading days (commands below), then tick the box and settle D1. M4 is not done until then.

- **Breakdown** (`paper.py`, migration `0002`): `_risk_margin_parts()` keeps `span`, `exposure`, `additional` and
  the source; `refresh_position_margin()` stores `PaperAccount.margin_breakdown` = `{source, span, exposure,
  additional, mis, total, at}`; `account_view()` returns it. The amount the funds check uses is unchanged (same sum).
  For the 15 % last resort the parts are `null` (it has none).
- **Model on live data** (`broker/finflock/model_margin.py`): broker legs and quotes to the M1 model. Spot = the
  underlying's last price; previous close = the underlying quote's `close` (Kite's previous session close), else the
  last daily close, else spot; daily sigma = EWMA of up to 260 daily closes read once a day from Kite
  (`KiteMarket.underlying_daily_closes`, retried after 10 min on failure), else the 9.3 % scan floor. Leg prices from
  the quote book, else the position's stored mark. A model expiry-day ELM is reported as `additional`, as the notebook
  maps Kite's `final.additional`. The capital plan is the notebook's `plan_capital`, anchored to Kite's figure for the
  same legs (the model scaled by Kite ÷ model, as §12 does with the Kite engine). Held into expiry day unless every short
  option already expires today; mixed expiries count the add-on on every short unit (the safe side).
- **`margins/basket/`** (queued `BASKET_MARGIN` command, decision-data tier): `{legs: [{conid, side, quantity?,
  price?}], plan?}`, or `{baskets: [{key, legs, plan?}]}` for many baskets in one command (the account roll-up is one
  command whatever the number of strategies; one bad basket reports its error and spoils nothing). Answer: `source`
  (`kite` / `model` / `unknown`), `span`, `exposure`, `additional`, `total`, Kite's figure and per-order rows, the
  model's figure and market inputs, and with `plan` the capital plan. `consider_positions=false`; places nothing
  (tested: no order, no ledger row, no cash change). PAPER only (the LIVE executor is still a placeholder).
- **Model instead of the 15 % fallback (D4):** when Kite fails, `_model_parts()` margins the basket with the model
  (`margin_source = model`); the old rule stays only when the model cannot price a leg (no quote and no stored mark,
  no underlying price, an expired contract), as `fallback`. `what_if` now says "margin model estimate". The Kite
  simulator's `basket_margins` answers from the model in Kite's shape (`initial`, `final` with net `option_premium`,
  `orders`), so a simulated paper account gets source `kite` instead of a 503.
- **Gate replay** (`docs/margin/m4/paper_gate_replay.py`). Real data: the options backtest replay of
  `RPS_OPTIONS_AUTO_SELECTOR` with a new instance's **default** parameters (instance 26's live parameters need a login
  to the deployed app, which was not available), 5m, NIFTY 3 Sep 2025 – 22 Dec 2026, 322 sessions, 40 trades, 164
  fills. Each fill was sent through the real `PaperExecutor` with Kite down (the only case D4 changes), same input,
  on `zerodha_backend` before (063a165), on this branch as first built, and on this branch after the buy-back fix
  below was merged in (`zerodha_backend` 9c1a98c):

  | Capital | Code | Trades entered | Orders | Rejections | Net P&L | Max drawdown | Margin at closes |
  |---|---|---|---|---|---|---|---|
  | ₹10,00,000 | before | 40 / 40 | 164 | none | ₹3,914.75 | ₹9,354.97 | fallback 109 |
  | ₹10,00,000 | M4, first build | 40 / 40 | 164 | none | ₹3,914.75 | ₹9,354.97 | model 109 |
  | ₹10,00,000 | M4 with the fix | 40 / 40 | 164 | none | ₹3,914.75 | ₹9,354.97 | model 109 |
  | ₹1,00,000 | before | 40 / 40 | 164 | none | ₹3,914.75 | ₹9,354.97 | fallback 109 |
  | ₹1,00,000 | M4, first build | 40 / 40 | 164 | 2 × `FFP_INSUFFICIENT_FUNDS` | ₹3,797.94 | ₹9,471.78 | model 112 |
  | ₹1,00,000 | **M4 with the fix** | 40 / 40 | 164 | **none** | ₹3,914.75 | ₹9,354.97 | model 109 |

  Trades do not drop: every entry is accepted in every run, and with the fix the result is the same as before M4 at
  both capitals. In the first build the 2 rejections were **both exit orders of one trade** (8 Apr 2026 09:21, bear call
  spread short 23,050 CE / long 23,100 CE, 65 units, deep in the money after a gap). Buying back the short needed
  ₹57,753 with ₹32,840 available; the second rejection was the long's exit, which would have left the short naked.
  The legs then settled at expiry instead (−₹116.81). The model surfaced it because it charges NSE exposure (2 % of the
  previous close) on the short leg even when it is hedged, as Zerodha does, where the old rule capped a hedged spread
  at its strike width (₹3,250). The cause was a pre-existing bug in the funds check: buying back a losing short counted
  its running loss twice, once held back from available funds and again inside the buy-back premium.
  **Fixed separately** on `rachit-20261228-paper-exit-funds` (tests first, merged into `zerodha_backend` as 9c1a98c, then
  into this branch): the buy-back now gets that loss back once, for the quantity it closes only; a second exit for a
  short another working buy already closes gets nothing back. That exit now needs ₹20,310 (was ₹57,753).
- **Capital these 40 trades need** (same replay at ₹10,00,000, its `capital_needed` output: for every order, the
  starting capital it needs to pass the funds check, which covers premium, margin, running loss, charges and realised
  losses so far; one lot per leg, default parameters, model margins): **₹87,470** at the most, on the 8 Apr exit above (it was ₹1,24,913 before the fix). The
  largest entry needs ₹84,005 (10 Nov 2025, while an earlier leg was still open); a single trade's entry needs
  ₹46,615 (median, lowest ₹39,751); the most blocked at any session close is ₹80,282. These are minimums for one
  historical path with no cushion; real Kite margins rise with volatility. The `money-needed` endpoint's recommended
  deposit (stress margin plus safety buffer, anchored to Kite) is the live figure.
- **Drift log** (`MarginDriftSample`, migration `0003`, `broker/finflock/margin_drift.py`): every Kite answer the
  paper broker gets (position margin, funds check, `margins/basket/`) is stored with the model's figure for the same
  basket: both breakdowns, gap and gap % of Kite, legs and prices, market inputs, Kite's per-order rows, and for each
  short option `exposure ÷ (rate × qty)`, the base Kite used (expiry-day orders flagged and left out of the D1 ratios).
  Kept 90 days. `GET margins/drift/?weeks=8`: per IST week the samples, mean / median / min / max gap %, the count
  more than 1 % below Kite, and Kite's exposure base ÷ previous close and ÷ spot (D1). **Alert:** a warning log line for
  every sample more than 1 % below Kite, and `alert: true` in the summary when the latest week has one; the account
  roll-up passes the summary on (for M5). Backend operator alerts read only the backend's own database, so the alert
  does not appear there. A failing record never touches the margin (tested).
- **Backend** (`apps/strategies/capital.py`): `GET strategy-instances/<id>/capital/` (option strategies only; 400
  otherwise, 503 when the broker cannot be asked) and `GET broker-sessions/<uuid>/finflock/money-needed/` (every option
  strategy whose portfolio uses that session). Per strategy: held legs from `StrategyAttributedPosition`; the next entry
  = its latest `OptionSelectionSnapshot`, sized as the plugin sizes an entry (lots × lot size × ratio), re-margined at
  today's prices (an expired selection is reported, not margined). Fields: `source`, `margin_now` (Kite's figure),
  `margin_expiry_day`, `stress_peak`, `entry_cash_next_entry`, `recommended` = the larger of holding and entering,
  `extra_needed` = recommended − margin already blocked; `headroom` = account available funds − extra needed,
  `short` when negative. Roll-up: totals, `headroom`, `cash_cover` = account cash − total recommended, `drift`. A held
  basket with no answer stays `unknown` with no money figure (never guessed). Timeout 45 s
  (`GATEWAY_COMMAND_TIMEOUT_BASKET_MARGIN_SECONDS`).
- **Tests** (each committed failing first): gateway `test_margin_paper.py` (9), `test_model_margin_live.py` (11),
  `test_basket_endpoint.py` (12), `test_margin_drift.py` (9), simulator (+3), Kite adapter (+1); backend
  `test_strategy_capital.py` (10).
- **Suites (Docker, `finflock-backend-test:local`), 28 Dec, after merging the buy-back fix:** gateway 261 passed,
  2 skipped (`zerodha_backend` 9c1a98c 216 passed, 2 skipped: +45). Full backend 2,785 passed, 8 skipped, 3 failed
  (`zerodha_backend` 2,775 passed, 8 skipped, the same 3 failed: +10). The 3 fail the same on `zerodha_backend`: the 2 known `tests/test_env_example_platform.py`
  ones and `tests/scorecard/test_recording_and_runs.py::test_calendar_expected_bars_and_sync` (the scorecard suite runs
  inside the full backend run).
- **Order-path benchmark** (`pytest tests/test_broker_command_dispatch.py tests/test_broker_sync.py --durations`):
  37 passed in 17.40 s before, 17.00 s after; slowest calls 0.16 s / 0.11 s. In the broker, the drift record adds one
  model margin (0.23 ms for a 4-leg condor) and one insert per Kite answer (Kite answers are cached 30 s per basket).
- **No `.env.example` change:** the model's defaults hold (`FINFLOCK_MARGIN_*` unset); D1 stays previous close until
  the Kite checks.
- **Kite checks, to run once deployed** (read-only; through the broker's session):
  1. `POST broker margins/basket/` with the four M0 baskets plus one short futures lot (one lot each, nearest
     monthly, strikes around the money), each as its own basket (`{"baskets": [...]}`). Keep the answers as
     fixtures under `gateway/finflock_broker/tests/fixtures/`.
  2. From the answers' `kite.orders`: exposure ÷ (rate × qty) per short option = Kite's exposure base. If it is not the
     previous close, set `FINFLOCK_MARGIN_EXPOSURE_NOTIONAL` in `.env.example` and update D1.
  3. After a few sessions, `GET margins/drift/`: `exposure_base_vs_prev_close` near 1.0 confirms D1;
     `min_gap_pct` above −1 confirms the model's floor.

### Phase M5: Money needed on the paper pages (frontend)

Branch off `zerodha_frontend`.

- [x] Broker console: margin source badge ("Zerodha exact" / "model estimate" / "unknown") and the SPAN / exposure / expiry-day breakdown under "Margin used".
- [x] Options strategy page: a "Money needed" card: margin now, margin on expiry day, recommended money, headroom in the account. Red when headroom is negative.
- [x] Verified against the real backend response, not sample data (real backend and broker code on the Kite simulator; see the results).

#### Phase M5 results (branch `rachit-20261228-margin-m5-paper-pages`, from `zerodha_frontend`)

- **Where:** `src/components/MarginSource.tsx` (badge and breakdown), `src/features/strategies/MoneyNeeded.tsx` (card),
  `BrokerConsolePage.tsx`, `StrategyDetailPage.tsx`, the types and one query (`strategyCapital`).
- **Broker console, "Margin used":** a source badge and the SPAN / Exposure / Expiry day lines. "Zerodha exact"
  (`kite`), "Model estimate" (`model`), "Rough estimate" (`fallback`, the 15 % rule; it has no parts, so none are
  shown), "Unknown" (a broker that does not say, such as one without M4). "Intraday equity" and "Open orders" appear
  only when they hold margin, so the lines add up to the total. No badge when no margin is used.
- **Strategy page, Overview tab, "Money needed":** margin now, margin on expiry day, recommended money (with the next
  entry's cash) and headroom, with the source badge. Negative headroom is red, with a line saying how much is missing.
  Only for option strategies on a Zerodha paper session (the broker margins paper only). Headroom is for this strategy
  alone and the card says so; the account total was added afterwards (below).
- **Load:** each read is a broker command, so the card refreshes once a minute, only on the Overview tab.
- **Tests:** `tests/moneyNeeded.test.tsx`, 11 cases, committed first (failing), with figures captured from the check below.
- **Check on real code:** the M4 backend (`zerodha_backend` 07ac098, throwaway SQLite) and the FinFlock Broker on the
  Kite simulator, 28 Dec 2026 during market hours. A one-lot NIFTY 5 Jan condor was bought through the broker API; the
  strategy's ownership of the legs was written straight into the test database. The two pages were mounted on their own
  (temporary harness, removed). Seen on screen and equal to the API, apart from price-driven figures that moved with the
  ticks: margin ₹85,339.83 = SPAN ₹19,472.21 + exposure ₹65,867.62; expiry day ₹1,51,207; a five-lot strategy
  ₹5,56,600 short, in red; a strategy with no structure yet. With the basket call made to fail, both pages switched to
  "Model estimate". "Rough estimate" and "Unknown" are covered by tests only.
- **Not checked:** the deployed app and real Kite answers. The simulator answers in Kite's place from the model, so
  "Zerodha exact" there is Zerodha's shape, not Zerodha's number. This waits for the M4 deploy, like the open M4 box.
- **Suites (worktree `trading-engine-zf`, vitest):** 284 passed, 26 failed (310); before 273 passed, 26 failed (299).
  Same failing set, the tests that need the missing `@assistant-ui/react`. `tsc -b` shows only the 4 known
  `AssistantPanel.tsx` lines. A production build cannot run here for the same reason.
- **Found, fixed separately** (`rachit-20261228-broker-console-fields`): the console read field names the broker does
  not send, so average cost and market price showed "—" on real data. By field name the same applied to the ledger's time, balance and note, and to
  the exchange and stamp duty lines of a charge.

#### M5 follow-up: before the first structure, and the account total (branch `rachit-20261228-money-needed-totals`)

- **Before the strategy picks a structure**, the "Money needed" card shows the latest finished backtest's recommended
  money, peak need and the headroom, marked "Backtest estimate", with its dates, lots and trade count, and a line when
  the strategy's version has changed since. It is also shown for a flat strategy when the broker cannot be asked (no
  headroom then). With no usable backtest it links to the Backtest tab.
- **Broker console, "Money needed for all strategies"** (`AccountMoneyNeeded.tsx`): totals, headroom and one row per
  option strategy from `money-needed/`. Connected paper sessions only, refreshed once a minute. Disabled strategies
  are counted; strategies without a figure are not, and the panel says how many. Backtest estimates are not in the total.
- **A short backtest understates the need:** 2 Nov to 22 Dec 2026 on default parameters made 1 trade and recommends
  ₹75,939; the 16-month run in M3 (other parameters) recommends ₹1,99,982. The card says so and shows the trade count.
- **Checked** on the real backend and broker code (Kite simulator) with that real backtest on the market database, after
  the close so prices were still: every figure on both pages equals the API.
- **Tests:** 7 more cases in `tests/moneyNeeded.test.tsx`, committed first (5 failed, 2 guards passed). Full suite after
  merging with the console field fix: 292 passed, the same 26 failed.

### Phase M6 (later): exact SPAN for backtests

- [ ] Nightly download of NSE's SPAN file next to the existing ingestion; parse NIFTY risk arrays (port of the notebook's `parse_spn`).
- [ ] Backtests use the file's SPAN where a day has one, the scenario model otherwise, and say which in the assumptions.

---

## 4. Order at a glance

| Order | Phase | What the user gets |
|---|---|---|
| 1 | M0 | Kite check scripts, the notebook in the repo, a safe exposure default; the charges mismatch raised (Kite check itself moved to M4) |
| 2 | M1 | One tested margin model, shared by broker and backtest |
| 3 | M2 + M3 | Every backtest says how much capital the strategy really needed, and when |
| 4 | M4 + M5 | Paper trading shows margin per strategy, whether it is exact, and how much money to keep; the exposure question settled on Kite's own numbers |
| 5 | M6 | Exact SPAN in backtests |
