# ATR band: the band-break exit, the BAND profile and the touch breach measure

Phase 4 of `ATR_BAND_INTEGRATION_PLAN.md`. **Every switch ships off.** With `band_exit_enabled` false, `exit_profile` not `BAND` and `rps_breach_measure` `SETTLEMENT`, every exit decision, every gate state and every breach number is what it was before. The vendored `finflock_options.py` is not edited.

## The wrapper

`gate_runtime.evaluate_exit_with_band(gate, position, snapshot, saved, *, entry_band, bar_close, bar_end, parameters)` runs the analyst's gate first (so its state, peak capture, recent spots and stale count, moves exactly as before), then applies the rules below in the reference module's order. It returns `(decision, saved)` like `evaluate_exit`.

| Step | Rule |
|---|---|
| 1 | The gate's decision is returned as it is when it is a session hold (`OUTSIDE_SESSION`, `CLOSING_PRINT_IGNORED`), the expiry-day time exit (`EXPIRY_DAY_TIME_EXIT`, at 14:45 or later) or the stale-quote emergency exit. The time exit therefore wins over a band break. |
| 2 | With `band_exit_enabled` and an entry band: on a **15-minute close** the bar's close is compared with the triggers. Below the lower trigger is `BAND_BREAK_DOWN`, above the upper is `BAND_BREAK_UP`. It wins over whatever the gate decided: a deferral on stale quotes, the hard stop, a favourable exit. The exit is protective (the wider limit offset, an alert). |
| 3 | With the `BAND` profile, a plain `HOLD` whose capture is at least `band_profit_target_capture` exits as `PROFIT_TARGET_<n>` (`n` = the target in percent, 70 by default). Not protective. A deferral, a stop or any other decision is never turned into the target. |
| 4 | Otherwise the gate's decision is returned. |

**Triggers**, as in `band_engine.ExitGate`: `lower = max(support − buffer, short put)` and `upper = min(resistance + buffer, short call)`, with `buffer = band_exit_buffer_atr × ATR14` of the **entry band**. A side the structure did not sell has no trigger, so a put credit spread is not closed by a rally and a call credit spread is not closed by a fall. (The reference module only covers the condor; this is the one extension.)

**The entry band is frozen.** The exit reads it by `entry_band_id` (`state_data` live, the position in the replay), never today's band. Live reads the stored `SessionBand` row; if the row is gone, the id itself (`YYYYMMDD:prior_close:atr14`, two decimals) is enough to rebuild it. A trade with no entry band id (opened before Phase 2) has no band exit.

**The 15-minute close.** A bar whose IST end minute is 0, 15, 30 or 45. On 1m and 5m strategies the other bars run no band check; on 15m it runs on every bar. **On 30m and 1h strategies every bar ends on a 15-minute mark, so it runs on every bar and the check is as coarse as the bar**: a 1h strategy compares one close an hour, not four. Results for those timeframes must say so. The close is the bar's close (`bar["close"]` live; in the replay the spot at the bar end, which is the minute close), not the quote spot used for the option marks.

**Metrics**, on every bar with the switch on and a known entry band (also on a deferred bar): `entry_band_id`, `band_check_ran` (1 or 0), `bar_close`, `lower_trigger`, `upper_trigger`. They are not added while the switch is off, so the ledger payload is unchanged.

## The BAND profile

`exit_profile = "BAND"`: the hard stop (`exit_stop_loss_fraction`, 50% of max loss by default) and the expiry-day time exit of the max-EV configuration; no profit lock, no expiry-eve lock, no giveback; plus the profit target and, if `band_exit_enabled`, the band break. The default profile (`DEFAULT`: max-EV for the auto selector, favourable for the rest) is not changed.

## Reason codes

New, in `gate_runtime.BandExitReason`: `BAND_BREAK_DOWN`, `BAND_BREAK_UP`, `PROFIT_TARGET_<n>` (any whole number; `PROFIT_TARGET_70` is a named member). The vendored `ExitReason` is untouched. No list of exit reasons exists elsewhere in `apps/` (labels, intelligence rules and reporting read the code from the decision as text), so nothing else needed the new codes.

## Recording stops for the cool-down

When the gate's action is `EXIT` with reason `HARD_STOP_LOSS`, `BAND_BREAK_DOWN` or `BAND_BREAK_UP` (`band_gate.STOP_REASONS`), the plugin writes the stop for the strategy's family into `state_data["band_cooldown"]` at the bar's end, in IST (`band_gate.record_stop`). The replay does the same on its run-wide `CooldownBook`. It is a record only: it is written whether or not the entry gate is on, and it survives the reset after an exit (Phase 3). A time exit, a profit target or a favourable exit is not a stop.

## Touch breach measure

`rps_breach_measure` in `entry_signal`: `SETTLEMENT` (default; the approved definition, unchanged) or `TOUCH`, where each side's probability is `min(1, 2 × settlement probability)`, the reflection rule for a driftless path. The per-side figures, the strike breach and a one-sided structure's total are doubled; a two-sided total is the capped sum of its sides, as `selection.strategy_breach_probability` sums them (that function is unchanged). `moneyness.settles_itm_probability` stays a settlement fact. Only with `TOUCH` does the result name the measure (`breach_measure`, and the method string `DETERMINISTIC_GBM_TOUCH_2X_SETTLEMENT_CONTRACT_IV`); the default output has no new key. Any other value raises `ValueError`.

## Parameters

In `risk_profile_presets.json` `base`, the parameter schema and `COMMON_DEFAULTS`.

| Parameter | Default |
|---|---|
| `band_exit_enabled` | `false` |
| `band_exit_buffer_atr` | `0.10` |
| `band_profit_target_capture` | `0.70` |
| `rps_breach_measure` | `"SETTLEMENT"` |
| `exit_profile` | `"DEFAULT"` (new choice: `"BAND"`) |

Nothing is added to `.env.example`.
