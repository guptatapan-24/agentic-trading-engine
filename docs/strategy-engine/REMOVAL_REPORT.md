# Removal of the Strategy Selection board (19 Nov 2026)

Source before removal: git tag `pre-strategy-engine-removal` in both repositories. The desk approved dropping the tables without an export.

## Backend (`Backend/trading-engine`)
- App `apps/strategy_selection/` (models, pipeline, regime, rules.json, services, tasks, views, urls, capture, migrations 0001 and 0002)
- `config/settings.py`: `INSTALLED_APPS` entry, `STRATEGY_SELECTION_TASK_ROUTES`, every `STRATEGY_SELECTION_*` setting, beat entries `strategy-selection-tick`, `strategy-selection-settle` and `strategy-selection-prune`
- `config/urls.py`: `strategy-selection/` route
- `apps/market_data/ibkr_options.py`: the chain-capture hook (`record_chain`) that fed the board from the strategies' chains
- `supervisord.conf`: program `celery-strategy-selection` (queue `strategy_selection`)
- Tests `tests/test_strategy_selection.py` and `tests/test_strategy_selection_chain_source.py`
- Database: tables `ss_run`, `ss_candidate` and `ss_chain_capture`, the app's `django_migrations` rows, content types and permissions, all dropped by `apps/strategy_engine/migrations/0002_drop_strategy_selection_board.py`
- No environment variables were set for the board in `.env` / `.env.example`

## Frontend (`Frontend/trading-engine`)
- `src/features/strategy-selection/` (page, tabs, drawer, queries, types, CSS)
- Nav item and route `/strategy-selection` → replaced by **Strategy Engine** at `/strategy-engine` (same position, under TRADING after Portfolio)
- `tests/app.test.tsx`: the nav label expectation

## The old board's regime ("macro regime")
Its regime classifier (`apps/strategy_selection/regime.py`) was removed with the app. The Intelligence module's macro news and calendar are a different feature and were not touched; the Strategy Engine only reads its stored calendar.

## Proof
- A search for `strategy_selection`, `StrategySelection`, `strategy-selection`, `STRATEGY_SELECTION`, `ss_run`, `ss_candidate` and `ss_chain_capture` finds only intended hits: the drop migration, provenance comments in the ported board code (`apps/strategy_engine/core/*`: "preserved from strategy_selection/…"), the analysts' reference package in `docs/strategy-engine/reference/`, the generic phrase "strategy selection" in unrelated docstrings, and false matches such as `process_run`.
- `manage.py check` passes; `makemigrations --check` shows no changes; migrations apply on SQLite.
- Backend suite: 1,561 passed, 21 failed. The same 21 fail on the untouched baseline (research-bundle line endings, local `.env`, readiness clock, Finnhub key environment). Gateway suite: 166 passed, 2 failed, the same 2 as on the baseline.
- Frontend: type-check and production build pass. `app.test.tsx` has 8 failures, identical on the baseline.
- `strategy_selection.md` at the repository root is left for the user to delete (as agreed).
