# Testing the agents locally with IBKR paper

**Local only.** Production builds from `.env.example`, never reads these files, and stays on Zerodha + FinFlock Broker.
Locally, one IBKR **paper** account does everything Zerodha + FinFlock do in production: market data, option chains,
order placement, fills, positions and cash. The agents act on it through the same engine endpoints as in production.

| Part | Production (Zerodha) | Local (this guide) |
|---|---|---|
| Market data | Kite, through FinFlock Broker | IBKR paper gateway (`MARKET_DATA_PRIMARY_PROVIDER=IBKR`) |
| Option chains | Kite | IBKR (`OPTION_CHAIN_PROVIDER=IBKR`) |
| Orders and fills | FinFlock Broker (simulated) | IBKR paper account (IBKR's own paper fills) |
| Broker session | Zerodha session, daily Kite login | "Local paper IBKR Gateway", created by the backend on start |
| FinFlock container | runs | not started (Compose profile `zerodha`) |

Files: `docker-compose.local-ibkr.yml` (override), `local-ibkr.env.example` (template for your untracked
`local-ibkr.env`).

## Things to know first

* **US stocks, not NSE.** IBKR refuses API orders on NSE (error 201), the reason production moved to Zerodha. So the
  local stack defaults to `USD` and the `SMART` exchange. NSE symbols can still be looked at
  (`LOCAL_IBKR_CURRENCY=INR`, `LOCAL_IBKR_EXCHANGE=NSE`), but their orders will be rejected.
* **US market hours:** 9:30–16:00 New York = **20:00–02:30 IST** (until March). Orders outside those hours wait.
* **Quotes are 15 minutes delayed** on a paper account unless your live account shares its market-data subscriptions
  with the paper account; then set `LOCAL_IBKR_MARKET_DATA_TYPE=LIVE`.
* **Model:** `INTELLIGENCE_LLM_PROVIDER=qch` with `QCH_API_KEY` gives the agents real reasoning with tools. With
  `fake`, only fixed playbooks and rules act; every other situation shows as `SKIPPED`.
* Needs Docker Compose 2.24.4 or later (the override uses `!override`). The images are `linux/amd64`; on Apple
  Silicon they run under emulation and are slower.

## 1. Set up

```bash
git checkout agents_backend
cp local-ibkr.env.example local-ibkr.env
```

Fill in `local-ibkr.env`: your IBKR **paper** username and password, the random values (commands are in the
file) and `QCH_API_KEY`. The file is git- and docker-ignored.

## 2. Start

```bash
docker compose --env-file local-ibkr.env -f docker-compose.options.yml -f docker-compose.local-ibkr.yml up -d --build
```

* IB Gateway login: watch it at http://127.0.0.1:18082/novnc/ (password `LOCAL_NOVNC_PASSWORD`). The gateway
  becomes healthy once logged in (up to 5 minutes); the backend starts after it.
* Backend: http://127.0.0.1:18000/healthz and http://127.0.0.1:8000 (same server).
* Logs: `docker compose -f docker-compose.options.yml -f docker-compose.local-ibkr.yml logs -f backend`.

Frontend, from a checkout of `agents_frontend`:

```bash
npm ci
```

```bash
npm run dev
```

Open http://localhost:5173. The dev server sends `/api/v1` to `localhost:8000`.

## 3. Check the broker

1. **Broker sessions:** "Local paper IBKR Gateway" shows `CONNECTED`, and its `DU…` paper account appears.
2. Create a portfolio on that account (Portfolio builder), e.g. "Agents test". Its id is in the URL and in
   `GET /api/v1/portfolios/`.
3. **Activity, manual ticket:** buy 1 share of a liquid stock (e.g. AAPL) with a market order during US hours.
   It should fill and appear in Portfolio. This proves orders, fills and positions flow through IBKR.
4. `GET http://127.0.0.1:8000/api/v1/agents/health/`: `enabled: true`, `reasoning_available: true` (with qch),
   all six agents listed.

## 4. Make each agent act

All agents start in `AUTO` locally (`LOCAL_AGENTS_MODE`). Watch everything on the **Agents** page: cards, Approvals,
Runs (open a run to see the tool steps), Messages, Situations, All actions. **Run now** on a card runs it at once.

| Agent | How to trigger it | What you should see |
|---|---|---|
| Risk: concentration | The demo threshold is 0.5% of NAV. Buy about $6,000 of one stock (e.g. 25 AAPL) on the test portfolio | Situation "AAPL is n% of portfolio"; with qch the run reads positions and messages the Rebalance agent |
| Execution: stuck order | Manual ticket: a limit buy far below the market (e.g. AAPL at $50). The demo threshold is 60 s | Situation "working for n min". Manual orders are never cancelled; the agent reports it to the Coordinator (Messages) |
| Strategy + Compliance + Execution of an agent order | Put the test portfolio's id in `LOCAL_AGENTS_PORTFOLIO_IDS` in `local-ibkr.env`, then re-run the `up -d` command. Keep no strategy on that portfolio | Every 10 min (demo) the Strategy agent reviews the portfolio. With qch it may call `place_order` (HIGH). Compliance approves or rejects it by rule; if approved, the order goes to IBKR with the limit taken from the quote and appears in Activity |
| Strategy: events, edge | Enable a strategy on a US stock on another portfolio and let it trade | Situations for high-impact events in the next 18 h (only if the outside-context feed has them, which needs its API keys); edge decay after 8 closed trades |
| Risk: live alerts, flatten | The same strategy with an open trade: intelligence live alerts appear while the trade is open | The Risk agent reads the alert and acknowledges it or pauses the strategy. At 90% of max loss it flattens the strategy without the model |
| Rebalance | A failed order intent on a portfolio, or a message from Risk | Runs the engine's rebalancer (HIGH, goes through Compliance) |
| Compliance | Any enabled paper strategy without a risk policy; any HIGH action | Situation "no risk policy"; review decisions in Runs |
| Coordinator | The daily brief for XNYS, two agents reporting on one strategy within 15 min | Brief shared with all agents; an incident situation |

To approve actions yourself, set an agent to **Propose** on its card; its actions then wait in Approvals.

## 5. Stop or reset

```bash
docker compose -f docker-compose.options.yml -f docker-compose.local-ibkr.yml down
```

Add `-v` to also delete the local database, Redis and gateway volumes (a fresh start). The IBKR paper account keeps
its positions; close them in the app or in IBKR's paper Client Portal.

## Troubleshooting

* **Backend never starts:** the gateway is not healthy. Check the noVNC screen and the
  `paper-ibkr-gateway` logs (wrong paper credentials, or a second login to the same paper user elsewhere).
* **Orders rejected with 201:** the instrument is on NSE. Use a US stock.
* **Agents' situations stay `SKIPPED`:** `reasoning_available` is false (provider `fake` or no `QCH_API_KEY`) or
  the $1 agent budget (`LOCAL_AGENTS_BUDGET_USD`) is spent.
* **`place_order` BLOCKED:** the portfolio is not in `LOCAL_AGENTS_PORTFOLIO_IDS`, an enabled strategy trades that
  instrument there, or the order is above `LOCAL_AGENTS_MAX_ORDER_NOTIONAL` (5000).
* Everything else: [RUNBOOK.md](RUNBOOK.md) section 6.
