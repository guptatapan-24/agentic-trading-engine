# 1-minute strategy fixes (26 Dec 2026)

On 23-24 Dec the 1-minute iron butterfly made 7 entries in about a session and a half. The trades themselves lost
Rs 78; the 60 fills cost Rs 1,712. Each exit took minutes to finish, and a new entry followed a few minutes later.

Every rule below is `AUTO` by default: on for 1-minute strategies, off for 5-minute and slower ones, which decide,
price and time out exactly as before. `ON` / `OFF` force a rule for one strategy.

## Re-entry guard (`reentry_guard_mode`)

| Rule | Parameter | Default | Ledger status |
|---|---|---|---|
| Wait after an exit before a new entry (same session only) | `reentry_wait_minutes` | 60 | `REENTRY_WAIT` |
| Most new entries in one session | `max_entries_per_day` | 1 | `DAILY_ENTRY_CAP` |
| No new entry for the rest of the session after a losing exit | `reentry_block_after_loss` | on | `NO_ENTRY_AFTER_LOSS` |

An exit counts as a loss when, on the exit bar, the position was worth less than its credit at tradable prices. Mid
prices are used when there were no tradable quotes. With neither, the exit is not counted as a loss. 0 turns a number
rule off. The check runs before the option chain is read. It never touches an open position. The book is
`state_data["reentry_guard"]`: `{date, entries, last_exit_at}`. It survives the reset after an exit. The backtest
replay applies the same rule. Code: `apps/strategies/option_analytics/reentry_guard.py`.

## Entry quality (`entry_quality_mode`)

These rules come from the analyst's review of the 23-24 Dec condor ledger. Each one refuses a new entry and never
touches an open position.

| Rule | Parameter | Default | Ledger status |
|---|---|---|---|
| Round-trip charges plus spread at most this share of the credit at tradable prices | `entry_max_cost_to_credit` | 0.30 | `ENTRY_COST_TOO_HIGH` |
| TQS at least this, and measured | `entry_min_tqs` | 28 | `TQS_BELOW_MIN` |
| Every check passes on this many closed bars in a row | `entry_persist_bars` | 5 | `ENTRY_PERSIST` |
| Iron condor shorts placed by the session band (`band_strike_mode = BAND`) | `entry_band_strikes` | on | - |
| Condor wing in points, when `band_wing_points` is empty | `entry_wing_points` | 100 | - |

The charges follow the Zerodha schedule: Rs 20 an order, exchange 0.03503%, SEBI, 18% GST, 0.15% STT on a sale and
0.003% stamp duty on a buy. They are counted for opening and closing every leg, and the full spread is added. The
streak is kept in `state_data["entry_streak"]`; a refused or missing bar starts it again. The iron butterfly keeps
its template strikes, because its wings are already 100 points. The backtest replay applies the same rules. Code:
`apps/strategies/option_analytics/entry_quality.py`.

## Fast exits (`fast_exit_mode`)

An order counts as a fast exit when it only reduces an option position and every strategy behind it is a fast-exit
strategy. An order shared with a 5-minute strategy keeps the normal rules.

| | Normal option order | Fast exit |
|---|---|---|
| Price room past the touch | 2% (`OPTION_MARKETABLE_LIMIT_BAND_PCT`) | 5% or Rs 1, whichever is wider (`OPTION_FAST_EXIT_BAND_PCT`, `OPTION_FAST_EXIT_MIN_POINTS`) |
| Unfilled order at the broker cancelled after | 300 s (`REBALANCE_ORDER_TIMEOUT_SECONDS`, checked every 60 s) | 30 s (`OPTION_FAST_EXIT_TIMEOUT_SECONDS`, checked every 15 s) |

A marketable limit still fills at the best price on offer. The extra room only lets it fill after the quote it was
priced from has moved. After a cancel the run ends, and the next plan prices what is left from a fresh quote. An
intent not yet sent (a wing waiting for the shorts) keeps the normal limit. The run lists its fast exits in
`snapshot["fast_exit_instruments"]`.

## Alert

`OPTION_EXIT_NOT_FILLED` (critical) is raised when a 1-minute strategy still holds a leg
`OPTION_EXIT_STUCK_ALERT_SECONDS` (default 90) after its exit bar ended. That is about a minute after the exit
decision. The alert clears itself once the legs are closed.

## Not changed

- The exit rule. The analyst proposes a money stop at 2x credit, a spot limit halfway into the wing and a 50% target,
  in place of the iron guard's spot guard. This waits for both analysts to agree.
- IV history (0/20): this needs past IV data loaded, not a code change.
- The 10:53 bar left in WAITING_FOR_INPUT: this needs the server logs of that minute.
