# Kite simulator: findings and build plan

Goal: test the whole trading stack (broker child, Kafka/Flink pipeline, strategy engine, board engine, OMS) without Zerodha. A fake Kite plugs into the FinFlock broker child. Everything behind it is the real code.

This file records what the first version does, what testing it found, and the phases that make it a proper test tool. Tick a box only when it is done and verified. If a box stays open, write the reason next to it.

---

## 1. Where things stand

### What exists (prototype, branch `rachit-20261222-kite-simulator`)

| Piece | File | What it does |
|---|---|---|
| Simulator | `gateway/finflock_broker/broker/finflock/simulator.py` | Seeded synthetic NSE market behind the same methods as `KiteClient` and the Kite ticker |
| Switch | `gateway/finflock_broker/config/settings.py` | `FINFLOCK_KITE_SIMULATOR=true`; refused unless `FINFLOCK_MODE=paper` |
| Wiring | `gateway/finflock_broker/broker/factory.py` | Passes the simulator's `client_factory` / `ticker_factory` to `FinFlockBrokerAdapter` |
| Health | `gateway/finflock_broker/gateway_service/views.py` | `/health` reports `kite_simulator: true/false` |
| Tests | `gateway/finflock_broker/tests/test_kite_simulator.py` | 8 tests, including the real adapter + `PaperExecutor` end to end |
| Stack | `docker-compose.sim.yml` | Postgres, Redis, Kafka, Flink, broker child (simulator on), backend. Backend on `127.0.0.1:18090` |

**Simulated:**
- Underlyings: NIFTY 50 (anchor 26000), NIFTY BANK (59000), INDIA VIX (13, mean-reverting) and 20 large-cap stocks.
- Derivatives:
  - NIFTY weekly options (Tuesday expiry, moved earlier on a holiday) and monthly options: 50-point strikes, ±20%, lot 65.
  - BANKNIFTY monthly options: 100-point strikes, ±15%, lot 30.
  - Futures for 4 months.
  - About 4,800 instruments in all.
- Prices:
  - Daily walk anchored so the 18 Dec 2026 close equals the reference price.
  - Minutes inside a day follow a Brownian bridge.
  - Ticks follow each minute's open → high/low → close, so bars built from ticks match the historical minute candles.
  - Futures are spot × e^(rT). Options are Black-76 with a VIX-based smile.
- Calendar: `market_calendar` with `NSE_TRADING_HOLIDAYS`, 09:15–15:30 IST. No ticks outside a session. After the close, REST quotes show the last close stamped 15:29:59, as Kite does.
- Deterministic: the same seed gives the same history, quotes and ticks, so a restart doesn't make prices jump.

**Not simulated (yet):**
- Basket margins: Kite's `basket_margins` raises, so `PaperExecutor` uses its 15% fallback.
- Time control: the simulator runs on the real clock only.
- Fault injection: no disconnects, API errors or token problems on demand.
- FINNIFTY, MIDCPNIFTY, SENSEX/BSE, or stock F&O.

### Verified so far

- [x] Host smoke test: 4,807 instruments; master CSV built in 0.05 s; 2 years of daily history in 1.26 s; NIFTY closes at 26000 on the anchor date; no ticks at night.
- [x] Broker suite in Docker: **171 passed, 2 skipped** (163 before; 8 new simulator tests).
- [x] Stack up on the simulator: all containers healthy. Flink `market-pipeline-v1` RUNNING and checkpointing.
- [x] Login through the backend's real path (`store_kite_token` → `push_kite_token`): the session goes `WAITING_FOR_LOGIN` → `CONNECTED`, commands enabled, market data LIVE, token expiry 06:00 IST.
- [x] Portfolio and paper account `FFP-SIM001` created automatically, ₹1 crore capital.
- [x] Execution readiness READY before any strategy was enabled. The only warning was `NSE_HOLIDAYS_MISSING_NEXT_YEAR`.
- [x] 25 strategies created on 1-minute bars:
  - 22 stock strategies covering every built-in plugin: SMA, RSI, Donchian, vol-target momentum, fixed weight.
  - 3 NIFTY option strategies: RPS auto-selector, iron condor, put credit spread.
