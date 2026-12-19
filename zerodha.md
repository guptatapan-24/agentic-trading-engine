# Zerodha migration and FinFlock Broker

Branches: Backend `zerodha_backend`, Frontend `zerodha_frontend`.
Status: in progress. This file is the plan and the contract every part is built against.

## 1. Why

IBKR stopped accepting API orders for NSE (error 201), so the platform moves to Zerodha (Kite Connect).
Zerodha has no paper account and no paper API: every order placed through Kite is real. The sandbox at
`sandbox.kite.trade` uses a shared demo app, LIMIT orders only, and an organiser-issued login. That is fine for
checking order plumbing, but not for measuring strategy performance.

So we build our own broker: **FinFlock Broker**.

| Mode | Market data | Orders, fills, money |
|---|---|---|
| PAPER | Live Kite prices (ticks, 5-level depth, candles) | FinFlock Broker: virtual account, simulated fills, real Zerodha charges and margins |
| LIVE (later) | Live Kite prices | Zerodha, through the Kite order API (real money) |

The engine (strategies, OMS, risk, reconciliation, scorecard, intelligence) cannot tell the two modes apart.
Going live is a session setting, not a code change.

## 2. What stays the same

- The IBKR gateway (`gateway/IB_gateway`) and its code are unchanged. IBKR sessions still work.
- The nightly NFO ingestion (`nfo_ingestion/`, `nfo_pipeline/`) is unchanged. Option candles still come from GDF
  through Dropbox, and index spot bars still come from a connected **IBKR paper** session. A Kite spot source can be
  added later behind a setting and run side by side before switching.
- The Backend's broker contract (the gateway HTTP API, commands, events, idempotency, recovery) is unchanged.
  FinFlock Broker implements it.

## 3. Architecture

```
Zerodha Kite (api.kite.trade, ws.kite.trade)
   ▲ prices, instruments, margins (and orders, LIVE only)
   │
FinFlock Broker  (Backend/gateway/finflock_broker, one container per broker session, internal network only)
   ├─ same /api/v1 contract as the IBKR gateway (commands, events, snapshots, idempotency, recovery)
   ├─ KiteMarketData: instrument master, ticker WebSocket → 5 s bars, historical candles for warm-up
   ├─ options: chain from the instrument master, quotes + locally computed IV / delta (Black-76)
   └─ Executor
        ├─ PaperExecutor: virtual account, fill engine, charges, margin, MIS square-off, expiry
        └─ KiteLiveExecutor: real Kite orders (gated off until live is approved)
   ▲ HTTP (Bearer token)
Backend (Django): sessions, Zerodha login callback, OMS, risk, strategies, scorecard ...
   ▲
Frontend: Broker Sessions (Login with Zerodha), Broker Console, existing pages unchanged
```

There is no gateway software for Zerodha. Kite is a plain HTTPS and WebSocket API. FinFlock Broker is a separate
container for isolation, so the Backend talks to paper and live the same way, and a Backend restart never touches
the virtual account.

## 4. Daily Zerodha login

1. The Frontend's Broker Sessions page has a "Login with Zerodha" button. It calls
   `GET /api/v1/broker-sessions/<uuid>/zerodha/login-url/`, which returns
   `{login_url}` = `https://kite.zerodha.com/connect/login?v=3&api_key=<key>&redirect_params=<urlencoded state=...>`.
2. The user logs in on Zerodha (password + TOTP).
3. Kite redirects to the registered URL:
   `https://finflockqfsplatform.cloud/qfsplatform/zerodha_trading_engine_backend/api/v1/broker/zerodha/callback/?request_token=...&status=success&state=...`
4. The Backend checks `state`, a signed HMAC token carrying the session uuid and an expiry. It exchanges the
   `request_token` at `POST /session/token` (checksum = sha256(api_key + request_token + api_secret)), stores the
   access token encrypted with `BROKER_SESSION_ENCRYPTION_KEY`, and pushes it to the child at
   `POST /api/v1/session/kite-token/`. It then redirects the browser to `ZERODHA_LOGIN_SUCCESS_REDIRECT`.
