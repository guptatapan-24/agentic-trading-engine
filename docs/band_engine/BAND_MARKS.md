# ATR band: mark validation and the running P&L

Phase 6 of `ATR_BAND_INTEGRATION_PLAN.md`. The exit change ships **off** (`band_marks_validation` false). The running-P&L change is reporting only and is on.

## Why

On 17 Dec 2026 the exit of trade 2 drew a running P&L of -15,744, then -6,584, then +9,684, then +1,699: the real result was the last figure. On 15 Dec the same exit drew +9,553 and ended at +2,191. The series adds a point after every fill and marks every leg that has not traded yet at its last fill price, which for a wing sold six minutes after the shorts were bought back is the price it was bought at a day or two earlier.

## Exit gate: `band_marks_validation`

`gate_runtime.check_marks(gate, position, snapshot)` runs `band_engine.validate_marks` on the quotes the gate just used. A structure's marks are invalid when:

- the cost to close (sum of leg mids, shorts bought back, longs sold) is outside `[0, width]`;
- the unrealised P&L that cost implies, `(credit - cost) x units`, is outside `[-(width - credit) x units - 1, credit x units + 1]`;
- a leg's quote is older than the gate's own age limit (60 s live, 930 s on a delayed PAPER session, not the module's fixed 60 s), or a leg's spread is wider than 25% of its mid, or a leg has no quote.

`evaluate_exit_with_band`, with the switch on, after the band-break check and the `BAND` target:

| Gate decision | Marks invalid | Result |
|---|---|---|
| EXIT on a 15-minute close beyond the band (`band_exit_enabled`) | any | exit, as in Phase 4 |
| expiry-day time exit, stale-quote emergency exit, session holds | any | returned first, unchanged |
| EXIT: `HARD_STOP_LOSS`, a favourable exit, `PROFIT_TARGET_n` | yes | **DEFER**, reason `MARKS_INVALID`, alert, detail says what was invalid and which exit waits |
| HOLD, or the gate's own DEFER | any | unchanged; a hold carries `marks_valid` 1.0 or 0.0 in its metrics |

Differences from the reference `ExitGate`: the reference defers before the time exit; here the expiry-day time exit is never deferred (a stuck deferral would carry the position through expiry). The decision's metrics gain `marks_valid` only while the switch is on. With it off the decision, the metrics and the saved gate state are the gate's own (tests).

## Running P&L (`reporting.strategy_pnl`)

- **One point per entry or exit.** Fills on option contracts that belong to one rebalance run (`OrderIntent.rebalance`, one entry or one exit decision, however many stages) give one point, after the run's last fill. Other fills (stocks, fills with no run, internal crosses, settlements) keep one point each. `strategy_pnl(instance, complete_structures_only=False)` is the old series. Every point kept is the point the old series had at that fill; the totals, legs and the final figure are the same.
- `trade_points` was not used as the plan suggested: it only finds the fill that leaves flat and the fill that returns to flat, so it cannot see where an exit starts. The rebalance run is the unit the engine itself stages (hedges first, shorts after the fill ratio; on an exit, shorts first).
- **`marks_valid`**: true when nothing is open; for an open structure that matches the instance's recorded legs, whether the unrealised P&L is within `[-(max loss x units) - fees to open - 1, credit x units + 1]` (credit and width from `build_position`); `null` when the open legs are not the recorded credit structure (half built or half closed, a stock, no record). `marks_fresh` and `marks_complete` are unchanged.

## Not verified here / risks

- **WIDE is strict for cheap legs.** The 25% spread limit flags a wing worth 2 points with a 0.5 spread. The Options Lab spread model (half spread 0.25, doubled on thin strikes) gives 25% to 50% on a 2-point leg, and real books near expiry are often as wide. With the switch on, stops and targets may wait more often than expected, with only the band break and the time exit as backstops. Phase 10 must report how often `MARKS_INVALID` fired, how many bars a stop waited, and what the deferred stops cost, before the switch is turned on.
- The before/after on real fills needs the deployed database: `docs/band_engine/pnl_before_after.py`.
