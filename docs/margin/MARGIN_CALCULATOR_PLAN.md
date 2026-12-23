# Margin calculator: options backtest and paper trading

Status: draft, 23 December 2026. Source model: `Finflock_Zerodha_Margin_Calculator.ipynb` (scenario SPAN + NSE exposure + Zerodha account rules, within 3% of Zerodha's calculator on 14 baskets checked on 23 Dec 2026, never more than 0.7% below it).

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
| D1 | Exposure base: 2% of previous close (NSE rule) or Zerodha's public 23,997.35? | Settle with one real Kite basket call in Phase M0. Use whichever Kite agrees with. |
| D2 | Backtest: report the capital needed, or also skip trades the deposit could not fund? | **Report only.** Trades, P&L and every existing number stay identical. Enforcement can be a later toggle, with its own replay. |
| D3 | Paper: add a pre-trade margin skip to the option strategies? | **No, not in this plan.** It tightens a gate. The broker's `FFP_INSUFFICIENT_FUNDS` check stays the only gate. |
| D4 | Replace the paper broker's fallback margin with the model? | Yes, in Phase M4, with the before/after replay. |
| D5 | Exact NSE SPAN files for backtests? | Later (Phase M6). Needs a nightly download of `nsccl.YYYYMMDD.s.zip`. |

---

## 3. Phases

One branch per phase, as in the local workflow. Backend phases from `zerodha_backend`, frontend phases from `zerodha_frontend`.

### Phase M0: Confirm on real data (no code)

- [ ] Send 4 baskets to Kite `POST /margins/basket` with the user's session (naked short CE, bear call spread, iron condor, short strangle), same strikes as the notebook's §11. Record the full JSON response.
- [ ] Run the same baskets through the model with `exposure_notional='prev_close'` and `'fixed'`. Settle D1 from the difference.
- [ ] Keep the responses as test fixtures (they also confirm the response shape the live code reads: `final.span`, `final.exposure`, `final.additional`).
- [x] Note only, not fixed here: options `exchange_pct` is 0.03503 in both `charges_default.json` files; the notebook says 0.03553 since 1-Apr-2026. Check Zerodha's charges page and raise it in the broker fix plan if it is wrong.

#### Phase M0 results (branch `rachit-20261223-margin-m0-real-data`)

- **Charges:** wrong in the code. `zerodha.com/charges` (fetched 23 Dec 2026) lists "NSE: 0.03553% (on premium)" for options and states no effective date. Raised as **S6** in `docs/audit/weekly_CAGR_and_broker_fix_plan.md` (Phase 6). Not changed here.
- **Notebook reproduced** in a scratch venv from `~/Downloads/Finflock_Zerodha_Margin_Calculator.ipynb` (the notebook is not in the repo): §11 gives mean |error| 1.24%, worst 2.96%, lowest −0.71%, the same as its saved output.
- **Scripts** (in `docs/margin/m0/`):
  - `kite_basket_check.py`: standard library only. Sends the 4 baskets plus one short futures lot (only to get the price scan range, as §11 did) to `POST /margins/basket?consider_positions=false`, with the same order shape the broker sends (`market.py:basket_margin`). Also records the `NSE:NIFTY 50` quote (spot and previous close) and each leg's last price. Places nothing. Reads `KITE_API_KEY` / `KITE_ACCESS_TOKEN` or asks for them with a hidden prompt, and refuses to write a file that contains either one.
  - `compare_model.py`: runs the notebook's model on the capture with `exposure_notional` set to `prev_close`, `fixed` (23,997.35) and `spot`, and prints the exposure base Kite used per short order (exposure ÷ (rate × qty)). That base settles D1 on its own.
  - Dry run against a fake Kite answering with §11's figures: both scripts work end to end, hedges are sent first, no credential reaches the output, and fixed mode gives the notebook's own errors (+2.56, +0.67, +0.84, +1.94%). This tests the scripts only. **It is not a result.**
- **Open, needs the user's Kite session** (Claude does not handle Kite credentials): run the capture, then the comparison:

  ```bash
  python3 docs/margin/m0/kite_basket_check.py --out gateway/finflock_broker/tests/fixtures/kite_margins_basket_<YYYYMMDD>.json
  python3 docs/margin/m0/compare_model.py --capture <that file> --notebook ~/Downloads/Finflock_Zerodha_Margin_Calculator.ipynb
  ```

  The first three boxes stay unticked until this has run. D1 is not settled.

### Phase M1: Margin model module (backend)

Branch `rachit-YYYYMMDD-margin-m1-model`.

- [ ] Tests first (`gateway/finflock_broker/tests/test_margin_model.py`), failing before the module exists:
  - the 14 Zerodha baskets of 23 Dec 2026: total within 3.5%, never more than 1% below Zerodha;
  - exposure matches to the paisa (2% per short lot, 3% beyond 10% OTM);
  - two lots = 2 × one lot; a long option has no SPAN and no exposure;
  - expiry day adds 2% × notional per short option, and expiring legs get no calendar offset;
  - hedge-first entry cash < short-first for every hedged structure;
  - recommended deposit = max(entry cash, stress peak + expiry add-on + charges) × 1.10.
- [ ] `gateway/finflock_broker/broker/finflock/margin_model.py`: pure-Python port of the notebook's `MarginConfig`, `ScenarioSpanEngine`, `ExposureEngine`, `entry_paths`, `plan_capital` and the replay planner. Uses `black76.py`. Settings overridable by `FINFLOCK_MARGIN_*` env vars (none needed in `.env.example` while defaults hold).
- [ ] Not ported: the notebook's `KiteMarginEngine` (the broker already calls Kite), the SPAN-file engine (Phase M6), plots.
- [ ] Vendor into `apps/backtest/zerodha_margin/` unchanged; extend the parity test to cover it.
- [ ] Full gateway and backend suites green in Docker.

### Phase M2: Capital needed in the options backtest (backend)

Branch `rachit-YYYYMMDD-margin-m2-backtest`. Report only (D2).

- [ ] Test first: a two-trade replay fixture where the required deposit, the binding moment and the per-trade entry margin are known by hand.
- [ ] Market inputs per session: spot and previous close from `index_underlying_candle`; daily σ by EWMA (λ 0.995) of index closes, so the scan range widens in volatile periods instead of sitting at the 9.3% floor; leg IV from the candle's derived IV (already loaded).
- [ ] In the replay, at every fill and at every session close, plus 09:15 on expiry days: blocked margin of the open book, entry cash (premium paid first, credit after the fill), expiry-day ELM. Same rules as the notebook's `BacktestCapitalPlanner`.
- [ ] Store (additive migration):
  - `BacktestTrade.margin` (JSON): entry SPAN, exposure, blocked, hedge-first entry cash, expiry-day add-on, peak while open;
  - `BacktestEquityPoint.margin_blocked`, `deposit_needed`;
  - `BacktestRun.summary.capital`: required deposit, recommended deposit, binding moment and reason, net P&L as % of recommended deposit, lots that fit the starting capital, and how many sessions the starting capital would have been short.
- [ ] Add `margin` to the `assumptions` block, and take "margin calls" out of `not_modelled` only for reporting (rejections are still not modelled).
- [ ] API: the fields above on `runs/<id>/`, `runs/<id>/trades/`, `runs/<id>/equity/`. No new route needed.
- [ ] Verify on one real strategy: run before and after. Trade list, P&L, charges and equity must be identical; only the new fields appear. Show the diff.
- [ ] Full suites green in Docker.

### Phase M3: Capital needed on the Backtest tab (frontend)

Branch off `zerodha_frontend`.

- [ ] Result section: a "Capital needed" metric (recommended deposit, with required deposit and the binding moment as its note) beside Net P&L; return on that capital next to return on starting capital.
- [ ] A clear line when the starting capital was too small: "Your ₹X would have run short on N sessions; the binding moment was 19 Jan 09:15, expiry-day margin."
- [ ] Equity chart: deposit needed as a second step line (expiry-day spikes visible).
- [ ] Trades table: "Margin at entry" column.
- [ ] Verified against a real backend run, not sample data.

### Phase M4: Money needed in paper trading (backend and broker)

Branch `rachit-YYYYMMDD-margin-m4-paper`.

- [ ] Broker keeps the breakdown: `_risk_margin()` stores SPAN, exposure and additional (and the source) instead of only their sum. `account_view()` returns them. No change to the amount used by the funds check.
- [ ] Broker read-only endpoint `margins/basket/`: margin of a given set of legs on its own (`consider_positions=false`), Kite first, model when Kite fails, with `source` and the breakdown. Places nothing.
- [ ] Backend, per option strategy instance, from its `StrategyAttributedPosition` legs:
  - margin now (Kite, via the new endpoint);
  - margin on expiry day if held (adds 2% ELM per short lot);
  - stress peak (model, scaled to Kite's level as in `plan_capital`);
  - entry cash for the next entry of its structure (hedge first);
  - recommended money for this strategy, and headroom against the account's available funds.
  Route: `strategy-instances/<id>/capital/`. Account roll-up: sum over strategies vs account cash.
- [ ] Replace `_fallback_margin` with the model (D4), and make the Kite simulator's `basket_margins` answer from the model instead of failing with 503. Gate change: before/after paper replay with trade count, rejections by reason, net P&L and max drawdown. Stop and report if trades drop sharply.
- [ ] Drift log: every Kite basket answer stored next to the model's figure for the same basket; a weekly summary of the gap. Alert if the model goes more than 1% below Kite.
- [ ] Tests first for each item; full suites and the `apply_execution` benchmark (order path) green in Docker.

### Phase M5: Money needed on the paper pages (frontend)

Branch off `zerodha_frontend`.

- [ ] Broker console: margin source badge ("Zerodha exact" / "model estimate" / "unknown") and the SPAN / exposure / expiry-day breakdown under "Margin used".
- [ ] Options strategy page: a "Money needed" card: margin now, margin on expiry day, recommended money, headroom in the account. Red when headroom is negative.
- [ ] Verified against the real backend response, not sample data.

### Phase M6 (later): exact SPAN for backtests

- [ ] Nightly download of NSE's SPAN file next to the existing ingestion; parse NIFTY risk arrays (port of the notebook's `parse_spn`).
- [ ] Backtests use the file's SPAN where a day has one, the scenario model otherwise, and say which in the assumptions.

---

## 4. Order at a glance

| Order | Phase | What the user gets |
|---|---|---|
| 1 | M0 | The exposure question settled on Zerodha's own numbers |
| 2 | M1 | One tested margin model, shared by broker and backtest |
| 3 | M2 + M3 | Every backtest says how much capital the strategy really needed, and when |
| 4 | M4 + M5 | Paper trading shows margin per strategy, whether it is exact, and how much money to keep |
| 5 | M6 | Exact SPAN in backtests |