5. The token is valid until about 06:00 IST the next day. Without a valid token the child reports
   `readyz.details.status = waiting_for_login`, and the Backend shows `WAITING_FOR_LOGIN`.

The same Kite login (one API key and user) serves every Zerodha session. Kite allows 3 WebSocket connections per
API key.

## 5. Contracts between the parts

### 5.1 Backend ⇄ FinFlock Broker

These are the same endpoints as the IBKR gateway, with the same envelope `{ok,data,error,meta}`, the same Bearer
`GATEWAY_SERVICE_TOKEN`, the same `Idempotency-Key` command semantics, and the same event types and row fields.
See `apps/broker_gateway/client.py`, `apps/broker_gateway/sync.py`, `gateway/IB_gateway/gateway_service/*`.

Translation rules at the FinFlock boundary, so the engine needs no changes:

| Topic | Rule |
|---|---|
| `conid` | Stable positive int53 from `sha256("KITE:" + exchange + ":" + tradingsymbol)`: first 8 bytes, big-endian, `& (2**53 - 1)` (JavaScript parses JSON numbers as doubles, so a larger conid is rounded in the browser and no longer qualifies), and 0 → 1. The Kite `instrument_token` is carried as `kite_instrument_token` in contract rows. It is **not** used as the conid, because Kite reuses option tokens after expiry. |
| Symbols | Engine symbol `NIFTY50` (IND) ↔ Kite `NSE:NIFTY 50` (token 256265); `BANKNIFTY` ↔ `NSE:NIFTY BANK`. Options: exchange `NFO`, `trading_class` = Kite `name` (e.g. `NIFTY`), `local_symbol` = Kite `tradingsymbol`. |
| Quantity / lots | Must match what the engine already used with IBKR for NSE options (see `apps/instruments/services.py::record_qualified_contract`, `plugins/options.py`, risk collateral). FinFlock converts to Kite units internally and validates lot multiples and freeze quantities. |
| Order types | MKT → MARKET (options: LIMIT with a market-protection band, like Kite), LMT → LIMIT, STP → SL-M (F&O: SL with a buffer), STP_LMT → SL. TIF DAY → DAY, GTC → rejected for now. |
| Product | NFO/BFO → NRML. Equity → `FINFLOCK_EQUITY_PRODUCT` (CNC default, or MIS). |
| Status vocabulary | IBKR words the engine maps (`sync.py STATUS_MAP`): PendingSubmit, PreSubmitted, Submitted, PendingCancel, Cancelled, Inactive (rejected), Filled. |
| Executions | `side` BOT/SLD, stable `execution_id`, UTC `executed_at`, `commission` = total Zerodha charges (breakdown in `charges`), `currency` INR. Every execution is re-sent in each snapshot. |
| Account summary tags | NetLiquidation, AvailableFunds, TotalCashValue, BuyingPower, DailyPnL, RealizedPnL, UnrealizedPnL, InitMarginReq, MaintMarginReq, ExcessLiquidity, all in INR. Re-emitted after every fill. |
| Account id | `FFP-<kite user id>` in PAPER, the Kite user id in LIVE. |
| `health` | `{connected, reconciled, mode:"paper"/"live", connection_generation, ...}`. `connected` is true only with a valid Kite token and a running ticker. |
| `market.raw` | 5 s BAR events, `provider:"KITE"`, `source` = `kite_live` / `kite_historical`, `market_data_type:"LIVE"`, `processing_mode` WARMUP/LIVE. |
| Option quotes | Same row shape as IBKR (`option_quotes`). `market_data_type: 1` (live), `iv` and `delta` computed locally (Black-76 on the future/spot with the existing solver logic), plus `oi`, `volume`, `bid`, `ask`, `last`. |
| What-if margin | `orders/what-if/` uses Kite `POST /margins/basket` (real SPAN + exposure), without placing an order. |
| Combo orders | Not supported (Kite has none). Strategies send legs separately, hedge first, as the terminal option templates already do. |

