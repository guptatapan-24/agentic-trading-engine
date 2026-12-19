# ATR band: one band per session

Phase 2 of `ATR_BAND_INTEGRATION_PLAN.md`. This page describes what is stored, how the band is named, when it counts as stale, and who reads it. Nothing here changes a trading decision: the entry gate and the exit gate still see the same numbers as before. What changed is that the band is now recorded once, with an id, and the ledger and chart show that record.

## The band record

Table `SessionBand` (`apps/strategies/models.py`, migration `0017`). One row per instrument, session date, multiplier `k` and band id.

| Field | Meaning |
|---|---|
| `instrument`, `session_date` | What the band is for. `session_date` is the date of the bar's `window_end`, as `build_observation` already uses it. |
| `k` | The ATR multiplier (`rps_atr_multiplier`, 0.75). |
| `band_id` | `YYYYMMDD:<prior_close to 2 dp>:<atr14 to 2 dp>`, for example `20261217:25652.20:235.04`. It is the `band_engine` format. |
| `prior_session_date` | Date of the daily row the band was built from (the feature cutoff). |
| `prior_close`, `prior_close_source` | The close used as the centre, and where it came from. `DAILY_BAR` today. `OFFICIAL_CLOSE` is Phase 8. |
| `atr14` | Wilder ATR14 of that daily row. |
| `support`, `resistance` | `prior_close - k * atr14` and `prior_close + k * atr14`. |
| `put_wall`, `call_wall`, `walls_observed_at` | The OI walls from the session's first chain read. Null until a chain has been read. Never overwritten. |
| `computed_at` | When this row was built (UTC). |
| `stale` | See below. |

Prices are stored as floats, not decimals, so the entry observation gets the same numbers whether it computes the band or reads it back. `band_id` does not contain `k`. Two strategies on the same instrument with different multipliers have the same id and different numbers, so every lookup filters on `k` as well.

## One band, built once

`session_band.current_band(instrument, session_date, features=..., k=..., now=...)` builds the band from the last daily row strictly before the session, the same cut `rps.build_observation` makes. It returns the stored row when the latest row for (instrument, session, `k`) has the same `band_id`. Otherwise it stores a new row.

A band rebuilt during the session (a daily bar arrived late or was corrected) therefore gets a new id and a later `computed_at`. The older row stays. That is what makes a roll visible on the chart and, in Phase 3, lets the entry gate wait after one.

If the same id comes back after a different one (the daily source flip-flops), the existing row is returned and no duplicate is made.

## Stale

A band is stale when the daily row it was built from is not the previous trading day:

```
stale = prior_session_date != nse_calendar().previous_trading_day(session_date)
```

The calendar is the shared holiday list (`NSE_TRADING_HOLIDAYS`). The remote feature database has lagged by one session before (6 Nov 2026); that is the case this flag is for. Nothing is blocked in Phase 2. The flag is stored, shown in the ledger and chart, and raised as an alert.

## The freshness job

Celery task `apps.strategies.tasks.session_band_freshness`, scheduled once a minute (`session-band-freshness`, routed to the `strategy_evaluation` queue). It acts only on trading days:

- **09:00 to 09:15 IST.** Builds today's band for every enabled option strategy's instrument that has none yet. A feature source that is down is logged and tried again next minute.
- **09:16 to 09:44 IST.** If an enabled option strategy has no band for today, or its band is stale, writes an `AuditEvent` of type `BAND_STALE` (aggregate `StrategyInstance`, `data.reason` is `MISSING` or `STALE`). One alert per strategy per session. It is an alert only.

## Who reads the band

| Reader | How |
|---|---|
| Entry (`prepare_option_context`) | `_observation_with_features` calls `session_band.live_band` before `build_observation`, passes the band in, and records the walls from the main chain. The id is on the observation (`band_id`), on every refusal (`measured.band_id`), on the `OptionSelectionSnapshot` (`band_id`) and in the plugin's state as `entry_band_id`. |
| Exit (`_live_hold_view`, `_exit_gate_context`) | Reads today's band the same way. The hold view and the exit-gate payload carry `band_id` (today's) and `entry_band_id` (the band the trade was opened in). The exit decision itself is untouched. |
| Ledger (`reporting._run_row`) | A row that names a band id takes `atr_support` and `atr_resistance` from that `SessionBand`. New fields: `band_id`, `band_stale`, `position_in_band` (0 at support, 1 at resistance), `to_support`, `to_resistance` (points). Hold and exit rows also carry `entry_band` (`band_id`, `support`, `resistance`). One query fetches every band on the page. Rows with no band id (older rows) keep their old numbers, and the new fields are null. |
| Chart (`reporting.atr_bands`) | Each bar takes the latest band computed at or before its `window_end`, so a mid-session rebuild is a step. A bar before the session's first band takes that first band. Each point carries `band_id` and `stale`. A date with no stored band keeps the old rule (the band of that date's first ledger row). |
| Options Lab replay | `ReplayStrategy.begin_session` builds one band per session with the same function on an in-memory store, with no database. Entries and exits record `entry_band_id` and `exit_band_id` on the trade. |

If the band cannot be stored (the database refuses the write), the failure is logged and the observation is computed from the daily features exactly as before. A band problem cannot stop an entry or an exit.

## Why a hold row used to show the wrong band

On a hold or exit row the ledger fell back to the band of the entry snapshot, and the chart drew the band of the first ledger row of each date. On 17 Dec the exit at 10:00 showed 15 Dec's entry band (25,645.53 to 26,126.17) while the live band was 25,417.16 to 25,887.24. The daily input was not late; the row simply displayed the entry band (Phase 0.1). The chart then drew that first row's band for the whole day (Phase 0.2). Both now read the stored band by id.

## What this phase does not do

It does not gate entries, change exits or move strikes (Phases 3 to 5). It does not use the NSE official close (Phase 8). It does not change `finflock_options.py`.
