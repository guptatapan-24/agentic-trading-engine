"""IST clock and session calendar (date-aware close, holidays, IBKR trading hours)."""
# Ported from the analysts' reference implementation finflock_strategy_engine.py (Strategy Engine v2.0.0).
# Quant logic is copied unchanged; every deliberate change is listed in docs/strategy-engine/QUANT_CHANGES.md.
from __future__ import annotations

import abc
import copy
import functools
import hashlib
import json
import logging
import math
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Optional

import numpy as np
from zoneinfo import ZoneInfo


# 8a SESSION CALENDAR (date-aware close, holidays, expiry from the chain - never a hard-coded weekday)
IST = ZoneInfo("Asia/Kolkata")
CLOSE_CHANGE_DATE = date(2026, 8, 3)


def now_ist() -> datetime:
    """Naive IST wall-clock time (the whole engine works in exchange-local naive datetimes)."""
    return datetime.now(IST).replace(tzinfo=None)


def to_ist_naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if isinstance(dt, date) and not isinstance(dt, datetime):
        return datetime.combine(dt, time(0, 0))
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(IST).replace(tzinfo=None)


def _hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def session_close_for(d: date) -> time:
    """NSE close: 15:30 before 3 Aug 2026, 15:40 from then (mapping doc s2.8)."""
    return time(15, 40) if d >= CLOSE_CHANGE_DATE else time(15, 30)


class SessionCalendar:
    """Trading days = completed sessions seen in IBKR daily history + forward days from IBKR
    tradingHours where available, otherwise weekdays minus configured holidays (flagged)."""

    def __init__(self, holidays: list, ibkr_closed_days: Optional[set] = None, ibkr_open_days: Optional[set] = None,
                 history_days: Optional[list] = None):
        self.holidays = {date.fromisoformat(h) if isinstance(h, str) else h for h in holidays}
        self.ibkr_closed = ibkr_closed_days or set()
        self.ibkr_open = ibkr_open_days or set()
        self.history = sorted(set(history_days or []))

    def is_trading_day(self, d: date) -> bool:
        if d in self.ibkr_open:
            return True
        if d in self.ibkr_closed or d in self.holidays or d.weekday() >= 5:
            return False
        if self.history and self.history[0] <= d <= self.history[-1]:
            return d in self.history
        return True

    def trading_days(self, start: date, end: date) -> list:
        out, d = [], start
        while d <= end:
            if self.is_trading_day(d):
                out.append(d)
            d += timedelta(days=1)
        return out

    def previous_session(self, d: date) -> Optional[date]:
        x = d - timedelta(days=1)
        for _ in range(15):
            if self.is_trading_day(x):
                return x
            x -= timedelta(days=1)
        return None

    def is_open(self, ts: datetime, open_s: str = "09:15") -> bool:
        return self.is_trading_day(ts.date()) and _hhmm(open_s) <= ts.time() < session_close_for(ts.date())
