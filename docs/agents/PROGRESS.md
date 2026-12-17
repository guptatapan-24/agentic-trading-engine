# Trading agents: progress

Branch: `agents_backend` (from `backend` f31bd32). Frontend: `agents_frontend` (from `frontend`).
Design and reference: [AGENTS.md](AGENTS.md). Operations: [RUNBOOK.md](RUNBOOK.md). File-level list: [CHANGELOG.md](CHANGELOG.md).

| Step | Status | Notes |
|---|---|---|
| 1 Agent app, tables, runtime, supervisor | **Done** | Session 1 |
| 2 Tools over intelligence data + engine actions | **Done** | Session 1 |
| 3 Six agents, playbooks, rules, model tool loop | **Done** | Session 1 |
| 4 Message bus between agents | **Done** | Session 1 |
| 5 API + Agents page (frontend) | **Done** | Session 1 |
| 6 Run against the real QCH model | **Not done** | QCH host not reachable from the build machine; check on the deployment (RUNBOOK section 7) |
| 6b Local test stack on IBKR paper | **Done, not run** | `LOCAL_IBKR_TESTING.md`; the Compose config renders, the stack was not started here (no IBKR credentials) |
| 7 Live deployment check (PROPOSE for one day, then AUTO one agent at a time) | **Not done** | RUNBOOK section 2 |
| 8 LIVE trading | **Not planned** | Paper only, enforced in code |

## Session 1: agents layer on top of the intelligence layer (16 Dec 2026)

Goal from the operator: keep the agents that do something the intelligence layer does not, drop the redundant ones,
treat intelligence data as the base, let agents talk to each other, run on their own and restart when they stop,
and act (including placing paper orders and rebalancing) instead of only advising.

### 1. What changed
- **New Django app `apps/agents`** (tables `agent_state`, `agent_situation`, `agent_run`, `agent_action`,
  `agent_message`; migration `0001_initial`). Engine references are plain ids plus labels, no foreign keys.
- **Six agents** (`apps/agents/agents/`): execution, risk, strategy, rebalance, compliance, coordinator.
  - Dropped from the earlier advisory set: **Market** (the layer's live monitor, outside-context feed and daily brief
    already cover it) and **Incidents** (folded into the Coordinator).
- **Situations from intelligence data.** Each agent detects situations from `intel_*` tables first (live alerts,
  live snapshots, change points, performance stats, lessons, context items, daily brief) and reads engine tables
  only for what the layer does not hold (working orders, positions, strategy state). Each situation stores a hash of
  its facts; the agent reasons again only when the facts change, so agent data follows the layer as it updates.
- **Three ways to handle a situation:** a fixed playbook (no model call), a rules handler, or the model tool loop
  (read tools, then action tools or `send_message`, then `finish`). The model uses the intelligence layer's client
  (QCH, tool calling, R11).
- **Actions through the engine.** `apps/agents/engine.py` calls the same view functions as the platform buttons
  (pause / enable / flatten strategy, cancel order, place order, run rebalancer) in-process with an Idempotency-Key,
  so the engine's validation, pre-trade risk and kill switches apply. Lifecycle: resolve target in code, guardrails,
  mode decides, engine call, verify.
- **Modes per agent:** OFF, OBSERVE, PROPOSE, AUTO. In AUTO, LOW / MEDIUM run at once, HIGH goes to the Compliance
  agent's rules, CRITICAL waits for a person.
- **Guardrails in code** (`guard.py`): paper only; agent orders only on `AGENTS_TRADING_PORTFOLIO_IDS` and never on
  an instrument an enabled strategy trades; notional cap; daily order cap; actions per hour; cooldown per tool and
  target; proposal expiry; re-check at approval and right before execution.
- **Message bus** (`bus.py`, `agent_message`): any agent can message another or `*`; a message wakes the recipient.
- **Always running** (`supervisor.py`): beat tick every `AGENTS_SUPERVISOR_SECONDS`; starts agents that are due or
  woken; a run whose lease expired is marked `STALLED`, `restart_count` goes up and the agent runs again at once.
  Wake hooks: intelligence model saves (after commit) and engine `Order` status changes (enqueue only).
- **Cost:** model calls are logged as `intel_llm_run_log` rows with scope `AGENT` (shared intelligence budget);
  `AGENTS_DAILY_BUDGET_USD` caps agents separately. No model or no budget: playbooks and rules still run.
- **API** `/api/v1/agents/`: list, control (mode, run now), actions (approve / reject), runs, situations, messages,
  health.
- **Frontend** `/agents` page: agent cards with mode switch and Run now, approvals, runs with the model's tool steps,
  messages, situations, all actions.

### 2. Tests
- `tests/agents/test_agents.py` (31): fake chat client (`ScriptedClient`), no network (R9). Covers tool lists per
  agent; guardrails (live refused, tool not allowed, reserved portfolio and strategy-owned instrument, limit price
  from the quote, cooldown, expiry); the four modes; compliance approving and rejecting HIGH actions and braking a
  failing agent; playbook flatten without the model; the model tool loop on a live alert; cancelling a stuck
  strategy order and never touching a manual one; waiting when no model is available; situations clearing;
  messages becoming situations; coordinator incidents; supervisor start and restart of dead runs, no double start;
  wake hooks (live alert, order hook only enqueues, nothing when off); the API (list, mode change, approve);
  outside text reaching the model only as data; call logging for the shared budget; `pause` through the real
  engine view.
- Backend full suite: 1954 passed, 4 skipped, 2 failed. The 2 failures are in `tests/test_env_example_platform.py`
  and fail the same way on a clean `backend` checkout.
- Frontend: `AgentsPage.test.tsx` (3) passed; `tsc -b` clean; `vite build` passes; the full vitest run shows the
  same 15 failures as a clean `frontend` checkout (one nav-list test updated for the new item).

### 3. Engine and config files touched
- `config/settings.py`: app registered, `agents` Celery queue route, `AGENTS_*` settings, beat entry when enabled.
- `config/test_settings.py`: agents off and no enqueue in tests.
- `config/urls.py`: one `include` for `/api/v1/agents/`.
- `supervisord.conf`: `celery-agents` program (queue `agents`, concurrency 2). Not a readiness role.
- `.env.example`: `AGENTS_*` block.
- `CLAUDE.md`: amendment to R1 (agents may act on PAPER through engine endpoints; the intelligence layer stays
  advisory).
- No engine model, view or task was changed. The engine `Order` hook is a `post_save` receiver in `apps/agents`
  that only enqueues a task after commit.

### 4. Assumptions
- Strategies only set targets; the engine turns the gap into orders. So agents steer strategies and use the
  rebalancer; they place their own orders only on reserved portfolios.
- Limit prices come from the latest quote, quantities from the engine's rebalancer; the model sets no numbers (R3).
- Thresholds are first guesses (see RUNBOOK section 5) and should be tuned after a week of PROPOSE.

### 5. Risks and gaps
- Not run against the real QCH model or a live deployment. Only `pause` went through the real engine view in tests;
  cancel, flatten, place order and rebalance were tested with the engine call mocked.
- A wrong threshold in AUTO can pause or flatten strategies too often; start in PROPOSE.
- `.env.example` already held real third-party keys before this work (QCH, Marketaux, Finedge, Dropbox). They were
  not touched here and should be rotated.

### 6. Next
1. Deploy, keep PROPOSE for a day, read every run on the Agents page.
2. Check the model on the deployment (RUNBOOK section 7).
3. Move agents to AUTO one at a time; set `AGENTS_TRADING_PORTFOLIO_IDS` last.
4. Integration test for cancel / flatten / place order / rebalance through the real engine views.
