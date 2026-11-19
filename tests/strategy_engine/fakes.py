"""TEST-ONLY fixtures for the Strategy Engine: an in-memory FakeBroker implementing BrokerGateway, deterministic bar
series and a scores / events double. Runtime code must never import this module (enforced by
test_no_simulation_guard.py)."""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta

from apps.strategy_engine.core.broker import BrokerGateway, BrokerUnavailable
from apps.strategy_engine.core.indicators import Bar
from apps.strategy_engine.core.models import OptionQuoteX, ScheduledEvent
from apps.strategy_engine.core.pricing import bs_delta, bs_price
from apps.strategy_engine.core.sources import EventSource, ScoreSource

NOW = datetime(2026, 11, 18, 11, 30)                 # Wednesday, a trading day; 17 Nov is the previous session
HOLIDAYS = {date(2026, 11, 10), date(2026, 11, 24)}
EXPIRIES = [date(2026, 11, 23), date(2026, 12, 1), date(2026, 12, 8), date(2026, 12, 15)]


def trading_days_back(end: date, n: int) -> list:
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5 and d not in HOLIDAYS:
            out.append(d)
        d -= timedelta(days=1)
    return list(reversed(out))


def range_bars(n=300, base=25000.0, amp=40.0, end=date(2026, 11, 17)):
    days = trading_days_back(end, n)
    out = []
    for i, d in enumerate(days):
        c = base + amp * math.sin(i * 1.7) + (5.0 if i % 2 else -5.0)
        out.append(Bar(datetime.combine(d, time(0)), c - 3, c + 60, c - 60, c, 0))
    return out


def trend_bars(n=300, base=20000.0, step=45.0, end=date(2026, 11, 17)):
    days = trading_days_back(end, n)
    out = []
    for i, d in enumerate(days):
        c = base + step * i + 10 * math.sin(i)
        out.append(Bar(datetime.combine(d, time(0)), c - step * 0.6, c + 25, c - step - 15, c, 0))
    return out


class FakeScores(ScoreSource):
    def __init__(self, rps=60.0, iv_score=50.0, tqs=80.0):
        self.rps, self.iv_score, self.tqs = rps, iv_score, tqs
        self.last_error = None

    def market(self, ms):
        if not ms.connected:
            return None
        return {"rps": self.rps, "iv_score": self.iv_score, "as_of": ms.as_of.isoformat()}

    def get_tqs(self, candidate, ms=None, metrics=None):
        return None if self.tqs is None else {"value": self.tqs, "coverage": 1.0, "provenance": "test"}


class FakeEvents(EventSource):
    def __init__(self, events=()):
        self.events = list(events)
        self.last_error = None

    def fetch(self):
        return {"as_of": NOW.date(), "events": [ScheduledEvent(d, n, "HIGH") for d, n in self.events]}


