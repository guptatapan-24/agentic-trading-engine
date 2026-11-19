# Strategy Engine (Market Regime & Strategy Selection Engine v2.0.0): operator guide

TRADING → **Strategy Engine** in the terminal. It classifies the NIFTY regime and evaluates 14 strategies. When execution is enabled, it trades only what passes every check, automatically through IBKR. Defaults are safe: execution **DISABLED**, every strategy **SHADOW**.

Files: `apps/strategy_engine/` (engine core in `core/`), `src/features/strategy-engine/` (screen), `tests/strategy_engine/`. Spec: `strategyengine.md`. Analysts' original: `reference/`. Changes against the original: `QUANT_CHANGES.md`.

## Running

- Worker: supervisor program `celery-strategy-engine` (queue `strategy_engine`, one process).
- Beat: `strategy-engine-cycle` every 5 minutes (in session; hourly outside it) and `strategy-engine-monitor` every 60 s (only when positions or orders exist).
- Data: the IBKR gateway session chosen with **Connect IBKR**, or else the only connected session with commands enabled. The engine never logs in or restarts a gateway; do that on the IBKR Sessions page.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `STRATEGY_ENGINE_ENABLED` | `true` | Schedules the cycle and monitor |
| `FINFLOCK_EXECUTION_MODE` | unset | `DISABLED` / `PAPER` / `LIVE`; overrides the board control |
| `FINFLOCK_ALLOW_LIVE` | unset | Must be exactly `YES` before LIVE can activate |
| `FINFLOCK_DESK_SETTINGS` | unset | JSON file `{"param.path": value}` for desk-owned values (e.g. `strategies.fixed_weight_rebalance.target_weights`) |
| `STRATEGY_ENGINE_EVENTS_MAX_AGE_HOURS` | `26` | Age after which the event calendar counts as unavailable |
| `NSE_TRADING_HOLIDAYS` | 10 and 24 Nov 2026 | Used by the existing exit gate; the engine's own list is `market.known_exchange_holidays` |

Board controls (stored in `se_settings`): execution mode request, kill switch, per-strategy OFF / SHADOW / AUTO, rollout stage 0–3, scheduler on/off, pause exits (typed `PAUSE EXITS`), cancel all, emergency flatten (typed `FLATTEN`).

## Commands

```
python manage.py strategy_engine list-strategies   # 14 lines: family, instrument, risk type
python manage.py strategy_engine check-ibkr        # connection, spot, lot from contract details, quotes, every input
python manage.py strategy_engine evaluate-once     # one evaluation; no orders; does not count for regime confirmation
python manage.py strategy_engine verify-paper      # PAPER only: 1-lot put buy at Rs 0.05 that cannot fill, ack, cancel, record
```

## Getting to live (run on the desk, in order)

| # | Step | Done when |
|---|---|---|
| 1 | Connect to the paper gateway session | `check-ibkr`: connected, spot, lot 65 from contract details, quotes and account available |
| 2 | Scores and events | Market Overview shows "Existing engine RPS / IV score" and "Event calendar" with fresh timestamps |
| 3 | SHADOW for several sessions | Regime readings and candidate stages agree with the desk's reading |
| 4 | Paper order routing | `verify-paper` acknowledges and cancels, and records the verification. **Needs IBKR to lift the NSE API order block.** |
| 5 | Paper autonomous lifecycle | One strategy on AUTO in PAPER: entry (one BAG combo) → fill → automatic exit, matching TWS (combo legs, contracts = 65 per lot, credit sign). The paper login needs **live** NSE data, otherwise the "Market data not live" gate blocks entries. |
| 6 | Live | After step 5 has been reviewed: LIVE + `FINFLOCK_ALLOW_LIVE=YES` on the live account, one strategy on AUTO |

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Red "IBKR is not connected" | No gateway session is connected with commands enabled. Fix it on the IBKR Sessions page, then **Connect IBKR**. |
| Requested PAPER but DISABLED (amber) | The banner lists why: not a DU account, not a paper session, or commands disabled |
| All option strategies "Unavailable" | Chain, lot or quotes missing (see Market Overview → data freshness); or no NSE option data permissions |
| Gate "Market data not live" | The session reads delayed data. Execution is blocked by design. |
| Gate "Unreconciled order status" | A submission was not acknowledged. The engine resolves it after 3× the timeout. Check TWS; use Cancel all if needed. |
| Gate "Daily P&L unavailable" | An open position has no mark yet (quotes stale) |
| Red "Time exit due, no fresh quotes" | A debit or futures position is due to exit but cannot be priced. Close it manually if quotes do not return. |
| Red "Exit due but not sent" | Exits paused, or the connected account does not match the position's mode |

## Maintenance

- Parameters: Strategy Library and `GET /api/v1/strategy-engine/config/` show each value with its status and source. Desk values go through `FINFLOCK_DESK_SETTINGS`; policy values are changed in `core/registry.json` with a `version` bump.
- Risk profiles are read from `apps/strategies/risk_profile_presets.json`.
- Holidays: update `market.known_exchange_holidays` and `NSE_TRADING_HOLIDAYS` every year.
- Logs: tables `se_decisions`, `se_orders`, `se_fills`, `se_positions`, `se_regime_log` and `se_evaluation_runs` (latest 500 kept). Include them in the daily database backup. Note: `CLEANUP_DATABASE_ON_START=true` flushes them like every other table.

## Rollback

1. Board: Cancel all working orders, or Emergency flatten. Open orders stay at IBKR otherwise.
2. Set `STRATEGY_ENGINE_ENABLED=false` and stop `celery-strategy-engine`.
3. Code: the previous state is tag `pre-strategy-engine-removal` (backend and frontend). The old board's tables were dropped (approved), so rolling back recreates them empty.
