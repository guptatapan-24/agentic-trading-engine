"""Market state: one consistent snapshot per evaluation, with per-input availability and freshness (reference 8g).

Changes from the reference (all in QUANT_CHANGES.md):
  * Q1/Q2  lot size comes from IBKR contract details through the gateway (chain["lot_size"]); MarketState.lot_size()
           returns units per lot = lot_size x multiplier. No lot -> the chain input is UNAVAILABLE, never 65.
  * Q4     option quote universe is bounded (dense strike grid near the money, 100-point grid further out, first N
           expiries) so the terminal's single IBKR gateway worker is not flooded every five minutes.
  * B-hist historical IV and trading-hours failures mark their input unavailable instead of aborting the snapshot.
  * scores are computed after the market inputs are collected, from this snapshot (in-process, no HTTP).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Optional

from .broker import BrokerGateway
from .calendar import SessionCalendar, now_ist
from .sources import EventSource, ScoreSource


@dataclass
class Input:
    name: str
    available: bool
    as_of: Optional[str] = None
    source: str = ""
    note: str = ""


@dataclass
class MarketState:
    as_of: datetime
    connected: bool
    inputs: dict = field(default_factory=dict)           # name -> Input
    spot: Optional[float] = None
    spot_ts: Optional[datetime] = None
    market_data_type: Optional[int] = None
    daily: list = field(default_factory=list)             # completed index sessions (today excluded)
    intraday: list = field(default_factory=list)          # today's 5-minute index bars
    iv_history: list = field(default_factory=list)
    chain: Optional[dict] = None
    quotes: list = field(default_factory=list)            # OptionQuoteX
    future: Optional[dict] = None
    future_daily: list = field(default_factory=list)
    account: Optional[dict] = None
    broker_positions: list = field(default_factory=list)
    open_orders: list = field(default_factory=list)
    calendar: Optional[SessionCalendar] = None
    events: Optional[dict] = None
    scores: Optional[dict] = None
    stocks: dict = field(default_factory=dict)            # symbol -> {"quote": {...}, "daily": [...]}

    def lot_size(self) -> Optional[float]:
        """Units per lot (P&L per index point per lot) = exchange lot x contract multiplier, both from IBKR."""
        if not self.chain or not self.chain.get("lot_size") or not self.chain.get("multiplier"):
            return None
        return float(self.chain["lot_size"]) * float(self.chain["multiplier"])

    def order_lot(self) -> Optional[int]:
        """IBKR order quantity (contracts) for one lot."""
        if not self.chain or not self.chain.get("lot_size"):
            return None
        return int(self.chain["lot_size"])

    def atm_iv(self, expiry) -> Optional[float]:
        if self.spot is None:
            return None
        qs = [q for q in self.quotes if q.expiry == expiry and q.iv]
        if not qs:
            return None
        k = min({q.strike for q in qs}, key=lambda s: abs(s - self.spot))
        ivs = [q.iv for q in qs if q.strike == k]
        return sum(ivs) / len(ivs) if ivs else None

    def inputs_dict(self) -> dict:
        return {k: asdict(v) for k, v in self.inputs.items()}


def quote_universe(spot, strikes, step, dense_pct, outer_pct):
    """Strikes to quote: every listed strike within +/-dense_pct of spot, then only multiples of 2 x step out to
    +/-outer_pct. Deterministic; returns [] without a spot."""
    if spot is None or not strikes:
        return []
    out = []
    for k in strikes:
        d = abs(k - spot) / spot
        if d <= dense_pct:
            out.append(k)
        elif d <= outer_pct and step and abs((k / (2 * step)) - round(k / (2 * step))) < 1e-9:
            out.append(k)
    return sorted(out)


class DataHub:
    """Collects a MarketState from the broker gateway. Failures mark inputs unavailable; nothing is filled in."""

    def __init__(self, gateway: Optional[BrokerGateway], cfg_registry: dict, scores: ScoreSource, events: EventSource):
        self.gw, self.reg, self.scores, self.events = gateway, cfg_registry, scores, events

    def _p(self, group, name, default=None):
        node = self.reg.get(group, {}).get(name)
        return default if node is None else node["value"]

    def collect(self, with_options=True, stock_symbols: Optional[list] = None) -> MarketState:
        ms = MarketState(as_of=now_ist(), connected=False)
        hol = self.reg["market"]["known_exchange_holidays"]["value"]
        status = {}
        try:
            status = self.gw.status() if self.gw is not None else {}
        except Exception as e:  # the gateway itself is down
            status = {"connected": False, "last_error": f"{type(e).__name__}: {e}"}
        if not status.get("connected"):
            ms.calendar = SessionCalendar(hol)
            ms.inputs["ibkr"] = Input("IBKR connection", False,
                                      note="Not connected: no market, account or order data" +
                                      (f" ({status.get('last_error')})" if status.get("last_error") else ""))
            return ms
        ms.connected = True
        ms.inputs["ibkr"] = Input("IBKR connection", True, ms.as_of.isoformat(timespec="seconds"), "IBKR")

        def grab(name, fn, label):
            try:
                v = fn()
                ms.inputs[name] = Input(label, True, now_ist().isoformat(timespec="seconds"), "IBKR")
                return v
            except Exception as e:
                ms.inputs[name] = Input(label, False, note=f"{type(e).__name__}: {e}")
                return None

        q = grab("spot", self.gw.index_quote, "NIFTY index quote")
        if q:
            ms.spot, ms.spot_ts, ms.market_data_type = q["price"], q["ts"], q.get("market_data_type")
            if ms.spot is None:
                ms.inputs["spot"] = Input("NIFTY index quote", False, note="IBKR returned no price")
        bars = grab("daily", lambda: self.gw.daily_bars("index"), "NIFTY daily bars") or []
        today = ms.as_of.date()
        ms.daily = [b for b in bars if b.ts.date() < today]
        ms.intraday = [b for b in (grab("intraday", self.gw.intraday_bars, "NIFTY 5-minute bars") or []) if b.ts.date() == today]
        ms.iv_history = grab("iv_history", self.gw.historical_iv, "Index implied-volatility history") or []
        if "iv_history" in ms.inputs and ms.inputs["iv_history"].available and not ms.iv_history:
            ms.inputs["iv_history"] = Input("Index implied-volatility history", False, source="IBKR",
                                            note="IBKR returned no OPTION_IMPLIED_VOLATILITY history")
        hint = grab("trading_hours", self.gw.trading_days_hint, "IBKR trading hours") or {}
        ms.calendar = SessionCalendar(hol, hint.get("closed"), hint.get("open"), [b.ts.date() for b in ms.daily])
        ms.account = grab("account", self.gw.account, "Account summary")
        ms.broker_positions = grab("positions", self.gw.positions, "Broker positions") or []
        ms.open_orders = grab("open_orders", self.gw.open_orders, "Open orders") or []
        ms.future = grab("future", self.gw.future_front, "NIFTY front-month future")
        ms.future_daily = [b for b in (grab("future_daily", lambda: self.gw.daily_bars("future"), "Continuous futures daily bars") or [])
                           if b.ts.date() < today]
        if with_options:
            ch = grab("chain", self.gw.option_chain, "Option chain (expiries, strikes, lot from contract details)")
            if ch:
                strikes = ch["strikes"]
                diffs = sorted({round(b - a, 2) for a, b in zip(strikes, strikes[1:]) if b > a})
                ch["strike_step"] = diffs[0] if diffs else None
                if not ch.get("lot_size") or not ch.get("multiplier") or not ch["strike_step"]:
                    ms.inputs["chain"] = Input("Option chain (expiries, strikes, lot from contract details)", False,
                                               note="IBKR contract details gave no lot size, multiplier or strike step")
                else:
                    ms.chain = ch
                    n_exp = int(self._p("data", "quote_universe_expiries", 3))
                    exps = [e for e in ch["expirations"] if e >= today][:n_exp]
                    ks = quote_universe(ms.spot, strikes, ch["strike_step"],
                                        float(self._p("data", "quote_universe_dense_pct", 0.04)),
                                        float(self._p("data", "quote_universe_outer_pct", 0.07)))
                    ms.quotes = grab("option_quotes", lambda: self.gw.option_quotes(exps, ks), "Option quotes and greeks") or []
                    if "option_quotes" in ms.inputs and ms.inputs["option_quotes"].available and not ms.quotes:
                        ms.inputs["option_quotes"] = Input("Option quotes and greeks", False, source="IBKR",
                                                           note="IBKR returned no option quotes for the requested strikes")
        try:
            ev = self.events.fetch()
        except Exception as e:
            ev, self.events.last_error = None, f"{type(e).__name__}: {e}"
        ms.events = ev
        ms.inputs["events"] = Input("Event calendar", ev is not None, None if ev is None else ev["as_of"].isoformat(),
                                    "Terminal event calendar", "" if ev else str(self.events.last_error or "unavailable"))
        for sym in stock_symbols or []:
            try:
                ms.stocks[sym] = {"daily": [b for b in self.gw.daily_bars("stock", sym) if b.ts.date() < today]}
            except Exception as e:
                ms.stocks[sym] = {"error": str(e)}
        if stock_symbols:
            try:
                for sym, qd in self.gw.stock_quotes(stock_symbols).items():
                    ms.stocks.setdefault(sym, {})["quote"] = qd
                ms.inputs["stocks"] = Input("Stock quotes", True, now_ist().isoformat(timespec="seconds"), "IBKR")
            except Exception as e:
                ms.inputs["stocks"] = Input("Stock quotes", False, note=str(e))
        if ms.market_data_type not in (None, 1):
            ms.inputs["market_data_type"] = Input("Live market data", False,
                                                  note=f"IBKR market data type {ms.market_data_type} (delayed/frozen): execution blocked")
        # Existing-engine scores (RPS / IV score) computed from THIS snapshot, after every market input is in.
        try:
            sc = self.scores.market(ms)
        except Exception as e:
            sc, self.scores.last_error = None, f"{type(e).__name__}: {e}"
        ms.scores = sc
        ms.inputs["engine_scores"] = Input("Existing engine RPS / IV score", sc is not None,
                                           None if not sc else str(sc.get("as_of") or ms.as_of.isoformat(timespec="seconds")),
                                           "Options Lab engine (in-process)",
                                           "" if sc else str(self.scores.last_error or "unavailable"))
        return ms