FinFlock-only endpoints (Bearer auth):
- `POST /api/v1/session/kite-token/` with `{api_key, access_token, user_id, expires_at}` → `{connected}`
- `GET  /api/v1/finflock/account/` → `{account_id, mode, currency, initial_capital, cash, available_funds, margin_used, realised_pnl, unrealised_pnl, charges_today, charges_total, net_liquidation, positions:[...], recent_fills:[... with charges breakdown], ledger:[...last 200 cash entries]}`
- `POST /api/v1/finflock/reset/` with `{initial_capital}` (PAPER only; refused while orders are open)
- `POST /api/v1/finflock/capital/` with `{amount}` (PAPER only; a positive amount adds capital, a negative one withdraws)

### 5.2 Frontend ⇄ Backend (new or changed)

- `POST /api/v1/broker-sessions/` adds `broker: "IBKR" | "ZERODHA"`. For ZERODHA: `{display_name, broker:"ZERODHA", mode:"paper"|"live", initial_capital}`, with no username or password.
- Session rows add `broker`, `initial_capital`, `zerodha_user_id`, `zerodha_token_expires_at`, `needs_zerodha_login`.
- `GET /api/v1/broker-sessions/<uuid>/zerodha/login-url/` → `{login_url}`
- `GET /api/v1/broker/zerodha/callback/` (browser redirect from Kite) → 302 to the Frontend
- `GET /api/v1/broker-sessions/<uuid>/finflock/account/`, `POST .../finflock/reset/`, `POST .../finflock/capital/` (proxies to the child)

## 6. FinFlock paper fill engine (the quant rules)

- **Account:** INR. Starting capital is set per session (default ₹10,00,000). The account tracks cash, blocked
  margin, realised and unrealised P&L, and charges. Every change is a ledger row.
- **Market orders:** fill against the live 5-level depth, walking the levels. Unfilled remainder: options or F&O →
  cancel the remainder (IOC-like, like market protection). Equity → fill at the last level + slippage. With no depth,
  fill at LTP ± `FINFLOCK_FALLBACK_SLIPPAGE_BPS`.
- **Limit orders:**
  - Marketable on arrival: fill like a market order, capped at the limit.
  - Resting: fill only when the market trades **through** the price (buy: best ask ≤ limit − 1 tick, or LTP < limit;
    sell: the mirror). A plain touch does not fill, which avoids optimistic fills.
  - Fill size is capped by the displayed opposite quantity at each update, so partial fills happen.
- **Stops:** SL-M triggers into a market order and SL into a limit order when LTP crosses the trigger.
- **Latency:** orders become eligible `FINFLOCK_LATENCY_MS` (default 250 ms) after acceptance.
- **Rejections, as Zerodha:**
  - outside 09:15–15:30 IST or on an NSE holiday
  - price outside the circuit band (from the Kite quote), or not on the tick size
  - quantity not a lot multiple, or above the freeze quantity
  - insufficient funds or margin
  - MARKET on options without a protection band
  - live data older than `FINFLOCK_STALE_QUOTE_SECONDS`
- **Margin:**
  - Equity CNC: full value. Equity MIS: value / `FINFLOCK_MIS_LEVERAGE` (default 5).
  - F&O: Kite `/margins/basket` for the resulting position, so spread benefit is counted. When Kite is unreachable:
    shorts at 15% of notional, longs pay premium only.
  - Margin is blocked at order entry and released on cancel or fill.
- **Zerodha charges, per order and side:**
  - Brokerage: equity delivery ₹0; equity intraday and F&O min(₹20, 0.03% of turnover); options a flat ₹20 per
    executed order.
  - STT: equity delivery 0.1% both sides; intraday 0.025% sell side; options 0.15% of premium on the sell side (0.1% before 1 Apr 2026)
    (0.15% of intrinsic value on exercise, 0.125% before 1 Apr 2026); futures 0.05% sell side (0.02% before 1 Apr 2026).
  - Exchange transaction (NSE): equity 0.00297%, futures 0.00173%, options 0.03503% of premium.
  - SEBI: ₹10 per crore. GST: 18% of (brokerage + exchange + SEBI).
  - Stamp duty, buy side: delivery 0.015%, intraday 0.003%, futures 0.002%, options 0.003%.
  - All rates are settings (`FINFLOCK_CHARGES_JSON`), so they can be corrected without a release.