- [x] Strategy 1 warmed up from simulator history through Kafka/Flink (20/20 bars) and reached `READY_WAITING_FOR_LIVE_BAR`.
- [ ] **Market-hours 1-minute stress test: not run.** The stack was torn down at 02:30 IST on 22 Dec, before the open. No trades, fills or rejections have been observed yet. This is Phase 1's first job.

---

## 2. Findings

### Engine findings (real code, would happen with real Kite too)

| # | Severity | Finding | Where | Evidence |
|---|---|---|---|---|
| F1 | High | **The board engine can't paper-trade on Zerodha.** It treats an account as paper only if it starts with `DU` (IBKR's paper prefix). FinFlock paper accounts are `FFP-…`, so a PAPER request becomes DISABLED. | `apps/strategy_engine/broker_adapter.py:135`, `apps/strategy_engine/core/execution.py:79` | `GET status`: account `FFP-SIM001`, `paper_account: false`. A PAPER request gives "PAPER mode requires a paper account (DU...) on a paper gateway session". |
| F2 | Medium | **The board engine can't get the front-month future.** It asks for an IBKR-style `CONTFUT` contract, and the FinFlock broker refuses that asset class. | `apps/strategy_engine/broker_adapter.py:205`, `:294`; refusal at `gateway/finflock_broker/broker/finflock/instruments.py:321` | Manual board cycle: future input "Unsupported asset_class CONTFUT". The other inputs (spot, chain, daily, account, intraday) were available. |
| F3 | Medium | **After the close, only one strategy can be enabled.** The raw-producer heartbeat is written only when a market event arrives. Off-hours there are no events, so once one strategy has a live subscription, readiness reports stale data and refuses every further enable. | `apps/market_data/fallback.py:283-293` (heartbeat write), `apps/execution/readiness.py` | Strategy 1 enabled (202). Strategies 2–25 got 503 `MARKET_DATA_STALE` (+ `MARKET_RAW_PRODUCER_HEARTBEAT_STALE`) and are BLOCKED. |
| F4 | Low | **The board engine's regime reads UNCERTAIN every night.** `fetch_candles` re-stamps a day candle at 00:00 UTC of its IST date. It then counts the candle as forming until start + 1 day, which is 05:30 IST the next morning. Between the close and 05:30 IST, the newest daily bar is missing. | `gateway/finflock_broker/broker/finflock/market.py:72-85` | Regime UNCERTAIN: "Daily history ends 2026-12-18, previous session is 2026-12-21". Off-hours readings don't count toward confirmation, so trading isn't affected. Same pattern as O1. |
| F5 | Open | **No one checks whether BLOCKED strategies recover at the open.** Unknown whether F3's BLOCKED strategies come back on their own at 09:15 or need a manual re-enable. No operator alert fires for them: `compute_alerts` covers login, stalled data, unmanaged positions, board disconnect and holidays, not BLOCKED strategies. | `apps/strategies/framework.py:253`, `apps/core/operator_alerts.py` | 02:20 IST snapshot: 24 BLOCKED, `operator_alerts: []`. |
| F6 | Info | The events calendar wasn't refreshed in the sim stack, so the board engine reported "calendar not refreshed". | board engine inputs | Expected on a fresh DB. Add a seeding step to the harness (Phase 4). |

### Simulator findings (things in the simulator to fix or improve)

