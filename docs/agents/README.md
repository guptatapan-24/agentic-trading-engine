# Agents

Agents do routine work that people do today, through the engine's own views (the same code path as the buttons on
the Orders and Strategies pages), behind guard rules written in code. The intelligence layer advises; agents act.

Seven agents: **Coordinator**, **Operations**, **Execution** (phase 1), **Risk**, **Strategy Manager** (phase 3),
**Trader**, **Research** (phase 4). The Assistant shows what they do and what waits for approval (phase 5). LIVE
(phase 6) is configuration only: see the checklist at the end.

## Switching on

Everything is off by default.

1. `AGENTS_ENABLED=true` in the environment. This adds the supervisor tick (every 10 s) to Celery beat. The
   `celery-agents` worker (supervisord) serves the `agents` queue.
2. Every agent starts in **OBSERVE**: it detects, decides and records what it would do (status `SIMULATED`), but never
   calls the engine. Watch the `/agents` page for a few days.
3. Give approvers the right to change modes and approve actions: staff users, or
   `python manage.py agents_grant_approver <username>` (group `AGENTS_APPROVER_GROUP`, default `agent-approvers`), or
   without a terminal, list them in `AGENTS_APPROVER_USERNAMES` (comma list) and redeploy.
4. Switch an agent to **PROPOSE** (every action waits for a person) or **AUTO** (LOW and MEDIUM risk actions run;
   HIGH waits for a person unless `AGENTS_AUTO_HIGH_RISK` lists that tool for that agent; CRITICAL always waits)
   from the `/agents` page.
5. LIVE portfolios: an agent acts on LIVE only if `ALLOW_LIVE_TRADING=true` **and** it is listed in
   `AGENTS_LIVE_AGENTS`. Otherwise it is paper only.

"Stop all agents" on the page (or `POST /api/v1/agents/stop-all/`) sets every agent to OFF and withdraws open
proposals. `AGENTS_ENABLED=false` stops them as well.

## What each agent does

| Agent | Runs | Does by itself (rules) | Reports to a person | Asks the model |
|---|---|---|---|---|
| Execution | every 20 s in the session, only while orders are working; at once on a rejection, partial fill or broker block | re-prices working strategy/rebalance limit orders toward the touch (inside `max_slippage_bps`, on the tick grid, at most `max_reprice_steps`), then cancels; an option leg of an entry still being built is never cancelled inside its wait (see below) | a person's own order stuck > 5 min (it never touches MANUAL orders); rejections; option positions expiring today after 15:00 | no (phase 1) |
| Operations | every 60 s pre-open and in the session, 5 min otherwise; at once on a broker session change | re-sends a valid stored Kite token to a disconnected broker child; broadcasts "freeze entries" when market data stalls and "resume" when it is back | Zerodha login at 08:30 (reminder) and 09:05 (page); BROKER_BLOCKED orders > 10 min; material reconciliation breaks > 15 min; known operator alerts | an alert code it has never seen |
| Coordinator | every 60 s pre-open and in the session, 5 min after the close, 15 min at night; at once on a message | pre-open check 08:45, close check 15:35, daily report 16:30 | approvals waiting > 10 min | incidents (two or more agents with serious findings on one strategy within 15 min; it may propose pausing the strategy); failed actions, repeated rejections, a braked agent |

| Risk | every 30 s in the session while trades are open or HIGH alerts wait; at once on a new HIGH live alert | flatten a trade at `flatten_at_loss_pct` (90%) of its max loss with a fresh quote (HIGH); a portfolio down `daily_loss_pct` (2%) of net liquidation today: pause the strategies that lost (MEDIUM) and set the portfolio kill switch (HIGH) | everything it proposes | an unacknowledged HIGH live alert (wait, pause or flatten, then acknowledge); a high-impact event within `event_hours_ahead` (3 h) while option trades are open |
| Strategy Manager | every 5 min pre-open and in the session, 15-30 min otherwise | pause each enabled instance of a strategy type with EDGE_DECAY on net returns and at least `edge_min_trades` (30) trades; propose enabling a strategy it paused when the edge monitor is STABLE again (HIGH); send PARAMETER suggestions (confidence >= 0.5) to Research; propose applying one that passed (HIGH) | enable and apply proposals | messages from other agents |
| Research | every 30 min in the session, 10 min otherwise, only while its backtests are recent | on a backtest request: four backtests (current and changed settings, in-sample and the last `out_of_sample_days` (60) days); when done, PASSED only if the change has `min_trades` (15) trades, a higher net and a drawdown no more than a quarter worse in BOTH windows; at most `max_runs_per_day` (8) | the verdict, to the Strategy Manager | other research questions |
| Trader | every 60 s in the session, only when `AGENTS_TRADER_PORTFOLIO_IDS` is set | closes a stray position no strategy owns on request (HIGH); own-book exits: `stop_loss_pct` (3%) below cost or held over `max_hold_days` (10) | close proposals | once a day between `own_book_from` and `own_book_until` (09:45-14:30): review the own book and maybe buy or sell |

