# FinFlock Broker (child service)

One container per Zerodha broker session. It speaks the same `/api/v1` contract as the IBKR gateway
(`gateway/IB_gateway`), so the Backend talks to it unchanged, and it gets its prices from Zerodha Kite Connect:

* **Kite market data**: daily instrument master, the ticker WebSocket (full mode, 5-level depth) turned into
  5-second `market.raw` bars, historical candles for warm-up and `market-data/history/`.
* **Options**: chain from the master, quotes from Kite `/quote`, IV and delta computed locally (Black-76).
* **Executor**: `PaperExecutor` (virtual INR account, fill engine, Zerodha charges, margin, MIS square-off,
  expiry settlement) in PAPER; `KiteLiveExecutor` (a stub that refuses every call until phase 4) in LIVE.

The plan and the contract are in `Backend/zerodha.md`; this file documents how this service implements it.

## Processes

`supervisord` runs three programs, nothing else (no Java, no X, no VNC):

| Program | Role |
|---|---|
| `nginx` on `$PORT` (8080) | public `/healthz`, `/readyz`, authenticated `/api/v1/*`; everything else 404 |
| `web` (gunicorn, 127.0.0.1:8001, 1 process x 4 threads) | Django API: validates, enqueues commands, reads snapshots |
| `broker` (`manage.py broker_worker`) | the only process that talks to Kite, runs the ticker and the executor, and the only writer of orders/fills |

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `DJANGO_SECRET_KEY` | required | Django secret; also derives the key that encrypts the stored Kite token |
| `GATEWAY_SERVICE_TOKEN` | required | Bearer token for `/api/v1/*` |
| `FINFLOCK_MODE` | `paper` | `paper` or `live` (`health.mode`; LIVE selects `KiteLiveExecutor`, which refuses until phase 4) |
| `BROKER_ADAPTER` | `finflock` | `finflock`, or `mock` (the IBKR mock, command-plumbing tests only) |
| `FINFLOCK_POSTGRES_HOST` / `_PORT` / `_DB` / `_USER` / `_PASSWORD` | unset | Postgres database of the paper account: the Backend sends its own (the platform's) for a managed child; nothing is created, as the platform refuses new databases and schemas; the platform's injected `POSTGRES_*` are ignored on purpose; SQLite at `GATEWAY_DB_PATH` (`/data/finflock.sqlite3`) only when unset (local runs, tests) |
| `FINFLOCK_POSTGRES_TABLE_PREFIX` | required with Postgres | `ffb_<12 hex of the session id>_`: every table, index, constraint and the migration history of this session carry it (`config/table_prefix.py`, `config/prefixed_postgresql`), so it shares the schema with the Backend, the IB Gateway child and other sessions; same session, same tables after every redeploy |
| `FINFLOCK_CACHE_DIR` | `/data/kite` | instrument-master cache (one CSV per day) |
| `FINFLOCK_INITIAL_CAPITAL` | `1000000` | starting INR capital of a new paper account |
| `FINFLOCK_EQUITY_PRODUCT` | `CNC` | product for equity orders: `CNC` or `MIS` (F&O is always `NRML`) |
| `FINFLOCK_LATENCY_MS` | `250` | an order becomes eligible this long after acceptance (also after a modify) |
| `FINFLOCK_STALE_QUOTE_SECONDS` | `10` | an order is rejected if no quote was observed within this window (REST refresh tried first) |
| `FINFLOCK_FALLBACK_SLIPPAGE_BPS` | `5` | slippage for fills without depth, and for the equity sweep beyond the visible book |
| `FINFLOCK_MIS_LEVERAGE` | `5` | equity MIS margin = value / leverage |
| `FINFLOCK_OPTION_PROTECTION_PCT` | `5` | band that turns an option MARKET order into a LIMIT (IOC) |
| `FINFLOCK_FNO_STOP_BUFFER_PCT` | `5` | F&O `STP` becomes SL with limit = trigger +/- this buffer |
| `FINFLOCK_FALLBACK_SHORT_MARGIN_PCT` | `15` | last-resort margin when Kite basket margins are unreachable and the margin model cannot price a leg (shorts and futures; long options pay premium only) |
| `FINFLOCK_MARGIN_<FIELD>` | (model defaults) | overrides a `MarginConfig` field of the margin model, e.g. `FINFLOCK_MARGIN_EXPOSURE_NOTIONAL=prev_close\|spot\|fixed` |
| `FINFLOCK_FREEZE_QUANTITIES_JSON` | built-in | `{"NIFTY":1800,...}` freeze quantities per F&O name (units); merged over the defaults |
| `FINFLOCK_CHARGES_JSON` | built-in | overrides of `broker/finflock/charges_default.json` (deep merge, percent units) |
| `FINFLOCK_RISK_FREE_RATE` | `0.065` | continuously compounded rate for Black-76 |
| `FINFLOCK_EXECUTION_HISTORY_DAYS` | `30` | executions / completed orders re-sent in every snapshot |
| `NSE_TRADING_HOLIDAYS` | empty | comma-separated ISO dates; **must hold the full year** |
| `BROKER_REFRESH_SECONDS` | `5` | snapshot period (a snapshot is also published right after any fill) |
| `FINFLOCK_TOKEN_CONNECT_WAIT_SECONDS` | `5` | how long `session/kite-token/` waits for the worker to reconnect before answering |

No Kite credentials are configured in the image or the environment: the Backend pushes the daily access token.

## Endpoints

All of the IBKR gateway's endpoints, with the same envelope `{ok,data,error,meta}`, Bearer auth, `Idempotency-Key`
command semantics (`409 IDEMPOTENCY_CONFLICT`, `Idempotency-Retry`), command queue, recovery, `events/?after=`,
`events/ack/`, `orders/<id>/state/` and `commands/<id>/`:

`health/ diagnostics/ session/ session/reconnect/ accounts/ account-summary/ positions/ open-orders/
completed-orders/ executions/ contracts/search/ contracts/option-chain/ contracts/qualify/ market-data/history/
market-data/schedule/ market-data/subscriptions/ market-data/subscriptions/cancel/ orders/ orders/<id>/ (PATCH)
orders/<id>/cancel/ options/orders/ orders/what-if/ options/quotes/ kill-switch/ events/ events/ack/`.

Differences in behaviour:

* `GET /readyz` returns 503 with `details.status = waiting_for_login` while there is no valid Kite token
  (none pushed, expired after `expires_at`, or refused by Kite), then `broker_connecting` / `broker_reconciling`.
* `health.connected` is true only with a valid token, a running ticker and a CONNECTED worker; `health.mode` is
  `FINFLOCK_MODE`; `health.kite_login` = `{valid, expires_at}`.
* `POST options/combo-orders/` → `400 COMBO_NOT_SUPPORTED` (nothing is queued).
* `orders/what-if/` uses Kite `POST /margins/basket` (see below).

FinFlock-only (Bearer auth):

| Endpoint | Body | Answer |
|---|---|---|
| `POST session/kite-token/` | `{api_key, access_token, user_id, expires_at}` (`expires_at` ISO with zone; default next 06:00 IST) | `{connected, user_id, expires_at, token_version}`; `409 KITE_USER_MISMATCH` if the account belongs to another Kite user |
| `GET finflock/account/` | | `{account_id, mode, currency, initial_capital, cash, available_funds, margin_used, realised_pnl, unrealised_pnl, charges_today, charges_total, net_liquidation, margin_source, margin_breakdown, positions, recent_fills, ledger}`; `margin_breakdown` = `{source, span, exposure, additional, mis, total, at}` at the last margin refresh (`{}` before it; parts are `null` for the 15 % fallback) |
| `POST finflock/reset/` | `{initial_capital}` | account view; `409 FFP_ORDERS_OPEN` / `FFP_POSITIONS_OPEN` |
| `POST finflock/capital/` | `{amount}` (+ adds, - withdraws) | account view; `409 CAPITAL_REFUSED` when a withdrawal exceeds available funds |
| `POST margins/basket/` (queued, `Idempotency-Key`) | `{legs: [{conid, side, quantity?, price?}], plan?}` or `{baskets: [{key, legs, plan?}]}` | read-only, places nothing; the legs on their own (`consider_positions=false`): `{source: kite\|model\|unknown, span, exposure, additional, total, kite, model, legs, ...}`; with `plan`, also `plan` = `{margin_now, margin_expiry_day, expiry_day_addon, stress_peak, entry_cash_hedge_first, recommended_deposit, anchor, ...}` (stress anchored to Kite's figure). With `baskets`, `{baskets: {key: report}}`. PAPER only |
| `GET margins/drift/?weeks=8` | | weekly summary of the margin model against Kite: per IST week samples, mean / median / min / max gap in % of Kite, `below_minus_1pct`, the exposure base Kite used vs the previous close and the spot; `alert` when the latest week has the model more than 1 % below Kite |

`reset/` and `capital/` accept an optional `Idempotency-Key`: a repeated key returns the stored answer (a different
body with the same key is `409 IDEMPOTENCY_CONFLICT`). Without a key they act every time. The account endpoints
answer `409 ACCOUNT_NOT_READY` before the first Kite login (the account id is `FFP-<kite user id>`) and
`409 PAPER_ONLY` in LIVE.

The access token is stored Fernet-encrypted in `KiteCredential` (key derived from `DJANGO_SECRET_KEY`), is passed to
Kite only in the `Authorization` header and the ticker URL, and is never logged or returned. A new token bumps
`token_version`; the worker reconnects (new `connection_generation`) within about a second. Re-pushing the same
token (a retried request) only updates `expires_at` and does not reconnect. A token Kite refuses (HTTP 403 /
TokenException, on connect, on the ticker handshake or mid-session) is expired at once, so `readyz` says
`waiting_for_login`.

## Kite usage

| Kite API | Use |
|---|---|
| `GET /user/profile` | token check on connect |
| `GET /instruments` | master (NSE, BSE, NFO, BFO kept), cached once per day after 08:30 IST |
| `wss://ws.kite.trade` | one connection, `full` mode for every subscribed / traded token |
| `GET /quote` (<= 500 keys, 1 req/s) | option quotes, circuit limits, fresh book when the ticker has none |
| `GET /instruments/historical/<token>/<interval>` (3 req/s) | warm-up and history |
| `POST /margins/basket?consider_positions=false` | F&O margin of the whole virtual book (spread benefit), what-if |

Identity: `conid = sha256("KITE:"+exchange+":"+tradingsymbol)[:8] & (2**53 - 1)` (low 53 bits, so a browser parses it exactly), `0 -> 1`; the Kite token is carried
as `kite_instrument_token`. Engine `NIFTY50` (IND) = `NSE:NIFTY 50`, `BANKNIFTY` = `NSE:NIFTY BANK` (also
FINNIFTY, MIDCPNIFTY, NIFTYNXT50, INDIAVIX, SENSEX, BANKEX). Options: exchange `NFO`, `trading_class` = Kite `name`,
`local_symbol` = Kite `tradingsymbol`, `symbol` = the engine underlying (`NIFTY50`), `multiplier "1"`,
`min_size = size_increment = lot size`, `min_tick` = tick size, `expiration` `YYYYMMDD`. This is exactly how IBKR
described NSE options (multiplier 1, lot 65, quantity in units), so `record_qualified_contract`, plugin lot math
and the strike x multiplier collateral need no change.

Bars: live ticks become epoch-aligned 5-second bars (`timeframe "5s"`, `source kite_live`, `processing_mode LIVE`)
for every subscription of the token, like IBKR's real-time bars. Warm-up bars are in the subscription timeframe
(`source kite_historical`, `processing_mode WARMUP`): 1m/5m/15m/1d from the native Kite intervals, 1h resampled
from minute candles onto epoch-aligned hours (the engine's own bucketing: 08:30-09:30 IST holds 09:15-09:30).
A `5s` subscription gets no warm-up (Kite has no 5-second history). Candles still forming are never emitted.
All bars carry `provider "KITE"` and `market_data_type "LIVE"`.

`market-data/history/` uses the same candles (`provider "KITE"`); `OPTION_IMPLIED_VOLATILITY` and `CONTFUT` are
refused. `market-data/schedule/` lists 09:15-15:30 IST sessions, skipping weekends and `NSE_TRADING_HOLIDAYS`.

Option quote rows have the IBKR shape plus `forward`, `forward_source`: `market_data_type 1`, `bid`/`ask` (best of
depth, `null` when empty), `last`, `oi`, `volume`, `observed_at` = when this service read the book.
`iv`/`delta`: Black-76 on the mid (else last), time to 15:30 IST of the expiry day over a 365-day year, forward =
the future of the same expiry; otherwise the next future's carry scaled to the option's expiry
(`S * (F/S)^(T_o/T_f)`); otherwise put-call parity at the requested strike nearest spot; otherwise
`S * e^{rT}`. Solver as `nfo_pipeline/transform.py` (bounds check, bisection on [1e-4, 5], residual check), so a
quote outside no-arbitrage bounds has `iv: null` rather than a wrong number. `delta` is the forward delta N(d1)
(call) / N(d1)-1 (put).

## Simulation assumptions (PAPER)

* **Clock and hours**: orders are accepted only 09:15-15:30 IST on weekdays that are not in `NSE_TRADING_HOLIDAYS`.
  Fills happen only inside those hours.
* **Quantities** are in exchange units; F&O must be a lot multiple and at most the freeze quantity (defaults:
  NIFTY 1800, BANKNIFTY 900, FINNIFTY 1800, MIDCPNIFTY 2800, NIFTYNXT50 600, SENSEX 1000, BANKEX 900 —
  TODO-verify against the current NSE/BSE circular and override with `FINFLOCK_FREEZE_QUANTITIES_JSON`).
  Partial F&O fills are floored to whole lots.
* **Order mapping**: MKT → MARKET (options: LIMIT at LTP +/- 5 %, IOC); LMT → LIMIT; STP → SL-M for equity, SL with
  a 5 % buffer for F&O; STP_LMT → SL. GTC is rejected. Buy stops need trigger > LTP, sell stops trigger < LTP.
* **Latency**: 250 ms from acceptance (and from a modification) before the order looks at the book; the fill uses
  the first quote received after that, never the quote at submission. In a quiet market an order therefore waits
  for the next tick.
* **Market orders** walk the 5 displayed levels. F&O remainder: cancelled (`FFP_IOC_REMAINDER`). Equity remainder:
  filled at the last visible level + 5 bps. No depth at all: whole order at LTP +/- 5 bps (rounded against the
  trader to the tick); an option order is still capped by its protection band.
* **Limit orders**: the marketable part fills on arrival like a market order capped at the limit; the rest rests.
  A resting order fills only on a trade-through: buy when asks at <= limit - 1 tick are displayed (quantity = their
  sum), or LTP < limit with a new trade (quantity = last traded quantity, only when day volume increased). The fill
  price is the limit (no price improvement). Each quote update is used once per order. A touch never fills.
* **Stops** trigger on LTP crossing the trigger; SL-M then behaves as a market order, SL as a limit order.
* **Rejections** (`Inactive`, with `error_code`): `FFP_MARKET_CLOSED`, `FFP_CIRCUIT_LIMIT` (circuit from Kite
  `/quote`), `FFP_TICK_SIZE`, `FFP_LOT_SIZE`, `FFP_FREEZE_QUANTITY`, `FFP_INSUFFICIENT_FUNDS`, `FFP_STALE_QUOTE`,
  `FFP_NO_PROTECTION_BAND`, `FFP_TIF_UNSUPPORTED`, `FFP_TRIGGER_CROSSED`, `FFP_INVALID_SL_PRICE`,
  `FFP_NO_HOLDINGS` (CNC sell beyond holdings), `FFP_NOT_TRADABLE` (indices). Malformed requests (unknown conid,
  identity mismatch, other account) fail the command instead.
* **Funds blocked at entry** = cash outlay (CNC buy value, option premium) + incremental margin + estimated charges,
  checked against available funds = cash - position margin - blocks of working orders - running loss on futures,
  short options and MIS stock. Buying back a short option counts the running loss on the part it closes once (that
  loss is already part of the premium), so a losing short can be exited when cash covers it. Released pro rata on fills
  and fully on cancel.
* **Margin**: CNC none (cash paid); MIS value / 5; F&O = SPAN + exposure + additional from Kite basket margins for
  the positions plus working F&O orders (spread benefit counted; long-option premium is cash, not margin). Order
  increment = basket(book + order) - basket(book). Without Kite: the margin model (`model_margin.py`, scenario SPAN
  + NSE exposure, margin plan D4) on the latest quotes (or the position's stored mark), the underlying's previous
  close and an EWMA sigma of its daily closes. Only when the model cannot price a leg: 15 % of underlying notional for
  short options, 15 % of notional for futures, 0 for long options (`margin_source` `kite`, `model` or `fallback`).
  Every Kite answer is stored next to the model's figure (`MarginDriftSample`, 90 days; `margins/drift/`), and a
  warning is logged when the model reads more than 1 % below Kite. The Kite simulator answers basket margins from the
  model. Position margin is recomputed after fills and every 60 s. There is no automatic liquidation when funds go negative from mark-to-market losses.
* **Cash**: CNC and options move cash by the traded value/premium; futures and MIS book realised P&L into cash on
  close; charges are always debited. NetLiquidation = cash + value of CNC/options + unrealised P&L of futures/MIS.
  Every change is a ledger row (DEPOSIT, WITHDRAWAL, RESET, PREMIUM, VALUE, REALISED, CHARGES).
* **Charges** (`charges_default.json`): as zerodha.md section 6. Each component is computed on the unrounded
  turnover and rounded to paise; GST on unrounded brokerage+exchange+SEBI. Option brokerage is Rs 20 per executed
  order and the Rs 20 cap applies per order across partial fills. Zerodha's contract note rounds some taxes per
  note, so single fills can differ by under a rupee.
* **Day rules**: new MIS orders are rejected from 15:20 IST (`FFP_MIS_CUTOFF`). 15:20 IST: working MIS orders
  cancelled, MIS positions closed at market (system orders, origin `SQUARE_OFF`); the square-off runs again on every
  pass while a MIS position or MIS order is still open. After 15:30: working DAY orders cancelled (`FFP_DAY_EXPIRED`); options expiring today (or
  earlier, if missed) settle at intrinsic value from the underlying's last price, futures at the underlying's last
  price, as system orders (origin `EXPIRY`) with an execution. Settlement charges: only STT 0.125 % of intrinsic
  value on long ITM options; nothing else (cash settlement, not a trade). If the underlying price is not
  available, settlement waits and retries.
* **Reporting**: IBKR status words; executions `BOT`/`SLD`, ids `FFP-<order id>-<n>` (stable), UTC `executed_at`,
  `commission` = total charges, `charges` = breakdown, `currency INR`; executions and completed orders of the last
  30 days are re-sent in every snapshot. Account summary tags (INR): NetLiquidation, AvailableFunds,
  TotalCashValue, BuyingPower (= max(0, AvailableFunds)), DailyPnL (NLV - NLV at the first look of the IST day),
  RealizedPnL (today's realised minus today's charges), UnrealizedPnL, InitMarginReq = MaintMarginReq (position
  margin + blocks), ExcessLiquidity (NLV - margin). CNC and MIS legs of one stock are reported as one position.
* **What-if**: `init_margin_change` = incremental basket margin + cash outlay (premium / CNC value / MIS margin),
  `maint_margin_change` the same, `commission` = estimated charges, `equity_with_loan_after` = NLV - commission.

## Run locally

```bash
cd Backend/gateway/finflock_broker
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest                                   # no network, fake Kite
export DJANGO_SECRET_KEY=local-dev-secret-value GATEWAY_SERVICE_TOKEN=local-dev-token FINFLOCK_CACHE_DIR=/tmp/kite
python manage.py migrate
python manage.py runserver 127.0.0.1:8001 &
python manage.py broker_worker           # waits for a Kite token
curl -s -H "Authorization: Bearer local-dev-token" -H "Content-Type: application/json" \
  -d '{"api_key":"<key>","access_token":"<token>","user_id":"<id>"}' http://127.0.0.1:8001/api/v1/session/kite-token/
```

Image (linux/amd64 is fine, nothing here is architecture-specific):

```bash
docker buildx build --platform linux/amd64 --load -t <registry>/finflock-broker:<version> .
docker run --rm -p 127.0.0.1:8080:8080 -e DJANGO_SECRET_KEY=... -e GATEWAY_SERVICE_TOKEN=... <image>
```

## TODO-verify

* Historical request window limits (minute 60 d, 5minute 100 d, 15minute 200 d, day 2000 d) come from the Kite
  forum, not the documentation page; the client chunks requests to stay inside them.
* `/quote` returns `oi` (example) or `open_interest` (attribute table); both are read.
* Freeze quantities change by NSE circular; keep `FINFLOCK_FREEZE_QUANTITIES_JSON` current.
* Kite Connect terms on using live market data for paper trading (zerodha.md section 10).
* Zerodha's exact market-protection band for options; 5 % is a conservative stand-in.
