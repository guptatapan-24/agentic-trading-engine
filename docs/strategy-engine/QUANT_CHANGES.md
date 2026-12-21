# Strategy Engine v2.0.0: quant and wiring changes against the analysts' reference

Reference: `reference/finflock_strategy_engine.py` (analysts' package, kept unchanged in this folder).
Rule followed: formulas, thresholds, check IDs, the stage machine, ranking and exit rules are ported unchanged.
Only wiring errors and clear bugs were fixed. Judgement calls are listed at the end and were not changed.
Every fix has a test in `tests/strategy_engine/`.

The board regression test (`test_board_pcs_ccs_ic_decisions_equal_the_reference`) runs the reference's own PCS / CCS / Iron Condor functions and ours on the same inputs. It requires identical candidates, check results, ranks and net EV.

## 1. Desk decisions applied (19 Nov 2026)

| Topic | Reference | Engine now | Why |
|---|---|---|---|
| Credit exits (PCS, CCS, IC, IB, delta PCS, CSP, selector credit picks) | Loss limit when cost to close ≥ 2× credit; profit target at 60%; time exit 15:00 on the session before expiry; thesis break | The terminal's existing exit gate (`finflock_options.ExitGate`), called unchanged with the live engine's defaults. Hard stop at 50% of max loss. Expiry-day exit at 14:45. FAVOURABLE profile: 90% profit lock, 80% expiry-eve lock from 14:30, giveback guard after a 70% peak and a 35-point drop, minimum ₹250 locked per lot. MAX_EV profile for the RPS selector. Stale quotes defer the decision, with an emergency exit when spot is ≥ 0.5 ATR beyond a short strike. The gate runs once per 5-minute bar. | Desk: "existing engine numbers only". This also resolves Q9 and the undefined `exit_plan.emergency_rule`. |
| Thesis break for credit positions | Exit | Logged as `THESIS_BREAK_INFO` only | Existing numbers only |
| Time exit for credit positions | 15:00 the session before expiry (capital plan) | Expiry day 14:45 (existing gate) | Desk: "engine's numbers". This **overrides the analysts' capital-plan rule** for credit structures. |
| Calendar, straddle, futures exits | Analysts' rules | Unchanged (analysts' rules) | Desk |
| Exit order type (Q16) | Natural limit, 60 s timeout, retry | Market orders (`execution.exit_order_type = MKT`), the live engine's order policy | Match the live engine's exit routine |
| Q11: daily loss limit | Realised P&L only | Realised P&L plus the latest mark of every open engine position. Without a mark, R6 reports UNAVAILABLE and the entry gate closes. | Desk delegated; the stricter, more reliable reading |
| Q12: one-sided limit (R5) | Only LONG / SHORT positions counted | A NEUTRAL structure's maximum loss counts toward both sides. A NEUTRAL candidate is checked against the larger side. | Desk delegated; each side of a condor carries one-sided risk |
| Roles | Admin token or localhost | No role check (desk). Every control action is audited with the user name, or UNKNOWN. | Desk |

## 2. Wiring fixes

