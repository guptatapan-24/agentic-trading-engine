"""Interfaces for the existing engine's scores (RPS / IV score / TQS) and the event calendar (reference section 8f).

The reference reached these over HTTP (FINFLOCK_SCORES_URL / FINFLOCK_EVENTS_URL). In the terminal they are computed
in-process by `apps.strategy_engine.scores_adapter` from the engine's own IBKR inputs with the existing Options Lab
functions, and the event calendar is read from the terminal's stored calendar. A source that cannot answer returns
None and every rule that needs it reports UNAVAILABLE; nothing is estimated.
"""
from __future__ import annotations

import abc
from typing import Optional


class ScoreSource(abc.ABC):
    configured: bool = True
    last_error: Optional[str] = None

    @abc.abstractmethod
    def market(self, ms) -> Optional[dict]:
        """{rps, iv_score, as_of, ...} for the evaluation's MarketState, or None."""

    @abc.abstractmethod
    def get_tqs(self, candidate, ms=None, metrics: Optional[dict] = None) -> Optional[dict]:
        """{value, coverage, provenance} for one candidate, or None."""


class EventSource(abc.ABC):
    url: Optional[str] = "terminal"
    last_error: Optional[str] = None

    @abc.abstractmethod
    def fetch(self) -> Optional[dict]:
        """{as_of: date, events: [ScheduledEvent]} or None when the calendar is unavailable or stale."""
