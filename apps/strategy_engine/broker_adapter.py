"""TerminalGateway: the engine's BrokerGateway on top of the terminal's existing IBKR gateway service.

Desk decision 2026-11-19: the Strategy Engine requests its own market data from IBKR (it does not reuse the chains the
strategies fetched), through the same gateway session the terminal already runs. No second IBKR client is opened.

Session choice: the session chosen with "Connect IBKR" (setting `gateway_session_id`), otherwise the only CONNECTED
session with commands enabled. Account: the session's available account (setting `account_id` overrides).
"""
from __future__ import annotations

import logging
import math
import time as _time
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal

from django.utils.dateparse import parse_datetime

from .core.broker import BrokerGateway, BrokerUnavailable
from .core.calendar import IST
from .core.indicators import Bar
from .core.models import OptionQuoteX, OrderSpec

LOG = logging.getLogger("strategy_engine.broker")
UNDERLYING = "NIFTY50"
EXCHANGE = "NSE"
CURRENCY = "INR"
QUOTE_CHUNK = 42
CHAIN_TTL = 900.0
LOT_TTL = 6 * 3600.0


def _naive_ist(value):
    if value in (None, ""):
        return None
    dt = value if isinstance(value, datetime) else parse_datetime(str(value))
    if dt is None:
        try:
            d = date.fromisoformat(str(value)[:10])
            return datetime(d.year, d.month, d.day)
        except ValueError:
            return None
    return dt.astimezone(IST).replace(tzinfo=None) if dt.tzinfo else dt


def _num(x, positive=False):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or (positive and v <= 0) or v < 0 and positive:
        return None
    return v


def _today() -> str:
    return datetime.now(IST).date().isoformat()


def _exp(value) -> date:
    s = str(value).replace("-", "")[:8]
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def _paper_prefix(session) -> str:
    """IBKR paper accounts are DU...; the FinFlock Broker child (Zerodha) names its paper account FFP-<user id>."""
    return "FFP-" if str(session.broker).upper() == "ZERODHA" else "DU"


