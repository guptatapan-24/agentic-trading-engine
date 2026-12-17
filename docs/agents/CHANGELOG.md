# Trading agents: changelog

## 2026-12-17: local test stack on IBKR paper

Added `docker-compose.local-ibkr.yml` (override for `docker-compose.options.yml`), `local-ibkr.env.example` and
`docs/agents/LOCAL_IBKR_TESTING.md`. Locally, IBKR paper provides market data, option chains, orders and fills;
FinFlock Broker is not started. `local-ibkr.env` added to `.gitignore` and `.dockerignore`. Production files
(`.env.example`, `docker-compose.options.yml`, code) unchanged.

## 2026-12-16: agents layer (branches `agents_backend`, `agents_frontend`)

### Added (backend, `apps/agents/`)
| File | Purpose |
|---|---|
| `models.py`, `migrations/0001_initial.py` | `AgentState`, `AgentSituation`, `AgentRun`, `AgentAction`, `AgentMessage` |
| `conf.py` | Settings access: enabled, modes, intervals, thresholds, limits |
| `base.py` | Shared system rules, `Situation`, `BaseAgent`, run context |
| `registry.py` | The six agents by name |
| `agents/execution.py` | Stuck, blocked and repeatedly rejected orders |
| `agents/risk.py` | Max-loss flatten playbook, live alerts, daily loss, concentration |
| `agents/strategy.py` | Edge decay / recovery, events ahead, broken strategies, reserved-portfolio review |
| `agents/rebalance.py` | Failed intents, daily capital review |
| `agents/compliance.py` | Review of HIGH actions by rule, strategies with no risk policy, AUTO brake |
| `agents/coordinator.py` | Incidents across agents, daily brief broadcast, reports from other agents |
| `tools/read.py` | Read tools over intelligence data and engine state |
| `tools/actions.py` | Action tools: pause / enable / flatten strategy, cancel order, place order, rebalance, acknowledge alert |
| `tools/messages.py` | `send_message`, `finish` |
| `guard.py` | Guardrails (paper only, caps, rate, cooldown, reserved portfolios) |
| `actions.py` | Submit, decide, execute, verify, expire |
| `engine.py` | In-process calls to the engine's own views with an Idempotency-Key |
| `reasoning.py` | Model tool loop, budget, call log (scope `AGENT`) |
| `runtime.py` | One run: lease, detect, handle, clear |
| `supervisor.py`, `tasks.py` | Beat tick, wake-ups, restart of stalled agents |
| `apps.py` | Wake hooks on intelligence saves and engine order status |
| `views.py`, `urls.py` | `/api/v1/agents/` |

### Added (docs and tests)
`docs/agents/AGENTS.md`, `PROGRESS.md`, `RUNBOOK.md`, `CHANGELOG.md`; `tests/agents/test_agents.py` (31 tests).

### Changed (backend)
`config/settings.py`, `config/test_settings.py`, `config/urls.py`, `supervisord.conf`, `.env.example`, `CLAUDE.md`
(R1 amendment), `README.md`, `docs/intelligence/PROGRESS.md`, `docs/intelligence/RUNBOOK.md`.

### Removed
Nothing in this repository. Compared with the earlier advisory agents (other repository), the Market and Incidents
agents were not carried over.

### Frontend
Added `src/features/agents/` (`AgentsPage.tsx`, `queries.ts`, `types.ts`, `agents.css`, `AgentsPage.test.tsx`).
Changed `src/routes/AppRoutes.tsx` (route `/agents`), `src/layouts/AppShell.tsx` (nav item), `tests/app.test.tsx`
(nav list), `README.md`.

### New settings
`AGENTS_ENABLED`, `AGENTS_LLM_ENABLED`, `AGENTS_DEFAULT_MODE`, `AGENTS_MODES`, `AGENTS_INTERVALS`,
`AGENTS_SUPERVISOR_SECONDS`, `AGENTS_LEASE_SECONDS`, `AGENTS_MAX_STEPS`, `AGENTS_MAX_SITUATIONS_PER_RUN`,
`AGENTS_MAX_ACTIONS_PER_HOUR`, `AGENTS_ACTIONS_PER_HOUR`, `AGENTS_ACTION_TTL_MINUTES`, `AGENTS_DAILY_BUDGET_USD`,
`AGENTS_COMPLIANCE_APPROVES_HIGH`, `AGENTS_TRADING_PORTFOLIO_IDS`, `AGENTS_MAX_ORDER_NOTIONAL`,
`AGENTS_MAX_DAILY_ORDERS`, `AGENTS_<AGENT>_THRESHOLDS`.
