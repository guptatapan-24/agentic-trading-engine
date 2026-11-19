# Strategy Engine: integration notes (Phase 0 findings)

## Architecture

| Item | Terminal |
|---|---|
| Backend | Django 5.1, DRF-style function views with envelope `{ok, data, error, meta}`, Celery 5.4 on Redis, PostgreSQL (SQLite in tests) |
| Frontend | React 18 + TypeScript, react-router 7, @tanstack/react-query, MUI plus the terminal's own components (`src/components/ui`) and CSS tokens |
| Side menu | `Frontend/trading-engine/src/layouts/AppShell.tsx` (`navigation`); routes in `src/routes/AppRoutes.tsx` |
| DB and migrations | Django migrations; engine tables `se_*` (`apps/strategy_engine/migrations`) |
| Jobs | Celery beat in `config/settings.py` (`CELERY_BEAT_SCHEDULE`); workers in `supervisord.conf`; new queue `strategy_engine`, worker `celery-strategy-engine` (concurrency 1) |
| Auth | No app-layer auth on engine endpoints. The desk decided that everyone may use the controls; actions are audited with the user name or UNKNOWN |

## IBKR layer: how each reference `BrokerGateway` method is served

All calls go through `apps/broker_gateway/client.GatewayClient` to the terminal's gateway session (`gateway/IB_gateway`).

| Reference method | Terminal implementation (`apps/strategy_engine/broker_adapter.py`) |
|---|---|
| status / connect | `BrokerGatewaySession` row (status, commands_enabled, mode, market_data_type) + `/health/`; the account comes from `session_accounts` |
| index_quote | `options/quotes/` with the NIFTY50 IND conid (qualified via `contracts/qualify/`) |
| daily_bars index / future / stock | `market-data/history/` (TRADES, 2 Y, 1 day). Continuous futures support was **added** to the gateway (`asset_class CONTFUT`) |
| intraday_bars | `market-data/history/` (5 mins, 2 D) |
| historical_iv | `market-data/history/` with `OPTION_IMPLIED_VOLATILITY` (**added** to the gateway's allowed list) |
| option_chain | `contracts/option-chain/` (day-scoped idempotency key) + lot from `contracts/qualify/` contract details (minSize / sizeIncrement) |
| option_quotes | `options/quotes/` in chunks of 42 contracts (gateway limit) |
| future_front | `contracts/qualify/` CONTFUT → front conid → `options/quotes/` with asset_class FUT (**added**) |
| account / positions / open_orders / executions | Gateway snapshots: `account-summary/`, `positions/`, `open-orders/`, `executions/` (executions mapped to engine orders by broker order id / perm id) |
| trading_days_hint | `tradingHours` from contract details (**added** to the qualify result) |
| what_if | **Added**: `orders/what-if/` → IBKR `whatIfOrder` (decision-data tier, never an order) |
| place | Multi-leg: **added** `options/combo-orders/` (BAG, PLACE_COMBO_ORDER, an order command with recovery). Single option leg: existing `options/orders/`. Futures and stocks: existing `orders/` |
| order_status / cancel | Existing `orders/<ref>/state/` (open and completed orders and gateway commands) and `orders/<ref>/cancel/` |

## Existing engines

- RPS, IV score and TQS live in `apps/strategies/option_analytics` (`rps.py`, `entry_signal.py`, `selection.py`). They are pure functions and are called in-process (`scores_adapter.py`); no HTTP.
- Event calendar: `apps/intelligence` context store (`intel_context_item`, Finnhub and RBI); read-only (`events_adapter.py`).
- Lot size and strike step: NIFTY lot 65 comes from IBKR contract details (`ibkr_options.py`: ceil(minSize / sizeIncrement) × sizeIncrement); multiplier 1; strike step 50 from the chain.
- How the live engine trades options: every leg is a separate single-contract order through the portfolio's order policy (default MKT); quantity in contracts; there were no combo orders in the terminal. Exits run through the analysts' exit gate (`finflock_options`, 16 Nov), once per completed 5-minute bar.
- **IBKR is currently blocking NSE API orders** (18 Nov). Market data still works, so the engine evaluates; nothing can be sent until IBKR lifts the block.

## The old Strategy Selection board (removed)

Inventory and removal: see `REMOVAL_REPORT.md`. It was a re-implementation of an earlier analyst prototype in terminal conventions (`apps/strategy_selection`), not a copy of the reference's preserved modules. The regression test therefore compares against the reference's preserved board code, which is the spec.

## Contradictions with the spec, and how they were resolved

- Spec §8.3 "one combo order": the terminal had no combo path → added to the gateway (desk: "do the best one").
- Spec exits for credit structures → replaced by the existing gate (desk decision; see `QUANT_CHANGES.md` §1).
- Spec §11.1 "50 ported tests": the reference tests were not shipped; 97 tests were written (`tests/strategy_engine`, plus 4 frontend tests), covering the same areas plus every fix.
- Route: `/strategy-engine` (the terminal uses flat routes); `/trading/strategy-engine` redirects there. API prefix: `/api/v1/strategy-engine/`.
