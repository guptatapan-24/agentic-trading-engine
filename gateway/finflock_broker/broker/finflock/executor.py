"""Order executor interface shared by PAPER (PaperExecutor) and LIVE (KiteLiveExecutor).

The adapter resolves the contract and hands the executor an `OrderRequest`;
everything below speaks the IBKR status vocabulary the Backend maps
(`apps/broker_gateway/sync.py STATUS_MAP`).
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal

#: IBKR order status words.
PENDING_SUBMIT, PRE_SUBMITTED, SUBMITTED = "PendingSubmit", "PreSubmitted", "Submitted"
PENDING_CANCEL, CANCELLED, INACTIVE, FILLED = "PendingCancel", "Cancelled", "Inactive", "Filled"
WORKING_STATUSES = (PENDING_SUBMIT, PRE_SUBMITTED, SUBMITTED)


class ExecutorError(ValueError):
    """A malformed request (the command fails; nothing reaches the book)."""


@dataclass
class OrderRequest:
    internal_id: str
    account: str
    side: str  # BUY / SELL
    quantity: Decimal
    order_type: str  # MKT LMT STP STP_LMT
    limit_price: Decimal | None
    stop_price: Decimal | None
    time_in_force: str
    instrument: object  # KiteInstrument
    contract: dict = field(default_factory=dict)


class MarketAccess(ABC):
    """What an executor may ask of the market-data side."""

    @abstractmethod
    def quote(self, instrument, *, max_age_seconds=None):
        """Latest Quote observed within max_age_seconds (refreshing over REST if needed), or None."""

    @abstractmethod
    def cached_quote(self, token):
        """The latest quote held in memory, however old, or None."""

    @abstractmethod
    def underlying_price(self, instrument):
        """Last price of a derivative's underlying (index or stock), or None."""

    def underlying_close(self, contract, day):
        """Official close of a derivative's underlying on `day`, or None while it is not available."""
        return None

    def underlying_daily_closes(self, contract, last_day, count):
        """Daily closes of a derivative's underlying up to `last_day`, oldest first, or None when unknown."""
        return None

    @abstractmethod
    def ensure_streaming(self, instruments):
        """Stream full-depth ticks for these instruments."""

    @abstractmethod
    def basket_margin(self, legs):
        """Kite basket margins for [(instrument, side, quantity, price)]; raise on failure."""

    @abstractmethod
    def resolve(self, conid):
        """KiteInstrument for a conid, or None."""


class Executor(ABC):
    @abstractmethod
    def place(self, order: OrderRequest) -> dict: ...

    @abstractmethod
    def modify(self, payload: dict) -> dict: ...

    @abstractmethod
    def cancel(self, payload: dict) -> dict: ...

    @abstractmethod
    def on_market_update(self, quotes: dict) -> None: ...

    @abstractmethod
    def periodic(self, now) -> None:
        """Latency releases, MIS square-off, DAY-order cancel at the close, expiry settlement."""

    @abstractmethod
    def snapshot(self) -> dict:
        """{accounts, account_summary, open_orders, completed_orders, executions, positions, reconciled}."""

    @abstractmethod
    def drain_events(self) -> list:
        """broker.order payloads produced since the last drain."""

    def what_if(self, legs) -> dict:
        raise NotImplementedError

    def tokens_of_interest(self) -> set:
        return set()

    def fills_since_drain(self) -> bool:
        return False
