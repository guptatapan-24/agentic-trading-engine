# 1-minute strategy fixes (26 Dec 2026)

On 23-24 Dec the 1-minute iron butterfly made 7 entries in about a session and a half. The trades themselves lost
Rs 78; the 60 fills cost Rs 1,712. Each exit took minutes to finish, and a new entry followed a few minutes later.

Every rule below is `AUTO` by default: on for 1-minute strategies, off for 5-minute and slower ones, which decide,
price and time out exactly as before. `ON` / `OFF` force a rule for one strategy.

## Re-entry guard (`reentry_guard_mode`)

| Rule | Parameter | Default | Ledger status |
|---|---|---|---|
| Wait after an exit before a new entry (same session only) | `reentry_wait_minutes` | 30 | `REENTRY_WAIT` |
| Most new entries in one session | `max_entries_per_day` | 2 | `DAILY_ENTRY_CAP` |

0 turns a rule off. The check runs before the option chain is read. It never touches an open position. The book is
`state_data["reentry_guard"]`: `{date, entries, last_exit_at}`. It survives the reset after an exit. The backtest
replay applies the same rule. Code: `apps/strategies/option_analytics/reentry_guard.py`.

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

- The iron guard thresholds: these are to be reviewed after a few sessions with the re-entry guard on.
- IV history (0/20): this needs past IV data loaded, not a code change.
- The 10:53 bar left in WAITING_FOR_INPUT: this needs the server logs of that minute.
