"""Shared fakes: no network anywhere in this suite."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from broker.finflock.executor import MarketAccess, OrderRequest
from broker.finflock.instruments import KiteInstrument, contract_row
from broker.finflock.quotes import Quote

D = Decimal
# Tuesday 1 Dec 2026, 10:00 IST: the market is open.
OPEN_TIME = datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now=OPEN_TIME):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now = self.now + timedelta(**kwargs)
        return self.now


def make_instrument(tradingsymbol, *, token, exchange="NFO", name="NIFTY", kind="CE", strike="0", expiry=None,
                    lot=75, tick="0.05", segment=None):
    segment = segment or {"CE": "NFO-OPT", "PE": "NFO-OPT", "FUT": "NFO-FUT", "EQ": exchange,
                          "INDEX": "INDICES"}[kind]
    return KiteInstrument(token=token, exchange_token=token >> 8, tradingsymbol=tradingsymbol, name=name,
                          expiry=expiry, strike=D(strike), tick_size=D(tick), lot_size=lot,
                          instrument_type="EQ" if kind == "INDEX" else kind, segment=segment, exchange=exchange)


EXPIRY = date(2026, 12, 29)
NIFTY_INDEX = make_instrument("NIFTY 50", token=256265, exchange="NSE", name="NIFTY 50", kind="INDEX", lot=0, tick="0")
NIFTY_CE = make_instrument("NIFTY26DEC26000CE", token=12345602, strike="26000", expiry=EXPIRY)
NIFTY_PE = make_instrument("NIFTY26DEC26000PE", token=12345702, kind="PE", strike="26000", expiry=EXPIRY)
NIFTY_CE_HEDGE = make_instrument("NIFTY26DEC26500CE", token=12345802, strike="26500", expiry=EXPIRY)
NIFTY_FUT = make_instrument("NIFTY26DECFUT", token=13245602, kind="FUT", expiry=EXPIRY)
INFY = make_instrument("INFY", token=408065, exchange="NSE", name="INFOSYS", kind="EQ", lot=1)
ALL = [NIFTY_INDEX, NIFTY_CE, NIFTY_PE, NIFTY_CE_HEDGE, NIFTY_FUT, INFY]


def row_for(inst):
    return contract_row(inst, underlying=NIFTY_INDEX if inst.is_derivative else None)


class FakeMarket(MarketAccess):
    def __init__(self, clock, instruments=ALL):
        self.clock = clock
        self.instruments = {inst.conid: inst for inst in instruments}
        self.quotes = {}
        self.underlying_prices = {}
        self.closes = {}  # (underlying conid, date) -> official close
        self.basket = None
        self.basket_calls = []
        self.streamed = set()
        self.daily_closes = {}  # underlying conid -> [close, ...] oldest first, all before today
        self.daily_close_calls = []

    def set_quote(self, inst, ltp, *, bids=(), asks=(), last_quantity=0, volume=None, lower=None, upper=None, age=0,
                  close=None):
        quote = Quote(token=inst.token, last_price=D(str(ltp)) if ltp is not None else None,
                      last_quantity=last_quantity, volume=volume,
                      bids=[(D(str(p)), q) for p, q in bids], asks=[(D(str(p)), q) for p, q in asks],
                      lower_circuit=D(str(lower)) if lower is not None else None,
                      upper_circuit=D(str(upper)) if upper is not None else None,
                      close=D(str(close)) if close is not None else None, received_at=self.clock() - timedelta(seconds=age))
        self.quotes[inst.token] = quote
        return quote

    def quote(self, instrument, *, max_age_seconds=None):
        quote = self.quotes.get(instrument.token)
        if quote is None:
            return None
        if max_age_seconds is not None and quote.age_seconds(self.clock()) > max_age_seconds:
            return None
        return quote

    def cached_quote(self, token):
        return self.quotes.get(token)

    def underlying_price(self, contract):
        value = self.underlying_prices.get(int(contract.get("underlying_conid") or 0))
        return D(str(value)) if value is not None else None

    def underlying_close(self, contract, day):
        value = self.closes.get((int(contract.get("underlying_conid") or 0), day))
        return D(str(value)) if value is not None else None

    def underlying_daily_closes(self, contract, last_day, count):
        conid = int(contract.get("underlying_conid") or 0)
        self.daily_close_calls.append((conid, last_day, count))
        closes = self.daily_closes.get(conid)
        if isinstance(closes, Exception):
            raise closes
        return [D(str(value)) for value in (closes or [])][-count:]

    def ensure_streaming(self, instruments):
        self.streamed |= {inst.token for inst in instruments}

    def basket_margin(self, legs):
        self.basket_calls.append(legs)
        if self.basket is None:
            raise RuntimeError("kite unreachable")
        return self.basket(legs)

    def resolve(self, conid):
        return self.instruments.get(int(conid))


def order(inst, side, quantity, order_type="MKT", *, limit=None, stop=None, internal_id=None, tif="DAY"):
    order.counter = getattr(order, "counter", 0) + 1
    return OrderRequest(internal_id=internal_id or f"ord-{order.counter}", account="FFP-AB1234", side=side,
                        quantity=D(str(quantity)), order_type=order_type,
                        limit_price=D(str(limit)) if limit is not None else None,
                        stop_price=D(str(stop)) if stop is not None else None, time_in_force=tif,
                        instrument=inst, contract=row_for(inst))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def market(clock):
    return FakeMarket(clock)


@pytest.fixture
def make_executor(clock, market, db):
    from broker.finflock.paper import PaperConfig, PaperExecutor

    def build(**overrides):
        config = PaperConfig(**{"initial_capital": D("1000000"), "latency_ms": 250, "holidays": frozenset(),
                                "margin_refresh_seconds": 0, **overrides})
        return PaperExecutor("FFP-AB1234", "AB1234", market, config=config, clock=clock)
    return build


@pytest.fixture(autouse=True)
def run_commit_hooks_on_drain(monkeypatch):
    """Order events are published on commit. A pytest-django test never really commits, so run the
    callbacks that survived (savepoint rollbacks already dropped theirs) when the events are read."""
    from django.db import connection
    from broker.finflock.paper import PaperExecutor

    for name in ("drain_events", "fills_since_drain"):
        original = getattr(PaperExecutor, name)

        def wrapped(self, _original=original):
            callbacks = [func for _sids, func, _robust in connection.run_on_commit]
            connection.run_on_commit = []
            for callback in callbacks:
                callback()
            return _original(self)
        monkeypatch.setattr(PaperExecutor, name, wrapped)
