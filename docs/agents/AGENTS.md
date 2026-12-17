# Trading agents (`apps/agents`)

Six agents that run the paper platform on their own: they read what the intelligence layer knows, reason with the
intelligence model, and act through the engine's own controls. **Paper only.** Every action tool refuses a LIVE
portfolio or a LIVE strategy instance in code, whatever the model says.

See also: [RUNBOOK.md](RUNBOOK.md) (operations), [PROGRESS.md](PROGRESS.md) (session reports),
[CHANGELOG.md](CHANGELOG.md) (files changed), [LOCAL_IBKR_TESTING.md](LOCAL_IBKR_TESTING.md) (local test with
IBKR paper).

## What changed compared with the advisory agents

| Before (advisory, `zerodha_backend`) | Now (`agents_backend`) |
|---|---|
| Six agents, each with its own collectors over engine tables | The intelligence layer's `intel_*` tables are the base; engine reads only where the layer holds nothing (working orders, positions, strategy state) |
| Market agent re-detected price moves and news | Dropped: the layer's live monitor, outside-context feed and daily brief already do this; agents read them through tools |
| Incidents agent only grouped alerts | Folded into the Coordinator, which also decides and tells the other agents |
| Output: an alert and an explanation; a person acts | Output: an action carried out through the engine, verified, and recorded |
| Agents never talked to each other | Message bus (`agent_message`): any agent can message another; the recipient wakes at once |
| Ran on fixed Celery timers | Supervisor plus event wake-ups; a dead run is detected by its lease and restarted |

## The agents

| Agent | Looks at (intelligence data first) | Can do | Fixed playbook (no model) |
|---|---|---|---|
| Execution | working, blocked and rejected orders; quotes | cancel a stuck strategy order (the engine then re-plans at the current price), acknowledge alerts, message others | stuck **manual** orders are only reported, never touched |
| Risk | live alerts and live marks on open trades (`intel_live_alert`, `intel_episode_live_snapshot`), daily loss per portfolio and currency, concentration | acknowledge an alert, pause a strategy, flatten a strategy, cancel orders | open trade at or above 90% of max loss: flatten the strategy |
| Strategy | edge monitor (`intel_change_point`), performance with n (`intel_performance_stat`), lessons, upcoming high-impact events, broken strategies | pause or enable a strategy; place paper orders on a portfolio reserved for agents | broken strategy: report to the coordinator |
| Rebalance | failed order intents, messages from other agents, performance across strategies | run the engine's rebalancer on a portfolio (the engine computes quantities) | none |
| Compliance | review requests, agents' failure rate, strategies with no risk policy | approve or reject HIGH risk actions by rule; pause a strategy | review rules; switch an agent from AUTO to PROPOSE after 3 failed actions in an hour |
| Coordinator | every report other agents send; findings from two or more agents on one strategy (incidents); the daily brief | pause a strategy, cancel orders, message any agent | share the daily brief with all agents; note routine reports |

## How a run works

```
trigger (schedule | new alert / reject / event | message | manual "Run now" | restart)
  -> take the agent's lease (one run at a time)
  -> detect situations from intelligence data (+ unread messages)
  -> for each new or changed situation (facts hash differs from the last one handled):
       fixed playbook?  -> submit those actions
       rules handler?   -> run it
       otherwise        -> model tool loop: read tools -> action tools / send_message -> finish
  -> situations no longer detected are CLEARED
  -> release the lease
```

Every action: **resolve target in code -> guardrails -> mode decides -> engine endpoint -> verify**.

* Modes (per agent, set on the Agents page): `OFF`, `OBSERVE` (record only), `PROPOSE` (a person approves),
  `AUTO` (LOW and MEDIUM risk run at once; HIGH risk goes to the Compliance agent, which approves or rejects by
  rule; CRITICAL always waits for a person).
* Guardrails (code, not the model): paper only; agent orders only on `AGENTS_TRADING_PORTFOLIO_IDS` and never on an
  instrument an enabled strategy trades on that portfolio; order notional cap; daily agent-order cap; actions per
  agent per hour; cooldown per tool and target; proposals expire after `AGENTS_ACTION_TTL_MINUTES`; re-checked at
  approval and again right before execution.
