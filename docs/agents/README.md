# Agents (phase 1)

Agents do routine work that people do today, through the engine's own views (the same code path as the buttons on
the Orders and Strategies pages), behind guard rules written in code. The intelligence layer advises; agents act.

Phase 1 ships three agents: **Coordinator**, **Operations** and **Execution**. Risk, Trader, Strategy Manager and
Research come in later phases; messages addressed to them already go to the Coordinator.

## Switching on

Everything is off by default.

1. `AGENTS_ENABLED=true` in the environment. This adds the supervisor tick (every 10 s) to Celery beat. The
   `celery-agents` worker (supervisord) serves the `agents` queue.
2. Every agent starts in **OBSERVE**: it detects, decides and records what it would do (status `SIMULATED`), but never
   calls the engine. Watch the `/agents` page for a few days.
3. Give approvers the right to change modes and approve actions: staff users, or
   `python manage.py agents_grant_approver <username>` (group `AGENTS_APPROVER_GROUP`, default `agent-approvers`).
4. Switch an agent to **PROPOSE** (every action waits for a person) or **AUTO** (LOW and MEDIUM risk actions run;
   HIGH and CRITICAL always wait for a person) from the `/agents` page.
5. LIVE portfolios: an agent acts on LIVE only if `ALLOW_LIVE_TRADING=true` **and** it is listed in
   `AGENTS_LIVE_AGENTS`. Otherwise it is paper only.

"Stop all agents" on the page (or `POST /api/v1/agents/stop-all/`) sets every agent to OFF and withdraws open
proposals. `AGENTS_ENABLED=false` stops them as well.

## What each agent does

| Agent | Runs | Does by itself (rules) | Reports to a person | Asks the model |
|---|---|---|---|---|
| Execution | every 20 s in the session, only while orders are working; at once on a rejection, partial fill or broker block | re-prices working strategy/rebalance limit orders toward the touch (inside `max_slippage_bps`, on the tick grid, at most `max_reprice_steps`), then cancels | a person's own order stuck > 5 min (it never touches MANUAL orders); rejections; option positions expiring today after 15:00 | no (phase 1) |
| Operations | every 60 s pre-open and in the session, 5 min otherwise; at once on a broker session change | re-sends a valid stored Kite token to a disconnected broker child; broadcasts "freeze entries" when market data stalls and "resume" when it is back | Zerodha login at 08:30 (reminder) and 09:05 (page); BROKER_BLOCKED orders > 10 min; material reconciliation breaks > 15 min; known operator alerts | an alert code it has never seen |
| Coordinator | every 60 s pre-open and in the session, 5 min after the close, 15 min at night; at once on a message | pre-open check 08:45, close check 15:35, daily report 16:30 | approvals waiting > 10 min | incidents (two or more agents with serious findings on one strategy within 15 min; it may propose pausing the strategy); failed actions, repeated rejections, a braked agent |

Thresholds can be changed per agent with `AGENTS_<AGENT>_THRESHOLDS` (JSON), intervals with `AGENTS_INTERVALS`.

## Guard rules (apps/agents/guard.py)

Checked in code before every action, in every mode:
brake (an agent with `AGENTS_BRAKE_FAILURES_PER_HOUR` failed actions stops itself and tells the Coordinator; an
approver releases it), the paper/live gate, `AGENTS_MAX_ACTIONS_PER_HOUR`, and a cooldown per tool and target. The
model never chooses a price or a quantity: tools compute them in code.

## Memory

Postgres only: situations, runs, actions with measured outcomes (`HELPED`, `NO_EFFECT`, `HURT`, `TOO_EARLY`),
messages and daily reports. Code builds a memory block of about `AGENTS_MEMORY_TOKENS` (4,000) tokens for each model
prompt: the agent's last decisions on the same target with their outcomes, other agents' actions on it, related
messages, intelligence-layer lessons and knowledge cards. Outcomes are labelled by code after the action
(5 min for orders and sessions); an approver can re-label one.

## API (`/api/v1/agents/`)

`GET /` agents · `GET attention/` what needs a person · `GET actions/`, `actions/<id>/` · `POST actions/<id>/approve/`,
`reject/`, `outcome/` · `GET runs/`, `runs/<id>/` · `GET situations/` · `GET messages/` · `GET reports/` ·
`GET memory/?strategy_instance_id=` (also meant for the Assistant later) · `GET health/` · `POST <name>/control/`
(`mode`, `run_now`, `release_brake`) · `POST stop-all/`. Every POST needs an `Idempotency-Key` header and an approver.

## Known limits (engine items still open)

- Orders in BROKER_BLOCKED cannot be cancelled from the platform yet (L4/O10): Operations reports them only.
- A modify does not update `OrderIntent.limit_price`; the agents keep the re-price history in their own actions.
- Zerodha login (password + TOTP) stays with a person.
