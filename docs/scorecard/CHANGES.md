# Strategy Scorecard: changes against the analyst's notebook

Reference: `strategy_risk_scorecard.ipynb` (analyst). Place the file in `reference/` for traceability. The formulas, status rules and rating rules are ported unchanged in `apps/scorecard/core/metrics.py`. The notebook's `self_test()` runs as a unit test and at the start of every scoring run; a run is not published if it fails.

## Kept exactly as the analyst defined them (not changed)

- All 13 measures and their formulas: 252 periods, ddof=1, Sortino downside deviation, CVaR as the mean of weeks at or below the 5th percentile, profit factor counting a break-even trade as a loss, the 365-day CAGR year.
- Status thresholds 350 / 90 / 60 / 40 / 20 and the per-tier status table, including the Calmar rule.
- Rating rules, including Sharpe above 2 rated "Look closer", Sortino rated relative to Sharpe, and CVaR rated relative to the average week. A rating is shown only when the status is OK.
- Data tiers 1, 2 and 3, and the ledger + screen-snapshot backfill logic (`core/backfill.py`).
- The output schema of `scorecard.json`, served at `GET /api/v1/scorecard/scorecard-json/` with `example_data: false`.

## Changed, because the notebook would break or give wrong numbers

| # | Change | Why | Test |
|---|---|---|---|
| C1 | Trading days come from the shared `nse_trading_calendar` table (IBKR trading hours + the stored NSE holiday list + settings + admin edits), not the `NSE_HOLIDAYS` string | A hard-coded list goes stale every year | `test_calendar_expected_bars_and_sync` |
| C2 | No example or synthetic data path (`RUN_EXAMPLE`, `build_example` removed); a guard test fails the build if one appears; imports reject `example_*` | Only the engine's real numbers | `test_no_synthetic_data_in_runtime_code`, `test_example_data_is_rejected` |
| C3 | Expected bars per session come from the calendar: every bar label from open to close inclusive, i.e. 76 at 09:15–15:30 (the analyst's number; the 15:40 close in the spec was wrong, 21 Dec 2026) | The notebook's constant 76 is hard-coded; the calendar is the source | same |
| C4 | No silent ₹2 lakh capital: capital history per strategy, and without capital the return measures are not computed ("Capital not configured"). Capital changes are cash flows: r_t = (E_t − flow_t) / E_{t−1} − 1, with measures on the time-weighted NAV | The notebook's `pct_change` would count an added ₹1 lakh as a +50% day | `test_constant_capital_matches_the_notebook_exactly` (identical when capital is constant), `test_capital_increase_is_a_cash_flow_not_a_return` |
| C5 | Trades: Strategy Engine strategies use their position records (fills rebuild as a cross-check); terminal strategy instances use flat-to-flat round trips of their own attributed fills (one structure at a time, so this is position-level) | Uses the engine's records, as the spec asks | `test_engine_strategy_uses_engine_positions` |
| C6 | An option leg held through expiry is settled at intrinsic value from the underlying's IBKR close on expiry day, not an assumed 0 | An in-the-money leg is not worth 0 | recorder `settle_expired_legs` |
| C7 | PAPER and LIVE are scored separately everywhere | Never mixed | all result rows carry a mode |
| C8 | Reconciliation on every run: the recorded realised net vs the engine's own books (attributed-fill P&L panel / engine positions), tolerance ₹1; a mismatch is a red flag and the result says "Unreconciled". Not against IBKR per strategy: IBKR has no per-strategy P&L. | Catches recording errors | `test_unreconciled_instance_is_flagged` |
| C9 | The entry credit of a multi-leg trade is the cash of the fills that build the position (until the first fill that reduces a leg). The notebook counted only fills with the identical timestamp. | The terminal fills legs seconds apart, which would understate the credit | `test_credit_counts_legs_filled_seconds_apart` |
| C10 | The equity starting point is the trading day before the first day (calendar), not a business day (which can be a holiday) | Holidays | covered by the run tests |
| C11 | The risk-free rate is per currency (INR 5.3% by default). A USD strategy gets no Sharpe, Sortino or CAGR rating until a USD rate is set. | The INR T-bill is wrong for USD strategies | `test_usd_instance_has_no_assumed_risk_free_rate` |

## Additions (information only, never rated)

- **Time in market:** the share of scored days with a position open at the close. It shows how much of a high Sharpe comes from flat days counted as 0% returns (the analyst's own caveat).
- **Data quality:** bar coverage, not-evaluated bars, duplicates, carried-forward days, stale marks, a missing close snapshot, unattributed fills on the account, trade-source mismatch, reconciliation.

## Open points (no change made)

- The Sortino-relative-to-Sharpe and CVaR-relative-to-average-week ratings make low-return strategies Red flag easily. Kept as the analyst defined them.
- The JSON export moved to `/scorecard-json/` because the terminal does not route URL paths ending in `.json`.
