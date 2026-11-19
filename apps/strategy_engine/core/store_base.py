"""Persistence interface used by the engine core (replaces the reference's SQLite `Store`).

Runtime: `apps.strategy_engine.store.DjangoStore` (se_* tables in the terminal database). Tests: an in-memory store
under tests/ only. Rows are plain dicts; JSON columns (legs, exit_plan, detail) are returned as JSON strings exactly
as the reference stored them, so the ported strategy code reads them unchanged. Datetimes are naive IST.
"""
from __future__ import annotations

import abc
from datetime import date, datetime
from typing import Optional


class EngineStore(abc.ABC):
    # settings -------------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def get_setting(self, key, default=None): ...

    @abc.abstractmethod
    def set_setting(self, key, value, actor: Optional[str] = None): ...

    # audit ----------------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def log_decision(self, run_id, strategy, candidate_id, stage, outcome, reason, payload=None, actor=None): ...

    @abc.abstractmethod
    def decisions(self, limit=400, outcome=None) -> list: ...

    # regime ---------------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def regime_latest(self) -> Optional[dict]:
        """{ts, observed, confirmed} of the newest regime_log row (any trigger)."""

    @abc.abstractmethod
    def regime_counted(self, n) -> list:
        """Newest n rows that count toward hysteresis, newest first: [{ts, observed, confirmed}]."""

    @abc.abstractmethod
    def regime_insert(self, ts, observed, confirmed, confidence, vol_state, counted, trigger, payload): ...

    @abc.abstractmethod
    def regime_history(self, limit=200) -> list: ...

    # evaluation runs ------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def save_run(self, run_id, ts, regime, data_status, n_candidates, n_eligible, payload, trigger): ...

    @abc.abstractmethod
    def latest_run(self) -> Optional[dict]: ...

    # positions ------------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def positions(self, statuses=None, strategy=None, limit=None) -> list: ...

    @abc.abstractmethod
    def position(self, position_id) -> Optional[dict]: ...

    @abc.abstractmethod
    def position_by_order(self, order_ref, purpose) -> Optional[dict]: ...

    @abc.abstractmethod
    def insert_position(self, row: dict): ...

    @abc.abstractmethod
    def update_position(self, position_id, **fields): ...

    @abc.abstractmethod
    def last_close(self, strategy, losses_only=False) -> Optional[datetime]: ...

    @abc.abstractmethod
    def realised_pnl_on(self, day: date) -> float: ...

    # orders ---------------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def order(self, order_ref) -> Optional[dict]: ...

    @abc.abstractmethod
    def orders(self, statuses=None, limit=200, purpose=None) -> list: ...

    @abc.abstractmethod
    def insert_order(self, row: dict): ...

    @abc.abstractmethod
    def update_order(self, order_ref, **fields): ...

    @abc.abstractmethod
    def count_orders_with_prefix(self, prefix) -> int: ...

    # fills ----------------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def upsert_fill(self, row: dict):
        """Insert by exec_id; a later report for the same exec_id updates the commission (IBKR sends it later)."""

    @abc.abstractmethod
    def fills(self, order_refs=None, limit=200) -> list: ...

    # alerts ---------------------------------------------------------------------------------------------------
    @abc.abstractmethod
    def raise_alert(self, key, level, message, position_id=None): ...

    @abc.abstractmethod
    def clear_alert(self, key): ...

    @abc.abstractmethod
    def alerts(self, active_only=True) -> list: ...
