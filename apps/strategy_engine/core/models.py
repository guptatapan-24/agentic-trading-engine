"""Typed records shared by every engine module (reference section 1 + OptionQuoteX / OrderSpec)."""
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


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/models.py
"""Typed records shared by every module.

Purpose : one vocabulary for inputs (market, quotes, instance state) and outputs
          (check results, structure decisions, candidate decisions).
Inputs  : none - plain dataclasses.
Outputs : dataclasses with to_dict() for the API / audit layer.
Depends : stdlib only.
"""


class Structure(str, Enum):
    IRON_CONDOR = "IRON_CONDOR"
    CALL_CREDIT_SPREAD = "CALL_CREDIT_SPREAD"
    PUT_CREDIT_SPREAD = "PUT_CREDIT_SPREAD"


class Regime(str, Enum):
    RANGE = "RANGE"
    UP_TREND = "UP_TREND"
    DOWN_TREND = "DOWN_TREND"
    EXPANSION = "EXPANSION"
    LOW_PREMIUM = "LOW_PREMIUM"
    UNCLASSIFIED = "UNCLASSIFIED"      # required input missing -> never treated as a pass


class CheckStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNAVAILABLE = "UNAVAILABLE"        # required input missing / invalid
    NOT_CONFIGURED = "NOT_CONFIGURED"  # proposal names the rule but gives no threshold
    INFO = "INFO"                      # displayed, not a condition


class RuleMode(str, Enum):
    ENFORCED = "ENFORCED"
    SHADOW = "SHADOW"                  # evaluated and logged, does not gate
    RETIRED = "RETIRED"                # existing rule replaced at this rollout stage
    INFO = "INFO"


class DecisionStatus(str, Enum):
    SELECTED = "SELECTED"                        # rank 1 among eligible for its instance
    ELIGIBLE = "ELIGIBLE"                        # passes every enforced check, lower rank
    REJECTED = "REJECTED"                        # failed >= 1 enforced check
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"  # enforced check could not be evaluated


class InstanceState(str, Enum):
    FLAT = "FLAT"
    SIGNAL = "SIGNAL"
    PENDING_ENTRY = "PENDING_ENTRY"
    OPEN = "OPEN"
    PENDING_EXIT = "PENDING_EXIT"


@dataclass
class OptionQuote:
    expiry: date
    strike: float
    right: str            # "C" or "P"
    bid: Optional[float]
    ask: Optional[float]
    iv: Optional[float]
    oi: Optional[int]
    volume: Optional[int]
    quote_ts: Optional[datetime]

    @property
    def mid(self) -> Optional[float]:
        if self.bid is None or self.ask is None or self.bid <= 0 or self.ask < self.bid:
            return None
        return (self.bid + self.ask) / 2.0


@dataclass
class ScheduledEvent:
    event_date: date
    name: str
    impact: str           # "HIGH" / "MEDIUM" / "LOW" as supplied by the calendar source


@dataclass
class MarketSnapshot:
    scenario_id: str
    provenance: str                       # "SIMULATED" in this prototype
    as_of: datetime
    spot: Optional[float]
    spot_ts: Optional[datetime]
    session_open: Optional[float]
    session_high: Optional[float]
    session_low: Optional[float]
    daily_closes: list                    # [(date, close)] oldest -> newest, completed sessions only
    anchor_close: Optional[float]         # close the range band is centred on
    anchor_date: Optional[date]
    atr: Optional[float]                  # daily Wilder ATR(14)
    atr_asof: Optional[date]
    atr_multiplier: float
    iv_score: Optional[float]             # existing engine IV score
    rps: Optional[float]                  # existing engine RPS
    realised_vol: Optional[float]
    iv_change_pct: Optional[float]
    atm_iv_by_expiry: dict                # {date: iv}
    trading_days: list                    # sorted list of trading dates (calendar)
    holidays: list
    events: Optional[list]                # None = calendar unavailable
    events_asof: Optional[date]
    expiries: list


@dataclass
class OpenPosition:
    instance_id: str
    structure: str
    expiry: date
    short_strikes: list
    opened_at: datetime


@dataclass
class InstanceStatus:
    instance_id: str
    name: str
    profile: str
    structures: list                       # structures routed to this instance
    state: InstanceState
    monitoring_active: bool
    open_positions: list
    pending_order_ref: Optional[str]
    last_loss_exit_ts: Optional[datetime]


@dataclass
class CheckResult:
    rule_id: str
    label: str
    group: str
    observed: Any
    threshold: Any
    comparator: str
    status: CheckStatus
    mode: RuleMode
    source: str
    value_status: str                      # EXISTING_CONFIG / PROPOSED_TEST_VALUE / ...
    detail: str = ""

    @property
    def blocks(self) -> bool:
        return self.mode == RuleMode.ENFORCED and self.status == CheckStatus.FAIL

    @property
    def awaits(self) -> bool:
        return self.mode == RuleMode.ENFORCED and self.status in (CheckStatus.UNAVAILABLE,)

    @property
    def shadow_fail(self) -> bool:
        return self.mode == RuleMode.SHADOW and self.status in (CheckStatus.FAIL, CheckStatus.UNAVAILABLE)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        d["mode"] = self.mode.value
        d["blocks"] = self.blocks
        d["awaits"] = self.awaits
        d["shadow_fail"] = self.shadow_fail
        return d


@dataclass
class Leg:
    right: str
    strike: float
    side: str             # "SELL" / "BUY"
    expiry: date
    bid: Optional[float]
    ask: Optional[float]
    iv: Optional[float]
    oi: Optional[int]
    quote_age_s: Optional[float]


@dataclass
class Candidate:
    candidate_id: str
    instance_id: str
    structure: Structure
    expiry: date
    trading_dte: int
    width: float
    legs: list
    method: str
    generation_notes: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)       # filled by risk/costs modules
    metric_flags: dict = field(default_factory=dict)  # CALCULATED / ESTIMATED / SIMULATED_INPUT / UNAVAILABLE


def jsonable(obj):
    """Recursively convert dates, enums and dataclasses for JSON output."""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if hasattr(obj, "to_dict"):
        return jsonable(obj.to_dict())
    if hasattr(obj, "__dataclass_fields__"):
        return jsonable(asdict(obj))
    if isinstance(obj, dict):
        return {str(jsonable(k)) if not isinstance(k, str) else k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(x) for x in obj]
    if isinstance(obj, float):
        return None if obj != obj else obj   # NaN -> null
    return obj


@dataclass
class OptionQuoteX(OptionQuote):
    """Board OptionQuote extended with live greeks and the IBKR contract id."""
    delta: Optional[float] = None
    gamma: Optional[float] = None
    vega: Optional[float] = None
    theta: Optional[float] = None
    last: Optional[float] = None
    con_id: Optional[int] = None


@dataclass
class OrderSpec:
    order_ref: str                 # idempotency key, also sent to IBKR as orderRef
    legs: list                     # [{con_id, sec_type, symbol, expiry, strike, right, side, ratio}]
    quantity: int                  # in IBKR order units
    limit_price: float             # combos: net price, negative = credit received; single legs: positive
    action: str = "BUY"
    tif: str = "DAY"
    what_if: bool = False
    order_type: str = "LMT"        # LMT (entries, natural price) or MKT (exits: the live engine's order policy, Q16)