class FakeBroker(BrokerGateway):
    def __init__(self, *, spot=25000.0, daily=None, iv=0.12, connected=True, account="DU1234567", paper=True,
                 nlv=600000.0, avail=500000.0, lot=65, multiplier=1.0, market_data_type=1, price_iv=None):
        self.connected, self.spot, self.iv = connected, spot, iv
        self.price_iv = price_iv or iv
        self.daily = daily if daily is not None else range_bars()
        self.account_id, self.paper = account, paper
        self.nlv, self.avail = nlv, avail
        self.lot, self.multiplier, self.mdt = lot, multiplier, market_data_type
        self._now = NOW
        self.clock = None           # test Clock; when set, quotes are stamped relative to the test's current time
        self.placed, self.cancelled = [], []
        self.statuses = {}          # order_ref -> status dict
        self.execs = []
        self.margin_change = 20000.0
        self.quote_overrides = {}   # (expiry, right, strike) -> (bid, ask)
        self.stale_quotes = False
        self.place_raises = None

    @property
    def now(self):
        return self.clock.now if self.clock else self._now

    @now.setter
    def now(self, value):
        self._now = value

    # ---------------------------------------------------------------- status
    def status(self):
        return {"connected": self.connected, "account": self.account_id, "paper_account": self.account_id.startswith("DU"),
                "paper_session": self.paper, "readonly": False, "market_data_type": self.mdt, "last_error": None}

    def connect(self):
        return {"ok": self.connected}

    def _need(self):
        if not self.connected:
            raise BrokerUnavailable("not connected")

    # ---------------------------------------------------------------- data
    def index_quote(self):
        self._need()
        return {"price": self.spot, "ts": self.now - timedelta(seconds=2), "market_data_type": self.mdt}

    def daily_bars(self, kind, symbol=None):
        self._need()
        return list(self.daily)

    def intraday_bars(self):
        self._need()
        start = datetime.combine(self.now.date(), time(9, 15))
        return [Bar(start + timedelta(minutes=5 * i), self.spot - 2, self.spot + 10, self.spot - 10, self.spot) for i in range(20)]

    def historical_iv(self):
        self._need()
        return [Bar(b.ts, self.iv, self.iv, self.iv, self.iv * (0.9 + 0.2 * ((i % 10) / 10))) for i, b in enumerate(self.daily[-250:])]

    def option_chain(self):
        self._need()
        centre = int(round(self.spot / 50) * 50)
        return {"expirations": list(EXPIRIES), "strikes": [float(k) for k in range(centre - 3000, centre + 3050, 50)],
                "multiplier": self.multiplier, "lot_size": self.lot, "trading_class": "NIFTY", "exchange": "NSE"}

    def _quote(self, e, r, k):
        T = max((datetime.combine(e, time(15, 40)) - self.now).total_seconds(), 0) / (365 * 86400)
        px = bs_price(self.spot, k, T, self.price_iv, 0.068, 0.012, r)
        if (e, r, k) in self.quote_overrides:
            bid, ask = self.quote_overrides[(e, r, k)]
        else:
            if px < 0.5:
                return None
            bid, ask = round(px * 0.995, 1), round(px * 1.005 + 0.05, 1)
        d = bs_delta(self.spot, k, T, self.iv, 0.068, 0.012, r)
        ts = self.now - timedelta(seconds=(600 if self.stale_quotes else 3))
        cid = int(e.strftime("%m%d")) * 100000 + int(k) * 2 + (1 if r == "C" else 0)
        return OptionQuoteX(e, float(k), r, bid, ask, self.iv, 1000, 500, ts, delta=d, last=px, con_id=cid)

    def option_quotes(self, expiries, strikes):
        self._need()
        out = []
        for e in expiries:
            for k in strikes:
                for r in ("C", "P"):
                    q = self._quote(e, r, float(k))
                    if q:
                        out.append(q)
        return out

    def future_front(self):
        self._need()
        return {"con_id": 999, "expiry": date(2026, 11, 24), "multiplier": 1.0, "lot_size": self.lot, "bid": self.spot + 40,
                "ask": self.spot + 41, "last": self.spot + 40.5, "ts": self.now - timedelta(seconds=2), "symbol": "NIFTY26NOVF"}

    def stock_quotes(self, symbols):
        return {}

    def account(self):
        self._need()
        return {"NetLiquidation": self.nlv, "AvailableFunds": self.avail, "InitMarginReq": 0.0, "currency": "INR"}

    def positions(self):
        return []

    def open_orders(self):
        return [{"order_ref": r, "status": s["status"]} for r, s in self.statuses.items() if s["status"] in ("Submitted", "PreSubmitted")]

    def executions(self):
        return list(self.execs)

    def trading_days_hint(self):
        return {"open": set(), "closed": set()}

    # ---------------------------------------------------------------- orders
    def what_if(self, spec):
        return {"init_margin_change": self.margin_change}

    def place(self, spec):
        if self.place_raises:
            raise self.place_raises
        self.placed.append(spec)
        self.statuses[spec.order_ref] = {"status": "Submitted", "filled": 0.0, "remaining": float(spec.quantity),
                                         "avg_fill_price": 0.0, "order_id": len(self.placed), "perm_id": 1000 + len(self.placed), "log": []}
        return {"order_id": len(self.placed), "perm_id": 1000 + len(self.placed), "status": "Submitted"}

    def fill(self, ref, avg, qty=None, status="Filled"):
        st = self.statuses[ref]
        q = st["remaining"] + st["filled"] if qty is None else qty
        st.update({"status": status, "filled": q, "avg_fill_price": avg, "remaining": 0.0 if status == "Filled" else st["remaining"] - q})

    def order_status(self, order_ref):
        return self.statuses.get(order_ref)

    def cancel(self, order_ref):
        self.cancelled.append(order_ref)
        if order_ref in self.statuses:
            self.statuses[order_ref]["status"] = "Cancelled"
        return {"ok": True}