* The engine path is unchanged: agents call the same view functions as the platform's buttons
  (`strategy-instances/<id>/pause|enable|flatten/`, `orders/`, `orders/<id>/cancel/`, `rebalancing/run/`), so the
  engine's validation, idempotency, pre-trade risk checks and kill switches apply.
* Numbers: the model never sets prices. Limit prices come from the latest quote; rebalance quantities come from the
  engine's rebalancer.
* Outside text (headlines, names, messages) reaches the model only inside a JSON block labelled as data.
* Cost: each model call is an `intel_llm_run_log` row with scope `AGENT`, so the intelligence daily budget sees it;
  `AGENTS_DAILY_BUDGET_USD` caps agents separately. With no model or no budget, playbooks and rules still run and the
  other situations wait for the next run.

## Always running

* `celery beat` runs `apps.agents.tasks.supervisor_tick` every `AGENTS_SUPERVISOR_SECONDS` (10 s).
* The supervisor starts an agent when it is due (its interval), woken (a durable flag), or when its previous run
  died (the lease expired: status `STALLED`, `restart_count` + 1, restarted at once).
* Wake-ups: a new or updated `LiveAlert` (risk), `ChangePointState` / high-impact `ContextItem` (strategy),
  `DailyBrief` (coordinator), `TradeEpisode` (risk, rebalance), an engine `Order` turning REJECTED / BROKER_BLOCKED
  (execution) or CANCELLED (rebalance), and any message to the agent. The engine `Order` hook only enqueues a Celery
  task after commit; it does no query and no write in the order path.
* Worker: supervisord program `celery-agents` (queue `agents`, concurrency 2). Not part of execution readiness.

## Strategies and agents

Strategies never place orders: each one sets a target position and the engine turns the gap into orders every
second. So agents steer strategies (pause, enable, flatten), use the rebalancer, and cancel stuck orders so the
engine re-plans. Agents place their own orders only on a portfolio reserved for them, never on an instrument a
strategy trades, because the next target pass would trade it back.

## API (`/api/v1/agents/`)

| Method and path | Purpose |
|---|---|
| `GET /` | every agent: mode, status, last run, open situations, actions waiting |
| `POST /<name>/control/` | `{"mode": "AUTO"}` and/or `{"run_now": true}`; Idempotency-Key required |
| `GET /actions/?status=PROPOSED` | actions (filter by status, agent) |
| `POST /actions/<id>/approve/`, `/reject/` | decide a PROPOSED or REVIEW action; Idempotency-Key required |
| `GET /runs/?with_work=1`, `/runs/<id>/` | runs with situations, the model's tool steps and the decision |
| `GET /situations/`, `/messages/`, `/health/` | open situations, the message feed, health |

## Settings

See the `AGENTS_*` block in `.env.example` and `config/settings.py`. Thresholds per agent are JSON, e.g.
`AGENTS_RISK_THRESHOLDS={"daily_loss_pct":3,"flatten_at_pct_of_max_loss":90,"max_position_weight_pct":25}`,
`AGENTS_EXECUTION_THRESHOLDS={"stuck_order_seconds":300}`, `AGENTS_STRATEGY_THRESHOLDS={"min_trades_for_edge_decision":8}`.

## Tables

`agent_state` (mode, lease, wake flag), `agent_situation`, `agent_run`, `agent_action`, `agent_message`. References
into the engine are plain ids plus labels (no database foreign keys), so engine deletes and the startup cleanup
never trip over them.

## Turning it on

1. Deploy `agents_backend` and `agents_frontend`; run migrations; make sure `celery-agents` is running.
2. Keep `AGENTS_DEFAULT_MODE=PROPOSE` for the first day; approve or reject on the Agents page and read each run.
3. Move agents to `AUTO` one at a time (execution, compliance and coordinator first; risk next; strategy last).
4. Only then set `AGENTS_TRADING_PORTFOLIO_IDS` if agents should place their own paper orders.

Details, tuning and troubleshooting: [RUNBOOK.md](RUNBOOK.md).