- **Day rules:**
  - MIS positions are squared off at 15:20 IST at market.
  - Options expire at the close of the expiry day: ITM settles at intrinsic value from the underlying's last
    price, OTM goes to zero.
  - Open DAY orders are cancelled at 15:30.
- **Persistence:** everything lives in the child's database (Postgres per session, or SQLite locally). A restart
  resumes the same account.

## 7. Strategies in scope

The first targets are the NIFTY 50 option templates in `apps/strategies`: Iron Butterfly, Iron Condor, Call Credit
Spread, Put Credit Spread, Delta Put Credit Spread and the RPS auto-selector. Each sends its legs separately, hedge
first. Exits become LIMIT orders with a protection band. Nothing is limited to NIFTY: any NSE/NFO instrument from
the Kite instrument master works, and the stock plugins (RSI, SMA, Donchian, …) run on NSE equities.

Strategy Engine v2 (`apps/strategy_engine`) depends on IBKR combo orders and a `DU` paper-account rule. It is out of
scope for this phase.

## 8. New deployment components

The Zerodha deployment uses its own infrastructure, not the IBKR deployment's. `.env.example` (used by hosting to
build the image) names new components. **Before the first deploy, these must exist on the host and these values must
be filled in the deployment's secret store (never committed):**

| Component | Value in `.env.example` |
|---|---|
| Public path | `APP_BASE_PATH=/qfsplatform/zerodha_trading_engine_backend`, `PUBLIC_BASE_URL=https://finflockqfsplatform.cloud/qfsplatform/zerodha_trading_engine_backend` (matches the Kite redirect URL) |
| Postgres | host `zerodha-postgres`, db `zerodha_trading_engine_db`, user `zerodha_admin`, password **to fill** |
| Redis | `redis://zerodha-redis:6379/0`, key prefix `zerodha:`, password **to fill** |
| Kafka | `zerodha-kafka:9092` |
| Flink | `http://zerodha-flink-jobmanager:8081` |
| Platform sub-containers | `zerodha-kafka`, `zerodha-flink-jobmanager`, `zerodha-flink-taskmanager` |
| IBKR gateway children DB | `zerodha_ib_gateway` on `zerodha-postgres` |
| FinFlock Broker image | `FINFLOCK_BROKER_IMAGE` **to fill** (build from `gateway/finflock_broker`) |
| FinFlock Broker DB | `zerodha_finflock_broker` on `zerodha-postgres` |
| Kite | `KITE_API_KEY`, `KITE_API_SECRET` **to fill** (secrets) |
| Safety | `ALLOW_LIVE_TRADING=false` until paper is proven |

Unchanged (shared data): the TimescaleDB feature database used by the ingestion and the RPS score, Dropbox/GDF,
and the QCH LLM gateway.

## 9. Phases

| Phase | Deliverable | State |
|---|---|---|
| 0 | Branches, settings, this file, `zerodha.env` gitignored, new deployment components | in progress |
| 1 | FinFlock Broker: Kite data + paper fill engine + charges + margin; Zerodha login; sessions; provider KITE; INR defaults | in progress |
| 2 | Option strategies on paper: chain, quotes with local IV/delta, basket margin, leg exits as LIMIT | in progress |
| 3 | Run paper daily; read the scorecard and intelligence reports | after deploy |
| 4 | LIVE: KiteLiveExecutor, static IP registered with Zerodha (SEBI), one lot per order, compare with paper | gated |

## 10. Open items

- Kite Connect terms on using live market data for paper trading: confirm with Zerodha.
- Sandbox access (`sandbox.kite.trade`) to test the live executor end to end: ask Zerodha for a sandbox login.
- Static IP for LIVE order APIs (SEBI retail algo framework).
- NSE holiday list: `NSE_TRADING_HOLIDAYS` must hold the full year.