Trader orders go through the manual-order view (same risk checks and audit), marked `origin=AGENT`, `source=AGENT:trader`.
The origin comes from an attribute only the agents set on the request; no HTTP header can claim it. The own book is
paper only, stocks and ETFs only, never an instrument a strategy holds, long only, limit orders at the touch, quantity
= `max_order_notional` (50,000) / price, at most `max_open_positions` (3). Execution works agent orders like strategy
orders (re-price toward the touch, then cancel); the intelligence journal records them with the manual orders,
with `origin` AGENT.

Thresholds can be changed per agent with `AGENTS_<AGENT>_THRESHOLDS` (JSON), intervals with `AGENTS_INTERVALS`.

### Option entries and pausing

An option structure fills leg by leg (hedges first, then shorts once the hedges fill), and a leg can need the
strategy's next bar. Until every leg has filled the trade looks like an uncovered short, so while the entry is inside
its wait of `entry_wait_bars` (2) bars of the strategy's timeframe (2 min on 1-minute, 10 on 5-minute, 30 on
15-minute; between `entry_wait_min_seconds` 60 and `entry_wait_max_seconds` 3600, set in
`INTELLIGENCE_LIVE_THRESHOLDS`; `apps/intelligence/services/entry_window.py`):
- the live monitor raises no HEDGE_LEG_UNFILLED, ADVERSE_EXCURSION, SHORT_STRIKE_PROXIMITY or SOFT_EXIT_PROXIMITY;
- Execution may re-price the leg but never cancels it (a cancelled option leg is not re-sent: the strategy closes the
  half-built structure at its next bar, LEG_MISSING), and `cancel_order` refuses it;
- Risk runs no max-loss flatten and reviews no alert for it; the Coordinator raises no incident on it.
After the wait everything works as before, and the strategy's own LEG_MISSING rule closes a structure whose leg order
ended unfilled.

A PAUSED strategy is held as it is: no new trades, and no exits, stops or remaining entry legs either. So
`pause_strategy` is refused while a strategy holds an open option trade or its option entry is being built; the agents
wait or propose `flatten_strategy` (a person approves). The Risk daily-loss playbook and the Strategy Manager's
edge-decay pause skip such strategies. The Coordinator counts only findings from a strategy's current trade (last
seen after its first fill), so a closed trade's alerts never count against the next one. A decided situation is
looked at again only when its decision facts change (for a live alert: the alert, its severity, the loss in 10-point
steps, quote freshness, legs filled), not on every P&L tick.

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
(5 min for re-prices and sessions, 20 min for a cancel (a cancelled option leg followed by the strategy's LEG_MISSING exit is HURT), 15 min for agent orders, 1 h for a flatten, 6 h for a backtest, 1-7 days for pause,
enable, kill switch and apply); an approver can re-label one.

## API (`/api/v1/agents/`)

`GET /` agents · `GET attention/` what needs a person · `GET actions/`, `actions/<id>/` · `POST actions/<id>/approve/`,
`reject/`, `outcome/` · `GET runs/`, `runs/<id>/` · `GET situations/` · `GET messages/` · `GET reports/` ·
`GET memory/?strategy_instance_id=` · `GET health/` · `POST <name>/control/`
(`mode`, `run_now`, `release_brake`) · `POST stop-all/`. Every POST needs an `Idempotency-Key` header and an approver.

The Assistant has two read-only lookups, `agents` (mode, last run, brake, recent actions) and `agent_approvals`
(pending actions). The approval card's buttons send the person's own decision to `actions/<id>/approve|reject/`;
the Assistant never approves anything itself.

## Known limits (engine items still open)

- Orders in BROKER_BLOCKED cannot be cancelled from the platform yet (L4/O10): Operations reports them only.
- A modify does not update `OrderIntent.limit_price`; the agents keep the re-price history in their own actions.
- Zerodha login (password + TOTP) stays with a person.
- Risk cannot hedge or roll a strategy's position: positions belong to strategies and the engine has no strategy-level
  adjustment path. It uses pause (strategies with no open option trade), flatten and the kill switch.
- Applying a suggestion works only when the strategy is disabled and flat (the suggestion service's own rule); it
  never switches the strategy back on.
- Research backtests option strategies only (the backtest engine's limit), up to yesterday.
- Ideas of the day are not turned into new strategies: that stays with a person.
- The Trader's own book has no proven edge. It stays on paper until its measured outcomes say otherwise.

## Phase 6: LIVE checklist

LIVE needs no code, only configuration, and should come last, one agent at a time:

1. At least four weeks in PAPER with the agent in AUTO, its outcomes on the `/agents` page mostly HELPED, no HURT you
   cannot explain, and no brake.
2. The open engine items that touch it are fixed (BROKER_BLOCKED cancel for Execution and Operations; the O1-O12 and
   A1/A2 prerequisites in the design document).
3. `ALLOW_LIVE_TRADING=true` is already set for the platform; add the agent to `AGENTS_LIVE_AGENTS` (start with
   `execution`, then `operations`, then `risk`). Never `trader` until its paper record is reviewed.
4. Keep HIGH actions with a person (`AGENTS_AUTO_HIGH_RISK` empty) for the first LIVE weeks.
5. Rotate every secret that was ever in `.env.example` or a commit before switching anything to LIVE.
6. Know the stop: "Stop all agents" on `/agents`, or `AGENTS_ENABLED=false`.
