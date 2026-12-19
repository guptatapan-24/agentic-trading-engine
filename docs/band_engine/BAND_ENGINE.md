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
| `prior_close`, `prior_close_source` | The close used as the centre, and where it came from. `DAILY_BAR`, or `OFFICIAL_CLOSE` when the strategy's `band_anchor` asks for it (Phase 8, below). |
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

It does not gate entries, change exits or move strikes (Phases 3 to 5). It does not change `finflock_options.py`.

---

## Phase 8: official-close anchor, marker reasons, the LONG tag

### The anchor (`band_anchor`)

Strategy parameter `band_anchor`, default `DAILY_BAR` (today's behaviour, byte for byte). `OFFICIAL_CLOSE` centres the band on the previous trading day's close from `sc_benchmark_closes` (symbol `NIFTY50`), for the NIFTY 50 only; any other instrument keeps the daily bar. ATR14 stays from the daily features. The band row records `prior_close_source = OFFICIAL_CLOSE`, and its `band_id` is built from the official close, so RPS (which reads the stored band), the gate, the exit and the chart all follow it. It is a decision change, so it is off until Phase 10 turns it on.

| Case | Result |
|---|---|
| Official close found, within 5 points of the daily bar's close | Band on the official close. No alert. |
| Official close found, more than 5 points from the daily bar's close | Band on the official close. `BAND_ANCHOR` audit event, `data.reason = ANCHOR_OFFSET`, with `official_close`, `official_close_source`, `daily_bar_close`, `offset_pts`, `max_offset_pts`, `band_id`. |
| No row for the previous trading day, or the table cannot be read | Band on the daily bar, source `DAILY_BAR`. `BAND_ANCHOR` event `OFFICIAL_CLOSE_MISSING` with `expected_date`, `daily_bar_close`, `error`. |
| The daily bar is itself stale (not the previous trading day) | Band on the official close; the offset is not measured (two different days); the `BAND_STALE` alert already covers it. |

The 5 points is `band_engine.BandEngineConfig.max_anchor_offset_pts`; there is no separate parameter. An alert is written when a band row is stored, once per kind, instrument and session (an offset alert once per band). Nothing is blocked.

**A late official close is a band roll.** If the close is missing at 09:00 and arrives at 09:30, the next evaluation stores a new `OFFICIAL_CLOSE` band with a later `computed_at`; the fallback row stays. Bands are kept apart by source, so a strategy on `DAILY_BAR` and another on `OFFICIAL_CLOSE` over the same instrument and `k` each find their own latest band and do not make each other roll. The morning job builds one band per (instrument, `k`, anchor) and, for `OFFICIAL_CLOSE`, keeps retrying until 09:15 while only the fallback exists.

**What the table holds (read this before turning it on).** `sc_benchmark_closes` is the Weekly CAGR page's table. `apps/scorecard/benchmark.py` fills it from a broker session's daily bars (`source` like "IBKR via IBKR session") and only tops up gaps from NSE's own file (`source` "NSE ind_close_all"). Phase 0.3 found the 18 Dec row equal to the last 5-minute bar close, not NSE's official close. So with today's data `OFFICIAL_CLOSE` may change nothing; the `official_close_source` in the offset alert shows which kind of row was used. The owner decides whether that table is the official source.

**Options Lab.** The replay passes the same anchor and, by default, the same table lookup (`ReplayStrategy.official_close` can be replaced). Alerts are counted as warnings `BAND_ANCHOR_OFFICIAL_CLOSE_MISSING` and `BAND_ANCHOR_ANCHOR_OFFSET`. Where the table has no close for a session, the replay uses the daily bar, as live does.

### Chart markers

`chart/` `trade_markers` (`reporting.chart_trade_markers`) keeps its fields and gains: `reason_code` (entry: the selected structure, for example `IRON_CONDOR`; exit: the first exit reason code), `reason_codes` (all of them), `band_id` (the band of the deciding row), `entry_band_id` (exits only) and `ledger_row_id`. The deciding row is the last `ENTERED` ledger row before an entry's first fill, and the first `EXITED` row after the entry's first fill for an exit (the rows after it, while the exit orders work, repeat the exit without its code). A marker whose row is not in the ledger window (the ledger holds the last 500 rows) gets nulls. Nothing is guessed.

Ledger rows gain `exit_reason_codes` (null except on `EXITED` rows): the exit gate's reason when it said EXIT (`HARD_STOP_LOSS`, `BAND_BREAK_DOWN`, `EXPIRY_DAY_TIME_EXIT`, ...), the soft exit's codes, or `EXPIRY_EXIT` / `HOLD_PERIOD_EXIT` for the two exits that carry no code. The backend sends one marker per entry and per exit; the count is right. The labels still count fills ("Entry · 7 fills"), which is the attribution problem of Phase 0.4, not a marker problem.

### The LONG tag stays

A held option structure reports `"LONG"` because the plugin's last argument to `StrategyDecision` is the **instance state**, not a direction. `MULTI_LEG` is not an allowed state (`StrategyInstance.STATES`), and four places decide from the state whether an instance is still evaluated: `framework.EVALUATION_READY_STATES` (and `evaluate_instance` refuses a state outside it), `evaluation_jobs.ACTIVE_STRATEGY_STATES` (a job for an instance outside it is dropped as stale), `market_streams.services.ACTIVE_STRATEGY_STATES` (which instances receive a bar at all) and the resume list in `market_data/fallback.py`. Renaming the state would stop a holding condor from being evaluated, so it could not exit. The tag is therefore unchanged; `tests/test_option_position_state.py` pins this. The header tag comes from a derived field instead (next section).

### `position_tag` and `prior_close_source` (read-only fields)

`position_tag` is on every strategy-instance row (list and detail): `{"kind": "MULTI_LEG", "structure": "IRON_CONDOR", "label": "Iron Condor", "legs": 4}`, or `null`. It is derived from `state_data.selected_strategy` and `state_data.legs`, for option strategies only, so it is present while a structure is being entered, held or exited and goes when an exit completes and resets that record. `state` is unchanged (`LONG`). No query is added (the row already has `state_data`).

Ledger rows gain `prior_close_source` (`DAILY_BAR` or `OFFICIAL_CLOSE`), the source of the centre of the band that row shows; `null` on a row with no stored band, as for `band_id`. It is on the row, not inside `entry_band` and not on the chart points.

### Ledger hold view: band triggers and the marks check (Phase 9 prerequisite)

A hold or exit row's `hold` (exit gate rows) now also carries `lower_trigger`, `upper_trigger`, `band_check_ran` (1 on a 15-minute close, 0 otherwise), `bar_close` and `marks_valid` (1 or 0), copied from the exit gate's own metrics. They are `null` unless the strategy has `band_exit_enabled` (the first four) or `band_marks_validation` (the last) on, so with the switches off nothing a screen shows changes. Before this, the metrics existed on the decision but `reporting._hold_view` copied a fixed list of keys, so the frontend could not show where the band-break triggers were. Test: `tests/test_band_hold_fields.py`.