| ID | Location | Before | After |
|---|---|---|---|
| Q1 | `core/data_hub.py`, `broker_adapter.py` | The lot came from the chain multiplier, or from a `size_increment` that the chain never returned. For NIFTY (multiplier 1) the lot was therefore missing. Registry default 65. | Lot = ceil(minSize / sizeIncrement) × sizeIncrement from IBKR contract details (the terminal's live rule). Units per lot = lot × multiplier. Without a lot, the chain input is UNAVAILABLE. The per-run config sets `lot_size` and `strike_step` to None before IBKR fills them, so there is never a fallback. Note: the reference's `Config` deep-copies the registry, so the "shared registry is mutated" concern was not real. |
| Q2 | `core/strategies/options.py` `order_units`, futures sizing | Lots when multiplier > 1, else lots × size increment (which was missing, so 1 unit) | IBKR quantity in contracts = lots × exchange lot, the live engine's convention. P&L = price difference × contracts × multiplier. |
| Q3 | `broker_adapter.py` | — | IBKR `modelGreeks.impliedVol` and `OPTION_IMPLIED_VOLATILITY` are decimals, and so is realised vol. Confirm on the first `check-ibkr`. |
| Q4 | `core/data_hub.py` | ±8% of spot × 4 expiries (about 660 contracts per cycle) | Every strike within ±4%, then only 100-point strikes out to ±7%, first 3 expiries (about 340 contracts, 9 gateway requests of 42). New registry entries `data.quote_universe_*` (IMPLEMENTATION_DEFAULT). The gateway has one worker shared with live trading. |
| Q5 | `core/regime.py` | Every evaluation counted toward the 2 confirmations, including manual clicks, the CLI and every 5-minute cycle overnight | Counts only a scheduled, in-session cycle at least one cycle after the previous counted one. Others are logged with `counted = false`. |
| Q7 | `core/engine.py` | An OFF peer disappeared from the RPS selector's pool | Peers are always evaluated when the selector is not OFF. An OFF peer is labelled "evaluated only as an input to the RPS selector" and is never executed. |
| Q8 | `core/engine.py`, `risk.py` R7 | Same legs could be queued by the selector and the peer | One leg set per cycle; ties go to the selector. The duplicate stays on the board with the reason. R7 also checks legs queued in the same cycle. |
| Q10 | `core/execution.py` | A rebalance trade became a position that was never closed, so R3 blocked the strategy forever | An equity rebalance trade is COMPLETED on fill |
| Q13 | `core/execution.py` | With mode DISABLED, due exits were only logged | Exits continue in the mode the position was opened in. A separate, typed "Pause exits" control (confirmation `PAUSE EXITS`) stops them, and every due exit then raises a red alert. |
| Q15 | `core/strategies/exits.py`, `futures.py` | A due time exit was silently skipped on stale quotes | A red alert "Time exit due, no fresh quotes (n ticks)" on every monitor tick. No automatic flatten. Credit positions follow the existing gate's own stale-quote rule. |
| Q17 | `core/execution.py` | Futures P&L dropped the quantity when multiplier = 1 | Price difference × contracts filled × multiplier |
| Q18 | `core/execution.py` | A partial exit fill closed the whole position, booked P&L on the full quantity and abandoned the remaining legs | Split: the filled part is CLOSED with P&L on the filled quantity; the remainder stays OPEN and keeps being managed |
| Q19 | `core/strategies/exits.py` | Time exits used the snapshot time (up to 5 minutes old) | Current IST time |
| Q14 | gateway `options/combo-orders/`, `orders/what-if/` | — | One BAG combo LIMIT order per entry (negative limit = credit) and IBKR `whatIfOrder`, both added to the gateway (additive). **Whether NSE accepts BAG combos for index options is not verified**: IBKR currently blocks NSE API orders, and this is rollout step 5. |

## 3. Bugs found in the reference (not in the spec's list)

| ID | Bug | Fix |
|---|---|---|
| B1 | A position opened by the RPS selector was thesis-checked against the selector's own matrix row (suitable in every trend), so a put spread bought in an uptrend would never thesis-break in a downtrend | The held structure's strategy is stored on the position (`source_strategy`) and used |
| B2 | The selector sent iron butterfly and calendar candidates to TQS as put credit spreads | Each candidate is scored on its own structure and economics |
| B3 | Fills were stored after order statuses were processed, and a later commission report never updated the fill, so realised P&L was overstated | Executions are stored first, commission updates are upserted, and today's closed positions are re-booked |
| B4 | An order IBKR no longer reported (restart) stayed SUBMITTED forever, blocking R2 and R3 | After 3× the timeout: NOT_SUBMITTED if there are no executions; otherwise UNCERTAIN plus a red alert |
| B6 | Hard-coded fallbacks: butterfly strike step 50, centre 0, momentum price = yesterday's close | Removed. The input reports unavailable instead. |
| B7 | The board pipeline crashed when the account value was missing (`None × 0.06`) | Reports "needs the IBKR account value" (unavailable) |
| B8 | Unpriceable butterfly, straddle and cash-secured-put candidates disappeared silently | Shown with their checks as Awaiting data |
| B9 | An unavailable liquidity reading counted as a "thin liquidity" conflict and cut confidence by 10 points | Only an observed thin market is a conflict |
| — | `verify-paper` used a 1-unit order, which NSE rejects (whole lots only) | One lot at ₹0.05 on a put whose bid is at least ₹1, so it cannot fill |

## 4. Inputs and sources (terminal integration)

- **Market data:** the engine requests its own IBKR data (index quote and bars, implied-vol history, chain, option quotes with greeks, front future, account, positions, orders, executions) through the terminal's gateway session. It does not reuse the strategies' chains (desk decision), and no second IBKR client is opened.
- **RPS, IV score, TQS:** computed in-process with the live engine's own functions (`rps.build_observation`, `entry_signal` components, `selection.calculate_tqs`). The IV history is IBKR's index `OPTION_IMPLIED_VOLATILITY` series. The live engine uses its own stored chain IV history, so the IV rank can differ slightly. Unmeasured TQS factors (events, term slope, liquidity without OI or volume) are left out, the live rule.
- **Risk profiles:** read from `apps/strategies/risk_profile_presets.json` at run time. The analysts' registry still has the old CONSERVATIVE values (41 / 30 / 39); the terminal has the team lead's 17 Nov values (35 / 27 / 28).
- **Event calendar:** the terminal's stored calendar (Intelligence context: Finnhub and RBI). Only high-impact India events and central-bank announcements count. It is unavailable when the source has not refreshed within 26 hours. IBKR has no economic calendar; this is the only non-IBKR input.
- **Session calendar:** IBKR trading hours plus `known_exchange_holidays`.

## 5. Open for the desk (not changed)

1. **Session close is 15:30 (fixed 21 Dec 2026).** The analysts' file moves the close to 15:40 from 3 Aug 2026. The owner confirmed NSE closes at 15:30, so `session_close_for` returns 15:30 for every date, `registry.json` has one `session_close` key (15:30), and the scorecard calendar uses 15:30. The reference copy `docs/strategy-engine/reference/finflock_strategy_engine.py` is left unchanged (it still has the 15:40 rule); the regression test pins its close to 15:30 before comparing.
2. **Q6:** the Long ATM Straddle is unsuitable in weak trends (in neither list), as delivered.
3. **Q8 precedence:** the selector wins ties. Please confirm.
4. **Delayed data on the paper session.** A PAPER gateway session without live NSE subscriptions reads delayed data (type 3). The engine then evaluates (on delayed data) but the "Market data not live" gate blocks every entry, per the spec. A paper login with live subscriptions is needed for step 5.
5. **Gateway idempotency replay (observation about the live engine).** The gateway replays a repeated idempotency key forever. The terminal's `instruments.option_chain` uses a key built only from the payload, so the live engine may keep receiving the first chain it ever fetched for an underlying (new weekly expiries would not appear) until gateway command rows are cleared. The Strategy Engine uses day-scoped keys. Not changed in the live engine.
6. **Holidays (changed 21 Dec 2026):** `known_exchange_holidays` is no longer a copy in `registry.json`. `service.build_engine` fills it from `NSE_TRADING_HOLIDAYS` (`config/nse_holidays.py`), the terminal's one list (status `TERMINAL_SETTING`). The shipped registry list is empty. The ported core is unchanged.
7. The analysts' `exit_plan.loss_limit_credit_multiple` and `profit_target_pct_max_profit` remain in the registry for display but no longer drive credit exits.
