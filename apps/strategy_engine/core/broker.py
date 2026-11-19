"""Broker gateway interface the engine talks to (reference section 8e).

Strategies, the data hub and the execution engine only see this interface. The runtime implementation
(`apps.strategy_engine.broker_adapter.TerminalGateway`) sits on the terminal's existing IBKR gateway service;
the reference's own ib_async client is not shipped. A fake implementation exists only under tests/.

Units (resolves Q1 / Q2, see QUANT_CHANGES.md):
  option_chain()["lot_size"]    exchange lot from IBKR contract details: ceil(minSize / sizeIncrement) x sizeIncrement
  option_chain()["multiplier"]  IBKR contract multiplier
  order quantity                IBKR contracts = lots x lot_size (the terminal's live convention)
  units per lot (P&L / point)   lot_size x multiplier
"""
from __future__ import annotations

import abc
from typing import Optional

from .models import OrderSpec


class BrokerUnavailable(RuntimeError):
    """IBKR (or the gateway session) cannot answer. Never replaced by a fallback value."""


class BrokerGateway(abc.ABC):
    @abc.abstractmethod
    def status(self) -> dict:
        """{connected, account, paper_account, readonly, market_data_type, session_id, mode, last_error}"""

    @abc.abstractmethod
    def connect(self) -> dict: ...

    @abc.abstractmethod
    def index_quote(self) -> dict:
        """{price, ts (naive IST), market_data_type}"""

    @abc.abstractmethod
    def daily_bars(self, kind: str, symbol: Optional[str] = None) -> list:
        """kind: index / future (continuous) / stock -> [Bar] (about 2 years, completed + today's partial)."""

    @abc.abstractmethod
    def intraday_bars(self) -> list:
        """Today's (and yesterday's) 5-minute index bars -> [Bar]."""

    @abc.abstractmethod
    def historical_iv(self) -> list:
        """Index OPTION_IMPLIED_VOLATILITY daily bars over one year -> [Bar] (close = IV, decimal)."""

    @abc.abstractmethod
    def option_chain(self) -> dict:
        """{expirations: [date], strikes: [float], multiplier, lot_size, trading_class, exchange}"""

    @abc.abstractmethod
    def option_quotes(self, expiries: list, strikes: list) -> list:
        """[OptionQuoteX] for every listed (expiry, strike, C/P); unlisted contracts are simply absent."""

    @abc.abstractmethod
    def future_front(self) -> dict:
        """{con_id, expiry, multiplier, lot_size, bid, ask, last, ts, symbol}"""

    @abc.abstractmethod
    def stock_quotes(self, symbols: list) -> dict: ...

    @abc.abstractmethod
    def account(self) -> dict:
        """{NetLiquidation, AvailableFunds, InitMarginReq, ... , currency, ts}"""

    @abc.abstractmethod
    def positions(self) -> list: ...

    @abc.abstractmethod
    def open_orders(self) -> list:
        """[{order_ref, status, filled, remaining, ...}] working at IBKR."""

    @abc.abstractmethod
    def executions(self) -> list:
        """[{exec_id, order_ref, ts, side, shares, price, symbol, con_id, commission}]"""

    @abc.abstractmethod
    def trading_days_hint(self) -> dict:
        """{open: set[date], closed: set[date]} from IBKR trading hours."""

    @abc.abstractmethod
    def what_if(self, spec: OrderSpec) -> dict:
        """{init_margin_change, maint_margin_change, commission, warning}"""

    @abc.abstractmethod
    def place(self, spec: OrderSpec) -> dict: ...

    @abc.abstractmethod
    def order_status(self, order_ref: str) -> Optional[dict]:
        """{status, filled, remaining, avg_fill_price, order_id, perm_id, log} or None when IBKR has no such order
        (open, completed or executed) for this session."""

    @abc.abstractmethod
    def cancel(self, order_ref: str) -> dict: ...