| # | Finding | Fix in |
|---|---|---|
| S1 | The quote's `ohlc` uses the previous close as `open`, and `high`/`low` are max/min(prev, last). Real Kite gives today's open, high and low. | Phase 3 |
| S2 | Option and future OI is fixed from the reference price (`inst.underlying.price`), not from the current spot, so OI never moves. | Phase 3 |
| S3 | Historical derivative volume is flat (`lot × minutes × 40`). Live derivative volume follows time-of-day and moneyness. The two don't agree. | Phase 3 |
| S4 | `basket_margins` always fails, so every order uses the 15% fallback margin. The real margin path (B2/B5/B8 work) isn't exercised. | Phase 3 |
| S5 | `profile()` returns user `SIM`, while the synthetic login stores `SIM001`. Harmless today, but the two should match. | Phase 3 |
| S6 | Early tuning showed futures spreads of about 8 points and thin stock depth. Both were fixed: futures 2 ticks; stock depth based on daily volume. Re-check against real Kite depth snapshots. | Phase 3 |
| S7 | The simulator runs on the wall clock only, so a full session test means waiting for 09:15 IST and running for 6¼ hours. This is the biggest limit. | Phase 2 |
| S8 | Instrument tokens are hashes, not real Kite token ranges. Fine for the broker (conids are derived from symbols), but anything that caches real tokens won't match. | Note only |

### Process notes

- Board-engine POSTs need the Django test client inside the container (curl gets 403 from CSRF). The policies route is `/strategy-policies/`, not `/policies/`.
- The readiness function is `collect_execution_readiness`.
- The test helpers (`create_strategies.py`, `snap.py`, `se_call.py`, `driver.py`) live only in a scratchpad today. Phase 4 moves them into the repo.

---

## 3. Build plan

Rules for every phase, from `CLAUDE.local.md`:
- One branch per phase, named `rachit-YYYYMMDD-task`, based on and merged into `zerodha_backend` with `--no-ff`.
- Reproduce each finding with a failing test before fixing it.
- Gate changes need a before/after replay.
- Run the full suites in Docker before calling a phase done.

### Phase 1: run the market-hours stress test and fix what blocks the engines

Goal: one full session (09:15–15:30 IST) on the simulator, with every strategy enabled and the board engine in PAPER.

- [ ] Bring the stack up (`docker compose -f docker-compose.sim.yml --env-file .env.local-stack up -d`) and log in with the synthetic token before 09:15.
- [ ] Create the 25-strategy set and enable all of them after 09:15. Record which ones are refused and why.
- [ ] Snapshot every 5 minutes. Record:
  - jobs, runs, targets, intents
  - risk rejections by reason, and sizing
  - orders, fills and positions
  - rebalances
  - `STALE_TARGET` rejections
  - live bars
  - operator alerts
- [ ] Check that 1-minute bars from ticks match the simulator's minute candles for the same minute (OHLC and volume).
- [ ] Check MIS square-off before the close and the end-of-day state after 15:30.
- [ ] **F1:** write a failing test where account `FFP-…` on a paper session must count as paper. Then fix the paper check in `broker_adapter.py` and `core/execution.py`, keeping the `DU` rule for IBKR. Verify the board engine reaches effective PAPER on the sim stack.
- [ ] **F2:** write a failing test for the board engine's future lookup on a FinFlock session. Fix it at the right layer: either resolve the front month on the engine side, or support `CONTFUT` in the broker's `qualify`. Pick one and give the reason here.
- [ ] **F3:** reproduce with a test (one strategy subscribed, market closed, second enable refused). Decide the intended rule, for example "market closed ⇒ stale data isn't a blocker for enabling". This loosens a gate, so write down why it's safe.
- [ ] **F4:** write a failing test where yesterday's daily candle is present at 20:00 IST. Fix the "still forming" rule for day candles so it uses the 15:30 IST session close.
- [ ] **F5:** check on the sim stack whether BLOCKED strategies recover at the open. If they don't, decide between auto-recovery and an operator alert, and record the decision.
- [ ] Write the stress-test results under this phase: trades, rejections by reason, fills, errors, latency.

### Phase 2: simulated clock

Goal: run a full session at any hour, and optionally faster than real time.

