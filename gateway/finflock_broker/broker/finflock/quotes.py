"""In-memory market quotes shared by the ticker thread, the bar builder and the fill engine."""

import itertools
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

_SEQUENCE = itertools.count(1)


def next_sequence():
    return next(_SEQUENCE)


@dataclass
class Quote:
    token: int
    last_price: Decimal | None = None
    last_quantity: int = 0
    volume: int | None = None
    oi: int | None = None
    #: [(price, quantity)] best first.
    bids: list = field(default_factory=list)
    asks: list = field(default_factory=list)
    lower_circuit: Decimal | None = None
    upper_circuit: Decimal | None = None
    close: Decimal | None = None
    exchange_time: datetime | None = None
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    sequence: int = field(default_factory=next_sequence)
    source: str = "ticker"

    def age_seconds(self, now=None):
        now = now or datetime.now(timezone.utc)
        # The exchange's own stamp when there is one: a REST quote fetched today for a stale book is not fresh.
        stamp = self.exchange_time or self.received_at
        return (now - min(stamp, self.received_at)).total_seconds()

    @property
    def best_bid(self):
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self):
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self):
        if self.bids and self.asks and self.bids[0][0] > 0 and self.asks[0][0] >= self.bids[0][0]:
            return (self.bids[0][0] + self.asks[0][0]) / 2
        return None


class QuoteBook:
    """Latest quote per instrument token. Thread safe; circuits are carried over from REST quotes."""

    def __init__(self):
        self._lock = threading.Lock()
        self._quotes = {}
        self._changed = set()

    def update(self, quote):
        with self._lock:
            previous = self._quotes.get(quote.token)
            if previous is not None:
                if quote.lower_circuit is None:
                    quote.lower_circuit = previous.lower_circuit
                if quote.upper_circuit is None:
                    quote.upper_circuit = previous.upper_circuit
                if quote.close is None:
                    quote.close = previous.close
                if quote.oi is None:
                    quote.oi = previous.oi
                if quote.volume is None:
                    quote.volume = previous.volume
            self._quotes[quote.token] = quote
            self._changed.add(quote.token)

    def get(self, token):
        with self._lock:
            return self._quotes.get(int(token))

    def drain_changed(self):
        with self._lock:
            changed, self._changed = self._changed, set()
            return {token: self._quotes[token] for token in changed if token in self._quotes}

    def clear(self):
        with self._lock:
            self._quotes.clear()
            self._changed.clear()