class TerminalGateway(BrokerGateway):
    def __init__(self, store, client_factory=None):
        self.store = store
        self._client_factory = client_factory
        self._client = None
        self._session = None
        self.last_error = None
        self._index = None
        self._chain = None
        self._chain_at = 0.0
        self._lot = {}

    # ---------------------------------------------------------------- session plumbing
    def _resolve_session(self):
        from apps.broker_gateway.models import BrokerGatewaySession
        chosen = self.store.get_setting("gateway_session_id")
        qs = BrokerGatewaySession.objects.filter(deleted_at__isnull=True)
        if chosen:
            return qs.filter(pk=chosen).first()
        live = [s for s in qs.filter(status=BrokerGatewaySession.Status.CONNECTED, commands_enabled=True).order_by("-updated_at")]
        return live[0] if len(live) == 1 else (live[0] if live else None)

    def _gw(self):
        from apps.broker_gateway.client import GatewayClient
        session = self._resolve_session()
        if session is None:
            raise BrokerUnavailable("No connected IBKR gateway session with commands enabled")
        session.refresh_from_db()
        if self._session is None or self._session.pk != session.pk:
            self._index = self._chain = None
            self._lot = {}
        self._session = session
        try:
            self._client = (self._client_factory or GatewayClient)(session, require_commands=True)
        except Exception as e:
            raise BrokerUnavailable(f"{type(e).__name__}: {e}")
        return self._client

    def _account(self):
        acct = self.store.get_setting("account_id")
        if acct:
            return acct
        if self._session is None:
            return None
        row = self._session.session_accounts.filter(available=True).select_related("broker_account").first()
        return row.broker_account.account_id if row else None

    def _call(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except BrokerUnavailable:
            raise
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            raise BrokerUnavailable(self.last_error)

    # ---------------------------------------------------------------- status / connect
    def status(self) -> dict:
        try:
            session = self._resolve_session()
        except Exception as e:
            return {"connected": False, "last_error": f"{type(e).__name__}: {e}"}
        if session is None:
            return {"connected": False, "last_error": "No IBKR gateway session is connected (IBKR Sessions page)"}
        self._session = session
        state = session.last_gateway_state or {}
        connected = (session.status == "CONNECTED" and bool(state.get("connected")))
        acct = self._account() or ""
        return {"connected": connected and session.commands_enabled, "session_id": str(session.pk),
                "session_name": session.display_name, "mode": str(session.mode).upper(), "account": acct,
                "paper_account": acct.startswith(_paper_prefix(session)) if acct else None,
                "paper_session": str(session.mode).lower() == "paper", "readonly": not session.commands_enabled,
                "market_data_type": 1 if str(session.market_data_type).upper() == "LIVE" else 3,
                "declared_market_data": str(session.market_data_type), "status": session.status,
                "last_error": self.last_error if connected else (state.get("last_error") or f"Session status {session.status}")}

    def connect(self) -> dict:
        """Selects / verifies the gateway session. It never logs in or restarts the IBKR child (that is done on the
        IBKR Sessions page, because a restart would also disconnect the strategies)."""
        st = self.status()
        if not st.get("connected"):
            return {"ok": False, "error": st.get("last_error") or "IBKR not connected"}
        try:
            self._gw().health()
            self._index_contract()
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            return {"ok": False, "error": self.last_error}
        self.last_error = None
        return {"ok": True, "session_id": st["session_id"], "account": st["account"], "mode": st["mode"]}

    # ---------------------------------------------------------------- contracts
    def _index_contract(self) -> dict:
        if self._index is None or self._index.get("_day") != _today():
            c = self._gw()
            res = self._call(c.qualify_contract_exact, {"symbol": UNDERLYING, "asset_class": "IND", "exchange": EXCHANGE,
                                                        "currency": CURRENCY}, f"se-qualify:{UNDERLYING}:IND:{_today()}")
            if not res or not res.get("conid"):
                raise BrokerUnavailable(f"IBKR index contract {UNDERLYING} not found on {EXCHANGE}")
            self._index = {**res, "_day": _today()}
        return self._index

    def _quote_rows(self, contracts):
        c = self._gw()
        rows, errors = [], []
        for i in range(0, len(contracts), QUOTE_CHUNK):
            res = self._call(c.option_quotes, contracts[i:i + QUOTE_CHUNK])
            rows += res.get("rows") or []
            errors += res.get("errors") or []
        if not rows and errors:
            raise BrokerUnavailable("; ".join(f"{e.get('error_code')}: {e.get('error_message')}" for e in errors[:3]))
        return rows

    # ---------------------------------------------------------------- market data
    def index_quote(self) -> dict:
        idx = self._index_contract()
        rows = self._quote_rows([{"conid": idx["conid"], "asset_class": "IND", "exchange": EXCHANGE, "currency": CURRENCY}])
        if not rows:
            raise BrokerUnavailable("IBKR returned no index quote")
        r = rows[0]
        price = _num(r.get("last"), positive=True)
        if price is None and _num(r.get("bid"), True) and _num(r.get("ask"), True):
            price = (float(r["bid"]) + float(r["ask"])) / 2
        return {"price": price, "ts": _naive_ist(r.get("observed_at")), "market_data_type": r.get("market_data_type"),
                "source": "IBKR"}

    def _history(self, payload, timeout=120):
        c = self._gw()
        res = self._call(c.historical_bars, payload, timeout=timeout)
        out = []
        for b in res.get("bars") or []:
            ts = _naive_ist(b["date"])
            out.append(Bar(ts, float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]), float(b.get("volume") or 0)))
        return out

    def daily_bars(self, kind: str, symbol=None) -> list:
        if kind == "index":
            idx = self._index_contract()
            payload = {"conid": idx["conid"], "symbol": UNDERLYING, "exchange": EXCHANGE, "currency": CURRENCY}
        elif kind == "future":
            payload = {"asset_class": "CONTFUT", "symbol": UNDERLYING, "exchange": EXCHANGE, "currency": CURRENCY}
        elif kind == "stock":
            q = self._call(self._gw().qualify_contract_exact, {"symbol": symbol, "asset_class": "STK", "exchange": EXCHANGE,
                                                                "currency": CURRENCY}, f"se-qualify:{symbol}:STK:{_today()}")
            payload = {"conid": q["conid"], "symbol": symbol, "exchange": EXCHANGE, "currency": CURRENCY}
        else:
            raise ValueError(kind)
        return self._history({**payload, "bar_size": "1 day", "duration": "2 Y", "what_to_show": "TRADES", "use_rth": True})

    def intraday_bars(self) -> list:
        idx = self._index_contract()
        return self._history({"conid": idx["conid"], "symbol": UNDERLYING, "exchange": EXCHANGE, "currency": CURRENCY,
                              "bar_size": "5 mins", "duration": "2 D", "what_to_show": "TRADES", "use_rth": True})

    def historical_iv(self) -> list:
        idx = self._index_contract()
        return self._history({"conid": idx["conid"], "symbol": UNDERLYING, "exchange": EXCHANGE, "currency": CURRENCY,
                              "bar_size": "1 day", "duration": "1 Y", "what_to_show": "OPTION_IMPLIED_VOLATILITY",
                              "use_rth": True})

    def option_chain(self) -> dict:
        if self._chain is not None and _time.monotonic() - self._chain_at < CHAIN_TTL:
            return dict(self._chain)
        idx = self._index_contract()
        # Day-scoped idempotency key: the gateway replays a repeated key forever, so a fixed key would return the
        # first chain ever fetched (new weekly expiries would never appear).
        payload = {"underlying_conid": idx["conid"], "symbol": UNDERLYING, "asset_class": "IND", "exchange": EXCHANGE,
                   "currency": CURRENCY}
        res = self._call(self._gw()._execute_retryable_command, "contracts/option-chain/", payload,
                         f"se-option-chain:{UNDERLYING}:{_today()}:{int(_time.time() // CHAIN_TTL)}", "OPTION_CHAIN")
        chains = [r for r in res.get("chains") or [] if r.get("exchange") == EXCHANGE] or (res.get("chains") or [])
        if not chains:
            raise BrokerUnavailable("IBKR returned no option chain")
        ch = max(chains, key=lambda r: len(r.get("expirations") or []))
        expirations = sorted(_exp(e) for e in ch["expirations"])
        strikes = sorted(float(s) for s in ch["strikes"])
        out = {"exchange": ch["exchange"], "trading_class": ch.get("trading_class") or "", "multiplier": float(ch["multiplier"]),
               "expirations": expirations, "strikes": strikes, "source": "IBKR reqSecDefOptParams"}
        out["lot_size"] = self._lot_size(out)
        self._chain, self._chain_at = out, _time.monotonic()
        return dict(out)

    def _lot_size(self, ch):
        """Exchange lot from IBKR contract details of one listed option: ceil(minSize / sizeIncrement) x sizeIncrement
        (the terminal's live rule). None when IBKR does not report it."""
        today = datetime.now(IST).date()
        exp = next((e for e in ch["expirations"] if e >= today), None)
        if exp is None:
            return None
        cached = self._lot.get(exp)
        if cached and _time.monotonic() - cached[1] < LOT_TTL:
            return cached[0]
        mid = ch["strikes"][len(ch["strikes"]) // 2]
        try:
            res = self._call(self._gw().qualify_contract_exact, {
                "symbol": UNDERLYING, "asset_class": "OPT", "exchange": ch["exchange"], "currency": CURRENCY,
                "expiration": exp.isoformat(), "strike": str(mid), "right": "C", "multiplier": str(ch["multiplier"]).rstrip("0").rstrip("."),
                "trading_class": ch["trading_class"]}, f"se-qualify-lot:{exp.isoformat()}")
        except BrokerUnavailable:
            return None
        minimum, increment = _num(res.get("min_size"), True), _num(res.get("size_increment"), True)
        if not minimum or not increment:
            return None
        lot = float((Decimal(str(minimum)) / Decimal(str(increment))).to_integral_value(rounding=ROUND_CEILING) * Decimal(str(increment)))
        self._lot[exp] = (lot, _time.monotonic())
        return lot

    def option_quotes(self, expiries: list, strikes: list) -> list:
        ch = self._chain or self.option_chain()
        mult = str(ch["multiplier"]).rstrip("0").rstrip(".")
        contracts = [{"symbol": UNDERLYING, "asset_class": "OPT", "currency": CURRENCY, "exchange": ch["exchange"],
                      "trading_class": ch["trading_class"], "multiplier": mult, "expiration": e.isoformat(),
                      "strike": str(k), "right": r} for e in expiries for k in strikes for r in ("C", "P")]
        out = []
        for r in self._quote_rows(contracts) if contracts else []:
            if r.get("right") not in ("C", "P") or not r.get("expiration") or r.get("strike") in (None, ""):
                continue
            delta = r.get("delta")
            out.append(OptionQuoteX(expiry=_exp(r["expiration"]), strike=float(r["strike"]), right=r["right"],
                                    bid=_num(r.get("bid"), True), ask=_num(r.get("ask"), True), iv=_num(r.get("iv"), True),
                                    oi=None if r.get("oi") is None else int(float(r["oi"])),
                                    volume=None if r.get("volume") is None else int(float(r["volume"])),
                                    quote_ts=_naive_ist(r.get("observed_at")),
                                    delta=None if delta is None else float(delta), last=_num(r.get("last"), True),
                                    con_id=int(r["conid"]) if r.get("conid") else None))
        return out

    def future_front(self) -> dict:
        c = self._gw()
        q = self._call(c.qualify_contract_exact, {"symbol": UNDERLYING, "asset_class": "CONTFUT", "exchange": EXCHANGE,
                                                  "currency": CURRENCY}, f"se-qualify:{UNDERLYING}:CONTFUT:{_today()}")
        if not q or not q.get("conid"):
            raise BrokerUnavailable("IBKR returned no front-month future")
        rows = self._quote_rows([{"conid": q["conid"], "asset_class": "FUT", "exchange": EXCHANGE, "currency": CURRENCY}])
        r = rows[0] if rows else {}
        minimum, increment = _num(q.get("min_size"), True), _num(q.get("size_increment"), True)
        lot = None
        if minimum and increment:
            lot = float((Decimal(str(minimum)) / Decimal(str(increment))).to_integral_value(rounding=ROUND_CEILING) * Decimal(str(increment)))
        return {"con_id": int(q["conid"]), "expiry": _exp(q["expiration"]) if q.get("expiration") else None,
                "multiplier": float(q.get("multiplier") or 1), "lot_size": lot, "bid": _num(r.get("bid"), True),
                "ask": _num(r.get("ask"), True), "last": _num(r.get("last"), True), "ts": _naive_ist(r.get("observed_at")),
                "symbol": q.get("local_symbol") or UNDERLYING, "market_data_type": r.get("market_data_type")}

    def stock_quotes(self, symbols: list) -> dict:
        c = self._gw()
        cons = []
        for s in symbols:
            q = self._call(c.qualify_contract_exact, {"symbol": s, "asset_class": "STK", "exchange": EXCHANGE, "currency": CURRENCY},
                           f"se-qualify:{s}:STK:{_today()}")
            cons.append({"conid": q["conid"], "asset_class": "STK", "exchange": EXCHANGE, "currency": CURRENCY, "_sym": s})
        rows = {str(r.get("conid")): r for r in self._quote_rows([{k: v for k, v in x.items() if k != "_sym"} for x in cons])}
        out = {}
        for x in cons:
            r = rows.get(str(x["conid"]), {})
            out[x["_sym"]] = {"con_id": x["conid"], "bid": _num(r.get("bid"), True), "ask": _num(r.get("ask"), True),
                              "last": _num(r.get("last"), True), "ts": _naive_ist(r.get("observed_at"))}
        return out

    # ---------------------------------------------------------------- account state
    def account(self) -> dict:
        rows = self._call(self._gw().account_summary)
        acct = self._account()
        out = {"account": acct, "currency": None}
        for v in rows or []:
            if acct and v.get("account") not in (acct, "All", None):
                continue
            if v.get("tag") in ("NetLiquidation", "AvailableFunds", "BuyingPower", "InitMarginReq", "MaintMarginReq",
                                "ExcessLiquidity", "TotalCashValue", "RealizedPnL", "UnrealizedPnL"):
                val = _num(v.get("value"))
                if val is not None or str(v.get("value")).startswith("-"):
                    try:
                        out[v["tag"]] = float(v["value"])
                        out["currency"] = v.get("currency")
                    except (TypeError, ValueError):
                        pass
        if "NetLiquidation" not in out:
            raise BrokerUnavailable("IBKR account summary has no NetLiquidation for the account")
        out["ts"] = datetime.now(IST).replace(tzinfo=None).isoformat(timespec="seconds")
        return out

    def positions(self) -> list:
        acct = self._account()
        return [{"account": p.get("account"), "con_id": p.get("conid"), "sec_type": p.get("asset_class"),
                 "symbol": p.get("local_symbol") or p.get("symbol"), "right": p.get("right") or "", "strike": p.get("strike"),
                 "expiry": p.get("expiration") or "", "position": float(p.get("quantity") or 0),
                 "avg_cost": float(p.get("average_cost") or 0), "market_price": float(p.get("market_price") or 0)}
                for p in self._call(self._gw().positions) or [] if not acct or p.get("account") == acct]

    def open_orders(self) -> list:
        return [{"order_ref": o.get("internal_id"), "order_id": o.get("broker_order_id"), "perm_id": o.get("permanent_id"),
                 "status": o.get("status"), "filled": float(o.get("filled_quantity") or 0),
                 "remaining": float(o.get("remaining_quantity") or 0), "symbol": o.get("symbol"),
                 "sec_type": o.get("asset_class")} for o in self._call(self._gw().open_orders) or []]

    def executions(self) -> list:
        """IBKR executions carry the broker order id, not our order ref: it is resolved through the engine's orders."""
        from .models import EngineOrder
        rows = self._call(self._gw().executions) or []
        ids = {str(r.get("broker_order_id")) for r in rows} | {str(r.get("permanent_id")) for r in rows}
        refs = {}
        for o in EngineOrder.objects.filter(ib_order_id__in=ids).values("order_ref", "ib_order_id"):
            refs[str(o["ib_order_id"])] = o["order_ref"]
        for o in EngineOrder.objects.filter(perm_id__in=ids).values("order_ref", "perm_id"):
            refs[str(o["perm_id"])] = o["order_ref"]
        out = []
        for r in rows:
            ref = refs.get(str(r.get("broker_order_id"))) or refs.get(str(r.get("permanent_id")))
            if not ref:
                continue                          # not an engine order
            if str(r.get("asset_class") or "").upper() == "BAG":
                continue                          # the combo summary row; legs are reported separately
            out.append({"exec_id": r["execution_id"], "order_ref": ref, "ts": _naive_ist(r.get("executed_at")),
                        "side": r.get("side"), "shares": float(r.get("quantity") or 0), "price": float(r.get("price") or 0),
                        "symbol": r.get("local_symbol") or r.get("symbol"), "con_id": r.get("conid"),
                        "commission": _num(r.get("commission"))})
        return out

    def trading_days_hint(self) -> dict:
        hours = self._index_contract().get("trading_hours") or ""
        open_d, closed_d = set(), set()
        for part in hours.split(";"):
            if not part:
                continue
            try:
                d = date(int(part[:4]), int(part[4:6]), int(part[6:8]))
            except ValueError:
                continue
            (closed_d if "CLOSED" in part else open_d).add(d)
        if not hours:
            raise BrokerUnavailable("IBKR contract details carry no trading hours")
        return {"open": open_d, "closed": closed_d}

    # ---------------------------------------------------------------- orders
    def _single(self, spec: OrderSpec) -> dict:
        lg = spec.legs[0]
        base = {"internal_id": spec.order_ref, "account": self._account(), "conid": int(lg["con_id"]), "side": lg["side"],
                "quantity": str(int(spec.quantity)), "order_type": spec.order_type, "time_in_force": spec.tif,
                "exchange": lg.get("exchange") or EXCHANGE, "currency": CURRENCY}
        if spec.order_type == "LMT":
            base["limit_price"] = str(round(abs(spec.limit_price), 2))
        if lg.get("sec_type") == "OPT":
            ch = self._chain or self.option_chain()
            base.update({"asset_class": "OPT", "symbol": UNDERLYING, "expiration": str(lg["expiry"])[:10], "strike": str(lg["strike"]),
                         "right": lg["right"], "multiplier": str(ch["multiplier"]).rstrip("0").rstrip("."),
                         "trading_class": ch["trading_class"], "exchange": ch["exchange"]})
        else:
            base.update({"asset_class": lg.get("sec_type") or "STK", "symbol": lg.get("symbol") or UNDERLYING})
        return base

    def _combo(self, spec: OrderSpec) -> dict:
        p = {"internal_id": spec.order_ref, "account": self._account(), "symbol": UNDERLYING, "exchange": EXCHANGE,
             "currency": CURRENCY, "legs": [{"conid": int(l["con_id"]), "side": l["side"], "ratio": int(l.get("ratio", 1))}
                                            for l in spec.legs],
             "quantity": str(int(spec.quantity)), "order_type": spec.order_type, "action": spec.action,
             "time_in_force": spec.tif}
        if spec.order_type == "LMT":
            p["limit_price"] = str(round(spec.limit_price, 2))
        return p

    def what_if(self, spec: OrderSpec) -> dict:
        payload = self._combo(spec) if len(spec.legs) > 1 else self._single(spec)
        return self._call(self._gw().what_if, payload)

    def place(self, spec: OrderSpec) -> dict:
        st = self.status()
        if st.get("readonly"):
            raise BrokerUnavailable("The gateway session does not accept orders (commands disabled)")
        c = self._gw()
        if len(spec.legs) > 1:
            queued = self._call(c.place_combo_order, self._combo(spec), spec.order_ref)
            op = "PLACE_ORDER"
        elif spec.legs[0].get("sec_type") == "OPT":
            queued = self._call(c.place_option_order, self._single(spec), spec.order_ref)
            op = "PLACE_ORDER"
        else:
            queued = self._call(c.place_order, self._single(spec), spec.order_ref)
            op = "PLACE_ORDER"
        result = self._call(c.wait_for_command, queued, operation=op)
        return {"order_id": result.get("broker_order_id"), "perm_id": result.get("permanent_id"), "status": result.get("status")}

    def order_status(self, order_ref: str):
        res = self._call(self._gw().order_state, order_ref)
        bo = res.get("broker_order") or {}
        if bo:
            return {"status": bo.get("status"), "filled": float(bo.get("filled_quantity") or 0),
                    "remaining": float(bo.get("remaining_quantity") or 0),
                    "avg_fill_price": float(bo.get("average_fill_price") or 0), "order_id": bo.get("broker_order_id"),
                    "perm_id": bo.get("permanent_id"),
                    "log": [str(x) for x in (bo.get("trade_log") or [])][-5:] + ([bo["error_message"]] if bo.get("error_message") else [])}
        failed = [c for c in res.get("commands") or [] if c.get("status") == "FAILED"]
        if failed and not res.get("reference"):
            return {"status": "Inactive", "filled": 0.0, "remaining": 0.0, "avg_fill_price": 0.0, "order_id": None,
                    "perm_id": None, "log": [str(failed[-1].get("last_error") or "Gateway refused the order")]}
        return None

    def cancel(self, order_ref: str) -> dict:
        n = int(_time.time())
        res = self._call(self._gw().cancel_order, order_ref, f"cancel:{order_ref}:{n}")
        return {"ok": True, "status": res.get("status")}