- [ ] Decide the approach and record why. Options:
  - a. `libfaketime` in the backend, Celery and broker containers (one `FAKETIME` value), with no code changes. Postgres `now()` and Kafka timestamps stay on real time, so check every DB-side default and every Flink event-time rule.
  - b. A clock setting read by the broker child only. **Not enough**: the backend's market-hours checks would still use the real clock.
  - c. A shared clock service read by both through one helper. Correct, but it touches many files.
- [ ] Support a time offset (for example "it is 09:10 IST now") at 1× speed first.
- [ ] Add a speed-up (for example 10×) only after 1× is verified end to end. Bar timers, Celery beat and Flink windows must all follow it.
- [ ] Add tests: the simulator, the gateway calendar and the backend's market-hours checks agree on "market open" at the faked time.
- [ ] Re-run Phase 1's session at a faked 09:10 and compare the results with the real-clock run. Same seed and same strategies should give the same trades.

### Phase 3: market realism

- [ ] **S1:** today's open/high/low in quote `ohlc`.
- [ ] **S2, S3:** OI follows spot and time. Historical and live derivative volume use one model.
- [ ] **S4:** a margin model instead of the 15% fallback. Approximate SPAN plus exposure per instrument type, checked against real `basket_margins` answers for a handful of orders (needs a real Kite session; give the command).
- [ ] **S5:** profile user id matches the login.
- [ ] **S6:** compare spreads and depth with a real Kite depth snapshot for NIFTY ATM options, a future and two stocks.
- [ ] Scenario days by seed or config:
  - trend day
  - chop day
  - gap up/down
  - VIX spike
  - a stock hitting its circuit limit
  - expiry day (with the weekly expiry moved by a holiday)
- [ ] More underlyings if strategies need them: FINNIFTY, MIDCPNIFTY, stock F&O.
- [ ] Keep it deterministic: the same seed and scenario give the same results (test).

### Phase 4: fault injection and test harness

- [ ] Sim-only control endpoints on the broker child (refused when the simulator is off):
  - drop and reconnect the ticker
  - freeze the feed (stale data)
  - make REST return 429/5xx for N calls
  - expire the token mid-session
  - force order rejects
  - mark a day as a holiday
- [ ] Move the helpers into the repo, for example `scripts/sim/`:
  - create the strategy set
  - snapshot
  - run a session
  - board-engine calls through the Django test client
- [ ] Seed the events calendar (F6) and the holiday list for next year (readiness warning).
- [ ] Add a report generator that turns snapshots into a summary: trades, rejections by reason, fills, P&L, alerts, timeline.
- [ ] Define pass criteria for a stress run. Examples:
  - no job errors
  - every enabled strategy evaluates on every bar
  - no orphan orders
  - square-off done by 15:20
  - alerts fire for every injected fault

### Phase 5: CI and docs

- [ ] A CI job that starts the sim stack with a faked clock (Phase 2) and runs a short session (for example 30 minutes at 10×) with the pass criteria.
- [ ] A guard test: the simulator never starts in live mode, and `/health` shows `kite_simulator`.
- [ ] A section in `gateway/finflock_broker/README.md`: how to switch it on, how to log in, ports, seeds, scenarios, faults.
- [ ] Results of each phase recorded in this file.

---

## 4. Running the prototype today

```bash
# images (built once): finflock-trading-engine:sim-local (amd64), finflock-broker:sim-local
docker compose -f docker-compose.sim.yml --env-file .env.local-stack up -d
# synthetic login (any well-formed token works); see the header of docker-compose.sim.yml
# backend: http://127.0.0.1:18090/api/v1, broker child: 127.0.0.1:18094, Flink UI: 127.0.0.1:18091
docker compose -f docker-compose.sim.yml --env-file .env.local-stack down -v   # tear down, keep images
```

Simulator settings:
- `FINFLOCK_KITE_SIMULATOR` (on/off)
- `FINFLOCK_SIM_SEED` (default `finflock-sim-1`)
- `FINFLOCK_SIM_VOL_SCALE`
- `FINFLOCK_SIM_TICK_SECONDS` (default 1)
- `NSE_TRADING_HOLIDAYS`
