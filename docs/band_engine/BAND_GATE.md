# ATR band: the entry gate

Phase 3 of `ATR_BAND_INTEGRATION_PLAN.md`. The gate decides whether a scored candidate may be entered, using the session band (`BAND_ENGINE.md`) and a cool-down kept in the strategy's state. **Every switch ships off.** With all of them off nothing in this page runs, and entries are the same as before.

## What it checks

`band_engine.entry_gate` (vendored, see its header for the local changes) with the settings below. A reason is **hard** (blocks) or **graded** (counts towards `band_max_graded_fails`).

| Switch | Reasons | Kind |
|---|---|---|
| `band_gate_hard_scores` | `EV_NOT_POSITIVE` (net EV ≤ `band_ev_floor_rs`), `POP_BELOW_FLOOR` (POP under the family floor), `TQS_BELOW_THRESHOLD` (TQS under `rps_tqs_threshold`) | hard |
| `band_gate_cooldown` | `COOLDOWN_AFTER_STOP` (a stop earlier in the same session), `BAND_ROLLED_RECHECK` (the band changed less than `band_reentry_gap_min` minutes after the last evaluation), `POST_STOP_RPS_BELOW` (the previous trading day had a stop and RPS is under `band_post_stop_min_rps`) | hard |
| `band_gate_position` | `OFF_CENTRE`: position in the band outside `band_p_min` to `band_p_max` | hard |
| `band_gate_walls` | `NO_PUT_WALL_AT_SUPPORT`, `NO_CALL_WALL_AT_RESISTANCE`: a wall missing, or further out than the band edge plus `band_wall_slack` × half-width | hard |
| `band_gate_shorts_outside` | `SHORTS_INSIDE_BAND` | graded |
| always, once any switch is on | `BAND_STALE` (no band, a stale band, or a band for another session) | hard |
| always, once any switch is on | `BAND_LATE` (band built after 09:15 IST), `NEAR_ATM_LOW_POP` | graded |
| always, once any switch is on | `TOO_MANY_GRADED_FAILS` (more than `band_max_graded_fails`) | hard |

The gate applies to the families in `band_gate_families` (default `["IRON_CONDOR"]`). An entry is a family name (`IRON_CONDOR`, `IRON_BUTTERFLY`, `CREDIT_SPREAD`) or a strategy key (`PUT_CREDIT_SPREAD`). A candidate of another family is never touched, even in the same auto-selector run. A put or call spread has no strike on one side; that side is placed where it fails no check.

What it reads, per candidate: POP from `pop`, net EV (rupees, per trade, after costs) from `net_expected_pnl`, TQS from `tqs`, strikes from the legs, and the credit in **points per unit** (`entry_cashflow ÷ (units × multiplier)`, pinned by a test against the legs' own bid and ask). The TQS threshold is the strategy's `rps_tqs_threshold` and the POP floor is the family's floor from the selector's own configuration, so the gate and the selector cannot disagree. The walls are the session band's (first chain read of the session, never overwritten).

All times are converted to IST before they reach the engine, whatever zone they arrive in.

## Where it runs

1. `selection.select_strategy(..., entry_filter=None)`. After a candidate has been scored and has cleared the hard gates and the net-P&L floor, the filter is called and returns reasons. A candidate with reasons is left out of `eligible`; the reasons are stored on `candidate.band_gate` (`None` = no filter ran, `[]` = let through).
2. `runtime.rank_candidates(..., band=None, cooldown=None)` builds the filter (`band_gate.make_entry_filter`) only when a switch is on. Each evaluation in the ledger's `rankings` then carries `band_gate`: `allowed`, `hard`, `graded`, `reasons`, `band_id`, `position_in_band`. A blocked candidate is `eligible: false` with `rejection_reason` starting `BAND_GATE:`. If that leaves no winner, the reason text says `blocked by the band entry gate (<structure>: <reasons>)`.
3. Live: `prepare_option_context` loads the session band row by id (`session_band.stored_band`) and the cool-down from state, and returns the updated cool-down as `band_cooldown`.
4. Replay: `ReplayStrategy` holds one `CooldownBook` for the run and records the session's walls on its first chain read.

A band that cannot be found blocks with `BAND_STALE` when the gate is on. (With the gate off a missing band never stops an entry; see `BAND_ENGINE.md`.)

## The cool-down in state

`state_data["band_cooldown"]`:

```json
{"stops": {"IRON_CONDOR": "2026-12-17T10:00:00+05:30"},
 "last_eval": {"IRON_CONDOR": {"band_id": "20261217:25652.20:313.39", "at": "2026-12-17T10:05:00+05:30"}}}
```

The plugin writes it on both the no-action path and the entry path, and keeps it through the reset after an exit. A missing or unreadable record is read as empty. The key is absent until the gate is on or a stop is recorded. Since Phase 4 a hard stop or a band break writes the stop into it, whether or not the gate is on (`BAND_EXIT.md`), so switching the gate on later does not start from an empty book.

`BAND_ROLLED_RECHECK` blocks one evaluation: the engine records the evaluation it was asked about, so the next bar on the same band passes. That is the reference module's behaviour and was left as received.

## Parameters

All in `risk_profile_presets.json` `base`, the parameter schema and `COMMON_DEFAULTS`. Defaults reproduce today's behaviour.

| Parameter | Default |
|---|---|
| `band_gate_families` | `["IRON_CONDOR"]` |
| `band_gate_hard_scores`, `band_gate_cooldown`, `band_gate_position`, `band_gate_walls`, `band_gate_shorts_outside` | `false` |
| `band_ev_floor_rs` | `0` |
| `band_reentry_gap_min` | `15` |
| `band_post_stop_min_rps` | `55` |
| `band_p_min`, `band_p_max` | `0.30`, `0.70` |
| `band_wall_slack` | `0.25` |
| `band_max_graded_fails` | `1` |

The engine's own `FINFLOCK_BAND_*` environment variables are not read; nothing is added to `.env.example`.
