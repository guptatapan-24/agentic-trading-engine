# Trading agents: runbook

Agents act on **PAPER only**. Every action goes through the engine's own endpoints, so the engine's risk checks,
idempotency and kill switches still apply. The intelligence layer stays advisory; agents read its data.
Reference: [AGENTS.md](AGENTS.md). Local test stack on IBKR paper: [LOCAL_IBKR_TESTING.md](LOCAL_IBKR_TESTING.md).

## 1. Is it healthy?

* `GET /api/v1/agents/health/`: `enabled`, `paper_only`, `reasoning_available` (model configured and on),
  mode and status per agent, `late_agents` (not run for 5 times its interval), `trading_portfolios`,
  `pending_actions` (PROPOSED + REVIEW).
* `GET /api/v1/agents/`: per agent mode, status, last run, open situations, actions waiting.
* Agent status: `IDLE`, `QUEUED`, `RUNNING`, `STALLED` (the last run died; the supervisor restarts it on the next
  tick and `restart_count` goes up), `ERROR`.
* Processes: `celery beat` (runs `agents-supervisor`) and supervisord program `celery-agents` (queue `agents`).
  If `celery-agents` is down nothing in trading breaks; agents catch up when it is back.

## 2. Turn it on, step by step

1. Deploy `agents_backend` and `agents_frontend`, run migrations, check `celery-agents` is running.
2. `AGENTS_ENABLED=true`, `AGENTS_DEFAULT_MODE=PROPOSE`. Restart web, beat and `celery-agents`.
3. For a day: open **Agents**, approve or reject each proposal, read the run that produced it.
4. Move agents to `AUTO` one at a time on the Agents page: execution, compliance, coordinator; then risk; then
   strategy and rebalance.
5. Only then, if agents should place their own paper orders, set `AGENTS_TRADING_PORTFOLIO_IDS=<id>,<id>` to
   portfolios that no strategy trades.

## 3. Turn it off

| Goal | How | Effect |
|---|---|---|
| Stop one agent | Agents page: mode `OFF` (or `POST /api/v1/agents/<name>/control/ {"mode":"OFF"}`) | It is not started again; its data stays |
| Watch only | mode `OBSERVE` | Actions are recorded as `SIMULATED`, never sent |
| A person approves everything | mode `PROPOSE` | Actions wait as `PROPOSED` until approved or expired |
| Stop the model, keep rules | `AGENTS_LLM_ENABLED=false` | Playbooks and rules run; other situations stay open |
| Stop everything | `AGENTS_ENABLED=false` and restart | No beat entry, hooks do nothing, API still readable |

Modes set on the page are stored in `agent_state` and survive restarts; `AGENTS_MODES` only applies the first time
an agent's row is created.

## 4. Approvals

* `PROPOSED`: waiting for a person (any HIGH action outside AUTO, every CRITICAL action).
* `REVIEW`: waiting for the Compliance agent (HIGH action in AUTO). Compliance rejects when the reason is shorter
  than `min_reason_chars`, too many HIGH actions ran this hour, or the agent order cap for the day is reached.
* Approve / reject: Agents page, or `POST /api/v1/agents/actions/<id>/approve|reject/` with an Idempotency-Key.
  Guardrails are checked again at approval and right before the engine call; a stale action becomes `BLOCKED`.
* Unanswered proposals become `EXPIRED` after `AGENTS_ACTION_TTL_MINUTES` (30).
* After a successful call the agent re-reads the engine: `EXECUTED` then `VERIFIED`. Otherwise `FAILED` with the
  engine status and message.
* Brake: 3 failed actions by one agent in an hour switches it from AUTO to PROPOSE (Compliance). Switch it back on
  the page after looking at the failures.

## 5. Tuning

Thresholds are JSON per agent (`AGENTS_<AGENT>_THRESHOLDS`); missing keys use the default.

| Agent | Key | Default |
|---|---|---|
| execution | `stuck_order_seconds`, `reject_window_minutes`, `rejects_to_escalate` | 300, 30, 3 |
| risk | `flatten_at_pct_of_max_loss`, `daily_loss_pct`, `max_position_weight_pct` | 90, 3, 25 |
| strategy | `min_trades_for_edge_decision`, `event_lookahead_hours`, `broken_minutes`, `review_every_minutes` | 8, 18, 10, 30 |
| rebalance | `failed_intent_window_minutes`, `min_trades_for_capital_review` | 60, 8 |
| compliance | `min_reason_chars`, `max_high_actions_per_hour`, `max_agent_orders_per_day`, `failures_before_brake` | 20, 5, 10, 3 |
| coordinator | `incident_window_minutes` | 15 |

Other limits: `AGENTS_MAX_ACTIONS_PER_HOUR` (20, per agent; `AGENTS_ACTIONS_PER_HOUR` overrides per agent),
`AGENTS_MAX_ORDER_NOTIONAL` (200000), `AGENTS_MAX_DAILY_ORDERS` (30), `AGENTS_MAX_STEPS` (6 model steps per
situation), `AGENTS_MAX_SITUATIONS_PER_RUN` (3), `AGENTS_INTERVALS` (seconds per agent), `AGENTS_LEASE_SECONDS` (240).

## 6. Something looks wrong

* **An agent keeps restarting** (`restart_count` rising): its run is longer than `AGENTS_LEASE_SECONDS`; check the
  `celery-agents` log for a slow model call, raise the lease, or lower `AGENTS_MAX_STEPS`.
* **Situations stay open, no actions:** `reasoning_available` is false or the agent budget is spent; runs show path
  `SKIPPED`. Playbooks and rules are unaffected.
* **Action `BLOCKED`:** read `blocked_reason` (live portfolio, cooldown, cap, reserved portfolio, instrument owned by
  a strategy). That is the guardrail working.
* **Action `FAILED`:** `engine_status` and the message come from the engine view; fix the cause there.
* **Agent too eager:** set it to PROPOSE, then raise its thresholds.

## 7. Model check on a deployment

With the QCH settings of the intelligence layer in place, `reasoning_available` is true in health. Press **Run now**
on the Strategy agent with a strategy that has an open edge-decay situation, or wait for one, and open the run: it
should list read-tool steps, then an action or a message, then `finish`. Each call is an `intel_llm_run_log` row with
scope `AGENT`.

## 8. Known limits

* Paper only; no switch for LIVE.
* Agents act on what the intelligence layer has computed; with little trade history most strategy situations wait
  for `min_trades_for_edge_decision` trades.
* Agents never set prices or quantities: limit prices come from the latest quote, rebalance quantities from the
  engine.
