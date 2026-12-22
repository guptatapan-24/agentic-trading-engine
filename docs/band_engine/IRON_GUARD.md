# Iron guard: exits for 1-minute iron butterflies and condors

Source: the analyst's notebook "Iron Butterfly / Iron Condor on NIFTY50: exit and risk fixes" (22 Dec 2026), built from the
18-21 Dec ledger of the 1-minute iron butterfly. The 5-minute strategies were not changed.

## What went wrong

On 21 Dec spot opened about 170 pts below the 25,800 short strikes and stayed out of the band all day. The position kept
holding because every exit read P&L only, and capture sat between -2% and 7% while the position carried short gamma into
expiry. There was no profit protection, and peaks could come from opening-minute marks.

## What runs now

`gate_runtime.evaluate_exit_with_band` runs the analyst's vendored gate first (unchanged) and the band break second, as
before. Then, for an iron butterfly or condor (a short put and a short call) on a 1-minute strategy, the iron guard
(`option_analytics/iron_guard.py`) checks, in this order:

| Code | Rule | Default |
|---|---|---|
| `LOSS_LIMIT` | smoothed capture <= -x of the credit | x = 100% |
| `SPOT_GUARD` | spot beyond short put - guard / short call + guard on 2 bars in a row, or more than 1.5 guards past a short on one bar | guard = min(75% of credit, 1 x today's ATR14) |
| `PROFIT_TARGET` | smoothed capture >= target | 50% |
| `PROFIT_LOCK` | after the peak reached 25%, capture falls to 50% of the peak | 25% / 50% |
| `PRE_EXPIRY_CARRY` | from 15:10 on the session before expiry, spot more than half a guard past a short | 15:10 / 0.5 |

* Smoothed capture is the median of the last 3 in-session bars, reset each session. Bars ending at or before 09:16 (the
  opening minute) and bars outside 09:15-15:30 never feed it or the peak.
* The guard is anchored on the short strikes, not on the band centre.
* Today's ATR14 is read from today's session band (live: the band the hold view already loads; replay: the session's
  band). When only the entry ATR is known it is used, and the row says `STALE_INPUTS` (`guard_inputs_stale = 1`).
* `SPOT_GUARD` and `PRE_EXPIRY_CARRY` read spot only: they exit on a plain hold or a stale-quote deferral, protectively,
  and skip the marks check, like the band break. The three P&L rules turn only a plain hold into an exit, and they go
  through the marks check when `band_marks_validation` is on.
* An exit the gate already decided (hard stop, favourable exits, expiry-day 14:45, stale-quote emergency) is kept.
* On a hold, the ledger text gets the guard line: `...; guard 25,710.00-25,890.00 (90 pts), smoothed capture 2%, peak 7%,
  lock not armed`. The metrics carry `guard_*` fields.
* State lives in `exit_gate_state["guard"]`, idempotent per bar like the gate's own.

## Switch and thresholds

`iron_guard_mode`: `AUTO` (default, on for `1m` only), `ON` (any timeframe), `OFF`. With it off the decision and the
saved state are exactly the gate's, which `tests/test_iron_guard.py` checks. Every threshold can be overridden per
strategy with `iron_guard_<field>` (fields of `iron_guard.GuardConfig`, e.g. `iron_guard_profit_target: 0.4`,
`iron_guard_carry_from: "14:50"`). They are the analyst's starting values, to be tuned on our own history.

## Not changed

* The analyst's vendored gate (`finflock_options.py`) and its 26 tests.
* The ledger columns RPS / IV score / TQS / ATR band: they are the entry values by design (the row says so); the live
  values are in the hold line. The analyst read them as "never refreshed".
* The band cool-down (`band_gate.STOP_REASONS`) does not count guard exits as stops.

# Condor profit lock

Source: the analyst's "Nifty iron condor: what went wrong with the exits" (22 Dec 2026) and his `iron_condor_engine.py`.
Trade 3 captured 65% of its credit on 22 Dec; nothing protected that profit and it fell through zero to the stop.

## The rule

Iron condors only (short put strike below the short call strike), every timeframe, on every bar with fresh quotes:

* **capture** = share of the credit kept if all four legs were closed now at tradable prices (shorts bought at the ask,
  wings sold at the bid), in percent;
* **best** = highest capture so far;
* **armed** once best reaches **50%**;
* **exit** (`CONDOR_PROFIT_LOCK`) when capture <= best - **20 points**: a normal close of all four legs, shorts first.

On his bars: Trade 3 exits at 42% after its 65% peak; Trade 1 (largest pullback 13 points after 50%) is held to 98%.

* A bar without fresh quotes (the gate defers) is skipped: stale prices never move `best` and never trigger the lock.
* It only turns a plain hold into an exit. The gate's own exits (hard stop, expiry-day 14:45, emergency, band break, iron
  guard) are kept. With `band_marks_validation` on, a lock exit on invalid marks waits (`MARKS_INVALID`).
* On a hold the ledger line gets `; condor lock: capture 55%, best 65%, floor 45%`, and the metrics carry
  `condor_lock_*`. State is `exit_gate_state["condor_lock"]`, idempotent per bar.
* A 1-minute condor also has the iron guard: its 50% profit target (mid prices) closes the trade first, so there the lock
  is the backstop.
* A lock exit is a profit exit, not a stop: it is not recorded for the band cool-down.

Settings: `condor_profit_lock_enabled` (default true), `condor_lock_arm_pct` (50), `condor_lock_giveback_pct` (20). An
impossible pair (giveback above arm, or outside 0-100) falls back to 50 / 20, as his engine refuses it.

## From the same report, not in this change

* Rule 2 (keep the 50%-of-max-loss stop only when it saves 3x the closing cost; size to the full max loss): a risk
  decision, left as it is.
* Rule 4 (no re-entry the day of a stop; TQS hard): already built, behind `band_gate_cooldown` and `band_gate_hard_scores`
  (off).
* Rule 5 (alert if a leg stays open 60 s after an exit starts) and the reporting fixes (P&L line, session to 15:40,
  official close for ATR): separate work.
