#!/usr/bin/env python3
"""FinFlock Market Regime & Strategy Selection Engine (single-file backend).

One process that:
  * reads live market, account, position and order state from Interactive Brokers (ib_async),
  * classifies the market with a central Market Regime Engine,
  * evaluates all 14 FinFlock strategies with their own entry, exit, sizing and risk logic,
  * ranks validated candidates and, when execution is enabled, submits and manages orders
    automatically through IBKR (paper first; live only after explicit enablement),
  * serves the Strategy Selection board (frontend/) and a JSON API.

There is no sample, mock or fallback market data in this file. When IBKR is not connected the
engine reports the disconnected state and evaluates nothing.

Sections
  0  Imports and utilities                 9  Market Regime Engine
  1  Models (from the deployed board)       10 Strategy-regime matrix and base class
  2  Rule registry and Config               11 Option strategies (existing PCS/CCS/IC + new)
  3  Checks                                 12 Futures-signal strategies
  4  Data validation                        13 Fixed-weight rebalance
  5  Legacy regime / eligibility (board)    14 RPS Options Auto Selector
  6  Costs, risk maths (board, extended)    15 Risk manager and unified pipeline
  7  Candidates, ranking, audit (board)     16 Execution engine and position manager
  8  Session calendar, indicators, store,   17 Scheduler, HTTP API, CLI
     IBKR gateway, score / event sources
"""
from __future__ import annotations

import abc
import argparse
import copy
import functools
import hashlib
import json
import logging
import math
import mimetypes
import os
import queue
import sqlite3
import sys
import threading
import time as _systime
import uuid
from concurrent.futures import Future as _Future
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import numpy as np

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

ENGINE_VERSION = "2.0.0"
LOG = logging.getLogger("finflock")


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/models.py
####################################################################################################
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


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/config.py
####################################################################################################
"""Configuration and rule-mode resolution.

Purpose : load the rule registry (config/thresholds.json), apply user overrides and
          decide for each rule whether it is ENFORCED, SHADOW or RETIRED at the
          selected rollout stage (Improvement Plan, Section 11 roadmap).
Inputs  : registry dict (from a ConfigRepository), rollout_stage (0-3), run_mode,
          overrides {"group.param": value}.
Outputs : Config object with param() / mode() accessors.
Depends : models.
Errors  : an override that is not one of the proposal's test values raises
          ConfigError - the board never accepts invented thresholds.
"""


RUN_MODES = ("SHADOW", "PAPER_HANDOFF")


class ConfigError(ValueError):
    pass


@dataclass
class Param:
    path: str
    value: Any
    status: str
    source: str
    phase: Optional[int]
    retire_at_stage: Optional[int]
    test_values: Optional[list]
    options: Optional[list]


class Config:
    def __init__(self, registry: dict, rollout_stage: Optional[int] = None,
                 run_mode: Optional[str] = None, overrides: Optional[dict] = None):
        self.registry = copy.deepcopy(registry)
        self.version = registry.get("version", "unknown")
        self.rollout_stage = int(registry.get("rollout_stage_default", 1) if rollout_stage is None else rollout_stage)
        if self.rollout_stage not in (0, 1, 2, 3):
            raise ConfigError("rollout_stage must be 0-3 (roadmap phases)")
        self.run_mode = run_mode or registry.get("run_mode_default", "SHADOW")
        if self.run_mode not in RUN_MODES:
            raise ConfigError(f"run_mode must be one of {RUN_MODES}")
        self.overrides = {}
        for path, value in (overrides or {}).items():
            self._apply_override(path, value)

    # ------------------------------------------------------------------ access
    def _node(self, path: str) -> dict:
        node: Any = self.registry
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                raise ConfigError(f"unknown parameter {path}")
            node = node[part]
        if not isinstance(node, dict) or "value" not in node:
            raise ConfigError(f"{path} is not a parameter")
        return node

    def param(self, path: str) -> Param:
        n = self._node(path)
        return Param(path, n.get("value"), n.get("status", "UNKNOWN"), n.get("source", ""),
                     n.get("phase"), n.get("retire_at_stage"), n.get("test_values"), n.get("options"))

    def value(self, path: str) -> Any:
        return self._node(path)["value"]

    def profile(self, name: str) -> dict:
        p = self.registry["profiles"].get(name)
        if p is None:
            raise ConfigError(f"unknown profile {name}")
        return p

    def mode(self, path: str) -> RuleMode:
        """ENFORCED when phase <= stage < retire_at_stage, RETIRED once replaced, else SHADOW."""
        p = self.param(path)
        if p.phase is None:
            return RuleMode.INFO
        if p.retire_at_stage is not None and self.rollout_stage >= p.retire_at_stage:
            return RuleMode.RETIRED
        return RuleMode.ENFORCED if p.phase <= self.rollout_stage else RuleMode.SHADOW

    # --------------------------------------------------------------- overrides
    def _apply_override(self, path: str, value: Any) -> None:
        node = self._node(path)
        allowed = node.get("test_values") or node.get("options")
        if path == "quality.tqs_validated" and isinstance(value, bool):
            allowed = [True, False]
        if not allowed:
            raise ConfigError(f"{path} has no proposal test values; it cannot be overridden from the board "
                              f"(status {node.get('status')})")
        if value not in allowed:
            raise ConfigError(f"{path}={value!r} is not a proposal test value {allowed}")
        node["value"] = value
        self.overrides[path] = value

    def describe(self) -> list:
        """Flat list of every parameter for the Configuration tab and the audit record."""
        out = []

        def walk(node, prefix):
            for k, v in node.items():
                if k.startswith("_") or not isinstance(v, dict):
                    continue
                path = f"{prefix}.{k}" if prefix else k
                if "value" in v:
                    p = self.param(path)
                    out.append({
                        "path": path, "value": p.value, "status": p.status, "source": p.source,
                        "phase": p.phase, "retire_at_stage": p.retire_at_stage,
                        "test_values": p.test_values, "options": p.options,
                        "mode": self.mode(path).value, "overridden": path in self.overrides,
                    })
                elif path != "profiles":
                    walk(v, path)
        walk(self.registry, "")
        return out


####################################################################################################
# 2 RULE REGISTRY (deployed board registry + engine additions). Every value carries its status and source.
####################################################################################################
DEFAULT_REGISTRY = json.loads(r"""{
 "_comment": "Rule registry for the Strategy Selection board. Every value carries its source and status. status: EXISTING_CONFIG (current FinFlock configuration or documented engine gate), PROPOSAL_FIXED (value stated in the proposal), PROPOSED_TEST_VALUE (proposal gives a test range; default is not validated), IMPLEMENTATION_DEFAULT (needed to run; not specified anywhere; must be confirmed), UNDEFINED (proposal names the rule but gives no value: evaluated as NOT_CONFIGURED and never counted as a pass). phase: roadmap phase in the Improvement Plan (Section 11). A rule is ENFORCED when phase <= rollout_stage (and stage < retire_at_stage if set); otherwise it runs in SHADOW.",
 "version": "ffe-config-2.0.0",
 "rollout_stage_default": 1,
 "run_mode_default": "SHADOW",
 "lot_size": {
  "value": 65,
  "status": "EXISTING_CONFIG",
  "source": "Project Overview: NIFTY lot 65 from Jan 2026 series"
 },
 "strike_step": {
  "value": 50,
  "status": "IMPLEMENTATION_DEFAULT",
  "source": "NIFTY weekly strike interval near ATM; confirm per expiry from option master"
 },
 "risk_free_rate": {
  "value": 0.068,
  "status": "EXISTING_CONFIG",
  "source": "rps_pop_risk_free_rate"
 },
 "dividend_yield": {
  "value": 0.012,
  "status": "EXISTING_CONFIG",
  "source": "rps_pop_dividend_yield"
 },
 "breach_simulation_paths": {
  "value": 10000,
  "status": "EXISTING_CONFIG",
  "source": "rps_breach_simulation_paths"
 },
 "breach_steps_per_trading_day": {
  "value": 75,
  "status": "IMPLEMENTATION_DEFAULT",
  "source": "One step per 5-minute bar (strategy timeframe); confirm against engine estimator"
 },
 "random_seed": {
  "value": 20261115,
  "status": "IMPLEMENTATION_DEFAULT",
  "source": "Fixed seed so breach estimates are reproducible in audit"
 },
 "breach_measure": {
  "value": "touch",
  "options": [
   "touch",
   "itm_expiry"
  ],
  "status": "PROPOSED_TEST_VALUE",
  "source": "Improvement Plan s2/s7: breach probably a path (touch) measure; definition must be fixed in code and UI (gap G1)"
 },
 "data": {
  "max_quote_age_seconds": {
   "value": 300,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Proposal requires fresh executable quotes (s8 step 5, s10) but gives no age limit; set to one 5-minute bar; confirm (gap G2)",
   "phase": 0
  },
  "max_spot_age_seconds": {
   "value": 300,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "As above (gap G2)",
   "phase": 0
  },
  "require_anchor_previous_session": {
   "value": true,
   "status": "PROPOSAL_FIXED",
   "source": "s1 decision 2 / s3: no entry on a stale daily anchor; anchor = previous close",
   "phase": 0
  },
  "require_atr_previous_session": {
   "value": true,
   "status": "PROPOSAL_FIXED",
   "source": "s3: band AND ATR were one session stale; s10 freshness stamps on daily anchors",
   "phase": 0
  },
  "require_event_calendar": {
   "value": true,
   "status": "PROPOSAL_FIXED",
   "source": "s7: regime adds a scheduled-event calendar input",
   "phase": 2
  },
  "max_bid_ask_pct_of_mid": {
   "value": 0.04,
   "test_values": [
    0.03,
    0.04,
    0.05
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s8 step 5 bid-ask per leg <= limit; earlier audit test range 3-5% of mid; default = midpoint",
   "phase": 3
  }
 },
 "state": {
  "block_when_pending": {
   "value": true,
   "status": "PROPOSAL_FIXED",
   "source": "s6 hard constraint: no entry while an order is pending; s10 state machine",
   "phase": 0
  },
  "require_monitoring_active": {
   "value": true,
   "status": "PROPOSAL_FIXED",
   "source": "s6 hard constraint: monitoring active",
   "phase": 0
  },
  "max_positions_per_family": {
   "value": 1,
   "status": "EXISTING_CONFIG",
   "source": "Tested optimiser setting: max 1 position per strategy family",
   "phase": 0
  },
  "max_concurrent_positions": {
   "value": 3,
   "status": "EXISTING_CONFIG",
   "source": "Tested configuration: max concurrent positions 3",
   "phase": 0
  },
  "loss_exit_cooldown_minutes": {
   "value": 60,
   "test_values": [
    30,
    60
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s3 cooldown after a loss exit; earlier audit test 30/60 min; default = more conservative; roadmap phase not stated (assigned 2, gap G9)",
   "phase": 2
  }
 },
 "regime": {
  "decision_times": {
   "value": [
    "09:45",
    "11:30",
    "13:30"
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s7: fixed decision times, 'for example 09:45, 11:30 and 13:30'",
   "phase": 2
  },
  "shock_range_atr": {
   "value": 1.5,
   "status": "PROPOSAL_FIXED",
   "source": "s7 Q1: gap or day range > ~1.5 ATR",
   "phase": 2
  },
  "iv_jump_threshold": {
   "value": null,
   "status": "UNDEFINED",
   "source": "s7 Q1 names 'IV jump' without a threshold (gap G3)",
   "phase": 2
  },
  "iv_rv_min_ratio": {
   "value": null,
   "status": "UNDEFINED",
   "source": "s7 Q2 names IV vs realised vol without a threshold (gap G4)",
   "phase": 2
  },
  "trend_threshold_atr_2s": {
   "value": 1.25,
   "test_values": [
    1.0,
    1.25,
    1.5
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s7 Q3: e.g. 1.0-1.5 ATR over 2 sessions; default = midpoint",
   "phase": 2
  },
  "regime_whitelist": {
   "value": {
    "UP_TREND": [
     "PUT_CREDIT_SPREAD"
    ],
    "DOWN_TREND": [
     "CALL_CREDIT_SPREAD"
    ],
    "RANGE": [
     "IRON_CONDOR"
    ],
    "EXPANSION": [],
    "LOW_PREMIUM": []
   },
   "status": "PROPOSAL_FIXED",
   "source": "s7 Figure 3",
   "phase": 2
  },
  "range_spread_fallback": {
   "value": "AWAITING_CONFIRMATION",
   "status": "UNDEFINED",
   "source": "s7: in RANGE, 'either spread if one side's premium is inadequate' - adequacy threshold not defined (gap G5)",
   "phase": 2
  }
 },
 "strikes": {
  "method_existing": {
   "value": "target_delta",
   "status": "EXISTING_CONFIG",
   "source": "target_delta -0.20, strike_width 100",
   "phase": 0,
   "retire_at_stage": 3
  },
  "target_delta_abs": {
   "value": 0.2,
   "status": "EXISTING_CONFIG",
   "source": "target_delta -0.20 (applied as |0.20| per side)"
  },
  "existing_width": {
   "value": 100,
   "status": "EXISTING_CONFIG",
   "source": "strike_width 100"
  },
  "existing_strike_count": {
   "value": 21,
   "status": "EXISTING_CONFIG",
   "source": "option_strike_count 21 (+/-10 around ATM)"
  },
  "method_proposed": {
   "value": "horizon_scaled",
   "status": "PROPOSAL_FIXED",
   "source": "s8 Figure 4: short strike = farther of k x ATR x sqrt(trading DTE) and target delta",
   "phase": 3
  },
  "k_multiplier": {
   "value": 1.0,
   "test_values": [
    0.75,
    1.0,
    1.25
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s8: k tested 0.75-1.25",
   "phase": 3
  },
  "width_candidates": {
   "value": [
    100,
    150,
    200
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s8 step 3: width from candidate set 100/150/200",
   "phase": 3
  },
  "ic_target_delta_abs": {
   "value": 0.2,
   "test_values": [
    0.15,
    0.2
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "Earlier audit IC test: per-side targets +/-0.15/0.20",
   "phase": 3
  },
  "universe_mode_proposed": {
   "value": "scale_with_dte",
   "status": "PROPOSAL_FIXED",
   "source": "s8: universe should widen with DTE so the strike is never forced by the window edge; implemented as: universe must contain short strike + widest wing (derived rule, gap G6)",
   "phase": 3
  },
  "oi_wall_rule": {
   "value": null,
   "status": "UNDEFINED",
   "source": "s8 step 2 'beyond OI wall if near' - 'near' not defined (gap G7); OI wall displayed only",
   "phase": 3
  }
 },
 "dte": {
  "existing_min_dte": {
   "value": 1,
   "status": "EXISTING_CONFIG",
   "source": "entry_min_dte 1",
   "phase": 0,
   "retire_at_stage": 2
  },
  "existing_max_dte": {
   "value": 45,
   "status": "EXISTING_CONFIG",
   "source": "entry_max_dte 45",
   "phase": 0,
   "retire_at_stage": 3
  },
  "spread_min_dte": {
   "value": 2,
   "test_values": [
    2,
    3
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s9: credit spreads min DTE test 2-3 trading days",
   "phase": 2
  },
  "ic_min_dte": {
   "value": 3,
   "status": "PROPOSED_TEST_VALUE",
   "source": "s9: iron condor test 3+ trading days",
   "phase": 2
  },
  "max_dte_cap": {
   "value": 12,
   "test_values": [
    10,
    12,
    14
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "Earlier audit: cap DTE at 10-14 or scale strike count; default = midpoint",
   "phase": 3
  }
 },
 "probability": {
  "spread_max_short_side_breach": {
   "value": 0.5,
   "status": "EXISTING_CONFIG",
   "source": "rps_max_upper/lower_breach_probability 0.50 (base)",
   "phase": 0
  },
  "ic_existing_per_side_breach": {
   "value": 0.8,
   "status": "EXISTING_CONFIG",
   "source": "IRON_CONDOR override 0.80 / 0.80",
   "phase": 0,
   "retire_at_stage": 2
  },
  "ic_existing_two_sided_fallback": {
   "value": "tighter_one_sided",
   "status": "EXISTING_CONFIG",
   "source": "rps_max_two_sided_breach_probability null -> tighter of the one-sided caps",
   "phase": 0,
   "retire_at_stage": 2
  },
  "ic_per_side_breach": {
   "value": 0.5,
   "test_values": [
    0.4,
    0.45,
    0.5,
    0.55
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s9 / earlier audit: return per side to 0.40-0.55 (touch basis)",
   "phase": 2
  },
  "ic_two_sided_breach_touch": {
   "value": 0.75,
   "test_values": [
    0.7,
    0.75,
    0.8
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s9: explicit two-sided cap, test 0.70/0.75/0.80 on touch",
   "phase": 2
  },
  "ic_two_sided_breach_itm": {
   "value": 0.4,
   "test_values": [
    0.35,
    0.4,
    0.45
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s9: or 0.35-0.45 on ITM-at-expiry",
   "phase": 2
  },
  "spread_min_pop": {
   "value": 0.55,
   "status": "EXISTING_CONFIG",
   "source": "Engine TQS minimum POP: credit spread 55% (s9 'structure floor read together with EV')",
   "phase": 2
  },
  "ic_min_pop": {
   "value": 0.45,
   "status": "EXISTING_CONFIG",
   "source": "Engine TQS minimum POP: iron condor 45%",
   "phase": 2
  },
  "volatility_source": {
   "value": "atm_iv_flat",
   "options": [
    "atm_iv_flat",
    "realised_vol"
   ],
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Proposal does not specify the distribution behind POP/EV/breach (gap G8). atm_iv_flat = ATM IV of the expiry (conservative: no volatility premium); realised_vol = snapshot realised volatility (assumes the IV-RV premium is earned). Lognormal, drift r-q in both. (unchanged from the deployed board)"
  }
 },
 "quality": {
  "spread_tqs_floor": {
   "value": 45,
   "test_values": [
    40,
    45,
    50
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s9: hard TQS floor once validated (test 40-50); stays SHADOW until tqs_validated",
   "phase": 2
  },
  "tqs_validated": {
   "value": false,
   "status": "PROPOSAL_FIXED",
   "source": "s9/s11 1a: TQS becomes a gate only once shown predictive"
  },
  "ic_tqs_floor_is_profile_floor": {
   "value": true,
   "status": "PROPOSAL_FIXED",
   "source": "s9: IC never admitted below the profile floor",
   "phase": 2
  }
 },
 "economics": {
  "cost_model": {
   "value": "per_leg_statutory",
   "options": [
    "per_leg_statutory",
    "observed_flat"
   ],
   "status": "PROPOSAL_FIXED",
   "source": "s9 Strategy 5: replace round_trip_cost_per_lot with a per-leg model"
  },
  "brokerage_per_order": {
   "value": 20.0,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Assumed flat broker charge per order; confirm with broker schedule (gap G10)"
  },
  "stt_sell_premium_rate": {
   "value": 0.0015,
   "status": "EXISTING_CONFIG",
   "source": "Project Overview: STT 0.15% on sold option premium from 1 Apr 2026"
  },
  "exchange_txn_rate": {
   "value": 0.0003503,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "NSE options transaction charge on premium; confirm current rate (gap G10)"
  },
  "sebi_fee_rate": {
   "value": 1e-06,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "SEBI fee Rs 10 per crore; confirm (gap G10)"
  },
  "stamp_duty_buy_rate": {
   "value": 3e-05,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Stamp duty 0.003% on buy side; confirm (gap G10)"
  },
  "gst_rate": {
   "value": 0.18,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "GST on brokerage + exchange + SEBI; confirm (gap G10)"
  },
  "observed_cost_per_fill": {
   "value": 38.42,
   "status": "EXISTING_CONFIG",
   "source": "Observed average commission per fill, Test Instance, 14 Nov snapshot"
  },
  "include_exit_costs": {
   "value": true,
   "status": "PROPOSAL_FIXED",
   "source": "Round-trip cost used throughout the proposal"
  },
  "net_ev_min_inr": {
   "value": 0,
   "test_values": [
    0,
    50,
    100
   ],
   "status": "PROPOSAL_FIXED",
   "source": "s1 decision 2 / s9: net EV after real cost >= 0 (test small positive margins)",
   "phase": 1
  },
  "ic_existing_min_net_pnl": {
   "value": -1000,
   "status": "EXISTING_CONFIG",
   "source": "IRON_CONDOR override rps_tqs_min_net_pnl -1000; superseded by net_ev_min_inr from stage 1",
   "phase": 0,
   "retire_at_stage": 1
  },
  "nlv_inr": {
   "value": null,
   "status": "EXISTING_CONFIG",
   "source": "Set at runtime to min(IBKR NetLiquidation, capital.policy_capital_inr). No default: without IBKR the budget is unavailable"
  },
  "max_loss_pct_nlv": {
   "value": 0.06,
   "status": "EXISTING_CONFIG",
   "source": "Capital plan: per-position max loss <= 6% of NLV (s6 hard constraint 'maximum loss per position')",
   "phase": 1
  },
  "spread_min_credit_to_width": {
   "value": 0.08,
   "status": "EXISTING_CONFIG",
   "source": "Engine TQS gate 'credit at least 8% of wing width'; proposal flags as permissive, no spread-specific replacement given (gap G11)",
   "phase": 3
  },
  "ic_min_credit_to_width": {
   "value": 0.25,
   "test_values": [
    0.2,
    0.25,
    0.3
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s11 IC-2: total credit >= 20/25/30% of wing width; default = midpoint",
   "phase": 3
  },
  "min_credit_to_cost": {
   "value": 2.0,
   "status": "EXISTING_CONFIG",
   "source": "Engine TQS gate 'cost at most 50% of credit' => credit / round-trip cost >= 2",
   "phase": 3
  },
  "ic_min_side_credit_share": {
   "value": null,
   "status": "UNDEFINED",
   "source": "s9: each side's credit >= a minimum share - share not defined (gap G12)",
   "phase": 3
  },
  "min_net_ev_to_max_loss": {
   "value": null,
   "status": "UNDEFINED",
   "source": "s9 Strategy 5 lists net EV / max loss as a floor without a value (gap G13); used for ranking",
   "phase": 3
  }
 },
 "profiles": {
  "CONSERVATIVE": {
   "rps_entry_floor": 41,
   "rps_iv_score_threshold": 30,
   "rps_tqs_threshold": 39
  },
  "NEUTRAL": {
   "rps_entry_floor": 38,
   "rps_iv_score_threshold": 25,
   "rps_tqs_threshold": 37
  },
  "AGGRESSIVE": {
   "rps_entry_floor": 35,
   "rps_iv_score_threshold": 20,
   "rps_tqs_threshold": 35
  },
  "_source": "risk_profile_presets.json (EXISTING_CONFIG). RPS floor is an existing gate retired at stage 2 (s7: RPS moves to a ranking input in RANGE)."
 },
 "exit_plan": {
  "_comment": "Handed to position management with an approved candidate. Not executed by this board.",
  "loss_limit_credit_multiple": {
   "value": 2.0,
   "test_values": [
    1.5,
    2.0,
    2.5
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s9 Figure 5 layer 2: spread value >= m x credit (test 1.5-2.5x)"
  },
  "profit_target_pct_max_profit": {
   "value": 0.6,
   "test_values": [
    0.5,
    0.6,
    0.7
   ],
   "status": "PROPOSED_TEST_VALUE",
   "source": "s9 layer 5: test 50-70% of max profit"
  },
  "time_exit": {
   "value": "close before final session when a short strike is within a buffer of spot",
   "status": "PROPOSAL_FIXED",
   "source": "s9 layer 4; buffer not defined (gap G14)"
  },
  "emergency_rule": {
   "value": "no fresh quotes for N bars while short strike within X -> flatten at first fresh quote",
   "status": "UNDEFINED",
   "source": "s9 layer 1: N and X not defined (gap G15)"
  }
 },
 "market": {
  "underlying_symbol": {
   "value": "NIFTY50",
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "IBKR symbol for the NIFTY 50 index on NSE; override with FINFLOCK_UNDERLYING if your IBKR contract search shows a different symbol"
  },
  "exchange": {
   "value": "NSE",
   "status": "EXISTING_CONFIG",
   "source": "NIFTY options and futures trade on NSE"
  },
  "currency": {
   "value": "INR",
   "status": "EXISTING_CONFIG",
   "source": "NSE contracts are INR-denominated"
  },
  "timezone": {
   "value": "Asia/Kolkata",
   "status": "EXISTING_CONFIG",
   "source": "exchange_timezone Asia/Kolkata"
  },
  "session_open": {
   "value": "09:15",
   "status": "EXISTING_CONFIG",
   "source": "session_open 09:15"
  },
  "session_close_before_2026_08_03": {
   "value": "15:30",
   "status": "EXISTING_CONFIG",
   "source": "Strategy-to-Index Mapping s2.8: close 15:30 before 3 Aug 2026"
  },
  "session_close_from_2026_08_03": {
   "value": "15:40",
   "status": "EXISTING_CONFIG",
   "source": "Strategy-to-Index Mapping s2.8: close moved to 15:40 from 3 Aug 2026"
  },
  "known_exchange_holidays": {
   "value": [
    "2026-11-10",
    "2026-11-24"
   ],
   "status": "EXISTING_CONFIG",
   "source": "Holidays confirmed in this project (10 Nov user-confirmed; 24 Nov in the mapping doc). Extend from the NSE circular; IBKR tradingHours overrides for the days it covers"
  },
  "daily_history": {
   "value": "2 Y",
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Enough daily bars for a 252-session volatility percentile and a 200-session trend filter"
  },
  "max_stale_daily_bar_sessions": {
   "value": 1,
   "status": "PROPOSAL_FIXED",
   "source": "Improvement Plan: daily anchor must be the previous session"
  }
 },
 "regime_engine": {
  "adx_period": {
   "value": 14,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Wilder's standard ADX period, same 14 as the existing daily_wilder_atr_period"
  },
  "adx_strong_trend": {
   "value": 25,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Wilder's convention: ADX >= 25 indicates a trending market"
  },
  "adx_no_trend": {
   "value": 18,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Below ~18-20 ADX the market is commonly read as non-trending; 18 leaves a 18-25 'weak trend' band"
  },
  "sma_fast": {
   "value": 20,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "About one trading month"
  },
  "sma_slow": {
   "value": 50,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "About one trading quarter"
  },
  "donchian_period": {
   "value": 20,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "20-session channel, the classic breakout window"
  },
  "volatility_percentile_window": {
   "value": 252,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "One year of sessions for the ATR% percentile"
  },
  "high_vol_percentile": {
   "value": 0.8,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Top quintile of the last year = high-volatility state"
  },
  "low_vol_percentile": {
   "value": 0.2,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Bottom quintile of the last year = low-volatility state"
  },
  "extreme_vol_percentile": {
   "value": 0.9,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Top decile with expanding ATR: volatility dominates direction, regime = HIGH_VOLATILITY"
  },
  "bollinger_period": {
   "value": 20,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Standard Bollinger window"
  },
  "squeeze_percentile": {
   "value": 0.2,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Band width in its bottom quintile = compression (possible breakout set-up)"
  },
  "efficiency_ratio_period": {
   "value": 10,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Kaufman efficiency ratio over two weeks: net move / path length"
  },
  "range_efficiency_max": {
   "value": 0.3,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Below 0.30 most of the path cancels out: range-like"
  },
  "rsi_period": {
   "value": 14,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Wilder's standard RSI period"
  },
  "min_history_sessions": {
   "value": 60,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "50-session SMA plus a margin for ADX warm-up; fewer bars -> UNCERTAIN"
  },
  "confirmation_evaluations": {
   "value": 2,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Hysteresis: a new regime must be seen on 2 consecutive evaluations before it replaces the confirmed one (avoids switching on noise)"
  },
  "min_confidence": {
   "value": 0.55,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Below 55% agreement among evidence the engine reports UNCERTAIN rather than a label"
  }
 },
 "capital": {
  "policy_capital_inr": {
   "value": 600000,
   "status": "EXISTING_CONFIG",
   "source": "Capital plan / mapping doc Phase 1: Rs 6 lakh funding. Budgets use min(live IBKR NLV, this cap)"
  },
  "max_loss_pct_nlv": {
   "value": 0.06,
   "status": "EXISTING_CONFIG",
   "source": "Capital plan: per-position max loss <= 6% of NLV"
  },
  "combined_max_loss_pct_nlv": {
   "value": 0.2,
   "status": "EXISTING_CONFIG",
   "source": "Capital plan: combined max loss <= 20% of NLV"
  },
  "one_sided_max_loss_pct_nlv": {
   "value": 0.18,
   "status": "EXISTING_CONFIG",
   "source": "Capital plan: one-sided max loss <= 18% of NLV"
  },
  "margin_use_max_pct_nlv": {
   "value": 0.4,
   "status": "EXISTING_CONFIG",
   "source": "Capital plan: margin <= 40% of NLV"
  },
  "max_positions": {
   "value": 3,
   "status": "EXISTING_CONFIG",
   "source": "Phase 1 policy: at most three positions"
  },
  "lots_per_position": {
   "value": 1,
   "status": "EXISTING_CONFIG",
   "source": "Phase 1 policy: one lot per position"
  },
  "defined_risk_only": {
   "value": true,
   "status": "EXISTING_CONFIG",
   "source": "Phase 1 policy: defined-risk only. Open-risk candidates (futures, cash-secured put) are evaluated but rejected at the risk stage while this is true"
  },
  "close_expiring_by": {
   "value": "15:00",
   "status": "EXISTING_CONFIG",
   "source": "Capital plan: expiring positions closed by 15:00 the session before expiry"
  },
  "daily_loss_limit_pct_nlv": {
   "value": 0.03,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Stop new entries after a day losing half of one maximum-loss position (6% / 2). Confirm with risk"
  }
 },
 "execution": {
  "mode": {
   "value": "DISABLED",
   "options": [
    "DISABLED",
    "PAPER",
    "LIVE"
   ],
   "status": "PROPOSAL_FIXED",
   "source": "Paper before live. Set FINFLOCK_EXECUTION_MODE; LIVE also needs FINFLOCK_ALLOW_LIVE and a recorded paper lifecycle verification"
  },
  "entry_cycle_minutes": {
   "value": 5,
   "status": "EXISTING_CONFIG",
   "source": "Strategy timeframe 5m"
  },
  "monitor_seconds": {
   "value": 60,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Open positions re-checked every minute between 5-minute evaluations"
  },
  "max_new_entries_per_cycle": {
   "value": 1,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "One new position per cycle so risk and margin are re-read from IBKR before the next one"
  },
  "order_timeout_seconds": {
   "value": 60,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Unfilled limit orders are cancelled after one minute and re-evaluated on fresh quotes rather than chased"
  },
  "limit_price_basis": {
   "value": "natural",
   "options": [
    "natural"
   ],
   "status": "PROPOSAL_FIXED",
   "source": "Limit at the executable (bid/ask) price used for net EV, so the order cannot fill worse than the evaluated economics"
  },
  "max_quote_age_at_submit_seconds": {
   "value": 15,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Quotes are re-read immediately before submission; anything older than 15 s is refused"
  },
  "max_spread_pct_at_submit": {
   "value": 0.05,
   "status": "PROPOSED_TEST_VALUE",
   "source": "Upper end of the 3-5% per-leg bid-ask test range"
  },
  "entry_window_end": {
   "value": "14:30",
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "No new option entries in the last hour; leaves time to manage before the close"
  }
 },
 "futures_costs": {
  "stt_sell_rate": {
   "value": 0.0005,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "STT on futures sell side 0.05% (Budget 2026 rate as understood). Confirm"
  },
  "exchange_txn_rate": {
   "value": 1.73e-05,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "NSE futures transaction charge 0.00173% as understood. Confirm"
  },
  "stamp_buy_rate": {
   "value": 2e-05,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Stamp duty 0.002% on futures buys as understood. Confirm"
  }
 },
 "equity_costs": {
  "stt_rate": {
   "value": 0.001,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Delivery equity STT 0.1% both sides as understood. Confirm"
  },
  "exchange_txn_rate": {
   "value": 2.97e-05,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "NSE cash transaction charge as understood. Confirm"
  },
  "stamp_buy_rate": {
   "value": 0.00015,
   "status": "IMPLEMENTATION_DEFAULT",
   "source": "Stamp duty 0.015% on delivery buys as understood. Confirm"
  }
 },
 "strategy_profiles": {
  "rps_auto_selector": {
   "value": "AGGRESSIVE",
   "status": "EXISTING_CONFIG",
   "source": "Test Instance (RPS Options Auto Selector) runs AGGRESSIVE"
  },
  "put_credit_spread": {
   "value": "AGGRESSIVE",
   "status": "EXISTING_CONFIG",
   "source": "Credit spreads ran on the Test Instance (AGGRESSIVE)"
  },
  "call_credit_spread": {
   "value": "AGGRESSIVE",
   "status": "EXISTING_CONFIG",
   "source": "As above"
  },
  "iron_condor": {
   "value": "CONSERVATIVE",
   "status": "EXISTING_CONFIG",
   "source": "Iron Condor Test runs CONSERVATIVE"
  }
 },
 "strategies": {
  "delta_put_credit_spread": {
   "short_delta": {
    "value": 0.3,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Short put chosen by live IBKR delta; 0.30 is the common delta-spread convention and keeps it distinct from the 0.20 fixed-delta spread"
   },
   "short_delta_tolerance": {
    "value": 0.05,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Accept a short strike only if its delta is within +/-0.05 of target; otherwise no trade"
   },
   "long_delta": {
    "value": 0.1,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Long wing chosen by delta too (width follows volatility instead of a fixed 100 points)"
   },
   "min_credit_to_width": {
    "value": 0.2,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Lower bound of the proposal's 20-30% credit test range"
   },
   "min_pop": {
    "value": 0.55,
    "status": "EXISTING_CONFIG",
    "source": "Engine minimum POP for credit spreads"
   }
  },
  "iron_butterfly": {
   "wing_multiple_of_expected_move": {
    "value": 1.0,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Wings one expected move from the ATM centre: protection where the market can typically reach"
   },
   "min_wing": {
    "value": 100,
    "status": "EXISTING_CONFIG",
    "source": "Existing minimum width (strike_width 100)"
   },
   "min_credit_to_width": {
    "value": 0.35,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "ATM butterflies collect a large share of the wing; below 35% the reward is under about half the risk"
   },
   "min_pop": {
    "value": 0.1,
    "status": "EXISTING_CONFIG",
    "source": "Engine TQS minimum POP for iron butterflies (10%)"
   },
   "profit_target_pct": {
    "value": 0.25,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Butterflies earn slowly and swing fast; 25% of max profit is the usual early-capture point"
   },
   "loss_limit_pct_max_loss": {
    "value": 0.5,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Close if half the maximum loss is reached"
   }
  },
  "calendar_call": {
   "min_front_back_iv_ratio": {
    "value": 1.0,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Sell the front only when it is at least as rich as the back month; otherwise the term structure works against the trade"
   },
   "min_pop": {
    "value": 0.35,
    "status": "EXISTING_CONFIG",
    "source": "Engine TQS minimum POP for calendars (35%)"
   },
   "profit_target_pct_debit": {
    "value": 0.3,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Calendars peak near the front expiry; take 30% of the debit as profit"
   },
   "loss_limit_pct_debit": {
    "value": 0.5,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Close if half the debit is lost"
   },
   "min_front_dte": {
    "value": 2,
    "status": "PROPOSED_TEST_VALUE",
    "source": "Spread minimum DTE (2-3)"
   }
  },
  "long_atm_straddle": {
   "max_iv_to_rv": {
    "value": 1.1,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Only buy movement when options are not rich: ATM IV at most 10% above realised volatility"
   },
   "min_dte": {
    "value": 3,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Avoid buying options in their final days, where time decay is fastest"
   },
   "max_dte": {
    "value": 12,
    "status": "PROPOSED_TEST_VALUE",
    "source": "Proposal max DTE cap (10-14)"
   },
   "profit_target_pct_debit": {
    "value": 0.5,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Take profit when the straddle is worth 1.5x what was paid"
   },
   "loss_limit_pct_debit": {
    "value": 0.4,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Close if 40% of the premium is lost (move did not come)"
   },
   "exit_sessions_before_expiry": {
    "value": 2,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Exit two sessions before expiry, before time decay accelerates"
   }
  },
  "cash_secured_put": {
   "short_delta": {
    "value": 0.2,
    "status": "EXISTING_CONFIG",
    "source": "target_delta -0.20"
   },
   "min_pop": {
    "value": 0.55,
    "status": "EXISTING_CONFIG",
    "source": "Engine minimum POP for short premium (credit spread floor)"
   },
   "profit_target_pct": {
    "value": 0.6,
    "status": "PROPOSED_TEST_VALUE",
    "source": "Proposal profit target 50-70%"
   },
   "loss_limit_credit_multiple": {
    "value": 2.0,
    "status": "PROPOSED_TEST_VALUE",
    "source": "Proposal loss limit 1.5-2.5x credit"
   }
  },
  "donchian_breakout": {
   "entry_period": {
    "value": 20,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Classic 20-session breakout channel"
   },
   "exit_period": {
    "value": 10,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Exit on a 10-session opposite channel (Turtle convention)"
   },
   "confirm_close_buffer_atr": {
    "value": 0.25,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Close must clear the channel by a quarter ATR, filtering one-tick false breaks"
   },
   "stop_atr": {
    "value": 2.0,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "2 ATR protective stop (Turtle 2N)"
   },
   "require_adx_rising": {
    "value": true,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Breakouts with rising ADX are less likely to be false"
   }
  },
  "sma_crossover": {
   "fast": {
    "value": 20,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "About one month"
   },
   "slow": {
    "value": 50,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "About one quarter"
   },
   "trend_filter": {
    "value": 200,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Trade only in the direction of the 200-session trend"
   },
   "confirm_bars": {
    "value": 2,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Cross must hold for two closes (whipsaw control)"
   },
   "min_separation_atr": {
    "value": 0.25,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Averages must separate by a quarter ATR; tiny crosses are noise"
   },
   "cooldown_sessions": {
    "value": 5,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "No re-entry for a week after an exit"
   },
   "stop_atr": {
    "value": 2.5,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Wider stop for a slower trend system"
   }
  },
  "rsi_mean_reversion": {
   "period": {
    "value": 14,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Wilder RSI(14)"
   },
   "oversold": {
    "value": 30,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Standard RSI oversold level"
   },
   "overbought": {
    "value": 70,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Standard RSI overbought level"
   },
   "trend_filter": {
    "value": 200,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Buy dips only above the 200-session average, sell rallies only below it"
   },
   "exit_rsi": {
    "value": 50,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Exit when RSI returns to neutral"
   },
   "time_stop_sessions": {
    "value": 5,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "A reversion that has not happened in a week is not happening"
   },
   "stop_atr": {
    "value": 2.0,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "2 ATR protective stop"
   }
  },
  "vol_target_momentum": {
   "lookback": {
    "value": 126,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Six months of momentum (mapping doc: 6-12 months)"
   },
   "skip": {
    "value": 21,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Skip the latest month (standard 12-1 style momentum)"
   },
   "target_vol": {
    "value": 0.15,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "15% annualised volatility target"
   },
   "vol_window": {
    "value": 20,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "One month of daily returns for the volatility estimate"
   },
   "max_leverage": {
    "value": 1.0,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Exposure never above account capital"
   },
   "stop_atr": {
    "value": 3.0,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Catastrophe stop for a slow trend position"
   }
  },
  "fixed_weight_rebalance": {
   "target_weights": {
    "value": {},
    "status": "UNDEFINED",
    "source": "No target portfolio has been specified. Set {\"SYMBOL\": weight} (weights sum to 1, NSE cash symbols) to enable"
   },
   "drift_band": {
    "value": 0.05,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Rebalance when any weight drifts 5 percentage points from target"
   },
   "min_trade_value_inr": {
    "value": 10000,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Skip trades so small that fixed costs dominate"
   },
   "max_single_weight": {
    "value": 0.4,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Concentration cap per holding"
   },
   "capital_fraction": {
    "value": 1.0,
    "status": "IMPLEMENTATION_DEFAULT",
    "source": "Share of account value allocated to the rebalanced portfolio"
   }
  }
 }
}""")


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/checks.py
####################################################################################################
"""Builds CheckResult records with mode, source and value status taken from the registry,
so every condition shown on the board is traceable to one registry entry."""


def compare(observed: Optional[float], threshold: Optional[float], comparator: str) -> CheckStatus:
    """Explicit comparison. Missing observed -> UNAVAILABLE; missing threshold -> NOT_CONFIGURED.
    Neither is ever converted into a PASS."""
    if threshold is None:
        return CheckStatus.NOT_CONFIGURED
    if observed is None:
        return CheckStatus.UNAVAILABLE
    ok = {">=": observed >= threshold, "<=": observed <= threshold, ">": observed > threshold,
          "<": observed < threshold, "==": observed == threshold}[comparator]
    return CheckStatus.PASS if ok else CheckStatus.FAIL


def make(cfg: Config, path: Optional[str], rule_id: str, label: str, group: str, observed: Any,
         threshold: Any, comparator: str, status: CheckStatus, detail: str = "",
         mode: Optional[RuleMode] = None) -> CheckResult:
    if path is None:
        source, vstatus, m = "Derived from inputs", "DERIVED", mode or RuleMode.INFO
    else:
        p = cfg.param(path)
        source, vstatus = p.source, p.status
        m = mode or cfg.mode(path)
    if status == CheckStatus.NOT_CONFIGURED and m == RuleMode.ENFORCED:
        # An undefined threshold cannot gate; it is surfaced as a gap instead of passing silently.
        m = RuleMode.SHADOW
        detail = (detail + " " if detail else "") + "Threshold undefined in proposal: shown as a gap, not counted as a pass."
    return CheckResult(rule_id=rule_id, label=label, group=group, observed=observed, threshold=threshold,
                       comparator=comparator, status=status, mode=m, source=source, value_status=vstatus,
                       detail=detail)


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/validation.py
####################################################################################################
"""Module 2 - Data validation and freshness.

Purpose : decide whether the inputs a decision needs are present, current and executable.
Inputs  : MarketSnapshot, Config, Leg records (per candidate).
Logic   : spot age <= max_spot_age; band anchor date == previous trading session;
          ATR as-of == previous trading session; event calendar present and current;
          per leg: two-sided executable quote, quote age <= max_quote_age, bid-ask <= limit.
Outputs : [CheckResult] per market and per leg; calendar helpers (previous session, trading DTE).
Depends : config, checks, models.
Errors  : missing input -> UNAVAILABLE (blocks as AWAITING_CONFIRMATION when the rule is
          enforced); stale input -> FAIL. Nothing missing is treated as fresh.
"""


def previous_trading_session(trading_days: list, today: date) -> Optional[date]:
    prior = [d for d in trading_days if d < today]
    return max(prior) if prior else None


def trading_dte(trading_days: list, today: date, expiry: date) -> Optional[int]:
    """Trading sessions after today up to and including expiry (expiry must be a trading day)."""
    if expiry not in trading_days:
        return None
    return sum(1 for d in trading_days if today < d <= expiry)


def market_checks(snap: MarketSnapshot, cfg: Config) -> list:
    out = []
    today = snap.as_of.date()
    # Spot freshness
    age = (snap.as_of - snap.spot_ts).total_seconds() if (snap.spot_ts and snap.spot is not None) else None
    lim = cfg.value("data.max_spot_age_seconds")
    out.append(make(cfg, "data.max_spot_age_seconds", "D1", "Spot price is fresh", "data",
                    None if age is None else round(age), lim, "<=", compare(age, lim, "<="),
                    "Spot timestamp missing" if age is None else ""))
    # Daily anchor = previous trading session
    prev = previous_trading_session(snap.trading_days, today)
    if snap.anchor_date is None or prev is None:
        st = CheckStatus.UNAVAILABLE
    else:
        st = CheckStatus.PASS if snap.anchor_date == prev else CheckStatus.FAIL
    out.append(make(cfg, "data.require_anchor_previous_session", "D2", "Band anchor is the previous session close",
                    "data", snap.anchor_date, prev, "==", st,
                    f"Band centre {snap.anchor_close} (anchor {snap.anchor_date}); previous session {prev}"))
    # ATR as-of = previous trading session
    if snap.atr is None or snap.atr_asof is None or prev is None:
        st = CheckStatus.UNAVAILABLE
    else:
        st = CheckStatus.PASS if snap.atr_asof == prev else CheckStatus.FAIL
    out.append(make(cfg, "data.require_atr_previous_session", "D3", "ATR includes the previous session",
                    "data", snap.atr_asof, prev, "==", st, f"ATR {snap.atr}"))
    # Event calendar availability
    if snap.events is None or snap.events_asof is None:
        st, obs = CheckStatus.UNAVAILABLE, None
    else:
        st, obs = (CheckStatus.PASS if snap.events_asof >= today else CheckStatus.FAIL), snap.events_asof
    out.append(make(cfg, "data.require_event_calendar", "D4", "Event calendar loaded for today", "data",
                    obs, today, ">=", st))
    return out


def leg_checks(leg: Leg, cfg: Config, label_prefix: str) -> list:
    out = []
    executable = leg.bid is not None and leg.ask is not None and leg.bid > 0 and leg.ask >= leg.bid
    out.append(make(cfg, "data.max_quote_age_seconds", "D5a", f"{label_prefix}: two-sided executable quote",
                    "data", f"bid {leg.bid} / ask {leg.ask}", "bid > 0 and ask >= bid", "is",
                    CheckStatus.PASS if executable else CheckStatus.UNAVAILABLE,
                    "" if executable else "Missing or invalid quote: candidate cannot be priced"))
    lim = cfg.value("data.max_quote_age_seconds")
    out.append(make(cfg, "data.max_quote_age_seconds", "D5b", f"{label_prefix}: quote age", "data",
                    None if leg.quote_age_s is None else round(leg.quote_age_s), lim, "<=",
                    compare(leg.quote_age_s, lim, "<=")))
    pct = None
    if executable:
        mid = (leg.bid + leg.ask) / 2
        pct = (leg.ask - leg.bid) / mid if mid > 0 else None
    lim2 = cfg.value("data.max_bid_ask_pct_of_mid")
    out.append(make(cfg, "data.max_bid_ask_pct_of_mid", "D6", f"{label_prefix}: bid-ask as share of mid", "data",
                    None if pct is None else round(pct, 4), lim2, "<=", compare(pct, lim2, "<=")))
    return out


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/regime.py
####################################################################################################
"""Module 1 - Market-regime classification (Improvement Plan Section 7, Figure 3).

Purpose : classify the market before any structure is considered.
Inputs  : MarketSnapshot (spot, session open/high/low, completed daily closes, ATR,
          anchor close, IV score, realised vol, IV change, event calendar), Config.
Logic   : Q1 shock/event  : |open - previous close| > shock_range_atr x ATR, or
                            (high - low) > shock_range_atr x ATR, or a scheduled event today
                            -> EXPANSION (no new trade). IV jump: threshold undefined (G3).
          Q2 premium      : IV/RV threshold undefined (G4) -> displayed, cannot assign
                            LOW_PREMIUM; IV score is checked per instance profile and
                            credit-vs-cost per candidate (eligibility / economics modules).
          Q3 direction    : two-session move = spot - close two sessions back, in ATR units.
                            >= +T -> UP_TREND, <= -T -> DOWN_TREND, else RANGE (T = trend
                            threshold, proposal test range 1.0-1.5).
          Missing spot/ATR/closes/calendar -> UNCLASSIFIED (never treated as RANGE).
Outputs : dict with regime, node results, supporting inputs, permitted structures,
          decision-time check.
Depends : config, checks, models.
"""


def _atr_units(move, atr):
    return None if move is None or not atr else move / atr


def decision_time_check(now: datetime, cfg: Config):
    times = cfg.value("regime.decision_times")
    hhmm = now.strftime("%H:%M")
    nxt = next((t for t in times if t > hhmm), None)
    st = CheckStatus.PASS if hhmm in times else CheckStatus.FAIL
    return make(cfg, "regime.decision_times", "R0", "Evaluation at a fixed decision time", "regime",
                hhmm, times, "in", st,
                "" if st == CheckStatus.PASS else f"Next decision time {nxt or 'tomorrow 09:45'}")


def legacy_classify(snap: MarketSnapshot, cfg: Config) -> dict:
    atr, spot = snap.atr, snap.spot
    closes = [c for c in snap.daily_closes if c[1] is not None]
    prev_close = closes[-1][1] if len(closes) >= 1 else None
    close_2 = closes[-2][1] if len(closes) >= 2 else None
    close_3 = closes[-3][1] if len(closes) >= 3 else None
    shock_k = cfg.value("regime.shock_range_atr")
    trend_t = cfg.value("regime.trend_threshold_atr_2s")

    gap = abs(snap.session_open - prev_close) if (snap.session_open is not None and prev_close is not None) else None
    day_range = (snap.session_high - snap.session_low) if (snap.session_high is not None and snap.session_low is not None) else None
    shock_lim = shock_k * atr if atr else None
    events_today = None if snap.events is None else [e for e in snap.events if e.event_date == snap.as_of.date()]

    q1 = [
        make(cfg, "regime.shock_range_atr", "R1a", "Opening gap vs previous close", "regime",
             None if gap is None else round(gap, 2), None if shock_lim is None else round(shock_lim, 2), "<=",
             compare(gap, shock_lim, "<="), f"{shock_k} x ATR"),
        make(cfg, "regime.shock_range_atr", "R1b", "Session range so far", "regime",
             None if day_range is None else round(day_range, 2), None if shock_lim is None else round(shock_lim, 2),
             "<=", compare(day_range, shock_lim, "<="), f"{shock_k} x ATR"),
        make(cfg, "data.require_event_calendar", "R1c", "No scheduled event today", "regime",
             None if events_today is None else [e.name for e in events_today], "none", "==",
             CheckStatus.UNAVAILABLE if events_today is None else
             (CheckStatus.PASS if not events_today else CheckStatus.FAIL)),
        make(cfg, "regime.iv_jump_threshold", "R1d", "IV jump", "regime", snap.iv_change_pct,
             cfg.value("regime.iv_jump_threshold"), "<=", compare(snap.iv_change_pct, cfg.value("regime.iv_jump_threshold"), "<=")),
    ]
    iv_rv = (snap.atm_iv_by_expiry and snap.realised_vol and
             (sorted(snap.atm_iv_by_expiry.items())[0][1] / snap.realised_vol)) or None
    q2 = [
        make(cfg, "regime.iv_rv_min_ratio", "R2a", "Front-expiry ATM IV / realised vol", "regime",
             None if iv_rv is None else round(iv_rv, 3), cfg.value("regime.iv_rv_min_ratio"), ">=",
             compare(iv_rv, cfg.value("regime.iv_rv_min_ratio"), ">=")),
    ]
    move2 = (spot - close_2) if (spot is not None and close_2 is not None) else None
    m2 = _atr_units(move2, atr)
    q3 = [
        make(cfg, "regime.trend_threshold_atr_2s", "R3a", "Two-session move (ATR units)", "regime",
             None if m2 is None else round(m2, 3), trend_t, "|x| <",
             CheckStatus.UNAVAILABLE if m2 is None else (CheckStatus.PASS if abs(m2) < trend_t else CheckStatus.FAIL),
             "PASS = balanced; FAIL = trending (direction sets the regime)"),
    ]

    band = None
    if snap.anchor_close is not None and atr:
        h = snap.atr_multiplier * atr
        band = {"low": round(snap.anchor_close - h, 2), "high": round(snap.anchor_close + h, 2),
                "anchor_close": snap.anchor_close, "anchor_date": snap.anchor_date}
    band_pos = None
    if band and spot is not None:
        band_pos = "ABOVE" if spot > band["high"] else "BELOW" if spot < band["low"] else "INSIDE"

    supporting = {
        "spot": spot, "previous_close": prev_close, "atr": atr, "atr_asof": snap.atr_asof,
        "move_today_atr": None if (spot is None or prev_close is None or not atr) else round((spot - prev_close) / atr, 3),
        "move_prev_session_atr": None if (prev_close is None or close_2 is None or not atr) else round((prev_close - close_2) / atr, 3),
        "move_two_session_atr": None if m2 is None else round(m2, 3),
        "move_three_session_atr": None if (spot is None or close_3 is None or not atr) else round((spot - close_3) / atr, 3),
        "band": band, "spot_vs_band": band_pos, "rps": snap.rps, "iv_score": snap.iv_score,
        "iv_rv_ratio": None if iv_rv is None else round(iv_rv, 3), "iv_change_pct": snap.iv_change_pct,
        "events_today": None if events_today is None else [e.name for e in events_today],
        "upcoming_events": None if snap.events is None else
        [{"date": e.event_date, "name": e.name, "impact": e.impact} for e in snap.events if e.event_date >= snap.as_of.date()],
    }

    # --- classification (explicit order of Figure 3) ---
    required_missing = [n for n, v in (("spot", spot), ("ATR", atr), ("close two sessions back", close_2),
                                       ("event calendar", snap.events)) if v is None]
    reason = []
    if required_missing:
        regime = Regime.UNCLASSIFIED
        reason.append("Required input missing: " + ", ".join(required_missing))
    elif any(c.status == CheckStatus.FAIL for c in q1[:3]):
        regime = Regime.EXPANSION
        reason.append("Q1 shock/event condition met: " + "; ".join(c.label for c in q1[:3] if c.status == CheckStatus.FAIL))
    elif m2 >= trend_t:
        regime = Regime.UP_TREND
        reason.append(f"Two-session move {m2:+.2f} ATR >= +{trend_t}")
    elif m2 <= -trend_t:
        regime = Regime.DOWN_TREND
        reason.append(f"Two-session move {m2:+.2f} ATR <= -{trend_t}")
    else:
        regime = Regime.RANGE
        reason.append(f"Two-session move {m2:+.2f} ATR within +/-{trend_t}")
    if regime not in (Regime.UNCLASSIFIED, Regime.EXPANSION):
        reason.append("Q2 premium test not evaluable at market level (IV/RV threshold undefined, gap G4); "
                      "IV score checked per instance, credit vs cost per candidate")

    wl = cfg.value("regime.regime_whitelist")
    permitted = wl.get(regime.value, []) if regime != Regime.UNCLASSIFIED else []
    return {
        "regime": regime.value,
        "reason": reason,
        "nodes": {"Q1_shock_event": [c.to_dict() for c in q1], "Q2_premium": [c.to_dict() for c in q2],
                  "Q3_direction": [c.to_dict() for c in q3]},
        "supporting": supporting,
        "permitted_structures": permitted,
        "whitelist_mode": cfg.mode("regime.regime_whitelist").value,
        "decision_time": decision_time_check(snap.as_of, cfg).to_dict(),
        "provenance": snap.provenance,
    }


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/eligibility.py
####################################################################################################
"""Module 3 - Strategy (structure) eligibility.

Purpose : decide, per structure, whether candidates may be generated and why.
Inputs  : regime result (module 1), market checks (module 2), InstanceStatus for the
          instance the structure is routed to, MarketSnapshot, Config.
Logic   : (a) market data checks D1-D4; (b) instance state: no pending order, monitoring
          active, family not already open, concurrent-position limit, loss-exit cooldown;
          (c) existing profile gates (RPS floor - retired at stage 2; IV score threshold);
          (d) regime alignment with the Figure 3 whitelist; RANGE fallback for spreads is
          undefined (G5) -> AWAITING; (e) fixed decision time.
          Status: any ENFORCED FAIL -> REJECTED; else any ENFORCED UNAVAILABLE ->
          AWAITING_CONFIRMATION; else ELIGIBLE. Run mode SHADOW shows ELIGIBLE as SHADOW.
Outputs : {structure: {status, display_state, instance, checks[], shadow_flags[]}}.
Depends : config, checks, models, validation, regime.
"""


FAMILY = {Structure.IRON_CONDOR.value: "IRON_CONDOR", Structure.CALL_CREDIT_SPREAD.value: "CREDIT_SPREAD",
          Structure.PUT_CREDIT_SPREAD.value: "CREDIT_SPREAD"}


def status_from_checks(checks: list) -> DecisionStatus:
    if any(c.blocks for c in checks):
        return DecisionStatus.REJECTED
    if any(c.awaits for c in checks):
        return DecisionStatus.AWAITING_CONFIRMATION
    return DecisionStatus.ELIGIBLE


def display_state(status: DecisionStatus, run_mode: str) -> str:
    if status in (DecisionStatus.ELIGIBLE, DecisionStatus.SELECTED) and run_mode == "SHADOW":
        return "SHADOW"
    return status.value


def profile_checks(snap: MarketSnapshot, inst, cfg: Config) -> list:
    prof = cfg.profile(inst.profile)
    src = f"risk_profile_presets.json ({inst.profile})"
    rps_mode = RuleMode.ENFORCED if cfg.rollout_stage < 2 else RuleMode.RETIRED
    out = []
    rps_floor = prof["rps_entry_floor"]
    st = CheckStatus.UNAVAILABLE if snap.rps is None else (CheckStatus.PASS if snap.rps >= rps_floor else CheckStatus.FAIL)
    out.append(CheckResult("P1", "RPS >= profile entry floor", "profile", snap.rps, rps_floor, ">=", st, rps_mode,
                           src + "; s7 moves RPS to a ranking input from stage 2", "EXISTING_CONFIG",
                           "Existing gate retired at stage 2" if rps_mode == RuleMode.RETIRED else ""))
    iv_thr = prof["rps_iv_score_threshold"]
    st = CheckStatus.UNAVAILABLE if snap.iv_score is None else (CheckStatus.PASS if snap.iv_score >= iv_thr else CheckStatus.FAIL)
    out.append(CheckResult("P2", "IV score >= profile threshold (Q2 premium input)", "profile", snap.iv_score, iv_thr,
                           ">=", st, RuleMode.ENFORCED, src, "EXISTING_CONFIG",
                           "Never binding in observed data; proposal: drop or raise to 35/45/55 (calibratable)"))
    return out


def state_checks(snap: MarketSnapshot, inst, structure: str, cfg: Config) -> list:
    out = []
    # Improvement Plan Figure 6: only FLAT may evaluate; a pending order locks selection.
    pending = inst.state in (InstanceState.PENDING_ENTRY, InstanceState.PENDING_EXIT, InstanceState.SIGNAL)
    if pending:
        why = "Pending-order lock: selection is frozen until the order resolves"
    elif inst.state == InstanceState.OPEN:
        why = "Position open: state machine allows evaluation only when FLAT"
    else:
        why = ""
    out.append(make(cfg, "state.block_when_pending", "S1", "Instance is FLAT (no pending order, no open position)",
                    "state", f"{inst.state.value}" + (f" ({inst.pending_order_ref})" if inst.pending_order_ref else ""),
                    "FLAT", "==", CheckStatus.PASS if inst.state == InstanceState.FLAT else CheckStatus.FAIL, why))
    out.append(make(cfg, "state.require_monitoring_active", "S5", "Position monitoring active", "state",
                    inst.monitoring_active, True, "==",
                    CheckStatus.PASS if inst.monitoring_active else CheckStatus.FAIL))
    fam = FAMILY[structure]
    same = [p for p in inst.open_positions if FAMILY.get(p.structure) == fam]
    lim = cfg.value("state.max_positions_per_family")
    out.append(make(cfg, "state.max_positions_per_family", "S2", f"Open positions in family {fam}", "state",
                    len(same), lim, "<", CheckStatus.PASS if len(same) < lim else CheckStatus.FAIL,
                    "; ".join(f"{p.structure} {p.expiry} shorts {p.short_strikes}" for p in same)))
    limc = cfg.value("state.max_concurrent_positions")
    out.append(make(cfg, "state.max_concurrent_positions", "S3", "Concurrent open positions", "state",
                    len(inst.open_positions), limc, "<",
                    CheckStatus.PASS if len(inst.open_positions) < limc else CheckStatus.FAIL))
    cd = cfg.value("state.loss_exit_cooldown_minutes")
    if inst.last_loss_exit_ts is None:
        st, obs = CheckStatus.PASS, "no loss exit recorded"
    else:
        mins = (snap.as_of - inst.last_loss_exit_ts).total_seconds() / 60
        st, obs = (CheckStatus.PASS if mins >= cd else CheckStatus.FAIL), round(mins, 1)
    out.append(make(cfg, "state.loss_exit_cooldown_minutes", "S4", "Minutes since last loss exit", "state",
                    obs, cd, ">=", st))
    return out


def regime_alignment(regime: dict, structure: str, cfg: Config) -> list:
    r = regime["regime"]
    path = "regime.regime_whitelist"
    if r == Regime.UNCLASSIFIED.value:
        return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r, "classified regime", "is",
                     CheckStatus.UNAVAILABLE, "; ".join(regime["reason"]))]
    if structure in regime["permitted_structures"]:
        return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r,
                     regime["permitted_structures"], "contains", CheckStatus.PASS)]
    if r == Regime.RANGE.value and structure != Structure.IRON_CONDOR.value:
        return [make(cfg, "regime.range_spread_fallback", "RA2", "RANGE: spread only if one condor side's premium is inadequate",
                     "regime", r, "adequacy threshold undefined (G5)", "is", CheckStatus.UNAVAILABLE,
                     "Proposal allows either spread in RANGE as a fallback but does not define 'inadequate'",
                     mode=cfg.mode("regime.regime_whitelist"))]
    return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r, regime["permitted_structures"],
                 "contains", CheckStatus.FAIL, f"{structure} is not permitted in {r}")]


def evaluate_structures(snap: MarketSnapshot, regime: dict, market_checks: list, instances: list,
                        cfg: Config) -> dict:
    route = {s: inst for inst in instances for s in inst.structures}
    out = {}
    dt_check = decision_time_check(snap.as_of, cfg)
    for s in (Structure.IRON_CONDOR.value, Structure.PUT_CREDIT_SPREAD.value, Structure.CALL_CREDIT_SPREAD.value):
        inst = route.get(s)
        if inst is None:
            out[s] = {"structure": s, "status": DecisionStatus.REJECTED.value, "display_state": "REJECTED",
                      "instance_id": None, "checks": [], "reason": "No instance routes this structure"}
            continue
        checks = list(market_checks) + state_checks(snap, inst, s, cfg) + profile_checks(snap, inst, cfg) \
            + regime_alignment(regime, s, cfg) + [dt_check]
        st = status_from_checks(checks)
        out[s] = {
            "structure": s, "instance_id": inst.instance_id, "instance_name": inst.name, "profile": inst.profile,
            "instance_state": inst.state.value, "status": st.value, "display_state": display_state(st, cfg.run_mode),
            "checks": [c.to_dict() for c in checks],
            "blocking": [c.label for c in checks if c.blocks],
            "awaiting": [c.label for c in checks if c.awaits],
            "shadow_flags": [c.label for c in checks if c.shadow_fail],
            "_check_objs": checks,
        }
    return out


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/costs.py
####################################################################################################
"""Module 6 - Transaction costs and net expected value.

Purpose : price the candidate at executable prices, charge realistic per-leg costs and
          compute the economics the proposal makes decisive (Strategy 5).
Inputs  : legs with bid/ask, lot size, cost-model parameters (Config), expected settlement
          loss from module 5.
Logic   : credit_exec   = sum(sell legs at bid) - sum(buy legs at ask)       [per unit]
          credit_mid    = same at mids; slippage_vs_mid = (mid - exec) x lot
          per fill (per_leg_statutory): brokerage + STT (sell premium) + exchange txn +
              SEBI + stamp (buy) + GST x (brokerage + exchange + SEBI)
          per fill (observed_flat): observed average commission per fill
          round trip    = entry fills + exit fills (exit priced at entry premiums -
                          ESTIMATED; exit prices are unknown at selection time)
          max_loss      = (widest wing - credit_exec) x lot
          net_ev        = (credit_exec - E[settlement loss]) x lot - round-trip cost
          ratios        = credit/width, credit/max loss, credit/round-trip cost, net EV/max loss
Outputs : dict of metrics plus per-fill cost breakdown.
Depends : config.
Errors  : any leg without an executable quote -> None (caller reports UNAVAILABLE).
"""


def fill_cost(premium: float, side: str, qty: int, cfg: Config) -> dict:
    model = cfg.value("economics.cost_model")
    if model == "observed_flat":
        return {"total": cfg.value("economics.observed_cost_per_fill"), "model": model}
    turnover = premium * qty
    brokerage = cfg.value("economics.brokerage_per_order")
    stt = cfg.value("economics.stt_sell_premium_rate") * turnover if side == "SELL" else 0.0
    exch = cfg.value("economics.exchange_txn_rate") * turnover
    sebi = cfg.value("economics.sebi_fee_rate") * turnover
    stamp = cfg.value("economics.stamp_duty_buy_rate") * turnover if side == "BUY" else 0.0
    gst = cfg.value("economics.gst_rate") * (brokerage + exch + sebi)
    total = brokerage + stt + exch + sebi + stamp + gst
    return {"total": total, "model": model, "brokerage": brokerage, "stt": stt, "exchange": exch,
            "sebi": sebi, "stamp": stamp, "gst": gst}


def price_and_costs(legs: list, lot: int, cfg: Config) -> Optional[dict]:
    if any(l.bid is None or l.ask is None or l.bid <= 0 or l.ask < l.bid for l in legs):
        return None
    credit_exec = sum(l.bid if l.side == "SELL" else -l.ask for l in legs)
    credit_mid = sum(((l.bid + l.ask) / 2) * (1 if l.side == "SELL" else -1) for l in legs)
    fills = []
    for l in legs:
        px = l.bid if l.side == "SELL" else l.ask
        fills.append({"stage": "entry", "leg": f"{l.side} {int(l.strike)}{l.right}", **fill_cost(px, l.side, lot, cfg)})
    if cfg.value("economics.include_exit_costs"):
        for l in legs:
            exit_side = "BUY" if l.side == "SELL" else "SELL"
            px = l.bid if l.side == "SELL" else l.ask
            fills.append({"stage": "exit (estimated at entry premium)", "leg": f"{exit_side} {int(l.strike)}{l.right}",
                          **fill_cost(px, exit_side, lot, cfg)})
    rt = sum(f["total"] for f in fills)
    return {"credit_exec": credit_exec, "credit_mid": credit_mid,
            "slippage_vs_mid_inr": (credit_mid - credit_exec) * lot, "round_trip_cost": rt,
            "fills": fills, "n_fills": len(fills)}


def economics(credit_exec: float, width: float, expected_loss_per_unit: Optional[float], lot: int,
              round_trip_cost: float) -> dict:
    max_loss = (width - credit_exec) * lot
    credit_inr = credit_exec * lot
    net_ev = None if expected_loss_per_unit is None else (credit_exec - expected_loss_per_unit) * lot - round_trip_cost
    return {
        "credit_inr": credit_inr,
        "max_loss_inr": max_loss,
        "credit_to_width": credit_exec / width if width else None,
        "credit_to_max_loss": credit_inr / max_loss if max_loss > 0 else None,
        "credit_to_cost": credit_inr / round_trip_cost if round_trip_cost > 0 else None,
        "gross_ev_inr": None if expected_loss_per_unit is None else (credit_exec - expected_loss_per_unit) * lot,
        "net_ev_inr": net_ev,
        "net_ev_to_max_loss": (net_ev / max_loss) if (net_ev is not None and max_loss > 0) else None,
    }


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/risk.py
####################################################################################################
"""Module 5 - Risk and probability calculations.

Purpose : explicit, reproducible probability and payoff numbers for a candidate.
Inputs  : spot, strikes, time to expiry (years, calendar), trading DTE, volatility
          (ATM IV of the expiry - volatility_source, gap G8), r, q, simulation settings.
Logic   : * Black-Scholes delta (strike selection by target delta).
          * Settlement distribution: lognormal, forward drift r - q, integrated on a fixed
            4,001-point standard-normal grid (z in [-8, 8]).
          * POP (gross)    = P(credit - settlement loss > 0).
          * POP (net)      = P(credit x lot - loss x lot - round-trip cost > 0).
          * Expected loss  = E[settlement loss], used by the economics module for EV.
          * Breach         = per-side and either-side probability, measure 'touch' (path,
            Monte Carlo, one step per 5-minute bar, fixed seed) or 'itm_expiry' (analytic).
Outputs : dicts of floats; every function returns None when a required input is missing.
Depends : numpy, math.
"""


_Z = np.linspace(-8.0, 8.0, 4001)
_W = np.exp(-0.5 * _Z ** 2) / math.sqrt(2 * math.pi) * (_Z[1] - _Z[0])


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_delta(S: float, K: float, T: float, sigma: float, r: float, q: float, right: str) -> Optional[float]:
    if min(S, K, T, sigma) <= 0:
        return None
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return math.exp(-q * T) * (norm_cdf(d1) if right == "C" else norm_cdf(d1) - 1.0)


def settlement_grid(S: float, T: float, sigma: float, r: float, q: float):
    F = S * math.exp((r - q) * T)
    ST = F * np.exp(-0.5 * sigma ** 2 * T + sigma * math.sqrt(T) * _Z)
    return ST, _W


def loss_at_settlement(ST: np.ndarray, legs: list) -> np.ndarray:
    """Per-unit amount owed at expiry by the short-premium structure (>= 0).
    legs: [(right, strike, side)] with side SELL / BUY."""
    owed = np.zeros_like(ST)
    for right, K, side in legs:
        intrinsic = np.maximum(ST - K, 0.0) if right == "C" else np.maximum(K - ST, 0.0)
        owed += intrinsic if side == "SELL" else -intrinsic
    return np.maximum(owed, 0.0)


def payoff_stats(S, T, sigma, r, q, legs, credit_per_unit, lot, round_trip_cost) -> Optional[dict]:
    if None in (S, T, sigma, credit_per_unit) or T <= 0 or sigma <= 0:
        return None
    ST, W = settlement_grid(S, T, sigma, r, q)
    loss = loss_at_settlement(ST, legs)
    expected_loss = float(np.sum(W * loss))
    pop_gross = float(np.sum(W[(credit_per_unit - loss) > 0]))
    pnl_net = (credit_per_unit - loss) * lot - round_trip_cost
    pop_net = float(np.sum(W[pnl_net > 0]))
    return {"expected_loss_per_unit": expected_loss, "pop": pop_gross, "pop_net_of_cost": pop_net,
            "prob_max_loss": float(np.sum(W[loss >= loss.max() - 1e-9])) if loss.max() > 0 else 0.0}


def _seed(base: int, *parts) -> int:
    h = hashlib.sha256(("|".join(map(str, (base,) + parts))).encode()).hexdigest()
    return int(h[:8], 16)


@functools.lru_cache(maxsize=512)
def breach_probabilities(S, T, trading_dte, sigma, r, q, short_call: Optional[float], short_put: Optional[float],
                         measure: str, paths: int, steps_per_day: int, seed: int) -> Optional[dict]:
    """Probability that the short strike(s) are breached before/at expiry.
    touch      : any monitored price at or beyond the strike (path measure, MC).
    itm_expiry : settlement beyond the strike (analytic lognormal)."""
    if None in (S, T, sigma) or T <= 0 or sigma <= 0 or (short_call is None and short_put is None):
        return None
    mu = (r - q - 0.5 * sigma ** 2)
    if measure == "itm_expiry":
        sd = sigma * math.sqrt(T)
        pc = None if short_call is None else 1 - norm_cdf((math.log(short_call / S) - mu * T) / sd)
        pp = None if short_put is None else norm_cdf((math.log(short_put / S) - mu * T) / sd)
        either = (pc or 0.0) + (pp or 0.0)
        return {"measure": measure, "call_side": pc, "put_side": pp, "either_side": either,
                "paths": None, "std_error_either": 0.0}
    n_steps = max(1, int(round(max(trading_dte, 1) * steps_per_day)))
    dt = T / n_steps
    rng = np.random.default_rng(_seed(seed, S, short_call, short_put, round(T, 8), sigma))
    log_s = np.full(paths, math.log(S))
    hit_c = np.zeros(paths, dtype=bool)
    hit_p = np.zeros(paths, dtype=bool)
    lc = None if short_call is None else math.log(short_call)
    lp = None if short_put is None else math.log(short_put)
    for _ in range(n_steps):
        log_s += mu * dt + sigma * math.sqrt(dt) * rng.standard_normal(paths)
        if lc is not None:
            hit_c |= log_s >= lc
        if lp is not None:
            hit_p |= log_s <= lp
    pc = float(hit_c.mean()) if lc is not None else None
    pp = float(hit_p.mean()) if lp is not None else None
    either = float((hit_c | hit_p).mean())
    return {"measure": measure, "call_side": pc, "put_side": pp, "either_side": either, "paths": paths,
            "steps": n_steps, "std_error_either": math.sqrt(either * (1 - either) / paths)}


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/candidates.py
####################################################################################################
"""Module 4 - Trade candidate generation and candidate-level checks.

Purpose : build concrete strike/expiry candidates for every structure that is not
          rejected at structure level, then attach risk, cost and rule checks.
Inputs  : MarketSnapshot, option chain [OptionQuote], structure decisions (module 3),
          Config, EngineScoreProvider (TQS).
Logic   : Strike method by rollout stage (roadmap phase 3):
            stage < 3 -> EXISTING: short strike = |delta| closest to target_delta (0.20),
                         width = 100, universe = 21 strikes around ATM.
            stage = 3 -> PROPOSED (s8 Figure 4): expected move = ATR x sqrt(trading DTE);
                         short strike = farther of (spot +/- k x move) and target-delta strike,
                         rounded outward to the strike grid; widths from candidate set;
                         universe must contain short strike + widest wing (derived, G6).
          Expiries: every listed expiry that is a trading day; DTE rules are checks, so
          short-DTE expiries appear as REJECTED with the reason (not silently dropped).
          Candidate checks: leg quotes (D5/D6), strike in universe (K1), DTE (T1/T2),
          breach caps (B1/B2), POP floor (P3), TQS (Q1), net EV (E1), max loss (E2),
          credit/width (E3), credit/cost (E4), IC side-credit share (E5, undefined),
          net EV/max loss floor (E6, undefined).
Outputs : [Candidate] with metrics, metric_flags and checks.
Depends : config, checks, models, validation, risk, costs, eligibility.
"""


def _years(as_of: datetime, expiry) -> float:
    end = datetime.combine(expiry, session_close_for(expiry))
    return max((end - as_of).total_seconds(), 0.0) / (365.0 * 86400.0)


def _chain_index(chain):
    return {(q.expiry, q.right, q.strike): q for q in chain}


def _leg(idx, expiry, right, strike, side, as_of) -> Leg:
    q = idx.get((expiry, right, float(strike)))
    if q is None:
        return Leg(right, float(strike), side, expiry, None, None, None, None, None)
    age = (as_of - q.quote_ts).total_seconds() if q.quote_ts else None
    return Leg(right, float(strike), side, expiry, q.bid, q.ask, q.iv, q.oi, age)


def _round_out(x, step, right):
    return math.ceil(x / step) * step if right == "C" else math.floor(x / step) * step


def _delta_strike(snap, idx, expiry, right, T, sigma, r, q, target):
    strikes = sorted({k for (e, rt, k) in idx if e == expiry and rt == right})
    best, bestd = None, None
    for K in strikes:
        d = bs_delta(snap.spot, K, T, sigma, r, q, right)
        if d is None:
            continue
        diff = abs(abs(d) - target)
        if bestd is None or diff < bestd:
            best, bestd = K, diff
    return best


def _universe(snap, cfg, stage_proposed, short_dist_max, widest):
    step = cfg.value("strike_step")
    atm = round(snap.spot / step) * step
    if stage_proposed:
        half = math.ceil((short_dist_max + widest) / step)   # derived: never forced by window edge
        count = 2 * half + 1
        mode = "scale_with_dte"
    else:
        count = cfg.value("strikes.existing_strike_count")
        half = (count - 1) // 2
        mode = "fixed"
    return {"atm": atm, "low": atm - half * step, "high": atm + half * step, "count": count, "mode": mode}


def legacy_generate_candidates(snap: MarketSnapshot, chain: list, structures: dict, cfg: Config, tqs_provider) -> list:
    idx = _chain_index(chain)
    r, q = cfg.value("risk_free_rate"), cfg.value("dividend_yield")
    lot = cfg.value("lot_size")
    proposed = cfg.rollout_stage >= 3
    step = cfg.value("strike_step")
    out = []
    for s, sd in structures.items():
        if sd.get("instance_id") is None:
            continue
        for expiry in sorted(snap.expiries):
            dte = trading_dte(snap.trading_days, snap.as_of.date(), expiry)
            sigma = snap.atm_iv_by_expiry.get(expiry)
            T = _years(snap.as_of, expiry)
            if dte is None or sigma is None or T <= 0 or snap.spot is None:
                out.append(_unpriceable(s, sd, expiry, dte, cfg, "Expiry not a trading day, or ATM IV / spot missing"))
                continue
            target = cfg.value("strikes.ic_target_delta_abs") if (proposed and s == Structure.IRON_CONDOR.value) \
                else cfg.value("strikes.target_delta_abs")
            widths = cfg.value("strikes.width_candidates") if proposed else [cfg.value("strikes.existing_width")]
            sides = {"IRON_CONDOR": ["C", "P"], "CALL_CREDIT_SPREAD": ["C"], "PUT_CREDIT_SPREAD": ["P"]}[s]
            shorts, notes = {}, []
            move = (snap.atr * math.sqrt(dte)) if (proposed and snap.atr) else None
            for rt in sides:
                kd = _delta_strike(snap, idx, expiry, rt, T, sigma, r, q, target)
                if proposed:
                    k = cfg.value("strikes.k_multiplier")
                    raw = snap.spot + k * move if rt == "C" else snap.spot - k * move
                    km = _round_out(raw, step, rt)
                    pick = max(km, kd) if rt == "C" else min(km, kd)
                    notes.append(f"{rt}: k x move -> {km:.0f}, delta {target} -> {kd:.0f}; farther = {pick:.0f}")
                    shorts[rt] = pick
                else:
                    shorts[rt] = kd
                    notes.append(f"{rt}: |delta| {target} -> {kd:.0f} (existing method)")
            short_dist = max(abs(v - snap.spot) for v in shorts.values())
            uni = _universe(snap, cfg, proposed, short_dist, max(widths))
            for w in widths:
                legs = []
                for rt in sides:
                    ks = shorts[rt]
                    kl = ks + w if rt == "C" else ks - w
                    legs.append(_leg(idx, expiry, rt, ks, "SELL", snap.as_of))
                    legs.append(_leg(idx, expiry, rt, kl, "BUY", snap.as_of))
                cid = f"{s[:2]}-{expiry:%d%b}-" + "-".join(f"{int(l.strike)}{l.right}" for l in legs if l.side == "SELL") + f"-W{int(w)}"
                c = Candidate(cid, sd["instance_id"], Structure(s), expiry, dte, w, legs,
                              "horizon_scaled" if proposed else "target_delta_existing", notes[:])
                c.metrics.update({"expected_move_pts": None if move is None else round(move, 1),
                                  "universe": uni, "atm_iv": sigma, "T_years": T})
                _evaluate(c, snap, cfg, sd, tqs_provider, lot, r, q)
                out.append(c)
    return out


def _unpriceable(s, sd, expiry, dte, cfg, why):
    c = Candidate(f"{s[:2]}-{expiry:%d%b}-NA", sd["instance_id"], Structure(s), expiry, dte or 0, 0, [], "n/a", [why])
    c.metrics["checks"] = [make(cfg, None, "X0", "Candidate can be priced", "data", None, "inputs present", "is",
                                CheckStatus.UNAVAILABLE, why, mode=RuleMode.ENFORCED)]
    c.metrics["structure_checks"] = sd["_check_objs"]
    return c


def _evaluate(c: Candidate, snap, cfg: Config, sd, tqs_provider, lot, r, q):
    checks: list = []
    flags = c.metric_flags
    # --- data quality per leg
    for l in c.legs:
        checks += leg_checks(l, cfg, f"{l.side} {int(l.strike)}{l.right}")
    # --- strike universe
    uni = c.metrics["universe"]
    inside = all(uni["low"] <= l.strike <= uni["high"] for l in c.legs)
    checks.append(make(cfg, "strikes.universe_mode_proposed" if cfg.rollout_stage >= 3 else "strikes.method_existing",
                       "K1", "All legs inside the strike universe", "strikes",
                       f"{int(min(l.strike for l in c.legs))}-{int(max(l.strike for l in c.legs))}",
                       f"{int(uni['low'])}-{int(uni['high'])} ({uni['count']} strikes, {uni['mode']})", "within",
                       CheckStatus.PASS if inside else CheckStatus.FAIL,
                       "" if inside else "Strike forced beyond the universe edge", mode=RuleMode.ENFORCED))
    # --- DTE
    is_ic = c.structure == Structure.IRON_CONDOR
    checks.append(make(cfg, "dte.existing_min_dte", "T0", "Trading DTE >= existing minimum", "dte", c.trading_dte,
                       cfg.value("dte.existing_min_dte"), ">=", compare(c.trading_dte, cfg.value("dte.existing_min_dte"), ">=")))
    path = "dte.ic_min_dte" if is_ic else "dte.spread_min_dte"
    checks.append(make(cfg, path, "T1", "Trading DTE >= structure minimum", "dte", c.trading_dte, cfg.value(path), ">=",
                       compare(c.trading_dte, cfg.value(path), ">=")))
    checks.append(make(cfg, "dte.existing_max_dte", "T2a", "Trading DTE <= existing maximum", "dte", c.trading_dte,
                       cfg.value("dte.existing_max_dte"), "<=", compare(c.trading_dte, cfg.value("dte.existing_max_dte"), "<=")))
    checks.append(make(cfg, "dte.max_dte_cap", "T2", "Trading DTE <= proposed cap", "dte", c.trading_dte,
                       cfg.value("dte.max_dte_cap"), "<=", compare(c.trading_dte, cfg.value("dte.max_dte_cap"), "<=")))

    # --- pricing, costs, probabilities
    pc = price_and_costs(c.legs, lot, cfg)
    T = c.metrics["T_years"]
    vs = cfg.value("probability.volatility_source")
    sigma = c.metrics["atm_iv"] if vs == "atm_iv_flat" else snap.realised_vol
    c.metrics["model_vol"] = sigma
    c.metrics["model_vol_source"] = vs
    if pc is None:
        for k in ("credit_exec", "credit_inr", "max_loss_inr", "net_ev_inr", "pop", "breach_max_side"):
            flags[k] = "UNAVAILABLE"
    else:
        c.metrics.update({k: pc[k] for k in ("credit_exec", "credit_mid", "slippage_vs_mid_inr", "round_trip_cost", "n_fills")})
        c.metrics["cost_breakdown"] = pc["fills"]
        flags.update({"credit_exec": "CALCULATED (bid/ask)", "round_trip_cost": "ESTIMATED (exit at entry premium)"})
        legs_t = [(l.right, l.strike, l.side) for l in c.legs]
        ps = payoff_stats(snap.spot, T, sigma, r, q, legs_t, pc["credit_exec"], lot, pc["round_trip_cost"])
        econ = economics(pc["credit_exec"], c.width, ps["expected_loss_per_unit"] if ps else None, lot, pc["round_trip_cost"])
        c.metrics.update(econ)
        if ps:
            c.metrics.update({"pop": ps["pop"], "pop_net_of_cost": ps["pop_net_of_cost"],
                              "expected_loss_per_unit": ps["expected_loss_per_unit"]})
            flags.update({"pop": f"ESTIMATED ({vs} lognormal, G8)", "net_ev_inr": f"ESTIMATED ({vs} lognormal, G8)"})
        sc = next((l.strike for l in c.legs if l.right == "C" and l.side == "SELL"), None)
        sp = next((l.strike for l in c.legs if l.right == "P" and l.side == "SELL"), None)
        br = breach_probabilities(snap.spot, T, c.trading_dte, sigma, r, q, sc, sp, cfg.value("breach_measure"),
                                  cfg.value("breach_simulation_paths"), cfg.value("breach_steps_per_trading_day"),
                                  cfg.value("random_seed"))
        if br:
            c.metrics["breach"] = br
            sides = [v for v in (br["call_side"], br["put_side"]) if v is not None]
            c.metrics["breach_max_side"] = max(sides)
            c.metrics["breach_either"] = br["either_side"]
            flags["breach_max_side"] = f"ESTIMATED ({br['measure']}, {'MC' if br['paths'] else 'analytic'})"
        c.metrics["short_strike_distance_pts"] = {l.right: round(abs(l.strike - snap.spot), 1)
                                                  for l in c.legs if l.side == "SELL"}
        if c.metrics.get("expected_move_pts"):
            c.metrics["short_distance_in_moves"] = {k: round(v / c.metrics["expected_move_pts"], 2)
                                                    for k, v in c.metrics["short_strike_distance_pts"].items()}
    m = c.metrics
    # --- breach caps
    if is_ic:
        old_side = cfg.value("probability.ic_existing_per_side_breach")
        checks.append(make(cfg, "probability.ic_existing_per_side_breach", "B1x", "Per-side breach <= existing IC override",
                           "probability", _r(m.get("breach_max_side")), old_side, "<=", compare(m.get("breach_max_side"), old_side, "<=")))
        checks.append(make(cfg, "probability.ic_existing_two_sided_fallback", "B2x",
                           "Two-sided breach <= tighter one-sided cap (null fallback)", "probability",
                           _r(m.get("breach_either")), old_side, "<=", compare(m.get("breach_either"), old_side, "<=")))
        new_side = cfg.value("probability.ic_per_side_breach")
        checks.append(make(cfg, "probability.ic_per_side_breach", "B1", "Per-side breach <= IC per-side cap", "probability",
                           _r(m.get("breach_max_side")), new_side, "<=", compare(m.get("breach_max_side"), new_side, "<=")))
        tpath = "probability.ic_two_sided_breach_touch" if cfg.value("breach_measure") == "touch" else "probability.ic_two_sided_breach_itm"
        checks.append(make(cfg, tpath, "B2", "Two-sided breach <= explicit IC cap", "probability",
                           _r(m.get("breach_either")), cfg.value(tpath), "<=", compare(m.get("breach_either"), cfg.value(tpath), "<=")))
    else:
        lim = cfg.value("probability.spread_max_short_side_breach")
        checks.append(make(cfg, "probability.spread_max_short_side_breach", "B1", "Short-side breach <= one-sided cap",
                           "probability", _r(m.get("breach_max_side")), lim, "<=", compare(m.get("breach_max_side"), lim, "<=")))
    # --- POP floor (read with EV)
    pp = "probability.ic_min_pop" if is_ic else "probability.spread_min_pop"
    checks.append(make(cfg, pp, "P3", "POP >= structure floor", "probability", _r(m.get("pop")), cfg.value(pp), ">=",
                       compare(m.get("pop"), cfg.value(pp), ">=")))
    # --- TQS (engine input)
    tq = tqs_provider.get_tqs(c)
    m["tqs"] = None if tq is None else tq["value"]
    m["tqs_coverage"] = None if tq is None else tq["coverage"]
    flags["tqs"] = "UNAVAILABLE" if tq is None else tq["provenance"]
    if is_ic:
        floor = cfg.profile(sd["profile"])["rps_tqs_threshold"]
        checks.append(make(cfg, "quality.ic_tqs_floor_is_profile_floor", "Q1", "TQS >= profile floor (IC)", "quality",
                           m["tqs"], floor, ">=", compare(m["tqs"], floor, ">="),
                           f"Profile {sd['profile']}; coverage {m['tqs_coverage']}"))
    else:
        floor = cfg.value("quality.spread_tqs_floor")
        mode = None if cfg.value("quality.tqs_validated") else RuleMode.SHADOW
        checks.append(make(cfg, "quality.spread_tqs_floor", "Q1", "TQS >= spread floor (once validated)", "quality",
                           m["tqs"], floor, ">=", compare(m["tqs"], floor, ">="),
                           "Shadow until TQS is shown predictive" if mode else "", mode=mode))
    # --- economics
    ev_min = cfg.value("economics.net_ev_min_inr")
    checks.append(make(cfg, "economics.net_ev_min_inr", "E1", "Net EV after real costs >= floor", "economics",
                       _r(m.get("net_ev_inr"), 2), ev_min, ">=", compare(m.get("net_ev_inr"), ev_min, ">=")))
    if is_ic:
        checks.append(make(cfg, "economics.ic_existing_min_net_pnl", "E1x", "Net P&L >= existing IC override (-1,000)",
                           "economics", _r(m.get("net_ev_inr"), 2), cfg.value("economics.ic_existing_min_net_pnl"), ">=",
                           compare(m.get("net_ev_inr"), cfg.value("economics.ic_existing_min_net_pnl"), ">=")))
    budget = cfg.value("economics.max_loss_pct_nlv") * cfg.value("economics.nlv_inr")
    checks.append(make(cfg, "economics.max_loss_pct_nlv", "E2", "Max loss <= per-position budget", "economics",
                       _r(m.get("max_loss_inr"), 2), round(budget, 2), "<=", compare(m.get("max_loss_inr"), budget, "<="),
                       "Budget = max_loss_pct_nlv x NLV (NLV simulated)"))
    cw = "economics.ic_min_credit_to_width" if is_ic else "economics.spread_min_credit_to_width"
    f = cfg.value(cw)
    checks.append(make(cfg, cw, "E3", "Credit / wing width >= floor", "economics", _r(m.get("credit_to_width")), f, ">=",
                       compare(m.get("credit_to_width"), f, ">="),
                       f"Equivalent credit / max loss floor = {f / (1 - f):.3f}"))
    checks.append(make(cfg, "economics.min_credit_to_cost", "E4", "Credit / round-trip cost >= floor", "economics",
                       _r(m.get("credit_to_cost")), cfg.value("economics.min_credit_to_cost"), ">=",
                       compare(m.get("credit_to_cost"), cfg.value("economics.min_credit_to_cost"), ">=")))
    if is_ic:
        share = None
        if pc is not None:
            cc = sum(l.bid if l.side == "SELL" else -l.ask for l in c.legs if l.right == "C")
            pcr = sum(l.bid if l.side == "SELL" else -l.ask for l in c.legs if l.right == "P")
            tot = cc + pcr
            share = min(cc, pcr) / tot if tot > 0 else None
            m["side_credit"] = {"call": round(cc, 2), "put": round(pcr, 2)}
        checks.append(make(cfg, "economics.ic_min_side_credit_share", "E5", "Smaller side's share of credit", "economics",
                           _r(share), None, ">=", compare(share, None, ">=")))
    checks.append(make(cfg, "economics.min_net_ev_to_max_loss", "E6", "Net EV / max loss floor", "economics",
                       _r(m.get("net_ev_to_max_loss"), 4), None, ">=", compare(m.get("net_ev_to_max_loss"), None, ">=")))
    if pc is not None and pc["credit_exec"] <= 0:
        checks.append(make(cfg, None, "E0", "Executable credit is positive", "economics", round(pc["credit_exec"], 2), 0,
                           ">", CheckStatus.FAIL, mode=RuleMode.ENFORCED))
    m["checks"] = checks
    m["structure_checks"] = sd["_check_objs"]


def _r(x, n=4):
    return None if x is None else round(x, n)


def candidate_status(c: Candidate):
    allc = c.metrics["structure_checks"] + c.metrics["checks"]
    return status_from_checks(allc), allc


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/ranking.py
####################################################################################################
"""Module 7 - Candidate ranking.

Purpose : order candidates that pass every ENFORCED check; never rank a rejected one.
Inputs  : [(Candidate, DecisionStatus, checks)].
Logic   : Ranking key (Improvement Plan s7 of the audit / s5 of the plan: 'the decisive
          quantity is net expected P&L per unit of maximum loss, after real costs'):
            1. net_ev_to_max_loss  (descending)
            2. pop                  (descending)    - tie-break, documented
            3. breach_max_side      (ascending)     - tie-break, documented
          Ranked separately per instance (the two tests are never merged). Rank 1 -> SELECTED.
          The full optimiser weighting is not specified in the proposal (gap G18), so it is
          not re-implemented here.
Outputs : rank, rank_reason per candidate; ordered list per instance.
Depends : models.
"""


def rank_key(m: dict):
    return (-(m.get("net_ev_to_max_loss") or -1e9), -(m.get("pop") or 0), (m.get("breach_max_side") or 1))


def legacy_rank(evaluated: list) -> dict:
    """evaluated: list of dicts {candidate, status, checks}. Mutates status to SELECTED for rank 1."""
    by_instance = {}
    for e in evaluated:
        if e["status"] == DecisionStatus.ELIGIBLE:
            by_instance.setdefault(e["candidate"].instance_id, []).append(e)
    for inst, rows in by_instance.items():
        rows.sort(key=lambda e: rank_key(e["candidate"].metrics))
        for i, e in enumerate(rows, start=1):
            e["rank"] = i
            m = e["candidate"].metrics
            if i == 1:
                e["status"] = DecisionStatus.SELECTED
                e["rank_reason"] = (f"Highest net EV / max loss among eligible candidates for this instance "
                                    f"({m.get('net_ev_to_max_loss', 0):.4f})")
            else:
                top = rows[0]["candidate"].metrics
                e["rank_reason"] = (f"Eligible but ranks #{i}: net EV / max loss {m.get('net_ev_to_max_loss', 0):.4f} "
                                    f"vs {top.get('net_ev_to_max_loss', 0):.4f} for #1")
    for e in evaluated:
        e.setdefault("rank", None)
        if e["status"] == DecisionStatus.REJECTED:
            e.setdefault("rank_reason", "Not ranked: failed an enforced check (ranking never overrides a hard constraint)")
        elif e["status"] == DecisionStatus.AWAITING_CONFIRMATION:
            e.setdefault("rank_reason", "Not ranked: an enforced check could not be evaluated")
    return {k: [e["candidate"].candidate_id for e in v] for k, v in by_instance.items()}


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/audit.py
####################################################################################################
"""Module 8 - Decision explanation and audit logging.

Purpose : turn every evaluation into a self-contained, explainable record and persist it.
Inputs  : candidate evaluation rows (ranking output), structure decisions, regime, Config.
Logic   : per candidate - passed / failed / awaiting / not-configured / shadow-flag lists,
          each with observed value, threshold, comparator, rule mode, source and value status;
          a one-line reason; decision mode SHADOW_ONLY (run mode SHADOW) or HANDOFF_ELIGIBLE;
          data provenance (SIMULATED in this prototype).
          per run - run id, timestamp, config version, rollout stage, overrides, regime,
          structure statuses and candidate summaries -> AuditRepository.
Outputs : decision record dicts (API) and a persisted run record.
Depends : models, AuditRepository.
"""


def _cd(c):
    return c.to_dict()


def decision_record(row: dict, cfg, provenance: str) -> dict:
    cand = row["candidate"]
    checks = row["checks"]
    status: DecisionStatus = row["status"]
    failed = [_cd(c) for c in checks if c.blocks]
    awaiting = [_cd(c) for c in checks if c.awaits]
    shadow = [_cd(c) for c in checks if c.shadow_fail]
    passed = [_cd(c) for c in checks if c.mode == RuleMode.ENFORCED and c.status == CheckStatus.PASS]
    notconf = [_cd(c) for c in checks if c.status == CheckStatus.NOT_CONFIGURED]
    retired = [_cd(c) for c in checks if c.mode == RuleMode.RETIRED]
    if status == DecisionStatus.REJECTED:
        reason = "Rejected: " + "; ".join(f"{f['label']} ({f['observed']} vs {f['comparator']} {f['threshold']})" for f in failed[:4])
    elif status == DecisionStatus.AWAITING_CONFIRMATION:
        reason = "Awaiting confirmation: " + "; ".join(f"{a['label']} - {a['detail'] or 'input unavailable'}" for a in awaiting[:4])
    else:
        reason = row.get("rank_reason", "Eligible")
    shadow_only = cfg.run_mode == "SHADOW"
    display = status.value
    if status in (DecisionStatus.SELECTED, DecisionStatus.ELIGIBLE) and shadow_only:
        display = "SHADOW"
    return {
        "candidate_id": cand.candidate_id,
        "instance_id": cand.instance_id,
        "structure": cand.structure.value,
        "expiry": cand.expiry,
        "decision": status.value,
        "display_state": display,
        "rank": row.get("rank"),
        "rank_reason": row.get("rank_reason"),
        "reason": reason,
        "decision_mode": "SHADOW_ONLY" if shadow_only else "HANDOFF_ELIGIBLE" if status in (DecisionStatus.SELECTED, DecisionStatus.ELIGIBLE) else "NOT_ACTIONABLE",
        "data_provenance": provenance,
        "counts": {"passed": len(passed), "failed": len(failed), "awaiting": len(awaiting),
                   "shadow_flags": len(shadow), "not_configured": len(notconf)},
        "passed": passed, "failed": failed, "awaiting": awaiting, "shadow_flags": shadow,
        "not_configured": notconf, "retired": retired,
        "all_checks": [_cd(c) for c in checks],
    }


def run_record(payload: dict, cfg) -> dict:
    digest = hashlib.sha256(json.dumps(jsonable(payload["inputs_fingerprint"]), sort_keys=True).encode()).hexdigest()[:16]
    return {
        "run_id": "RUN-" + uuid.uuid4().hex[:12].upper(),
        "evaluated_at": datetime.now().isoformat(timespec="seconds"),
        "market_as_of": payload["market"]["as_of"],
        "scenario_id": payload["market"]["scenario_id"],
        "data_provenance": payload["market"]["provenance"],
        "config_version": cfg.version, "rollout_stage": cfg.rollout_stage, "run_mode": cfg.run_mode,
        "overrides": cfg.overrides, "inputs_digest": digest,
        "regime": payload["regime"]["regime"],
        "structures": {k: v["status"] for k, v in payload["structures"].items()},
        "candidates": [{"candidate_id": d["candidate_id"], "decision": d["decision"], "rank": d["rank"],
                        "reason": d["reason"]} for d in payload["decisions"]],
    }


####################################################################################################
# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/shadow.py
####################################################################################################
"""Module 9 - Shadow-mode evaluation.

Purpose : track every candidate (selected, eligible, rejected) without execution, so the
          proposal's validation questions can be answered later: do rejected candidates
          outperform accepted ones? do predicted POP / breach match outcomes?
Inputs  : decision rows from a run; later, a settlement price per expiry supplied by the
          caller (market data at expiry - NOT available in this prototype, so the board only
          accepts a user-entered hypothetical price, labelled HYPOTHETICAL).
Logic   : record = legs, executable credit, round-trip cost, lot, predicted POP / breach /
          net EV, decision and the shadow flags that would have rejected it.
          outcome  = (credit - settlement loss) x lot - round-trip cost   (at expiry)
          summary  = per decision group: count, mean outcome, share profitable, mean predicted POP.
Outputs : shadow records; outcome dicts; summary dict.
Depends : risk (loss_at_settlement), ShadowRepository.
"""


def records_from_run(run_id: str, rows: list, decisions: list, cfg) -> list:
    dmap = {d["candidate_id"]: d for d in decisions}
    out = []
    for r in rows:
        c = r["candidate"]
        d = dmap[c.candidate_id]
        m = c.metrics
        out.append({
            "shadow_id": f"{run_id}:{c.candidate_id}",
            "run_id": run_id, "recorded_at": datetime.now().isoformat(timespec="seconds"),
            "candidate_id": c.candidate_id, "instance_id": c.instance_id, "structure": c.structure.value,
            "expiry": c.expiry.isoformat(), "legs": [{"right": l.right, "strike": l.strike, "side": l.side} for l in c.legs],
            "lot": cfg.value("lot_size"), "credit_exec": m.get("credit_exec"), "round_trip_cost": m.get("round_trip_cost"),
            "predicted_pop": m.get("pop"), "predicted_breach_max_side": m.get("breach_max_side"),
            "predicted_net_ev": m.get("net_ev_inr"), "decision": d["decision"], "display_state": d["display_state"],
            "shadow_flags": [f["rule_id"] for f in d["shadow_flags"]],
            "executed": False, "outcome": None,
        })
    return out


def evaluate_outcome(record: dict, settlement_price: float, label: str = "HYPOTHETICAL") -> dict:
    if record.get("credit_exec") is None or record.get("round_trip_cost") is None or not record["legs"]:
        return {"status": "UNAVAILABLE", "reason": "candidate was never priced"}
    legs = [(l["right"], l["strike"], l["side"]) for l in record["legs"]]
    loss = float(loss_at_settlement(np.array([settlement_price]), legs)[0])
    pnl = (record["credit_exec"] - loss) * record["lot"] - record["round_trip_cost"]
    return {"status": "EVALUATED", "label": label, "settlement_price": settlement_price,
            "settlement_loss_per_unit": loss, "net_pnl_inr": pnl, "profitable": pnl > 0}


def summarise(records: list) -> dict:
    groups = {}
    for r in records:
        o = r.get("outcome")
        if not o or o.get("status") != "EVALUATED":
            continue
        g = "accepted" if r["decision"] in ("SELECTED", "ELIGIBLE") else "rejected"
        groups.setdefault(g, []).append((o["net_pnl_inr"], r.get("predicted_pop")))
    out = {}
    for g, v in groups.items():
        pnl = [x[0] for x in v]
        pops = [x[1] for x in v if x[1] is not None]
        out[g] = {"n": len(v), "mean_net_pnl_inr": sum(pnl) / len(v),
                  "share_profitable": sum(1 for x in pnl if x > 0) / len(v),
                  "mean_predicted_pop": (sum(pops) / len(pops)) if pops else None}
    out["note"] = "Hypothetical outcomes from user-entered settlement prices; not evidence of profitability."
    return out


####################################################################################################
# 8a SESSION CALENDAR (date-aware close, holidays, expiry from the chain - never a hard-coded weekday)
####################################################################################################
IST = ZoneInfo("Asia/Kolkata") if ZoneInfo else timezone(timedelta(hours=5, minutes=30))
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


####################################################################################################
# 8b INDICATORS (explicit formulas; all return None when history is too short)
####################################################################################################
@dataclass
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def closes(bars):
    return [b.close for b in bars]


def sma(values, n):
    return None if len(values) < n else sum(values[-n:]) / n


def sma_series(values, n):
    out = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def true_ranges(bars):
    out = []
    for i, b in enumerate(bars):
        if i == 0:
            out.append(b.high - b.low)
        else:
            pc = bars[i - 1].close
            out.append(max(b.high - b.low, abs(b.high - pc), abs(b.low - pc)))
    return out


def wilder_series(values, n):
    """Wilder smoothing: first value = simple mean of n, then (prev*(n-1)+x)/n."""
    out = [None] * len(values)
    if len(values) < n:
        return out
    v = sum(values[:n]) / n
    out[n - 1] = v
    for i in range(n, len(values)):
        v = (v * (n - 1) + values[i]) / n
        out[i] = v
    return out


def atr_series(bars, n=14):
    return wilder_series(true_ranges(bars), n)


def atr(bars, n=14):
    s = atr_series(bars, n)
    return s[-1] if s and s[-1] is not None else None


def rsi_series(values, n=14):
    out = [None] * len(values)
    if len(values) <= n:
        return out
    gains = [max(values[i] - values[i - 1], 0.0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0.0) for i in range(1, len(values))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(values)):
        ag = (ag * (n - 1) + gains[i - 1]) / n
        al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def adx_series(bars, n=14):
    """Wilder ADX with +DI / -DI. Returns (adx, plus_di, minus_di) series."""
    L = len(bars)
    pdm, mdm = [0.0] * L, [0.0] * L
    for i in range(1, L):
        up = bars[i].high - bars[i - 1].high
        dn = bars[i - 1].low - bars[i].low
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0
    tr = true_ranges(bars)
    str_, sp, sm = wilder_series(tr, n), wilder_series(pdm, n), wilder_series(mdm, n)
    pdi, mdi, dx = [None] * L, [None] * L, [None] * L
    for i in range(L):
        if str_[i]:
            pdi[i] = 100 * sp[i] / str_[i]
            mdi[i] = 100 * sm[i] / str_[i]
            s = pdi[i] + mdi[i]
            dx[i] = 0.0 if s == 0 else 100 * abs(pdi[i] - mdi[i]) / s
    first = next((i for i, v in enumerate(dx) if v is not None), None)
    adx = [None] * L
    if first is not None and L - first >= n:
        vals = dx[first:]
        sm2 = wilder_series(vals, n)
        for j, v in enumerate(sm2):
            adx[first + j] = v
    return adx, pdi, mdi


def donchian(bars, n, upto=None):
    """Channel of the n bars BEFORE index `upto` (exclusive), so today's bar can break it."""
    upto = len(bars) if upto is None else upto
    if upto < n:
        return None, None
    window = bars[upto - n:upto]
    return max(b.high for b in window), min(b.low for b in window)


def log_returns(values):
    return [math.log(values[i] / values[i - 1]) for i in range(1, len(values)) if values[i - 1] > 0 and values[i] > 0]


def realised_vol(values, n=20, periods_per_year=252):
    r = log_returns(values)
    if len(r) < n:
        return None
    w = r[-n:]
    m = sum(w) / n
    var = sum((x - m) ** 2 for x in w) / (n - 1)
    return math.sqrt(var) * math.sqrt(periods_per_year)


def bollinger_width_series(values, n=20, k=2.0):
    out = [None] * len(values)
    for i in range(n - 1, len(values)):
        w = values[i - n + 1:i + 1]
        m = sum(w) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        out[i] = (2 * k * sd) / m if m else None
    return out


def efficiency_ratio(values, n=10):
    if len(values) <= n:
        return None
    net = abs(values[-1] - values[-1 - n])
    path = sum(abs(values[i] - values[i - 1]) for i in range(len(values) - n, len(values)))
    return None if path == 0 else net / path


def percentile_rank(series, value):
    s = [x for x in series if x is not None]
    if not s or value is None:
        return None
    return sum(1 for x in s if x <= value) / len(s)


####################################################################################################
# 8c GENERAL PAYOFF (any combination of long/short calls and puts; extends the board's short-premium maths)
####################################################################################################
def structure_value_at(ST: np.ndarray, legs: list) -> np.ndarray:
    """Value of the position at expiry per unit: + intrinsic of bought legs - intrinsic of sold legs."""
    v = np.zeros_like(ST)
    for right, K, side in legs:
        intrinsic = np.maximum(ST - K, 0.0) if right == "C" else np.maximum(K - ST, 0.0)
        v += intrinsic if side == "BUY" else -intrinsic
    return v


def general_payoff_stats(S, T, sigma, r, q, legs, net_credit, lot, round_trip_cost) -> Optional[dict]:
    """P&L per unit at expiry = net_credit + value_at_expiry (net_credit < 0 for debit trades)."""
    if None in (S, T, sigma, net_credit) or T <= 0 or sigma <= 0:
        return None
    ST, W = settlement_grid(S, T, sigma, r, q)
    pnl_unit = net_credit + structure_value_at(ST, legs)
    exp_unit = float(np.sum(W * pnl_unit))
    pnl_net = pnl_unit * lot - round_trip_cost
    return {"expected_pnl_per_unit": exp_unit, "pop": float(np.sum(W[pnl_unit > 0])),
            "pop_net_of_cost": float(np.sum(W[pnl_net > 0])),
            "gross_ev_inr": exp_unit * lot, "net_ev_inr": exp_unit * lot - round_trip_cost,
            "worst_unit": float(pnl_unit.min()), "best_unit": float(pnl_unit.max())}


def bs_price(S, K, T, sigma, r, q, right) -> Optional[float]:
    if min(S, K, sigma) <= 0 or T <= 0:
        return max(S - K, 0.0) if right == "C" else max(K - S, 0.0)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if right == "C":
        return S * math.exp(-q * T) * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2)
    return K * math.exp(-r * T) * norm_cdf(-d2) - S * math.exp(-q * T) * norm_cdf(-d1)


def breakevens(legs, net_credit, lo, hi, step=1.0) -> list:
    xs = np.arange(lo, hi + step, step)
    v = net_credit + structure_value_at(xs, legs)
    out = []
    for i in range(1, len(xs)):
        if (v[i - 1] <= 0 < v[i]) or (v[i - 1] > 0 >= v[i]):
            out.append(round(float(xs[i]), 1))
    return out


####################################################################################################
# 8d PERSISTENT STORE (SQLite; created empty - no seed records)
####################################################################################################
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS regime_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, observed TEXT NOT NULL,
  confirmed TEXT NOT NULL, confidence REAL, vol_state TEXT, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS evaluation_runs (run_id TEXT PRIMARY KEY, ts TEXT NOT NULL, regime TEXT, data_status TEXT,
  n_candidates INTEGER, n_eligible INTEGER, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, run_id TEXT, strategy TEXT,
  candidate_id TEXT, stage TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS orders (order_ref TEXT PRIMARY KEY, ts TEXT NOT NULL, strategy TEXT NOT NULL, candidate_id TEXT,
  purpose TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL, ib_order_id INTEGER, perm_id INTEGER, limit_price REAL,
  quantity REAL, filled REAL DEFAULT 0, avg_fill_price REAL, legs TEXT NOT NULL, detail TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fills (exec_id TEXT PRIMARY KEY, order_ref TEXT, ts TEXT NOT NULL, symbol TEXT, side TEXT,
  quantity REAL, price REAL, commission REAL, payload TEXT);
CREATE TABLE IF NOT EXISTS positions (position_id TEXT PRIMARY KEY, strategy TEXT NOT NULL, opened_at TEXT NOT NULL,
  status TEXT NOT NULL, entry_order_ref TEXT, exit_order_ref TEXT, legs TEXT NOT NULL, entry_net REAL, quantity REAL,
  exit_plan TEXT NOT NULL, max_loss REAL, closed_at TEXT, realised_pnl REAL, detail TEXT);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        c = self._conn()
        try:
            c.executescript(SCHEMA)
        finally:
            c.close()

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def execute(self, sql, args=()):
        with self._lock:
            c = self._conn()
            try:
                with c:
                    return c.execute(sql, args).rowcount
            finally:
                c.close()

    def query(self, sql, args=()):
        with self._lock:
            c = self._conn()
            try:
                return [dict(r) for r in c.execute(sql, args).fetchall()]
            finally:
                c.close()

    # settings
    def get_setting(self, key, default=None):
        r = self.query("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(r[0]["value"]) if r else default

    def set_setting(self, key, value):
        self.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                     (key, json.dumps(value), now_ist().isoformat(timespec="seconds")))

    # audit
    def log_decision(self, run_id, strategy, candidate_id, stage, outcome, reason, payload=None):
        self.execute("INSERT INTO decisions(ts,run_id,strategy,candidate_id,stage,outcome,reason,payload) VALUES(?,?,?,?,?,?,?,?)",
                     (now_ist().isoformat(timespec="seconds"), run_id, strategy, candidate_id, stage, outcome, reason,
                      json.dumps(jsonable(payload)) if payload is not None else None))


####################################################################################################
# 8e BROKER GATEWAY INTERFACE + IBKR IMPLEMENTATION (ib_async). No mock or fallback implementation ships.
####################################################################################################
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


class BrokerGateway(abc.ABC):
    """Everything the engine needs from the broker. Any method may raise BrokerUnavailable."""

    @abc.abstractmethod
    def status(self) -> dict: ...
    @abc.abstractmethod
    def connect(self) -> dict: ...
    @abc.abstractmethod
    def disconnect(self) -> None: ...
    @abc.abstractmethod
    def index_quote(self) -> dict: ...
    @abc.abstractmethod
    def daily_bars(self, kind: str, symbol: Optional[str] = None) -> list: ...
    @abc.abstractmethod
    def intraday_bars(self) -> list: ...
    @abc.abstractmethod
    def historical_iv(self) -> list: ...
    @abc.abstractmethod
    def option_chain(self) -> dict: ...
    @abc.abstractmethod
    def option_quotes(self, expiries: list, strikes: list) -> list: ...
    @abc.abstractmethod
    def future_front(self) -> dict: ...
    @abc.abstractmethod
    def stock_quotes(self, symbols: list) -> dict: ...
    @abc.abstractmethod
    def account(self) -> dict: ...
    @abc.abstractmethod
    def positions(self) -> list: ...
    @abc.abstractmethod
    def open_orders(self) -> list: ...
    @abc.abstractmethod
    def executions(self) -> list: ...
    @abc.abstractmethod
    def trading_days_hint(self) -> dict: ...
    @abc.abstractmethod
    def what_if(self, spec: OrderSpec) -> dict: ...
    @abc.abstractmethod
    def place(self, spec: OrderSpec) -> dict: ...
    @abc.abstractmethod
    def order_status(self, order_ref: str) -> Optional[dict]: ...
    @abc.abstractmethod
    def cancel(self, order_ref: str) -> dict: ...


class BrokerUnavailable(RuntimeError):
    pass


class IBKRGateway(BrokerGateway):
    """ib_async adapter. All ib_async calls run on one worker thread that owns the asyncio loop.

    Connection follows the conventions of the existing FinFlock IBKR adapter (ibor-reference/iborkit):
    IB_HOST / IB_PORT / IB_CLIENT_ID / IB_ACCOUNT environment variables; paper ports 7497 (TWS) and
    4002 (Gateway). Order placement is only possible when the engine's execution mode allows it.
    """

    PAPER_PORTS = {7497, 4002}

    def __init__(self, host: str, port: int, client_id: int, account: str, underlying: str, exchange: str,
                 currency: str, readonly: bool):
        self.host, self.port, self.client_id, self.account_id = host, port, client_id, account
        self.underlying, self.exchange, self.currency, self.readonly = underlying, exchange, currency, readonly
        self.ib = None
        self._q: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._worker, name="ibkr-worker", daemon=True)
        self._thread.start()
        self.last_error: Optional[str] = None
        self.market_data_type: Optional[int] = None
        self._index = self._chain = self._future = None
        self._trades: dict = {}            # order_ref -> ib_async Trade
        self._contract_cache: dict = {}

    # ---------------------------------------------------------------- worker thread plumbing
    def _worker(self):
        import asyncio
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        while True:
            try:
                fn, fut = self._q.get(timeout=0.2)
            except queue.Empty:
                if self.ib is not None and self.ib.isConnected():
                    try:
                        self.ib.sleep(0.05)
                    except Exception as e:  # keep the loop alive
                        self.last_error = str(e)
                continue
            try:
                fut.set_result(fn())
            except Exception as e:
                fut.set_exception(e)

    def _call(self, fn, timeout=60):
        fut: _Future = _Future()
        self._q.put((fn, fut))
        return fut.result(timeout=timeout)

    def _need(self):
        if self.ib is None or not self.ib.isConnected():
            raise BrokerUnavailable("IBKR is not connected")

    # ---------------------------------------------------------------- connection
    def connect(self) -> dict:
        def _c():
            from ib_async import IB, Index
            if self.ib is None:
                self.ib = IB()
            if not self.ib.isConnected():
                self.ib.connect(self.host, self.port, clientId=self.client_id, readonly=self.readonly,
                                account=self.account_id or "", timeout=10)
                self.ib.reqMarketDataType(1)       # live only; delayed data is detected and blocks execution
            accts = self.ib.managedAccounts()
            if not self.account_id and accts:
                self.account_id = accts[0]
            idx = Index(self.underlying, self.exchange, self.currency)
            q = self.ib.qualifyContracts(idx)
            self._index = q[0] if q else None
            return {"accounts": accts, "server_time": str(self.ib.reqCurrentTime())}
        try:
            out = self._call(_c, timeout=30)
            self.last_error = None
            return {"ok": True, **out}
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            return {"ok": False, "error": self.last_error}

    def disconnect(self) -> None:
        def _d():
            if self.ib is not None and self.ib.isConnected():
                self.ib.disconnect()
        try:
            self._call(_d, timeout=10)
        except Exception:
            pass

    def status(self) -> dict:
        connected = bool(self.ib is not None and self.ib.isConnected())
        acct = self.account_id or ""
        return {"connected": connected, "host": self.host, "port": self.port, "client_id": self.client_id,
                "account": acct, "paper_account": acct.startswith("DU") if acct else None,
                "paper_port": self.port in self.PAPER_PORTS, "readonly": self.readonly,
                "market_data_type": self.market_data_type,
                "index_contract": None if self._index is None else getattr(self._index, "conId", None),
                "last_error": self.last_error}

    # ---------------------------------------------------------------- market data
    def _ticker_fields(self, t) -> dict:
        def ok(x):
            return None if x is None or (isinstance(x, float) and (math.isnan(x) or x <= 0)) else float(x)
        self.market_data_type = getattr(t, "marketDataType", self.market_data_type)
        g = getattr(t, "modelGreeks", None)
        return {"bid": ok(t.bid), "ask": ok(t.ask), "last": ok(t.last), "close": ok(getattr(t, "close", None)),
                "ts": to_ist_naive(t.time) if getattr(t, "time", None) else None,
                "delta": None if g is None or g.delta is None or math.isnan(g.delta) else float(g.delta),
                "iv": None if g is None or g.impliedVol is None or math.isnan(g.impliedVol) else float(g.impliedVol),
                "gamma": None if g is None or g.gamma is None or math.isnan(g.gamma) else float(g.gamma),
                "vega": None if g is None or g.vega is None or math.isnan(g.vega) else float(g.vega),
                "theta": None if g is None or g.theta is None or math.isnan(g.theta) else float(g.theta),
                "market_data_type": getattr(t, "marketDataType", None)}

    def _snapshot(self, contracts, wait=2.5):
        """Streaming subscribe -> wait -> read -> cancel, in batches under the 100-line limit."""
        out = []
        for i in range(0, len(contracts), 80):
            batch = contracts[i:i + 80]
            tickers = [self.ib.reqMktData(c, "", False, False) for c in batch]
            self.ib.sleep(wait)
            for c, t in zip(batch, tickers):
                out.append((c, self._ticker_fields(t)))
                self.ib.cancelMktData(c)
        return out

    def index_quote(self) -> dict:
        def _q():
            self._need()
            if self._index is None:
                raise BrokerUnavailable(f"index contract {self.underlying} not found on {self.exchange}")
            (_, f), = self._snapshot([self._index], wait=2.0)
            price = f["last"] or (None if not (f["bid"] and f["ask"]) else (f["bid"] + f["ask"]) / 2)
            return {"price": price, "ts": f["ts"], "market_data_type": f["market_data_type"], "source": "IBKR"}
        return self._call(_q)

    def _hist(self, contract, duration, bar, what="TRADES"):
        bars = self.ib.reqHistoricalData(contract, endDateTime="", durationStr=duration, barSizeSetting=bar,
                                         whatToShow=what, useRTH=True, formatDate=1)
        out = []
        for b in bars:
            ts = b.date if isinstance(b.date, datetime) else datetime.combine(b.date, time(0, 0))
            out.append(Bar(to_ist_naive(ts), float(b.open), float(b.high), float(b.low), float(b.close),
                           float(getattr(b, "volume", 0) or 0)))
        return out

    def daily_bars(self, kind: str, symbol: Optional[str] = None) -> list:
        def _d():
            self._need()
            from ib_async import ContFuture, Stock
            if kind == "index":
                c = self._index
            elif kind == "future":
                q = self.ib.qualifyContracts(ContFuture(self.underlying, self.exchange, self.currency))
                c = q[0] if q else None
            elif kind == "stock":
                q = self.ib.qualifyContracts(Stock(symbol, self.exchange, self.currency))
                c = q[0] if q else None
            else:
                raise ValueError(kind)
            if c is None:
                raise BrokerUnavailable(f"no IBKR contract for {kind} {symbol or self.underlying}")
            return self._hist(c, DEFAULT_REGISTRY["market"]["daily_history"]["value"], "1 day")
        return self._call(_d, timeout=120)

    def intraday_bars(self) -> list:
        def _i():
            self._need()
            return self._hist(self._index, "2 D", "5 mins")
        return self._call(_i, timeout=120)

    def historical_iv(self) -> list:
        def _h():
            self._need()
            return self._hist(self._index, "1 Y", "1 day", what="OPTION_IMPLIED_VOLATILITY")
        try:
            return self._call(_h, timeout=120)
        except Exception as e:
            self.last_error = f"historical IV: {e}"
            return []

    def option_chain(self) -> dict:
        def _c():
            self._need()
            params = self.ib.reqSecDefOptParams(self._index.symbol, "", self._index.secType, self._index.conId)
            chains = [p for p in params if p.exchange == self.exchange] or params
            if not chains:
                raise BrokerUnavailable("IBKR returned no option chain")
            ch = max(chains, key=lambda p: len(p.expirations))
            self._chain = ch
            return {"exchange": ch.exchange, "trading_class": ch.tradingClass, "multiplier": float(ch.multiplier),
                    "expirations": sorted(date(int(e[:4]), int(e[4:6]), int(e[6:8])) for e in ch.expirations),
                    "strikes": sorted(float(s) for s in ch.strikes), "source": "IBKR reqSecDefOptParams"}
        return self._call(_c, timeout=60)

    def option_quotes(self, expiries: list, strikes: list) -> list:
        def _o():
            self._need()
            from ib_async import Option
            ch = self._chain
            if ch is None:
                raise BrokerUnavailable("option chain not loaded")
            cons = [Option(self._index.symbol, e.strftime("%Y%m%d"), k, r, ch.exchange, tradingClass=ch.tradingClass,
                           currency=self.currency) for e in expiries for k in strikes for r in ("C", "P")]
            q = [c for c in self.ib.qualifyContracts(*cons) if getattr(c, "conId", 0)]
            out = []
            for c, f in self._snapshot(q):
                e = c.lastTradeDateOrContractMonth
                out.append(OptionQuoteX(expiry=date(int(e[:4]), int(e[4:6]), int(e[6:8])), strike=float(c.strike),
                                        right=c.right, bid=f["bid"], ask=f["ask"], iv=f["iv"], oi=None, volume=None,
                                        quote_ts=f["ts"], delta=f["delta"], gamma=f["gamma"], vega=f["vega"],
                                        theta=f["theta"], last=f["last"], con_id=c.conId))
            return out
        return self._call(_o, timeout=240)

    def future_front(self) -> dict:
        def _f():
            self._need()
            from ib_async import Future
            cds = self.ib.reqContractDetails(Future(self.underlying, exchange=self.exchange, currency=self.currency))
            if not cds:
                raise BrokerUnavailable("no futures contracts returned")
            today = now_ist().date()
            live = []
            for cd in cds:
                e = cd.contract.lastTradeDateOrContractMonth
                ed = date(int(e[:4]), int(e[4:6]), int(e[6:8])) if len(e) >= 8 else None
                if ed and ed >= today:
                    live.append((ed, cd))
            ed, cd = min(live, key=lambda x: x[0])
            (_, f), = self._snapshot([cd.contract], wait=2.0)
            return {"con_id": cd.contract.conId, "expiry": ed, "multiplier": float(cd.contract.multiplier or 1),
                    "size_increment": float(getattr(cd, "sizeIncrement", 0) or 0) or None,
                    "bid": f["bid"], "ask": f["ask"], "last": f["last"], "ts": f["ts"], "symbol": cd.contract.localSymbol}
        return self._call(_f, timeout=60)

    def stock_quotes(self, symbols: list) -> dict:
        def _s():
            self._need()
            from ib_async import Stock
            cons = self.ib.qualifyContracts(*[Stock(s, self.exchange, self.currency) for s in symbols])
            return {c.symbol: {"con_id": c.conId, **f} for c, f in self._snapshot(cons)}
        return self._call(_s, timeout=120)

    # ---------------------------------------------------------------- account state
    def account(self) -> dict:
        def _a():
            self._need()
            vals = self.ib.accountSummary(self.account_id or "")
            out = {"account": self.account_id, "currency": None}
            for v in vals:
                if v.tag in ("NetLiquidation", "AvailableFunds", "BuyingPower", "InitMarginReq", "MaintMarginReq",
                             "ExcessLiquidity", "TotalCashValue", "RealizedPnL", "UnrealizedPnL"):
                    try:
                        out[v.tag] = float(v.value)
                        out["currency"] = v.currency
                    except ValueError:
                        pass
            out["ts"] = now_ist().isoformat(timespec="seconds")
            return out
        return self._call(_a)

    def positions(self) -> list:
        def _p():
            self._need()
            return [{"account": p.account, "con_id": p.contract.conId, "sec_type": p.contract.secType,
                     "symbol": p.contract.localSymbol or p.contract.symbol, "right": getattr(p.contract, "right", ""),
                     "strike": getattr(p.contract, "strike", 0.0), "expiry": getattr(p.contract, "lastTradeDateOrContractMonth", ""),
                     "position": float(p.position), "avg_cost": float(p.avgCost)} for p in self.ib.positions()]
        return self._call(_p)

    def open_orders(self) -> list:
        def _o():
            self._need()
            return [{"order_ref": t.order.orderRef, "order_id": t.order.orderId, "perm_id": t.order.permId,
                     "status": t.orderStatus.status, "filled": float(t.orderStatus.filled),
                     "remaining": float(t.orderStatus.remaining), "symbol": t.contract.symbol,
                     "sec_type": t.contract.secType} for t in self.ib.openTrades()]
        return self._call(_o)

    def executions(self) -> list:
        def _e():
            self._need()
            out = []
            for f in self.ib.reqExecutions():
                ex = f.execution
                out.append({"exec_id": ex.execId, "order_ref": ex.orderRef, "ts": to_ist_naive(ex.time),
                            "side": ex.side, "shares": float(ex.shares), "price": float(ex.price),
                            "symbol": f.contract.localSymbol or f.contract.symbol, "con_id": f.contract.conId,
                            "commission": float(getattr(f.commissionReport, "commission", 0) or 0)})
            return out
        return self._call(_e)

    def trading_days_hint(self) -> dict:
        """Open / closed days from the index contract's tradingHours (IBKR covers roughly a week ahead)."""
        def _t():
            self._need()
            cds = self.ib.reqContractDetails(self._index)
            open_d, closed_d = set(), set()
            for part in (cds[0].tradingHours if cds else "").split(";"):
                if not part:
                    continue
                day = part[:8]
                try:
                    d = date(int(day[:4]), int(day[4:6]), int(day[6:8]))
                except ValueError:
                    continue
                (closed_d if "CLOSED" in part else open_d).add(d)
            return {"open": open_d, "closed": closed_d}
        try:
            return self._call(_t)
        except Exception:
            return {"open": set(), "closed": set()}

    # ---------------------------------------------------------------- orders
    def _build(self, spec: OrderSpec):
        from ib_async import ComboLeg, Contract, LimitOrder
        if len(spec.legs) == 1:
            lg = spec.legs[0]
            c = Contract(conId=lg["con_id"], exchange=self.exchange)
            self.ib.qualifyContracts(c)
            o = LimitOrder("BUY" if lg["side"] == "BUY" else "SELL", spec.quantity, round(abs(spec.limit_price), 2))
        else:
            c = Contract(symbol=self._index.symbol if self._index else self.underlying, secType="BAG",
                         currency=self.currency, exchange=self.exchange,
                         comboLegs=[ComboLeg(conId=lg["con_id"], ratio=int(lg.get("ratio", 1)), action=lg["side"],
                                             exchange=self.exchange) for lg in spec.legs])
            o = LimitOrder(spec.action, spec.quantity, round(spec.limit_price, 2))
        o.orderRef = spec.order_ref
        o.tif = spec.tif
        if self.account_id:
            o.account = self.account_id
        return c, o

    def what_if(self, spec: OrderSpec) -> dict:
        def _w():
            self._need()
            c, o = self._build(spec)
            st = self.ib.whatIfOrder(c, o)
            def num(x):
                try:
                    v = float(x)
                    return None if abs(v) > 1e300 else v
                except (TypeError, ValueError):
                    return None
            return {"init_margin_change": num(getattr(st, "initMarginChange", None)),
                    "maint_margin_change": num(getattr(st, "maintMarginChange", None)),
                    "equity_with_loan_after": num(getattr(st, "equityWithLoanAfter", None)),
                    "commission": num(getattr(st, "commission", None)), "warning": getattr(st, "warningText", "")}
        return self._call(_w)

    def place(self, spec: OrderSpec) -> dict:
        if self.readonly:
            raise BrokerUnavailable("IBKR session is read-only (IB_READONLY=true); orders cannot be placed")
        def _p():
            self._need()
            c, o = self._build(spec)
            t = self.ib.placeOrder(c, o)
            self.ib.sleep(1.0)
            self._trades[spec.order_ref] = t
            return {"order_id": t.order.orderId, "perm_id": t.order.permId, "status": t.orderStatus.status}
        return self._call(_p)

    def order_status(self, order_ref: str) -> Optional[dict]:
        def _s():
            self._need()
            t = self._trades.get(order_ref)
            if t is None:   # reconcile from IBKR after a restart or an uncertain submission
                t = next((x for x in self.ib.trades() if x.order.orderRef == order_ref), None)
            if t is None:
                return None
            return {"status": t.orderStatus.status, "filled": float(t.orderStatus.filled),
                    "remaining": float(t.orderStatus.remaining), "avg_fill_price": float(t.orderStatus.avgFillPrice or 0),
                    "order_id": t.order.orderId, "perm_id": t.order.permId,
                    "log": [str(e.message) for e in t.log if getattr(e, "message", "")][-5:]}
        return self._call(_s)

    def cancel(self, order_ref: str) -> dict:
        def _x():
            self._need()
            t = self._trades.get(order_ref) or next((x for x in self.ib.trades() if x.order.orderRef == order_ref), None)
            if t is None:
                return {"ok": False, "error": "order not found at IBKR"}
            self.ib.cancelOrder(t.order)
            self.ib.sleep(1.0)
            return {"ok": True, "status": t.orderStatus.status}
        return self._call(_x)


####################################################################################################
# 8f EXISTING-ENGINE SCORES (RPS / IV score / TQS) AND EVENT CALENDAR - external sources, never fabricated
####################################################################################################
def _http_json(url: str, payload: Optional[dict] = None, timeout: float = 8.0):
    data = None if payload is None else json.dumps(jsonable(payload)).encode()
    req = Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class EngineScoreSource:
    """Reads RPS, IV score and per-candidate TQS from the existing Options Lab engine.

    Contract (to be confirmed with the core developer - integration point I5):
      GET  {FINFLOCK_SCORES_URL}/market?symbol=NIFTY  -> {"rps": float, "iv_score": float, "as_of": iso}
      POST {FINFLOCK_SCORES_URL}/tqs  {"structure", "expiry", "legs":[...]} -> {"value": float, "coverage": float}
    Not configured or failing -> None, and every rule that needs the score reports UNAVAILABLE.
    """

    def __init__(self, base_url: Optional[str]):
        self.base = (base_url or "").rstrip("/") or None
        self.last_error = None

    @property
    def configured(self):
        return self.base is not None

    def market(self, symbol: str) -> Optional[dict]:
        if not self.base:
            return None
        try:
            return _http_json(f"{self.base}/market?symbol={symbol}")
        except Exception as e:
            self.last_error = str(e)
            return None

    def get_tqs(self, candidate) -> Optional[dict]:
        if not self.base:
            return None
        try:
            r = _http_json(f"{self.base}/tqs", {"structure": candidate.structure.value, "expiry": candidate.expiry,
                                               "legs": [asdict(l) for l in candidate.legs]})
            return {"value": float(r["value"]), "coverage": float(r.get("coverage", 0)),
                    "provenance": "Existing engine TQS"}
        except Exception as e:
            self.last_error = str(e)
            return None


class EventSource:
    """Scheduled-event calendar from the Event Risk Engine (integration point I6).
    GET {FINFLOCK_EVENTS_URL} -> {"as_of": "YYYY-MM-DD", "events": [{"date","name","impact"}]}"""

    def __init__(self, url: Optional[str]):
        self.url = url or None
        self.last_error = None

    def fetch(self) -> Optional[dict]:
        if not self.url:
            return None
        try:
            r = _http_json(self.url)
            return {"as_of": date.fromisoformat(r["as_of"]),
                    "events": [ScheduledEvent(date.fromisoformat(e["date"]), e["name"], e.get("impact", "")) for e in r["events"]]}
        except Exception as e:
            self.last_error = str(e)
            return None


####################################################################################################
# 8g MARKET STATE - one consistent snapshot per evaluation, with per-input availability and freshness
####################################################################################################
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
        if not self.chain:
            return None
        m = self.chain.get("multiplier") or 0
        return m if m > 1 else self.chain.get("size_increment")

    def atm_iv(self, expiry) -> Optional[float]:
        if self.spot is None:
            return None
        qs = [q for q in self.quotes if q.expiry == expiry and q.iv]
        if not qs:
            return None
        k = min({q.strike for q in qs}, key=lambda s: abs(s - self.spot))
        ivs = [q.iv for q in qs if q.strike == k]
        return sum(ivs) / len(ivs) if ivs else None


class DataHub:
    """Collects a MarketState from the broker gateway. Failures mark inputs unavailable; nothing is filled in."""

    def __init__(self, gateway: Optional[BrokerGateway], cfg_registry: dict, scores: EngineScoreSource, events: EventSource):
        self.gw, self.reg, self.scores, self.events = gateway, cfg_registry, scores, events

    def _strikes_needed(self, spot, strikes, step):
        """Option universe wide enough for every option strategy: +/- 2.5 expected-move-equivalents (capped)."""
        if spot is None or not strikes:
            return []
        lo, hi = spot * 0.92, spot * 1.08
        return [k for k in strikes if lo <= k <= hi and (step is None or abs(k / step - round(k / step)) < 1e-6)]

    def collect(self, with_options=True, stock_symbols: Optional[list] = None) -> MarketState:
        ms = MarketState(as_of=now_ist(), connected=False)
        hol = self.reg["market"]["known_exchange_holidays"]["value"]
        if self.gw is None or not self.gw.status().get("connected"):
            ms.calendar = SessionCalendar(hol)
            ms.inputs["ibkr"] = Input("IBKR connection", False, note="Not connected: no market, account or order data")
            return ms
        ms.connected = True
        ms.inputs["ibkr"] = Input("IBKR connection", True, ms.as_of.isoformat(timespec="seconds"), "IBKR")

        def grab(name, fn, label):
            try:
                v = fn()
                ms.inputs[name] = Input(label, True, ms.as_of.isoformat(timespec="seconds"), "IBKR")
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
        ms.iv_history = self.gw.historical_iv() or []
        ms.inputs["iv_history"] = Input("Index implied-volatility history", bool(ms.iv_history), source="IBKR",
                                        note="" if ms.iv_history else "IBKR returned no OPTION_IMPLIED_VOLATILITY history")
        hint = self.gw.trading_days_hint()
        ms.calendar = SessionCalendar(hol, hint.get("closed"), hint.get("open"), [b.ts.date() for b in ms.daily])
        ms.account = grab("account", self.gw.account, "Account summary")
        ms.broker_positions = grab("positions", self.gw.positions, "Broker positions") or []
        ms.open_orders = grab("open_orders", self.gw.open_orders, "Open orders") or []
        ms.future = grab("future", self.gw.future_front, "NIFTY front-month future")
        ms.future_daily = [b for b in (grab("future_daily", lambda: self.gw.daily_bars("future"), "Continuous futures daily bars") or [])
                           if b.ts.date() < today]
        if with_options:
            ch = grab("chain", self.gw.option_chain, "Option chain (expiries, strikes, multiplier)")
            if ch:
                strikes = ch["strikes"]
                diffs = sorted({round(b - a, 2) for a, b in zip(strikes, strikes[1:]) if b > a})
                ch["strike_step"] = diffs[0] if diffs else None
                ms.chain = ch
                exps = [e for e in ch["expirations"] if e >= today][:4]
                ks = self._strikes_needed(ms.spot, strikes, ch["strike_step"])
                ms.quotes = grab("option_quotes", lambda: self.gw.option_quotes(exps, ks), "Option quotes and greeks") or []
        ev = self.events.fetch()
        ms.events = ev
        ms.inputs["events"] = Input("Event calendar", ev is not None, None if ev is None else ev["as_of"].isoformat(),
                                    "Event Risk Engine", "" if ev else ("FINFLOCK_EVENTS_URL not set" if not self.events.url else str(self.events.last_error)))
        sc = self.scores.market(self.reg["market"]["underlying_symbol"]["value"])
        ms.scores = sc
        ms.inputs["engine_scores"] = Input("Existing engine RPS / IV score", sc is not None, source="Options Lab engine",
                                           note="" if sc else ("FINFLOCK_SCORES_URL not set" if not self.scores.configured else str(self.scores.last_error)))
        for sym in stock_symbols or []:
            try:
                ms.stocks[sym] = {"daily": [b for b in self.gw.daily_bars("stock", sym) if b.ts.date() < today]}
            except Exception as e:
                ms.stocks[sym] = {"error": str(e)}
        if stock_symbols:
            try:
                for sym, qd in self.gw.stock_quotes(stock_symbols).items():
                    ms.stocks.setdefault(sym, {})["quote"] = qd
            except Exception as e:
                ms.inputs["stocks"] = Input("Stock quotes", False, note=str(e))
        if ms.market_data_type not in (None, 1):
            ms.inputs["market_data_type"] = Input("Live market data", False, note=f"IBKR market data type {ms.market_data_type} (delayed/frozen): execution blocked")
        return ms


####################################################################################################
# 9 MARKET REGIME ENGINE - central; data-aware; confidence, evidence, conflicts, hysteresis
####################################################################################################
REGIMES = ["STRONG_UPTREND", "WEAK_UPTREND", "STRONG_DOWNTREND", "WEAK_DOWNTREND", "RANGE_BOUND",
           "HIGH_VOLATILITY", "LOW_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"]

# Bridge to the deployed board's whitelist (Figure 3), so the preserved PCS / CCS / IC logic is unchanged.
LEGACY_REGIME_BRIDGE = {"STRONG_UPTREND": "UP_TREND", "WEAK_UPTREND": "UP_TREND", "STRONG_DOWNTREND": "DOWN_TREND",
                        "WEAK_DOWNTREND": "DOWN_TREND", "RANGE_BOUND": "RANGE", "LOW_VOLATILITY": "RANGE",
                        "HIGH_VOLATILITY": "EXPANSION", "BREAKOUT_TRANSITION": "EXPANSION", "UNCERTAIN": "UNCLASSIFIED"}


class MarketRegimeEngine:
    """Classifies the market from the dimensions that are actually observed.

    Dimensions (each reports value, reading, availability):
      direction & trend strength : SMA20 vs SMA50, SMA20 slope, ADX(14) with +DI/-DI, two-session move in ATR
                                   (the deployed board's Q3 rule)
      volatility level/behaviour : ATR% percentile over 1 year, ATR expanding/contracting, realised vol
      momentum                   : 20-session rate of change sign and RSI(14)
      mean reversion             : RSI extremes and Kaufman efficiency ratio
      range vs directional       : efficiency ratio, ADX
      breakout                   : close beyond the 20-session Donchian channel; Bollinger squeeze release
      intraday structure         : spot vs today's VWAP-proxy (mean of 5-minute closes) and opening-range position
      options-implied volatility : front ATM IV vs realised; front/next IV term structure; IV percentile
      liquidity / execution      : share of near-the-money quotes with two-sided prices; median spread %
      events                     : Event Risk Engine calendar (today = shock, per the deployed board's Q1)
      breadth / participation    : no IBKR source configured -> reported UNAVAILABLE, never estimated
    Classification order (first rule that fires wins), then confidence and hysteresis are applied.
    """

    def __init__(self, cfg: Config, store: Store):
        self.cfg, self.store = cfg, store

    def p(self, name):
        return self.cfg.value("regime_engine." + name)

    def assess(self, ms: MarketState) -> dict:
        d = ms.daily
        dims, evidence, conflicts = {}, [], []
        need = self.p("min_history_sessions")
        prev = ms.calendar.previous_session(ms.as_of.date()) if ms.calendar else None
        stale = bool(d) and prev is not None and d[-1].ts.date() < prev
        if not ms.connected or ms.spot is None or len(d) < need or stale:
            why = ("IBKR not connected" if not ms.connected else "No live index price" if ms.spot is None
                   else f"Only {len(d)} completed sessions (need {need})" if len(d) < need
                   else f"Daily history ends {d[-1].ts.date()}, previous session is {prev}")
            return self._finish(ms, "UNCERTAIN", None, 0.0, dims, [why], [], why_uncertain=why)

        c = closes(d)
        atr_s = atr_series(d, 14)
        a = atr_s[-1]
        s20, s50 = sma(c, self.p("sma_fast")), sma(c, self.p("sma_slow"))
        s20_prev = sma(c[:-5], self.p("sma_fast"))
        adx, pdi, mdi = adx_series(d, self.p("adx_period"))
        adx_now, adx_5 = adx[-1], (adx[-6] if len(adx) > 6 else None)
        move2 = (ms.spot - c[-2]) / a if a else None                  # deployed board's two-session move
        gap = abs((ms.intraday[0].open if ms.intraday else ms.spot) - c[-1]) / a if a else None
        day_range = ((max(b.high for b in ms.intraday) - min(b.low for b in ms.intraday)) / a) if (a and ms.intraday) else None
        atr_pct = [x / cc if x else None for x, cc in zip(atr_s, c)]
        win = self.p("volatility_percentile_window")
        vol_pct = percentile_rank(atr_pct[-win:], atr_pct[-1])
        atr_expanding = a is not None and atr_s[-6] is not None and a > atr_s[-6] * 1.05
        rv20 = realised_vol(c, 20)
        rsi = rsi_series(c, self.p("rsi_period"))[-1]
        er = efficiency_ratio(c, self.p("efficiency_ratio_period"))
        up, lo = donchian(d, self.p("donchian_period"))
        bbw = bollinger_width_series(c, self.p("bollinger_period"))
        bb_pct = percentile_rank(bbw[-win:], bbw[-2] if len(bbw) > 1 else None)
        roc20 = (c[-1] / c[-21] - 1) if len(c) > 21 else None
        front = next((e for e in (ms.chain or {}).get("expirations", []) if e >= ms.as_of.date()), None)
        nxt = next((e for e in (ms.chain or {}).get("expirations", []) if front and e > front), None)
        iv_f, iv_n = (ms.atm_iv(front) if front else None), (ms.atm_iv(nxt) if nxt else None)
        iv_hist = [b.close for b in ms.iv_history]
        iv_pct = percentile_rank(iv_hist, iv_hist[-1]) if iv_hist else None
        events_today = None if ms.events is None else [e.name for e in ms.events["events"] if e.event_date == ms.as_of.date()]
        nq = [x for x in ms.quotes if ms.spot and abs(x.strike - ms.spot) <= 0.02 * ms.spot]
        two_sided = [x for x in nq if x.bid and x.ask and x.ask >= x.bid]
        spreads = sorted((x.ask - x.bid) / ((x.ask + x.bid) / 2) for x in two_sided if x.ask + x.bid > 0)
        vwap = (sum(b.close for b in ms.intraday) / len(ms.intraday)) if ms.intraday else None

        def dim(name, value, reading, available=True, note=""):
            dims[name] = {"value": None if value is None else (round(value, 4) if isinstance(value, float) else value),
                          "reading": reading, "available": available, "note": note}

        dim("trend_sma", None if s50 is None else (s20 - s50) / a, "UP" if s20 > s50 else "DOWN", s50 is not None)
        dim("sma20_slope_atr", None if s20_prev is None else (s20 - s20_prev) / a, "UP" if (s20_prev and s20 > s20_prev) else "DOWN")
        dim("adx", adx_now, "STRONG" if adx_now and adx_now >= self.p("adx_strong_trend") else
            "NONE" if adx_now is not None and adx_now < self.p("adx_no_trend") else "WEAK", adx_now is not None)
        dim("di_direction", None if pdi[-1] is None else pdi[-1] - mdi[-1], "UP" if (pdi[-1] or 0) > (mdi[-1] or 0) else "DOWN")
        dim("two_session_move_atr", move2, "UP" if move2 and move2 >= self.cfg.value("regime.trend_threshold_atr_2s") else
            "DOWN" if move2 and move2 <= -self.cfg.value("regime.trend_threshold_atr_2s") else "FLAT")
        dim("atr_pct_percentile", vol_pct, "HIGH" if vol_pct and vol_pct >= self.p("high_vol_percentile") else
            "LOW" if vol_pct is not None and vol_pct <= self.p("low_vol_percentile") else "NORMAL", vol_pct is not None)
        dim("atr_expanding", atr_expanding, "EXPANDING" if atr_expanding else "STABLE/CONTRACTING")
        dim("realised_vol_20d", rv20, "annualised")
        dim("momentum_roc20", roc20, "UP" if (roc20 or 0) > 0 else "DOWN", roc20 is not None)
        dim("rsi14", rsi, "OVERBOUGHT" if rsi and rsi >= 70 else "OVERSOLD" if rsi is not None and rsi <= 30 else "NEUTRAL")
        dim("efficiency_ratio", er, "RANGE" if er is not None and er <= self.p("range_efficiency_max") else "DIRECTIONAL", er is not None)
        dim("donchian_position", None, "ABOVE" if up and ms.spot > up else "BELOW" if lo and ms.spot < lo else "INSIDE", up is not None)
        dim("bollinger_width_pct", bb_pct, "SQUEEZE" if bb_pct is not None and bb_pct <= self.p("squeeze_percentile") else "NORMAL", bb_pct is not None)
        dim("shock_gap_atr", gap, "SHOCK" if gap is not None and gap > self.cfg.value("regime.shock_range_atr") else "NORMAL", gap is not None)
        dim("shock_range_atr", day_range, "SHOCK" if day_range is not None and day_range > self.cfg.value("regime.shock_range_atr") else "NORMAL",
            day_range is not None, "" if day_range is not None else "No intraday bars yet")
        dim("intraday_vs_vwap_proxy", None if vwap is None else (ms.spot - vwap) / a, "ABOVE" if vwap and ms.spot > vwap else "BELOW",
            vwap is not None, "Mean of today's 5-minute closes (IBKR index bars carry no volume)")
        dim("atm_iv_front", iv_f, "front expiry", iv_f is not None)
        dim("iv_to_rv", None if not (iv_f and rv20) else iv_f / rv20, "RICH" if (iv_f and rv20 and iv_f / rv20 > 1.1) else "CHEAP/FAIR",
            bool(iv_f and rv20))
        dim("iv_term_front_next", None if not (iv_f and iv_n) else iv_f / iv_n, "INVERTED" if (iv_f and iv_n and iv_f > iv_n) else "NORMAL",
            bool(iv_f and iv_n))
        dim("iv_percentile_1y", iv_pct, "HIGH" if iv_pct and iv_pct >= 0.8 else "LOW" if iv_pct is not None and iv_pct <= 0.2 else "NORMAL",
            iv_pct is not None, "" if iv_pct is not None else "No IBKR IV history")
        dim("liquidity_two_sided_share", (len(two_sided) / len(nq)) if nq else None, "OK" if nq and len(two_sided) / len(nq) >= 0.8 else "THIN",
            bool(nq))
        dim("liquidity_median_spread_pct", spreads[len(spreads) // 2] if spreads else None, "near-the-money", bool(spreads))
        dim("events_today", events_today, "EVENT" if events_today else "NONE", events_today is not None,
            "" if events_today is not None else "Event calendar unavailable")
        dim("breadth", None, "UNAVAILABLE", False, "No breadth / participation feed is configured; not estimated")

        # ---------------- classification (first rule that fires) ----------------
        T = self.cfg.value("regime.trend_threshold_atr_2s")
        strong, weak_lo = self.p("adx_strong_trend"), self.p("adx_no_trend")
        up_votes = [dims["trend_sma"]["reading"] == "UP", dims["sma20_slope_atr"]["reading"] == "UP",
                    dims["di_direction"]["reading"] == "UP", dims["momentum_roc20"]["reading"] == "UP",
                    dims["two_session_move_atr"]["reading"] == "UP"]
        dn_votes = [dims["trend_sma"]["reading"] == "DOWN", dims["sma20_slope_atr"]["reading"] == "DOWN",
                    dims["di_direction"]["reading"] == "DOWN", dims["momentum_roc20"]["reading"] == "DOWN",
                    dims["two_session_move_atr"]["reading"] == "DOWN"]
        nu, nd = sum(up_votes), sum(dn_votes)
        shock = dims["shock_gap_atr"]["reading"] == "SHOCK" or dims["shock_range_atr"]["reading"] == "SHOCK" or bool(events_today)
        extreme_vol = vol_pct is not None and vol_pct >= self.p("extreme_vol_percentile") and atr_expanding
        breakout = dims["donchian_position"]["reading"] in ("ABOVE", "BELOW") and (
            (adx_now is not None and adx_5 is not None and adx_now > adx_5 and adx_5 < strong) or (bb_pct is not None and bb_pct <= self.p("squeeze_percentile")))
        rangey = (adx_now is not None and adx_now < weak_lo) and (er is not None and er <= self.p("range_efficiency_max")) and abs(move2 or 0) < T

        if shock:
            label = "HIGH_VOLATILITY"
            evidence.append("Shock or scheduled event today (deployed board Q1: gap or range > %.1f ATR, or event)" % self.cfg.value("regime.shock_range_atr"))
        elif extreme_vol:
            label = "HIGH_VOLATILITY"
            evidence.append(f"ATR% in the top decile of the last year ({vol_pct:.0%}) and expanding")
        elif breakout:
            label = "BREAKOUT_TRANSITION"
            evidence.append(f"Spot {dims['donchian_position']['reading'].lower()} the {self.p('donchian_period')}-session channel "
                            f"with {'rising ADX from a low level' if adx_5 and adx_now and adx_now > adx_5 else 'a Bollinger squeeze'}")
        elif adx_now is not None and adx_now >= strong and (nu >= 4 or nd >= 4):
            label = "STRONG_UPTREND" if nu >= 4 else "STRONG_DOWNTREND"
            evidence.append(f"ADX {adx_now:.1f} >= {strong} with {max(nu, nd)}/5 direction signals agreeing")
        elif rangey:
            label = "LOW_VOLATILITY" if (vol_pct is not None and vol_pct <= self.p("low_vol_percentile")) else "RANGE_BOUND"
            evidence.append(f"ADX {adx_now:.1f} < {weak_lo}, efficiency ratio {er:.2f} <= {self.p('range_efficiency_max')}, two-session move {move2:+.2f} ATR within +/-{T}")
            if label == "LOW_VOLATILITY":
                evidence.append(f"ATR% in the bottom quintile ({vol_pct:.0%})")
        elif nu >= 3 and nu > nd:
            label = "WEAK_UPTREND"
            evidence.append(f"{nu}/5 direction signals up, ADX {adx_now if adx_now is None else round(adx_now, 1)} below the strong-trend level")
        elif nd >= 3 and nd > nu:
            label = "WEAK_DOWNTREND"
            evidence.append(f"{nd}/5 direction signals down, ADX {adx_now if adx_now is None else round(adx_now, 1)} below the strong-trend level")
        else:
            label = "UNCERTAIN"
            evidence.append(f"Direction signals split {nu} up / {nd} down without a range signature")

        # ---------------- conflicts and confidence ----------------
        if label in ("STRONG_UPTREND", "WEAK_UPTREND") and dims["rsi14"]["reading"] == "OVERBOUGHT":
            conflicts.append("RSI overbought: trend may be stretched")
        if label in ("STRONG_DOWNTREND", "WEAK_DOWNTREND") and dims["rsi14"]["reading"] == "OVERSOLD":
            conflicts.append("RSI oversold: downtrend may be stretched")
        if label.endswith("UPTREND") and dims["intraday_vs_vwap_proxy"]["reading"] == "BELOW" and dims["intraday_vs_vwap_proxy"]["available"]:
            conflicts.append("Trading below today's average price")
        if label.endswith("DOWNTREND") and dims["intraday_vs_vwap_proxy"]["reading"] == "ABOVE" and dims["intraday_vs_vwap_proxy"]["available"]:
            conflicts.append("Trading above today's average price")
        if label in ("RANGE_BOUND", "LOW_VOLATILITY") and dims["iv_term_front_next"]["reading"] == "INVERTED":
            conflicts.append("Front IV above next expiry: market pricing near-term movement")
        if label in ("RANGE_BOUND", "LOW_VOLATILITY") and dims["donchian_position"]["reading"] != "INSIDE":
            conflicts.append("Spot outside the 20-session channel")
        if dims["liquidity_two_sided_share"]["reading"] == "THIN":
            conflicts.append("Thin near-the-money option liquidity")
        # Confidence = share of the label's own supporting signals that agree, minus 0.1 per conflict.
        if label.endswith("TREND"):
            agree = max(nu, nd) / 5
        elif label in ("RANGE_BOUND", "LOW_VOLATILITY"):
            agree = sum([adx_now is not None and adx_now < weak_lo, er is not None and er <= self.p("range_efficiency_max"),
                         abs(move2 or 0) < T, dims["donchian_position"]["reading"] == "INSIDE", not atr_expanding]) / 5
        elif label == "BREAKOUT_TRANSITION":
            side_up = dims["donchian_position"]["reading"] == "ABOVE"
            agree = sum([True, adx_now is not None and adx_5 is not None and adx_now > adx_5, atr_expanding,
                         bb_pct is not None and bb_pct <= self.p("squeeze_percentile"), (nu if side_up else nd) >= 3]) / 5
        elif label == "HIGH_VOLATILITY":
            agree = 1.0 if shock else 0.8      # shock/event is an observed fact; extreme-percentile reading is a judgement
        else:
            agree = 0.0
        confidence = max(0.0, min(1.0, agree - 0.1 * len(conflicts)))
        if label != "UNCERTAIN" and label != "HIGH_VOLATILITY" and confidence < self.p("min_confidence"):
            conflicts.append(f"Confidence {confidence:.0%} below {self.p('min_confidence'):.0%}: reported as UNCERTAIN")
            evidence.append(f"Raw reading was {label}")
            label = "UNCERTAIN"
        vol_state = dims["atr_pct_percentile"]["reading"]
        return self._finish(ms, label, vol_state, confidence, dims, evidence, conflicts)

    def _finish(self, ms, observed, vol_state, confidence, dims, evidence, conflicts, why_uncertain=None):
        """Hysteresis: a new observed regime replaces the confirmed one only after N consecutive observations.
        UNCERTAIN caused by missing/stale data is applied immediately (never keep trading on old certainty)."""
        n = self.p("confirmation_evaluations")
        hist = self.store.query("SELECT observed, confirmed FROM regime_log ORDER BY id DESC LIMIT ?", (n,))
        prev_confirmed = hist[0]["confirmed"] if hist else None
        if why_uncertain or prev_confirmed is None:
            confirmed, transition = observed, (prev_confirmed is not None and prev_confirmed != observed)
            pending = None
        else:
            recent = [observed] + [h["observed"] for h in hist[:n - 1]]
            if observed != prev_confirmed and len(recent) >= n and all(r == observed for r in recent):
                confirmed, transition, pending = observed, True, None
            else:
                confirmed, transition = prev_confirmed, False
                pending = observed if observed != prev_confirmed else None
        payload = {"as_of": ms.as_of, "observed": observed, "confirmed": confirmed, "confidence": round(confidence, 3),
                   "vol_state": vol_state, "transition": transition, "pending_regime": pending,
                   "confirmation_needed": n, "dimensions": dims, "evidence": evidence, "conflicts": conflicts,
                   "data_freshness": {k: asdict(v) for k, v in ms.inputs.items()},
                   "legacy_regime": LEGACY_REGIME_BRIDGE[confirmed], "data_uncertain": bool(why_uncertain)}
        self.store.execute("INSERT INTO regime_log(ts,observed,confirmed,confidence,vol_state,payload) VALUES(?,?,?,?,?,?)",
                           (ms.as_of.isoformat(timespec="seconds"), observed, confirmed, confidence, vol_state,
                            json.dumps(jsonable(payload))))
        return payload

    def legacy_regime_dict(self, assessment: dict, ms: MarketState) -> dict:
        """Builds the deployed board's regime dict so the preserved PCS/CCS/IC eligibility runs unchanged."""
        legacy = assessment["legacy_regime"]
        wl = self.cfg.value("regime.regime_whitelist")
        return {"regime": legacy, "reason": assessment["evidence"], "nodes": {}, "supporting": {},
                "permitted_structures": wl.get(legacy, []), "whitelist_mode": self.cfg.mode("regime.regime_whitelist").value,
                "decision_time": decision_time_check(ms.as_of, self.cfg).to_dict(), "provenance": "IBKR"}


####################################################################################################
# 10 STRATEGY-REGIME MATRIX (central relationship) AND STRATEGY BASE
####################################################################################################
FAMILIES = {"PREMIUM_SELLING": "Premium selling", "TIME_SPREAD": "Time spread", "LONG_VOLATILITY": "Long volatility",
            "FUTURES_SIGNAL": "Futures signal", "ALLOCATION": "Allocation"}

STRATEGY_MATRIX = {
    "rps_auto_selector": {"name": "RPS Options Auto Selector", "family": "PREMIUM_SELLING",
        "suitable": ["RANGE_BOUND", "LOW_VOLATILITY", "WEAK_UPTREND", "WEAK_DOWNTREND", "STRONG_UPTREND", "STRONG_DOWNTREND"],
        "unsuitable": ["HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"],
        "supports": "A structure whose own regime fit, TQS band and economics all pass",
        "invalidates": "Shock or event day, unclassified market, missing engine scores",
        "risk": "Inherits the chosen structure's defined risk",
        "data": ["chain", "option_quotes", "engine_scores", "daily"]},
    "put_credit_spread": {"name": "Put Credit Spread", "family": "PREMIUM_SELLING",
        "suitable": ["STRONG_UPTREND", "WEAK_UPTREND"], "conditional": ["RANGE_BOUND", "LOW_VOLATILITY"],
        "unsuitable": ["STRONG_DOWNTREND", "WEAK_DOWNTREND", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"],
        "supports": "Market moving away from or holding above the short put", "invalidates": "Confirmed down-trend or shock",
        "risk": "Loss below the short put, capped at width minus credit", "data": ["chain", "option_quotes", "daily"]},
    "call_credit_spread": {"name": "Call Credit Spread", "family": "PREMIUM_SELLING",
        "suitable": ["STRONG_DOWNTREND", "WEAK_DOWNTREND"], "conditional": ["RANGE_BOUND", "LOW_VOLATILITY"],
        "unsuitable": ["STRONG_UPTREND", "WEAK_UPTREND", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"],
        "supports": "Market moving away from or capped below the short call", "invalidates": "Confirmed up-trend or shock (the 6 Nov loss)",
        "risk": "Loss above the short call, capped at width minus credit", "data": ["chain", "option_quotes", "daily"]},
    "delta_put_credit_spread": {"name": "Delta Put Credit Spread", "family": "PREMIUM_SELLING",
        "suitable": ["STRONG_UPTREND", "WEAK_UPTREND"], "conditional": ["RANGE_BOUND"],
        "unsuitable": ["STRONG_DOWNTREND", "WEAK_DOWNTREND", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN", "LOW_VOLATILITY"],
        "supports": "Live put deltas available; premium adequate at the target delta", "invalidates": "No strike within the delta band",
        "risk": "Width set by deltas, so maximum loss varies with volatility", "data": ["chain", "option_quotes"]},
    "iron_condor": {"name": "Iron Condor", "family": "PREMIUM_SELLING",
        "suitable": ["RANGE_BOUND", "LOW_VOLATILITY"], "conditional": [],
        "unsuitable": ["STRONG_UPTREND", "STRONG_DOWNTREND", "WEAK_UPTREND", "WEAK_DOWNTREND", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"],
        "supports": "Contained two-session move, low ADX", "invalidates": "Trend or shock",
        "risk": "Two loss sides; combined touch probability capped", "data": ["chain", "option_quotes", "daily"]},
    "iron_butterfly": {"name": "Iron Butterfly", "family": "PREMIUM_SELLING",
        "suitable": ["LOW_VOLATILITY", "RANGE_BOUND"], "conditional": [],
        "unsuitable": ["STRONG_UPTREND", "STRONG_DOWNTREND", "WEAK_UPTREND", "WEAK_DOWNTREND", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"],
        "supports": "Price pinned near the ATM strike, premium rich", "invalidates": "Directional drift or volatility expansion",
        "risk": "Short ATM straddle with long wings: high gamma near expiry", "data": ["chain", "option_quotes"]},
    "calendar_call": {"name": "Calendar Call Strategy", "family": "TIME_SPREAD",
        "suitable": ["RANGE_BOUND", "LOW_VOLATILITY", "WEAK_UPTREND"], "conditional": [],
        "unsuitable": ["STRONG_UPTREND", "STRONG_DOWNTREND", "WEAK_DOWNTREND", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"],
        "supports": "Front IV at least as rich as the back month; spot near the strike", "invalidates": "Inverted risk in the back month, large move away",
        "risk": "Debit at risk; back-month IV collapse; two-expiry fill risk", "data": ["chain", "option_quotes"]},
    "long_atm_straddle": {"name": "Long ATM Straddle", "family": "LONG_VOLATILITY",
        "suitable": ["BREAKOUT_TRANSITION", "LOW_VOLATILITY"], "conditional": ["RANGE_BOUND"],
        "unsuitable": ["HIGH_VOLATILITY", "STRONG_UPTREND", "STRONG_DOWNTREND", "UNCERTAIN"],
        "supports": "Options not rich (IV/RV <= limit) ahead of an expected expansion", "invalidates": "Rich IV, volatility already expanded",
        "risk": "Premium paid; time decay", "data": ["chain", "option_quotes", "daily"]},
    "cash_secured_put": {"name": "Cash-Secured Put", "family": "PREMIUM_SELLING",
        "suitable": ["STRONG_UPTREND", "WEAK_UPTREND"], "conditional": ["RANGE_BOUND"],
        "unsuitable": ["STRONG_DOWNTREND", "WEAK_DOWNTREND", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"],
        "supports": "Willingness to hold strike x lot in cash", "invalidates": "Insufficient cash or down-trend",
        "risk": "Undefined below the strike to zero; cash settlement (index) or assignment (stock)", "data": ["chain", "option_quotes", "account"]},
    "donchian_breakout": {"name": "Donchian Breakout", "family": "FUTURES_SIGNAL",
        "suitable": ["BREAKOUT_TRANSITION", "STRONG_UPTREND", "STRONG_DOWNTREND"], "conditional": ["WEAK_UPTREND", "WEAK_DOWNTREND"],
        "unsuitable": ["RANGE_BOUND", "LOW_VOLATILITY", "UNCERTAIN"],
        "supports": "Close beyond the channel with expanding trend strength", "invalidates": "Close back inside the channel",
        "risk": "Open-ended futures exposure; gap risk beyond the stop", "data": ["future", "future_daily"]},
    "sma_crossover": {"name": "SMA Crossover", "family": "FUTURES_SIGNAL",
        "suitable": ["STRONG_UPTREND", "STRONG_DOWNTREND", "WEAK_UPTREND", "WEAK_DOWNTREND"], "conditional": ["BREAKOUT_TRANSITION"],
        "unsuitable": ["RANGE_BOUND", "LOW_VOLATILITY", "UNCERTAIN"],
        "supports": "Confirmed cross in the direction of the long trend", "invalidates": "Reverse cross",
        "risk": "Open-ended futures exposure; whipsaw", "data": ["future", "future_daily"]},
    "rsi_mean_reversion": {"name": "RSI Mean Reversion", "family": "FUTURES_SIGNAL",
        "suitable": ["RANGE_BOUND", "WEAK_UPTREND", "WEAK_DOWNTREND"], "conditional": ["LOW_VOLATILITY"],
        "unsuitable": ["STRONG_UPTREND", "STRONG_DOWNTREND", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"],
        "supports": "Extreme RSI that is turning, in the direction of the long trend", "invalidates": "Strong trend (extremes persist)",
        "risk": "Open-ended futures exposure; catching a falling market", "data": ["future", "future_daily"]},
    "vol_target_momentum": {"name": "Volatility-Target Momentum", "family": "FUTURES_SIGNAL",
        "suitable": ["STRONG_UPTREND", "STRONG_DOWNTREND", "WEAK_UPTREND", "WEAK_DOWNTREND"], "conditional": ["BREAKOUT_TRANSITION", "HIGH_VOLATILITY"],
        "unsuitable": ["RANGE_BOUND", "UNCERTAIN"],
        "supports": "Persistent multi-month momentum; size scaled to volatility", "invalidates": "Momentum sign flip",
        "risk": "Open-ended futures exposure; size shrinks as volatility rises", "data": ["future", "future_daily", "account"]},
    "fixed_weight_rebalance": {"name": "Fixed-Weight Rebalance", "family": "ALLOCATION",
        "suitable": REGIMES, "conditional": [], "unsuitable": [],
        "supports": "Weights drifted beyond the band", "invalidates": "No target portfolio, missing prices",
        "risk": "Market exposure of the whole portfolio; concentration and costs", "data": ["account", "positions", "stocks"]},
}


def regime_fit(sid: str, regime: str) -> dict:
    m = STRATEGY_MATRIX[sid]
    if regime in m["suitable"]:
        return {"fit": "SUITABLE", "score": 1.0, "reason": f"{m['name']} is suited to {regime}"}
    if regime in m.get("conditional", []):
        return {"fit": "CONDITIONAL", "score": 0.5, "reason": f"{m['name']} is conditionally suited to {regime}"}
    return {"fit": "UNSUITABLE", "score": 0.0, "reason": f"{m['name']} is not suited to {regime}"}


@dataclass
class Opportunity:
    """One concrete trade candidate from any strategy, in a common shape for ranking, review and execution."""
    candidate_id: str
    strategy: str
    instrument: str                   # OPTIONS / FUTURES / EQUITIES
    description: str
    legs: list                        # [{con_id, sec_type, symbol, expiry, strike, right, side, ratio, bid, ask, quote_ts}]
    quantity: int                     # IBKR order units
    lots: float
    entry_net: Optional[float]        # per unit: + credit received, - debit paid (options); entry price (futures)
    max_loss: Optional[float]
    max_profit: Optional[float]
    capital_required: Optional[float]
    net_ev: Optional[float]
    pop: Optional[float]
    breach: Optional[float]
    defined_risk: bool
    checks: list                      # CheckResult
    exit_plan: dict
    metrics: dict = field(default_factory=dict)
    flags: dict = field(default_factory=dict)
    direction: Optional[str] = None   # LONG / SHORT / NEUTRAL
    stage: str = "SIGNAL"
    rank: Optional[int] = None
    rank_reason: str = ""
    reason: str = ""

    @property
    def rank_key(self):
        return None if (self.net_ev is None or not self.max_loss) else self.net_ev / self.max_loss

    def status(self):
        st = status_from_checks(self.checks)
        return st

    def to_dict(self):
        d = asdict(self)
        d["checks"] = [c.to_dict() for c in self.checks]
        d["validation"] = status_from_checks(self.checks).value
        d["rank_key"] = self.rank_key
        return jsonable(d)


@dataclass
class EvalContext:
    cfg: Config
    ms: MarketState
    regime: dict
    store: Store
    scores: EngineScoreSource
    budget_nlv: Optional[float]
    open_positions: list
    run_id: str

    @property
    def today(self):
        return self.ms.as_of.date()


def chk(cfg, path, rule_id, label, group, observed, threshold, comparator, status=None, detail="", mode=None):
    if status is None:
        status = compare(observed, threshold, comparator)
    return make(cfg, path, rule_id, label, group, observed, threshold, comparator, status, detail, mode=mode)


def fact(rule_id, label, group, observed, ok, detail="", source="Strategy logic", value_status="IMPLEMENTATION_DEFAULT",
         mode=RuleMode.ENFORCED, threshold=None, comparator="is"):
    return CheckResult(rule_id, label, group, observed, threshold, comparator,
                       CheckStatus.PASS if ok is True else CheckStatus.FAIL if ok is False else CheckStatus.UNAVAILABLE,
                       mode, source, value_status, detail)


class Strategy(abc.ABC):
    sid: str = ""
    instrument = "OPTIONS"
    defined_risk = True

    def __init__(self):
        m = STRATEGY_MATRIX[self.sid]
        self.name, self.family = m["name"], m["family"]

    def params(self, cfg):
        return {k: v["value"] for k, v in cfg.registry.get("strategies", {}).get(self.sid, {}).items()}

    def param_meta(self, cfg):
        return cfg.registry.get("strategies", {}).get(self.sid, {})

    def missing_inputs(self, ms: MarketState) -> list:
        out = []
        for k in STRATEGY_MATRIX[self.sid]["data"]:
            inp = ms.inputs.get(k)
            if inp is None or not inp.available:
                out.append(k if inp is None else f"{inp.name}: {inp.note or 'unavailable'}")
        return out

    @abc.abstractmethod
    def evaluate(self, ctx: EvalContext) -> dict:
        """-> {"signal": bool, "signal_checks": [CheckResult], "opportunities": [Opportunity], "explanation": str}"""

    @abc.abstractmethod
    def manage(self, pos: dict, ctx: EvalContext, marks: dict) -> Optional[dict]:
        """-> None (hold) or {"reason": str, "rule": str} to exit."""

    def describe(self, cfg) -> dict:
        m = STRATEGY_MATRIX[self.sid]
        return {"id": self.sid, "name": self.name, "family": self.family, "family_label": FAMILIES[self.family],
                "instrument": self.instrument, "defined_risk": self.defined_risk, "suitable": m["suitable"],
                "conditional": m.get("conditional", []), "unsuitable": m["unsuitable"], "supports": m["supports"],
                "invalidates": m["invalidates"], "risk": m["risk"], "data": m["data"],
                "parameters": [{"name": k, **v} for k, v in self.param_meta(cfg).items()],
                "logic": (self.__doc__ or "").strip()}


####################################################################################################
# 11 OPTION STRATEGIES
####################################################################################################
def quote_index(ms):
    return {(q.expiry, q.right, q.strike): q for q in ms.quotes}


def expiries_in_window(ctx, lo, hi):
    out = []
    for e in (ctx.ms.chain or {}).get("expirations", []):
        if e <= ctx.today:
            continue
        dte = len(ctx.ms.calendar.trading_days(ctx.today + timedelta(days=1), e))
        if lo <= dte <= hi and ctx.ms.calendar.is_trading_day(e):
            out.append((e, dte))
    return out


def years_to(ctx, expiry):
    end = datetime.combine(expiry, session_close_for(expiry))
    return max((end - ctx.ms.as_of).total_seconds(), 0.0) / (365.0 * 86400.0)


def model_vol(ctx, expiry):
    vs = ctx.cfg.value("probability.volatility_source")
    if vs == "atm_iv_flat":
        return ctx.ms.atm_iv(expiry), "atm_iv_flat"
    return realised_vol(closes(ctx.ms.daily), 20), "realised_vol"


def opt_leg(q, side, lot_units_per_lot=1):
    age = (now_ist() - q.quote_ts).total_seconds() if q.quote_ts else None
    return {"con_id": q.con_id, "sec_type": "OPT", "expiry": q.expiry, "strike": q.strike, "right": q.right, "side": side,
            "ratio": 1, "bid": q.bid, "ask": q.ask, "iv": q.iv, "delta": q.delta, "quote_ts": q.quote_ts,
            "quote_age_s": None if age is None else round(age, 1)}


def board_leg(lg):
    return Leg(lg["right"], lg["strike"], lg["side"], lg["expiry"], lg["bid"], lg["ask"], lg.get("iv"), None, lg.get("quote_age_s"))


def natural_net(legs):
    """Executable net per unit: + credit / - debit. Sells at bid, buys at ask."""
    if any(lg["bid"] is None or lg["ask"] is None for lg in legs):
        return None
    return sum(lg["bid"] if lg["side"] == "SELL" else -lg["ask"] for lg in legs)


def round_trip_cost(legs, lot, cfg):
    total = 0.0
    for lg in legs:
        px = lg["bid"] if lg["side"] == "SELL" else lg["ask"]
        total += fill_cost(px, lg["side"], lot, cfg)["total"]
        total += fill_cost(px, "BUY" if lg["side"] == "SELL" else "SELL", lot, cfg)["total"]
    return total


def common_option_checks(ctx, legs, struct_min_dte_path, dte):
    cfg = ctx.cfg
    out = []
    for lg in legs:
        out += leg_checks(board_leg(lg), cfg, f"{lg['side']} {int(lg['strike'])}{lg['right']} {lg['expiry']:%d%b}")
    out.append(chk(cfg, "dte.existing_min_dte", "T0", "Trading DTE >= existing minimum", "dte", dte, cfg.value("dte.existing_min_dte"), ">="))
    if struct_min_dte_path:
        out.append(chk(cfg, struct_min_dte_path, "T1", "Trading DTE >= structure minimum", "dte", dte, cfg.value(struct_min_dte_path), ">="))
    out.append(chk(cfg, "dte.max_dte_cap", "T2", "Trading DTE <= proposed cap", "dte", dte, cfg.value("dte.max_dte_cap"), "<="))
    ts = [lg["quote_ts"] for lg in legs if lg["quote_ts"]]
    skew = (max(ts) - min(ts)).total_seconds() if len(ts) == len(legs) and ts else None
    out.append(fact("D7", "Leg quotes taken within 15 s of each other", "data", None if skew is None else round(skew, 1),
                    None if skew is None else skew <= 15, "Multi-leg timestamp consistency", threshold=15, comparator="<="))
    return out


def economics_checks(ctx, net_ev, max_loss, credit_inr, rt_cost, pop, pop_path, credit_floor=None, credit_floor_obs=None,
                     credit_floor_label="Credit / width >= floor", credit_floor_status="IMPLEMENTATION_DEFAULT", credit_floor_src=""):
    cfg = ctx.cfg
    out = [chk(cfg, "economics.net_ev_min_inr", "E1", "Net EV after real costs >= floor", "economics",
               None if net_ev is None else round(net_ev, 2), cfg.value("economics.net_ev_min_inr"), ">=")]
    budget = None if ctx.budget_nlv is None else cfg.value("economics.max_loss_pct_nlv") * ctx.budget_nlv
    out.append(chk(cfg, "economics.max_loss_pct_nlv", "E2", "Max loss <= per-position budget", "economics",
                   None if max_loss is None else round(max_loss, 2), None if budget is None else round(budget, 2), "<=",
                   status=CheckStatus.UNAVAILABLE if budget is None else None,
                   detail="Budget = 6% x min(IBKR NLV, policy capital)" if budget else "Account value unavailable"))
    if credit_inr is not None and credit_inr > 0:
        out.append(chk(cfg, "economics.min_credit_to_cost", "E4", "Credit / round-trip cost >= floor", "economics",
                       round(credit_inr / rt_cost, 3) if rt_cost else None, cfg.value("economics.min_credit_to_cost"), ">="))
    if credit_floor is not None:
        out.append(fact("E3", credit_floor_label, "economics", None if credit_floor_obs is None else round(credit_floor_obs, 4),
                        None if credit_floor_obs is None else credit_floor_obs >= credit_floor, source=credit_floor_src,
                        value_status=credit_floor_status, threshold=credit_floor, comparator=">="))
    if pop_path:
        floor = cfg.value(pop_path) if "." in pop_path and not pop_path.startswith("strategies.") else None
        if floor is None:
            sid, name = pop_path.split(".")[1:]
            floor = cfg.registry["strategies"][sid][name]["value"]
            out.append(fact("P3", "POP >= structure floor", "probability", None if pop is None else round(pop, 4),
                            None if pop is None else pop >= floor, source=cfg.registry["strategies"][sid][name]["source"],
                            value_status=cfg.registry["strategies"][sid][name]["status"], threshold=floor, comparator=">="))
        else:
            out.append(chk(cfg, pop_path, "P3", "POP >= structure floor", "probability", None if pop is None else round(pop, 4), floor, ">="))
    return out


class LegacyBoardStrategy(Strategy):
    """Wraps the deployed board's PCS / CCS / Iron Condor pipeline without changing it: the board's eligibility,
    candidate generation (existing / horizon-scaled strikes by rollout stage), costs, probability and the
    full rule set (D*, S*, P*, RA, K1, T*, B*, Q1, E*) run exactly as before. Only the inputs now come from IBKR."""
    structure = ""

    def evaluate(self, ctx):
        res = LEGACY_CACHE.get(ctx.run_id) or run_legacy_board(ctx)
        LEGACY_CACHE.clear()
        LEGACY_CACHE[ctx.run_id] = res
        if res.get("unavailable"):
            return {"signal": False, "signal_checks": [], "opportunities": [], "explanation": res["unavailable"]}
        rows = [r for r in res["rows"] if r["candidate"].structure.value == self.structure]
        struct = res["structures"].get(self.structure, {})
        sig_checks = struct.get("_check_objs", [])
        opps = []
        lot = ctx.ms.lot_size()
        qi = quote_index(ctx.ms)
        for r in rows:
            c = r["candidate"]
            m = c.metrics
            legs = []
            for l in c.legs:
                q = qi.get((l.expiry, l.right, l.strike))
                legs.append({"con_id": getattr(q, "con_id", None), "sec_type": "OPT", "expiry": l.expiry, "strike": l.strike,
                             "right": l.right, "side": l.side, "ratio": 1, "bid": l.bid, "ask": l.ask, "iv": l.iv,
                             "delta": getattr(q, "delta", None), "quote_ts": getattr(q, "quote_ts", None), "quote_age_s": l.quote_age_s})
            ep = {k: v["value"] for k, v in ctx.cfg.registry["exit_plan"].items() if not k.startswith("_")}
            opps.append(Opportunity(
                candidate_id=f"{self.sid}:{c.candidate_id}", strategy=self.sid, instrument="OPTIONS",
                description=f"{self.name} {c.expiry:%d %b} " + " / ".join(f"{'S' if l.side == 'SELL' else 'B'} {int(l.strike)}{l.right}" for l in c.legs),
                legs=legs, quantity=order_units(ctx), lots=ctx.cfg.value("capital.lots_per_position"),
                entry_net=m.get("credit_exec"), max_loss=m.get("max_loss_inr"), max_profit=m.get("credit_inr"),
                capital_required=m.get("max_loss_inr"), net_ev=m.get("net_ev_inr"), pop=m.get("pop"),
                breach=m.get("breach_either") if self.structure == "IRON_CONDOR" else m.get("breach_max_side"),
                defined_risk=True, checks=r["checks"],
                exit_plan={"type": "credit", "loss_limit_credit_multiple": ep["loss_limit_credit_multiple"],
                           "profit_target_pct": ep["profit_target_pct_max_profit"], "close_before_expiry": True,
                           "expiry": c.expiry}, metrics={k: v for k, v in m.items() if k not in ("checks", "structure_checks")},
                flags=c.metric_flags, direction="NEUTRAL" if self.structure == "IRON_CONDOR" else ("LONG" if self.structure == "PUT_CREDIT_SPREAD" else "SHORT"),
                reason=r.get("reason", "")))
        any_eligible = any(status_from_checks(o.checks) == DecisionStatus.ELIGIBLE for o in opps)
        return {"signal": bool(opps) and struct.get("status") != "REJECTED", "signal_checks": sig_checks, "opportunities": opps,
                "explanation": ("Board pipeline produced " + str(len(opps)) + " candidates; " +
                                ("at least one passes every enforced rule" if any_eligible else "none passes every enforced rule"))}

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks)


LEGACY_CACHE: dict = {}


def order_units(ctx) -> int:
    """IBKR order quantity for one lot. NSE options on IBKR carry the lot in the multiplier when it is > 1;
    otherwise quantity is in units and must be a multiple of the size increment. Verify on paper (README)."""
    lots = ctx.cfg.value("capital.lots_per_position")
    ch = ctx.ms.chain or {}
    return int(lots if (ch.get("multiplier") or 0) > 1 else lots * (ch.get("size_increment") or 1))


def run_legacy_board(ctx) -> dict:
    ms, cfg = ctx.ms, ctx.cfg
    if not ms.connected or ms.spot is None or not ms.daily or not ms.chain or not ms.quotes:
        return {"unavailable": "Board pipeline needs IBKR spot, daily history, option chain and quotes: " +
                ", ".join(k for k in ("spot", "daily", "chain", "option_quotes") if not ms.inputs.get(k, Input(k, False)).available)}
    lot = ms.lot_size()
    cfg.registry["lot_size"]["value"] = lot
    cfg.registry["lot_size"]["source"] = "IBKR contract multiplier / size increment (date-aware)"
    if ms.chain.get("strike_step"):
        cfg.registry["strike_step"]["value"] = ms.chain["strike_step"]
    cfg.registry["economics"]["nlv_inr"]["value"] = ctx.budget_nlv
    d = ms.daily
    hist_days = [b.ts.date() for b in d]
    snap = MarketSnapshot(
        scenario_id="live", provenance="IBKR", as_of=ms.as_of, spot=ms.spot, spot_ts=ms.spot_ts,
        session_open=ms.intraday[0].open if ms.intraday else None,
        session_high=max(b.high for b in ms.intraday) if ms.intraday else None,
        session_low=min(b.low for b in ms.intraday) if ms.intraday else None,
        daily_closes=[(b.ts.date(), b.close) for b in d[-10:]], anchor_close=d[-1].close, anchor_date=d[-1].ts.date(),
        atr=atr(d, cfg.value("regime_engine.adx_period")), atr_asof=d[-1].ts.date(), atr_multiplier=0.75,
        iv_score=(ms.scores or {}).get("iv_score"), rps=(ms.scores or {}).get("rps"), realised_vol=realised_vol(closes(d), 20),
        iv_change_pct=None, atm_iv_by_expiry={e: ms.atm_iv(e) for e in ms.chain["expirations"][:4]},
        trading_days=ms.calendar.trading_days(hist_days[0], ctx.today + timedelta(days=70)), holidays=[],
        events=None if ms.events is None else ms.events["events"], events_asof=None if ms.events is None else ms.events["as_of"],
        expiries=[e for e in ms.chain["expirations"] if e > ctx.today][:3])
    instances = []
    for sid, struct in (("put_credit_spread", "PUT_CREDIT_SPREAD"), ("call_credit_spread", "CALL_CREDIT_SPREAD"), ("iron_condor", "IRON_CONDOR")):
        mine = [p for p in ctx.open_positions if p["strategy"] == sid]
        pending = [p for p in mine if p["status"] in ("PENDING_ENTRY", "PENDING_EXIT")]
        last_loss = ctx.store.query("SELECT closed_at FROM positions WHERE strategy=? AND realised_pnl<0 ORDER BY closed_at DESC LIMIT 1", (sid,))
        instances.append(InstanceStatus(
            instance_id=sid, name=STRATEGY_MATRIX[sid]["name"], profile=cfg.value("strategy_profiles." + sid), structures=[struct],
            state=InstanceState.PENDING_ENTRY if pending else InstanceState.OPEN if mine else InstanceState.FLAT,
            monitoring_active=ms.connected,
            open_positions=[OpenPosition(sid, struct, date.fromisoformat(json.loads(p["legs"])[0]["expiry"]), [], datetime.fromisoformat(p["opened_at"])) for p in mine if p["status"] == "OPEN"],
            pending_order_ref=pending[0]["entry_order_ref"] if pending else None,
            last_loss_exit_ts=datetime.fromisoformat(last_loss[0]["closed_at"]) if last_loss and last_loss[0]["closed_at"] else None))
    mchecks = market_checks(snap, cfg)
    regime_dict = {**ctx.regime["legacy_dict"]}
    structs = evaluate_structures(snap, regime_dict, mchecks, instances, cfg)
    cands = legacy_generate_candidates(snap, ms.quotes, structs, cfg, ctx.scores)
    rows = []
    for c in cands:
        st, allc = candidate_status(c)
        rows.append({"candidate": c, "status": st, "checks": allc})
    legacy_rank(rows)
    for r in rows:
        r["reason"] = decision_record(r, cfg, "IBKR")["reason"]
    return {"rows": rows, "structures": structs, "market_checks": mchecks}


class PutCreditSpread(LegacyBoardStrategy):
    """Preserved deployed-board Put Credit Spread: |delta| 0.20 short put (stage < 3) or the horizon-scaled strike
    (stage 3), 100-point wing, executable credit, per-leg costs, POP / breach from the board's model, and every
    board rule (freshness, anchor, state machine, profile gates, regime alignment, DTE, breach caps, POP floor,
    TQS, net EV, loss budget, credit floors)."""
    sid, structure = "put_credit_spread", "PUT_CREDIT_SPREAD"


class CallCreditSpread(LegacyBoardStrategy):
    """Preserved deployed-board Call Credit Spread: mirror of the put spread on the call side, with the same
    board rules. Regime alignment stops call spreads in up-trends (the 6 Nov failure)."""
    sid, structure = "call_credit_spread", "CALL_CREDIT_SPREAD"


class IronCondor(LegacyBoardStrategy):
    """Preserved deployed-board Iron Condor: both sides built together, combined (either-side) touch probability
    and per-side caps, existing 0.80 overrides retired at stage 2, profile TQS floor, credit / width floor, net EV
    on the whole four-leg structure and its four-leg cost."""
    sid, structure = "iron_condor", "IRON_CONDOR"


def _econ(ctx, legs, expiry, lot):
    """Pricing, cost, payoff and probability for a set of option legs on one expiry (shared by new structures)."""
    net = natural_net(legs)
    if net is None:
        return None
    rt = round_trip_cost(legs, lot, ctx.cfg)
    sigma, vsrc = model_vol(ctx, expiry)
    T = years_to(ctx, expiry)
    r, q = ctx.cfg.value("risk_free_rate"), ctx.cfg.value("dividend_yield")
    st = general_payoff_stats(ctx.ms.spot, T, sigma, r, q, [(l["right"], l["strike"], l["side"]) for l in legs], net, lot, rt)
    return {"net": net, "rt_cost": rt, "sigma": sigma, "vol_source": vsrc, "T": T, "stats": st, "r": r, "q": q}


class DeltaPutCreditSpread(Strategy):
    """Short put chosen by LIVE IBKR delta (target 0.30 +/- 0.05), long put chosen by delta (0.10), so the width
    follows volatility rather than a fixed 100 points. Distinct from the board's put spread, which uses a 0.20
    delta (or horizon-scaled distance) and a fixed width. Credit / width >= 20%, POP >= 55%, net EV >= 0, loss
    budget, one-sided breach cap 50%. Exits: 2x-credit loss limit, 60% profit target, close before expiry."""
    sid = "delta_put_credit_spread"

    def evaluate(self, ctx):
        p, cfg = self.params(ctx.cfg), ctx.cfg
        sig = []
        if not ctx.ms.quotes:
            return {"signal": False, "signal_checks": [], "opportunities": [], "explanation": "No option quotes"}
        exps = expiries_in_window(ctx, cfg.value("dte.spread_min_dte"), cfg.value("dte.max_dte_cap"))
        sig.append(fact("SIG1", "Expiry inside the 2-12 trading-day window", "signal", [str(e) for e, _ in exps], bool(exps)))
        opps, lot = [], ctx.ms.lot_size()
        for e, dte in exps:
            puts = [q for q in ctx.ms.quotes if q.expiry == e and q.right == "P" and q.delta is not None]
            if not puts:
                sig.append(fact("SIG2", f"Live put deltas for {e:%d %b}", "signal", 0, None, "IBKR returned no model greeks"))
                continue
            short = min(puts, key=lambda q: abs(abs(q.delta) - p["short_delta"]))
            in_band = abs(abs(short.delta) - p["short_delta"]) <= p["short_delta_tolerance"]
            longs = [q for q in puts if q.strike < short.strike]
            if not longs:
                continue
            lng = min(longs, key=lambda q: abs(abs(q.delta) - p["long_delta"]))
            legs = [opt_leg(short, "SELL"), opt_leg(lng, "BUY")]
            ec = _econ(ctx, legs, e, lot)
            width = short.strike - lng.strike
            checks = [fact("DLT1", f"Short put delta within +/-{p['short_delta_tolerance']} of {p['short_delta']}", "strikes",
                           round(abs(short.delta), 3), in_band, source=self.param_meta(cfg)["short_delta"]["source"],
                           threshold=p["short_delta"], comparator="~")]
            checks += common_option_checks(ctx, legs, "dte.spread_min_dte", dte)
            if ec is None or ec["stats"] is None:
                checks.append(fact("X1", "Candidate can be priced", "data", None, None, "Missing bid/ask or volatility"))
                opps.append(self._opp(ctx, e, legs, None, None, None, None, checks, width, ec))
                continue
            st, net = ec["stats"], ec["net"]
            max_loss = (width - net) * lot + ec["rt_cost"] if net > 0 else None
            br = breach_probabilities(ctx.ms.spot, ec["T"], dte, ec["sigma"], ec["r"], ec["q"], None, short.strike,
                                      cfg.value("breach_measure"), cfg.value("breach_simulation_paths"),
                                      cfg.value("breach_steps_per_trading_day"), cfg.value("random_seed"))
            checks.append(fact("E0", "Executable credit is positive", "economics", round(net, 2), net > 0, threshold=0, comparator=">"))
            checks.append(chk(cfg, "probability.spread_max_short_side_breach", "B1", "Short-side breach <= one-sided cap", "probability",
                              None if br is None else round(br["put_side"], 4), cfg.value("probability.spread_max_short_side_breach"), "<="))
            checks += economics_checks(ctx, st["net_ev_inr"], max_loss, net * lot, ec["rt_cost"], st["pop"],
                                       "strategies.delta_put_credit_spread.min_pop", p["min_credit_to_width"], net / width if width else None,
                                       credit_floor_src=self.param_meta(cfg)["min_credit_to_width"]["source"])
            opps.append(self._opp(ctx, e, legs, net, max_loss, st, br, checks, width, ec))
        return {"signal": bool(opps), "signal_checks": sig, "opportunities": opps,
                "explanation": f"{len(opps)} delta-selected spreads built" if opps else "No expiry produced a delta-selected spread"}

    def _opp(self, ctx, e, legs, net, max_loss, st, br, checks, width, ec):
        lot = ctx.ms.lot_size()
        return Opportunity(f"{self.sid}:{e:%d%b}-{int(legs[0]['strike'])}P-{int(legs[1]['strike'])}P", self.sid, "OPTIONS",
                           f"Delta put spread {e:%d %b} S {int(legs[0]['strike'])}P (delta {legs[0]['delta']}) / B {int(legs[1]['strike'])}P",
                           legs, order_units(ctx), ctx.cfg.value("capital.lots_per_position"), net, max_loss,
                           None if net is None else net * lot, max_loss, None if st is None else st["net_ev_inr"],
                           None if st is None else st["pop"], None if br is None else br["put_side"], True, checks,
                           {"type": "credit", "loss_limit_credit_multiple": self.params(ctx.cfg).get("loss_limit_credit_multiple", ctx.cfg.value("exit_plan.loss_limit_credit_multiple")),
                            "profit_target_pct": ctx.cfg.value("exit_plan.profit_target_pct_max_profit"), "close_before_expiry": True, "expiry": e},
                           {"width": width, "round_trip_cost": None if ec is None else ec["rt_cost"],
                            "model_vol": None if ec is None else ec["sigma"], "vol_source": None if ec is None else ec["vol_source"]},
                           {"pop": "ESTIMATED", "net_ev": "ESTIMATED", "credit": "CALCULATED (bid/ask)"}, "LONG")

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks)


class IronButterfly(Strategy):
    """Short ATM call and put at the strike nearest spot, long wings one expected move away (ATR x sqrt(DTE),
    at least 100 points, rounded out to the strike grid). Credit / width >= 35%, POP >= 10% (engine floor),
    net EV >= 0 on all four legs and their costs, loss budget. Breakevens = centre +/- credit. Exits: 25% profit,
    half of maximum loss, close before expiry. Combined position risk; legs are never treated separately."""
    sid = "iron_butterfly"

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        qi, lot, step = quote_index(ms), ms.lot_size(), (ms.chain or {}).get("strike_step") or 50
        exps = expiries_in_window(ctx, cfg.value("dte.ic_min_dte"), cfg.value("dte.max_dte_cap"))
        a = atr(ms.daily, 14) if ms.daily else None
        sig = [fact("SIG1", "Expiry inside the window", "signal", [str(e) for e, _ in exps], bool(exps)),
               fact("SIG2", "ATR available for the wing distance", "signal", None if a is None else round(a, 1), a is not None)]
        opps = []
        for e, dte in exps:
            if a is None or ms.spot is None:
                break
            k0 = min({q.strike for q in ms.quotes if q.expiry == e} or {0}, key=lambda k: abs(k - ms.spot))
            w = max(p["min_wing"], math.ceil(p["wing_multiple_of_expected_move"] * a * math.sqrt(dte) / step) * step)
            keys = [(e, "C", k0), (e, "P", k0), (e, "C", k0 + w), (e, "P", k0 - w)]
            qs = [qi.get(k) for k in keys]
            if any(q is None for q in qs):
                sig.append(fact("SIG3", f"All four strikes quoted for {e:%d %b}", "signal", f"centre {k0}, wing {w}", None,
                                "A wing strike is outside the quoted range"))
                continue
            legs = [opt_leg(qs[0], "SELL"), opt_leg(qs[1], "SELL"), opt_leg(qs[2], "BUY"), opt_leg(qs[3], "BUY")]
            ec = _econ(ctx, legs, e, lot)
            checks = common_option_checks(ctx, legs, "dte.ic_min_dte", dte)
            if ec is None or ec["stats"] is None:
                checks.append(fact("X1", "Candidate can be priced", "data", None, None))
                continue
            net, st = ec["net"], ec["stats"]
            max_loss = (w - net) * lot + ec["rt_cost"]
            checks.append(fact("E0", "Executable credit is positive", "economics", round(net, 2), net > 0, threshold=0, comparator=">"))
            checks.append(fact("B0", "Breach cap not applied", "probability", "ATM short strikes", True,
                               "An ATM centre is touched almost surely; risk is controlled by credit/width, EV and the loss budget",
                               mode=RuleMode.INFO))
            checks += economics_checks(ctx, st["net_ev_inr"], max_loss, net * lot, ec["rt_cost"], st["pop"],
                                       "strategies.iron_butterfly.min_pop", p["min_credit_to_width"], net / w,
                                       credit_floor_src=self.param_meta(cfg)["min_credit_to_width"]["source"])
            opps.append(Opportunity(f"{self.sid}:{e:%d%b}-{int(k0)}-W{int(w)}", self.sid, "OPTIONS",
                                    f"Iron butterfly {e:%d %b} centre {int(k0)}, wings +/-{int(w)}", legs, order_units(ctx),
                                    cfg.value("capital.lots_per_position"), net, max_loss, net * lot, max_loss, st["net_ev_inr"],
                                    st["pop"], None, True, checks,
                                    {"type": "credit", "profit_target_pct": p["profit_target_pct"],
                                     "loss_limit_pct_max_loss": p["loss_limit_pct_max_loss"], "close_before_expiry": True, "expiry": e},
                                    {"centre": k0, "wing": w, "breakevens": [round(k0 - net, 1), round(k0 + net, 1)],
                                     "round_trip_cost": ec["rt_cost"], "model_vol": ec["sigma"], "vol_source": ec["vol_source"]},
                                    {"pop": "ESTIMATED", "net_ev": "ESTIMATED"}, "NEUTRAL"))
        return {"signal": bool(opps), "signal_checks": sig, "opportunities": opps,
                "explanation": f"{len(opps)} butterflies built" if opps else "No butterfly could be built"}

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks)


class CalendarCall(Strategy):
    """Sell the nearest call expiry (>= 2 trading days) and buy the next expiry at the same strike (ATM; one strike
    above in a weak up-trend). Term filter: front ATM IV / back ATM IV >= 1.0. Debit = back ask - front bid.
    Value at the front expiry = back call (Black-Scholes, back-month IV, remaining time) - front intrinsic; EV and
    POP integrate this over the settlement distribution. Maximum loss = debit + costs. Both legs must be quoted
    within 15 s of each other and are sent as ONE combo order (no legging), to avoid mismatched fills.
    Exits: 30% of debit profit, 50% of debit loss, close by 15:00 the session before the front expiry."""
    sid = "calendar_call"

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        exps = expiries_in_window(ctx, p["min_front_dte"], 60)
        sig = [fact("SIG1", "Front and back expiries available", "signal", [str(e) for e, _ in exps[:2]], len(exps) >= 2)]
        if len(exps) < 2 or ms.spot is None:
            return {"signal": False, "signal_checks": sig, "opportunities": [], "explanation": "Needs two expiries"}
        (front, fdte), (back, bdte) = exps[0], exps[1]
        qi, lot = quote_index(ms), ms.lot_size()
        ks = sorted({q.strike for q in ms.quotes if q.expiry == front})
        if not ks:
            return {"signal": False, "signal_checks": sig, "opportunities": [], "explanation": "No front-expiry quotes"}
        k = min(ks, key=lambda s: abs(s - ms.spot))
        if ctx.regime["confirmed"] == "WEAK_UPTREND":
            higher = [s for s in ks if s > k]
            k = higher[0] if higher else k
        iv_f, iv_b = ms.atm_iv(front), ms.atm_iv(back)
        ratio = None if not (iv_f and iv_b) else iv_f / iv_b
        sig.append(fact("CAL1", "Front IV / back IV >= minimum", "signal", None if ratio is None else round(ratio, 3),
                        None if ratio is None else ratio >= p["min_front_back_iv_ratio"],
                        source=self.param_meta(cfg)["min_front_back_iv_ratio"]["source"], threshold=p["min_front_back_iv_ratio"], comparator=">="))
        qf, qb = qi.get((front, "C", k)), qi.get((back, "C", k))
        if qf is None or qb is None:
            return {"signal": False, "signal_checks": sig, "opportunities": [], "explanation": f"Strike {k} not quoted in both expiries"}
        legs = [opt_leg(qf, "SELL"), opt_leg(qb, "BUY")]
        net = natural_net(legs)
        checks = common_option_checks(ctx, legs, "dte.spread_min_dte", fdte) + sig
        rt = round_trip_cost(legs, lot, cfg)
        stats = None
        if net is not None and iv_b and iv_f:
            sigma, vsrc = model_vol(ctx, front)
            T1, T2 = years_to(ctx, front), years_to(ctx, back)
            r, q = cfg.value("risk_free_rate"), cfg.value("dividend_yield")
            ST, W = settlement_grid(ms.spot, T1, sigma, r, q)
            back_val = np.array([bs_price(float(s), k, T2 - T1, iv_b, r, q, "C") for s in ST])
            pnl_unit = net + back_val - np.maximum(ST - k, 0.0)
            exp_unit = float(np.sum(W * pnl_unit))
            stats = {"pop": float(np.sum(W[pnl_unit > 0])), "net_ev_inr": exp_unit * lot - rt, "gross_ev_inr": exp_unit * lot,
                     "vol_source": vsrc}
        debit = None if net is None else -net
        max_loss = None if debit is None else debit * lot + rt
        checks.append(fact("E0", "Net debit is positive", "economics", None if debit is None else round(debit, 2),
                           None if debit is None else debit > 0, threshold=0, comparator=">"))
        checks += economics_checks(ctx, None if stats is None else stats["net_ev_inr"], max_loss, None, rt,
                                   None if stats is None else stats["pop"], "strategies.calendar_call.min_pop")
        opp = Opportunity(f"{self.sid}:{front:%d%b}-{back:%d%b}-{int(k)}C", self.sid, "OPTIONS",
                          f"Calendar call {int(k)}C: sell {front:%d %b}, buy {back:%d %b}", legs, order_units(ctx),
                          cfg.value("capital.lots_per_position"), net, max_loss, None, max_loss,
                          None if stats is None else stats["net_ev_inr"], None if stats is None else stats["pop"], None, True, checks,
                          {"type": "debit", "profit_target_pct_debit": p["profit_target_pct_debit"],
                           "loss_limit_pct_debit": p["loss_limit_pct_debit"], "close_before_expiry": True, "expiry": front},
                          {"front": front, "back": back, "strike": k, "iv_front": iv_f, "iv_back": iv_b, "round_trip_cost": rt},
                          {"pop": "ESTIMATED", "net_ev": "ESTIMATED (Black-Scholes back-leg value)"}, "NEUTRAL")
        return {"signal": True, "signal_checks": sig, "opportunities": [opp], "explanation": "Calendar built at the ATM strike"}

    def manage(self, pos, ctx, marks):
        return manage_debit_position(pos, ctx, marks)


class LongATMStraddle(Strategy):
    """Buy the ATM call and put on one expiry (3-12 trading days). Enters only when options are NOT rich:
    ATM IV / 20-session realised vol <= 1.10 - a high-volatility regime with rich IV is therefore rejected rather
    than assumed favourable. Breakevens = strike +/- debit; maximum loss = debit + costs; EV over the settlement
    distribution must be >= 0. Exits: +50% of debit, -40% of debit, two sessions before expiry."""
    sid = "long_atm_straddle"
    defined_risk = True

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        qi, lot = quote_index(ms), ms.lot_size()
        exps = expiries_in_window(ctx, p["min_dte"], p["max_dte"])
        rv = realised_vol(closes(ms.daily), 20) if ms.daily else None
        sig = [fact("SIG1", "Expiry inside the window", "signal", [str(e) for e, _ in exps], bool(exps))]
        opps = []
        for e, dte in exps:
            ks = sorted({q.strike for q in ms.quotes if q.expiry == e})
            if not ks or ms.spot is None:
                continue
            k = min(ks, key=lambda s: abs(s - ms.spot))
            qc, qp = qi.get((e, "C", k)), qi.get((e, "P", k))
            if qc is None or qp is None:
                continue
            iv = ms.atm_iv(e)
            rich = None if not (iv and rv) else iv / rv
            legs = [opt_leg(qc, "BUY"), opt_leg(qp, "BUY")]
            ec = _econ(ctx, legs, e, lot)
            checks = common_option_checks(ctx, legs, None, dte)
            checks.append(fact("STR1", "ATM IV / realised vol <= limit (options not rich)", "signal", None if rich is None else round(rich, 3),
                               None if rich is None else rich <= p["max_iv_to_rv"], source=self.param_meta(cfg)["max_iv_to_rv"]["source"],
                               threshold=p["max_iv_to_rv"], comparator="<="))
            if ec is None or ec["stats"] is None:
                checks.append(fact("X1", "Candidate can be priced", "data", None, None))
                continue
            debit = -ec["net"]
            max_loss = debit * lot + ec["rt_cost"]
            checks += economics_checks(ctx, ec["stats"]["net_ev_inr"], max_loss, None, ec["rt_cost"], None, None)
            opps.append(Opportunity(f"{self.sid}:{e:%d%b}-{int(k)}", self.sid, "OPTIONS", f"Long straddle {e:%d %b} {int(k)}",
                                    legs, order_units(ctx), cfg.value("capital.lots_per_position"), ec["net"], max_loss, None, max_loss,
                                    ec["stats"]["net_ev_inr"], ec["stats"]["pop"], None, True, checks,
                                    {"type": "debit", "profit_target_pct_debit": p["profit_target_pct_debit"],
                                     "loss_limit_pct_debit": p["loss_limit_pct_debit"],
                                     "exit_sessions_before_expiry": p["exit_sessions_before_expiry"], "expiry": e},
                                    {"breakevens": [round(k - debit, 1), round(k + debit, 1)], "iv_to_rv": rich,
                                     "round_trip_cost": ec["rt_cost"], "vega": (qc.vega or 0) + (qp.vega or 0)},
                                    {"pop": "ESTIMATED", "net_ev": "ESTIMATED"}, "NEUTRAL"))
        return {"signal": bool(opps), "signal_checks": sig, "opportunities": opps,
                "explanation": f"{len(opps)} straddles priced" if opps else "No straddle could be priced"}

    def manage(self, pos, ctx, marks):
        return manage_debit_position(pos, ctx, marks)


class CashSecuredPut(Strategy):
    """Sell one put at the 0.20 live delta (2-12 trading days) and hold cash = strike x lot. Requires IBKR
    AvailableFunds >= that cash before it can validate. Maximum loss = (strike - credit) x lot (settlement to
    zero; NIFTY index options are cash-settled, stock puts would be assigned). Under the defined-risk-only policy
    and the 6% loss budget this candidate is evaluated in full and then rejected at the risk stage."""
    sid = "cash_secured_put"
    defined_risk = False

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        lot = ms.lot_size()
        exps = expiries_in_window(ctx, cfg.value("dte.spread_min_dte"), cfg.value("dte.max_dte_cap"))
        sig = [fact("SIG1", "Expiry inside the window", "signal", [str(e) for e, _ in exps], bool(exps))]
        opps = []
        avail = (ms.account or {}).get("AvailableFunds")
        for e, dte in exps:
            puts = [q for q in ms.quotes if q.expiry == e and q.right == "P" and q.delta is not None]
            if not puts:
                continue
            q = min(puts, key=lambda x: abs(abs(x.delta) - p["short_delta"]))
            legs = [opt_leg(q, "SELL")]
            ec = _econ(ctx, legs, e, lot)
            checks = common_option_checks(ctx, legs, "dte.spread_min_dte", dte)
            cash = q.strike * lot
            checks.append(fact("CSP1", "Available funds >= strike x lot", "capital", None if avail is None else round(avail, 0),
                               None if avail is None else avail >= cash, f"Cash required {cash:,.0f}",
                               source="Cash-secured definition", value_status="PROPOSAL_FIXED", threshold=round(cash, 0), comparator=">="))
            if ec is None or ec["stats"] is None:
                checks.append(fact("X1", "Candidate can be priced", "data", None, None))
                continue
            net = ec["net"]
            max_loss = (q.strike - net) * lot + ec["rt_cost"]
            checks += economics_checks(ctx, ec["stats"]["net_ev_inr"], max_loss, net * lot, ec["rt_cost"], ec["stats"]["pop"],
                                       "strategies.cash_secured_put.min_pop")
            opps.append(Opportunity(f"{self.sid}:{e:%d%b}-{int(q.strike)}P", self.sid, "OPTIONS",
                                    f"Cash-secured put {e:%d %b} S {int(q.strike)}P (delta {q.delta})", legs, order_units(ctx),
                                    cfg.value("capital.lots_per_position"), net, max_loss, net * lot, cash, ec["stats"]["net_ev_inr"],
                                    ec["stats"]["pop"], None, False, checks,
                                    {"type": "credit", "loss_limit_credit_multiple": p["loss_limit_credit_multiple"],
                                     "profit_target_pct": p["profit_target_pct"], "close_before_expiry": True, "expiry": e},
                                    {"cash_required": cash, "settlement": "Cash-settled index option" if ms.chain else None,
                                     "round_trip_cost": ec["rt_cost"]}, {"pop": "ESTIMATED"}, "LONG"))
        return {"signal": bool(opps), "signal_checks": sig, "opportunities": opps,
                "explanation": f"{len(opps)} puts priced" if opps else "No put could be priced"}

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks)


####################################################################################################
# 11b POSITION MANAGEMENT RULES SHARED BY OPTION STRATEGIES
####################################################################################################
def _expiry_exit_due(ctx, expiry, sessions_before=0) -> Optional[str]:
    """Capital plan: expiring positions closed by 15:00 the session before expiry; never held into expiry day."""
    if expiry is None:
        return None
    exp = expiry if isinstance(expiry, date) else date.fromisoformat(str(expiry)[:10])
    cal, now = ctx.ms.calendar, ctx.ms.as_of
    if now.date() >= exp:
        return "Expiry day reached"
    prev = cal.previous_session(exp)
    cutoff = _hhmm(ctx.cfg.value("capital.close_expiring_by"))
    if sessions_before:
        remaining = len(cal.trading_days(now.date() + timedelta(days=1), exp))
        if remaining <= sessions_before:
            return f"{remaining} sessions left (exit {sessions_before} sessions before expiry)"
    if prev and now.date() == prev and now.time() >= cutoff:
        return f"Session before expiry, after {ctx.cfg.value('capital.close_expiring_by')}"
    return None


def _regime_invalidation(pos, ctx) -> Optional[str]:
    reg = ctx.regime
    if reg.get("observed") == "UNCERTAIN" and reg.get("data_uncertain"):
        return None                                     # never act on a regime we cannot observe
    fit = regime_fit(pos["strategy"], reg["confirmed"])
    if fit["fit"] == "UNSUITABLE" and reg["confirmed"] != "UNCERTAIN":
        return f"Confirmed regime {reg['confirmed']} invalidates the {STRATEGY_MATRIX[pos['strategy']]['name']} thesis"
    return None


def manage_credit_position(pos, ctx, marks):
    ep = json.loads(pos["exit_plan"]) if isinstance(pos["exit_plan"], str) else pos["exit_plan"]
    credit = pos["entry_net"]
    if not marks.get("fresh"):
        return None                                     # no decisions on stale quotes; monitor raises an alert
    cost = marks["close_cost"]                          # per unit, buy back at ask / sell longs at bid
    lot = marks["lot"]
    if ep.get("loss_limit_credit_multiple") and cost >= ep["loss_limit_credit_multiple"] * credit:
        return {"rule": "LOSS_LIMIT", "reason": f"Cost to close {cost:.2f} >= {ep['loss_limit_credit_multiple']} x credit {credit:.2f}"}
    if ep.get("loss_limit_pct_max_loss") and pos.get("max_loss") and (cost - credit) * lot >= ep["loss_limit_pct_max_loss"] * pos["max_loss"]:
        return {"rule": "LOSS_LIMIT", "reason": f"Loss {(cost - credit) * lot:,.0f} >= {ep['loss_limit_pct_max_loss']:.0%} of max loss"}
    if ep.get("profit_target_pct") and cost <= (1 - ep["profit_target_pct"]) * credit:
        return {"rule": "PROFIT_TARGET", "reason": f"Cost to close {cost:.2f} <= {(1 - ep['profit_target_pct']):.0%} of credit (target {ep['profit_target_pct']:.0%})"}
    t = _expiry_exit_due(ctx, ep.get("expiry"))
    if t:
        return {"rule": "TIME_EXIT", "reason": t}
    inv = _regime_invalidation(pos, ctx)
    if inv:
        return {"rule": "THESIS_BREAK", "reason": inv}
    return None


def manage_debit_position(pos, ctx, marks):
    ep = json.loads(pos["exit_plan"]) if isinstance(pos["exit_plan"], str) else pos["exit_plan"]
    debit = -pos["entry_net"]
    if not marks.get("fresh"):
        return None
    value = marks["close_value"]                        # per unit, sell at bid / buy back shorts at ask
    if ep.get("profit_target_pct_debit") and value >= debit * (1 + ep["profit_target_pct_debit"]):
        return {"rule": "PROFIT_TARGET", "reason": f"Value {value:.2f} >= debit {debit:.2f} x {1 + ep['profit_target_pct_debit']:.2f}"}
    if ep.get("loss_limit_pct_debit") and value <= debit * (1 - ep["loss_limit_pct_debit"]):
        return {"rule": "LOSS_LIMIT", "reason": f"Value {value:.2f} <= debit {debit:.2f} x {1 - ep['loss_limit_pct_debit']:.2f}"}
    t = _expiry_exit_due(ctx, ep.get("expiry"), ep.get("exit_sessions_before_expiry", 0))
    if t:
        return {"rule": "TIME_EXIT", "reason": t}
    inv = _regime_invalidation(pos, ctx)
    if inv:
        return {"rule": "THESIS_BREAK", "reason": inv}
    return None


####################################################################################################
# 12 FUTURES-SIGNAL STRATEGIES (NIFTY front-month future; daily signals from continuous futures history)
####################################################################################################
def futures_costs(price, side, mult, lots, cfg):
    turnover = price * mult * lots
    brokerage = cfg.value("economics.brokerage_per_order")
    stt = cfg.value("futures_costs.stt_sell_rate") * turnover if side == "SELL" else 0.0
    exch = cfg.value("futures_costs.exchange_txn_rate") * turnover
    sebi = cfg.value("economics.sebi_fee_rate") * turnover
    stamp = cfg.value("futures_costs.stamp_buy_rate") * turnover if side == "BUY" else 0.0
    return brokerage + stt + exch + sebi + stamp + cfg.value("economics.gst_rate") * (brokerage + exch + sebi)


class FuturesStrategy(Strategy):
    instrument = "FUTURES"
    defined_risk = False

    def bars(self, ctx):
        return ctx.ms.future_daily

    @abc.abstractmethod
    def signal(self, ctx, bars) -> tuple:
        """-> (direction 'LONG'/'SHORT'/None, [CheckResult], stop_price or None, lots or None, notes dict)"""

    def evaluate(self, ctx):
        ms, cfg = ctx.ms, ctx.cfg
        bars = self.bars(ctx)
        fut = ms.future
        if not fut or not bars:
            return {"signal": False, "signal_checks": [], "opportunities": [],
                    "explanation": "Needs the NIFTY front-month future and continuous futures history from IBKR"}
        prev = ms.calendar.previous_session(ctx.today)
        base = [fact("FD1", "Futures daily history includes the previous session", "data", str(bars[-1].ts.date()),
                     prev is not None and bars[-1].ts.date() >= prev, threshold=str(prev), comparator=">=",
                     source="Improvement Plan: daily anchor must be current", value_status="PROPOSAL_FIXED")]
        direction, sig_checks, stop, lots, notes = self.signal(ctx, bars)
        sig_checks = base + sig_checks
        if direction is None:
            return {"signal": False, "signal_checks": sig_checks, "opportunities": [], "explanation": notes.get("why", "No signal")}
        side = "BUY" if direction == "LONG" else "SELL"
        px = fut["ask"] if side == "BUY" else fut["bid"]
        mult = fut["multiplier"] if fut["multiplier"] > 1 else (fut.get("size_increment") or 1)
        lots = lots if lots is not None else cfg.value("capital.lots_per_position")
        age = (now_ist() - fut["ts"]).total_seconds() if fut.get("ts") else None
        checks = list(sig_checks)
        checks.append(chk(cfg, "data.max_quote_age_seconds", "D5b", "Future quote age", "data",
                          None if age is None else round(age), cfg.value("data.max_quote_age_seconds"), "<="))
        checks.append(fact("D5a", "Two-sided future quote", "data", f"bid {fut['bid']} / ask {fut['ask']}",
                           bool(fut["bid"] and fut["ask"] and fut["ask"] >= fut["bid"]) if fut["bid"] or fut["ask"] else None))
        if px is None or stop is None or lots < 1:
            checks.append(fact("FS0", "Position can be sized (>= 1 lot)", "risk", lots, False if lots is not None and lots < 1 else None,
                               notes.get("size_note", "")))
            loss = None
        else:
            cost = futures_costs(px, side, mult, lots, cfg) + futures_costs(px, "SELL" if side == "BUY" else "BUY", mult, lots, cfg)
            loss = abs(px - stop) * mult * lots + cost
        budget = None if ctx.budget_nlv is None else cfg.value("economics.max_loss_pct_nlv") * ctx.budget_nlv
        checks.append(chk(cfg, "economics.max_loss_pct_nlv", "E2", "Loss at the stop <= per-position budget", "economics",
                          None if loss is None else round(loss, 2), None if budget is None else round(budget, 2), "<=",
                          status=CheckStatus.UNAVAILABLE if budget is None or loss is None else None,
                          detail="Gap risk beyond the stop is NOT capped (open-ended exposure)"))
        opp = Opportunity(f"{self.sid}:{ctx.today:%d%b}-{direction}", self.sid, "FUTURES",
                          f"{self.name}: {direction} {fut['symbol']} at {px}", [{"con_id": fut["con_id"], "sec_type": "FUT",
                          "expiry": fut["expiry"], "strike": None, "right": None, "side": side, "ratio": 1, "bid": fut["bid"],
                          "ask": fut["ask"], "quote_ts": fut["ts"], "quote_age_s": None if age is None else round(age, 1)}],
                          int(lots if fut["multiplier"] > 1 else lots * mult), lots, px, loss, None, None, None, None, None, False, checks,
                          {"type": "futures", "stop": stop, "direction": direction, **notes.get("exit", {}), "strategy": self.sid},
                          {"notional": None if px is None else px * mult * lots, "stop": stop, **{k: v for k, v in notes.items() if k not in ("exit", "why")}},
                          {"net_ev": "NOT MODELLED (no probability model for futures signals)"}, direction)
        return {"signal": True, "signal_checks": sig_checks, "opportunities": [opp], "explanation": notes.get("why", f"{direction} signal")}

    def manage(self, pos, ctx, marks):
        ep = json.loads(pos["exit_plan"]) if isinstance(pos["exit_plan"], str) else pos["exit_plan"]
        px = marks.get("price")
        if px is None or not marks.get("fresh"):
            return None
        long = ep["direction"] == "LONG"
        if (long and px <= ep["stop"]) or (not long and px >= ep["stop"]):
            return {"rule": "STOP", "reason": f"Price {px} through stop {ep['stop']:.1f}"}
        ex = self.exit_signal(ctx, self.bars(ctx), ep, pos)
        if ex:
            return ex
        if ctx.ms.future and ctx.ms.future.get("expiry") and pos.get("legs"):
            leg_exp = json.loads(pos["legs"])[0].get("expiry")
            if leg_exp and str(leg_exp)[:10] != str(ctx.ms.future["expiry"]):
                return {"rule": "ROLL", "reason": "Front-month contract changed; close and re-evaluate on the new front month"}
            t = _expiry_exit_due(ctx, leg_exp)
            if t:
                return {"rule": "TIME_EXIT", "reason": t}
        return None

    def exit_signal(self, ctx, bars, ep, pos):
        return None


class DonchianBreakout(FuturesStrategy):
    """20-session Donchian channel on daily futures closes. LONG when the last close exceeds the prior 20-session
    high by >= 0.25 ATR (and, if enabled, ADX is rising); SHORT on the mirror. False-breakout control: exit if the
    close falls back inside the entry channel within two sessions. Exits: 10-session opposite channel, 2-ATR stop."""
    sid = "donchian_breakout"

    def signal(self, ctx, bars):
        p, cfg = self.params(ctx.cfg), ctx.cfg
        n = p["entry_period"]
        if len(bars) < n + 20:
            return None, [fact("DC0", "History >= channel + 20 sessions", "signal", len(bars), False)], None, None, {"why": "Not enough history"}
        hi, lo = donchian(bars, n, len(bars) - 1)
        a = atr(bars[:-1], 14)
        c = bars[-1].close
        adx, _, _ = adx_series(bars, 14)
        rising = adx[-1] is not None and adx[-2] is not None and adx[-1] > adx[-2]
        buf = p["confirm_close_buffer_atr"] * a
        up_ok, dn_ok = c >= hi + buf, c <= lo - buf
        checks = [fact("DC1", f"Close beyond {n}-session channel by >= {p['confirm_close_buffer_atr']} ATR", "signal",
                       f"close {c:.1f}; channel {lo:.1f}-{hi:.1f}; buffer {buf:.1f}", up_ok or dn_ok,
                       source=self.param_meta(cfg)["confirm_close_buffer_atr"]["source"]),
                  fact("DC2", "ADX rising", "signal", None if adx[-1] is None else round(adx[-1], 1),
                       rising if p["require_adx_rising"] else True, mode=RuleMode.ENFORCED if p["require_adx_rising"] else RuleMode.INFO)]
        if not (up_ok or dn_ok) or (p["require_adx_rising"] and not rising):
            return None, checks, None, None, {"why": "No confirmed breakout"}
        d = "LONG" if up_ok else "SHORT"
        stop = c - p["stop_atr"] * a if d == "LONG" else c + p["stop_atr"] * a
        return d, checks, stop, None, {"why": f"Confirmed {d.lower()} breakout", "channel_high": hi, "channel_low": lo, "atr": a,
                                       "exit": {"exit_period": p["exit_period"], "entry_channel": [lo, hi], "entry_date": str(ctx.today)}}

    def exit_signal(self, ctx, bars, ep, pos):
        lo_hi = ep.get("entry_channel")
        c = bars[-1].close
        held = len([b for b in bars if str(b.ts.date()) >= ep.get("entry_date", "9999")])
        if lo_hi and held <= 2 and lo_hi[0] <= c <= lo_hi[1]:
            return {"rule": "FALSE_BREAKOUT", "reason": f"Close {c:.1f} back inside the entry channel within two sessions"}
        h, l = donchian(bars, ep["exit_period"], len(bars) - 1)
        if ep["direction"] == "LONG" and l is not None and c < l:
            return {"rule": "CHANNEL_EXIT", "reason": f"Close {c:.1f} below the {ep['exit_period']}-session low {l:.1f}"}
        if ep["direction"] == "SHORT" and h is not None and c > h:
            return {"rule": "CHANNEL_EXIT", "reason": f"Close {c:.1f} above the {ep['exit_period']}-session high {h:.1f}"}
        return None


class SMACrossover(FuturesStrategy):
    """20 / 50 session simple moving averages on daily futures closes. Entry on a cross that has held for two
    closes, with the averages at least 0.25 ATR apart, in the direction of the 200-session trend, and not within
    five sessions of the last exit (whipsaw controls). Exits: reverse cross, 2.5-ATR stop."""
    sid = "sma_crossover"

    def signal(self, ctx, bars):
        p, cfg = self.params(ctx.cfg), ctx.cfg
        c = closes(bars)
        if len(c) < p["trend_filter"] + p["confirm_bars"] + 1:
            return None, [fact("SM0", f"History >= {p['trend_filter']} sessions", "signal", len(c), False)], None, None, {"why": "Not enough history"}
        f, s, t = sma_series(c, p["fast"]), sma_series(c, p["slow"]), sma(c, p["trend_filter"])
        a = atr(bars, 14)
        k = p["confirm_bars"]
        above = [f[-i] > s[-i] for i in range(1, k + 2)]
        crossed_up = all(above[:k]) and not above[k]
        crossed_dn = not any(above[:k]) and above[k]
        sep = abs(f[-1] - s[-1]) / a
        last_exit = ctx.store.query("SELECT closed_at FROM positions WHERE strategy=? AND closed_at IS NOT NULL ORDER BY closed_at DESC LIMIT 1", (self.sid,))
        sessions_since = None
        if last_exit:
            sessions_since = len(ctx.ms.calendar.trading_days(datetime.fromisoformat(last_exit[0]["closed_at"]).date() + timedelta(days=1), ctx.today))
        checks = [fact("SM1", f"Cross held for {k} closes", "signal", "up" if crossed_up else "down" if crossed_dn else "none", crossed_up or crossed_dn),
                  fact("SM2", f"Averages >= {p['min_separation_atr']} ATR apart", "signal", round(sep, 3), sep >= p["min_separation_atr"],
                       threshold=p["min_separation_atr"], comparator=">="),
                  fact("SM3", f"In the direction of the {p['trend_filter']}-session trend", "signal", f"close {c[-1]:.1f} vs SMA {t:.1f}",
                       (crossed_up and c[-1] > t) or (crossed_dn and c[-1] < t)),
                  fact("SM4", f"No exit in the last {p['cooldown_sessions']} sessions", "signal", sessions_since,
                       sessions_since is None or sessions_since >= p["cooldown_sessions"])]
        if not all(x.status == CheckStatus.PASS for x in checks):
            return None, checks, None, None, {"why": "No confirmed crossover"}
        d = "LONG" if crossed_up else "SHORT"
        stop = c[-1] - p["stop_atr"] * a if d == "LONG" else c[-1] + p["stop_atr"] * a
        return d, checks, stop, None, {"why": f"Confirmed {d.lower()} crossover", "exit": {"fast": p["fast"], "slow": p["slow"]}}

    def exit_signal(self, ctx, bars, ep, pos):
        c = closes(bars)
        f, s = sma(c, ep["fast"]), sma(c, ep["slow"])
        if ep["direction"] == "LONG" and f < s:
            return {"rule": "REVERSE_CROSS", "reason": "Fast average back below the slow average"}
        if ep["direction"] == "SHORT" and f > s:
            return {"rule": "REVERSE_CROSS", "reason": "Fast average back above the slow average"}
        return None


class RSIMeanReversion(FuturesStrategy):
    """Wilder RSI(14) on daily futures closes. An extreme alone is not a trade: LONG needs RSI below 30 that has
    turned up AND a close above the prior close AND price above the 200-session average; SHORT is the mirror.
    The regime engine already excludes strong trends. Exits: RSI back to 50, 5-session time stop, 2-ATR stop."""
    sid = "rsi_mean_reversion"

    def signal(self, ctx, bars):
        p = self.params(ctx.cfg)
        c = closes(bars)
        if len(c) < p["trend_filter"] + 2:
            return None, [fact("RS0", f"History >= {p['trend_filter']} sessions", "signal", len(c), False)], None, None, {"why": "Not enough history"}
        r = rsi_series(c, p["period"])
        t = sma(c, p["trend_filter"])
        a = atr(bars, 14)
        oversold_turn = r[-2] is not None and r[-2] < p["oversold"] and r[-1] > r[-2] and c[-1] > c[-2]
        overbought_turn = r[-2] is not None and r[-2] > p["overbought"] and r[-1] < r[-2] and c[-1] < c[-2]
        long_ok, short_ok = oversold_turn and c[-1] > t, overbought_turn and c[-1] < t
        checks = [fact("RS1", "RSI extreme on the prior close", "signal", None if r[-2] is None else round(r[-2], 1),
                       r[-2] is not None and (r[-2] < p["oversold"] or r[-2] > p["overbought"])),
                  fact("RS2", "RSI turning and price confirming", "signal", None if r[-1] is None else round(r[-1], 1), oversold_turn or overbought_turn),
                  fact("RS3", f"Trade with the {p['trend_filter']}-session trend", "signal", f"close {c[-1]:.1f} vs SMA {t:.1f}", long_ok or short_ok)]
        if not (long_ok or short_ok):
            return None, checks, None, None, {"why": "No confirmed RSI reversal"}
        d = "LONG" if long_ok else "SHORT"
        stop = c[-1] - p["stop_atr"] * a if d == "LONG" else c[-1] + p["stop_atr"] * a
        return d, checks, stop, None, {"why": f"RSI {d.lower()} reversal", "exit": {"exit_rsi": p["exit_rsi"], "period": p["period"],
                                                                                     "time_stop_sessions": p["time_stop_sessions"], "entry_date": str(ctx.today)}}

    def exit_signal(self, ctx, bars, ep, pos):
        r = rsi_series(closes(bars), ep["period"])[-1]
        if ep["direction"] == "LONG" and r is not None and r >= ep["exit_rsi"]:
            return {"rule": "RSI_EXIT", "reason": f"RSI {r:.1f} back to {ep['exit_rsi']}"}
        if ep["direction"] == "SHORT" and r is not None and r <= ep["exit_rsi"]:
            return {"rule": "RSI_EXIT", "reason": f"RSI {r:.1f} back to {ep['exit_rsi']}"}
        held = len(ctx.ms.calendar.trading_days(date.fromisoformat(ep["entry_date"]) + timedelta(days=1), ctx.today))
        if held >= ep["time_stop_sessions"]:
            return {"rule": "TIME_STOP", "reason": f"{held} sessions without reverting"}
        return None


class VolTargetMomentum(FuturesStrategy):
    """Momentum = return over 126 sessions skipping the latest 21. Position size targets 15% annualised volatility:
    lots = floor(target_vol / realised_vol(20) x capital x max_leverage / (price x multiplier)), then capped by the
    one-lot policy. If the target allows less than one lot the trade is not taken (volatility too high for the
    account). Exits: momentum sign flips, 3-ATR catastrophe stop; size is re-checked each evaluation."""
    sid = "vol_target_momentum"

    def signal(self, ctx, bars):
        p, cfg, fut = self.params(ctx.cfg), ctx.cfg, ctx.ms.future
        c = closes(bars)
        if len(c) < p["lookback"] + p["skip"] + 1:
            return None, [fact("VT0", "History >= lookback + skip", "signal", len(c), False)], None, None, {"why": "Not enough history"}
        mom = c[-1 - p["skip"]] / c[-1 - p["skip"] - p["lookback"]] - 1
        rv = realised_vol(c, p["vol_window"])
        a = atr(bars, 14)
        px = fut["last"] or fut["ask"] or c[-1]
        mult = fut["multiplier"] if fut["multiplier"] > 1 else (fut.get("size_increment") or 1)
        cap = ctx.budget_nlv
        target = None if (cap is None or not rv) else math.floor(p["target_vol"] / rv * cap * p["max_leverage"] / (px * mult))
        lots = None if target is None else min(target, cfg.value("capital.lots_per_position"))
        checks = [fact("VT1", "Momentum sign", "signal", round(mom, 4), mom != 0),
                  fact("VT2", "Realised volatility available", "signal", None if rv is None else round(rv, 4), rv is not None),
                  fact("VT3", "Volatility-target size >= 1 lot", "risk", target, None if target is None else target >= 1,
                       f"target lots = {p['target_vol']} / {rv if rv is None else round(rv, 3)} x capital / notional; capped at the one-lot policy",
                       threshold=1, comparator=">=")]
        if mom == 0 or target is None or target < 1:
            return None, checks, None, lots, {"why": "No momentum or size below one lot", "size_note": "Target exposure below one lot"}
        d = "LONG" if mom > 0 else "SHORT"
        stop = c[-1] - p["stop_atr"] * a if d == "LONG" else c[-1] + p["stop_atr"] * a
        return d, checks, stop, lots, {"why": f"{d.lower()} momentum {mom:+.1%}, size {lots} lot(s)", "target_lots": target,
                                       "realised_vol": rv, "exit": {"lookback": p["lookback"], "skip": p["skip"]}}

    def exit_signal(self, ctx, bars, ep, pos):
        c = closes(bars)
        mom = c[-1 - ep["skip"]] / c[-1 - ep["skip"] - ep["lookback"]] - 1
        if (ep["direction"] == "LONG" and mom < 0) or (ep["direction"] == "SHORT" and mom > 0):
            return {"rule": "MOMENTUM_FLIP", "reason": f"Momentum now {mom:+.1%}"}
        return None


####################################################################################################
# 13 FIXED-WEIGHT REBALANCE (cash-market portfolio from IBKR positions and quotes - never from options data)
####################################################################################################
class FixedWeightRebalance(Strategy):
    """Target weights per NSE cash symbol (configured). Value each holding at the live IBKR mid; drift =
    actual weight - target weight. Rebalance when any |drift| >= 5 points: trade each holding back to target,
    skipping trades under the minimum value (fixed costs) and refusing targets above the 40% concentration cap.
    Costs: brokerage + STT + exchange + stamp + GST per order. Requires IBKR positions, account value and stock
    quotes; with no target portfolio configured the strategy reports itself unavailable."""
    sid = "fixed_weight_rebalance"
    instrument = "EQUITIES"
    defined_risk = False

    def missing_inputs(self, ms):
        return [k for k in ("account", "positions") if not ms.inputs.get(k, Input(k, False)).available]

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        tw = p["target_weights"] or {}
        if not tw:
            return {"signal": False, "signal_checks": [fact("FW0", "Target portfolio defined", "signal", {}, None,
                    "fixed_weight_rebalance.target_weights is empty (UNDEFINED). Configure it to enable.")],
                    "opportunities": [], "explanation": "No target portfolio configured"}
        checks = [fact("FW1", "Target weights sum to 1", "signal", round(sum(tw.values()), 4), abs(sum(tw.values()) - 1) < 1e-6),
                  fact("FW2", f"No target above {p['max_single_weight']:.0%}", "risk", max(tw.values()), max(tw.values()) <= p["max_single_weight"])]
        nlv = (ms.account or {}).get("NetLiquidation")
        if nlv is None:
            return {"signal": False, "signal_checks": checks + [fact("FW3", "Account value from IBKR", "data", None, None)],
                    "opportunities": [], "explanation": "Account value unavailable"}
        capital = nlv * p["capital_fraction"]
        held = {pp["symbol"]: pp["position"] for pp in ms.broker_positions if pp["sec_type"] == "STK"}
        prices, missing = {}, []
        for sym in tw:
            qd = (ms.stocks.get(sym) or {}).get("quote") or {}
            mid = (qd["bid"] + qd["ask"]) / 2 if qd.get("bid") and qd.get("ask") else None
            if mid is None:
                missing.append(sym)
            prices[sym] = mid
        if missing:
            return {"signal": False, "signal_checks": checks + [fact("FW4", "Live quotes for every holding", "data", missing, None)],
                    "opportunities": [], "explanation": "Missing quotes: " + ", ".join(missing)}
        values = {s: held.get(s, 0) * prices[s] for s in tw}
        drift = {s: values[s] / capital - tw[s] for s in tw}
        worst = max(abs(x) for x in drift.values())
        checks.append(fact("FW5", f"Some weight drifted >= {p['drift_band']:.0%}", "signal", round(worst, 4), worst >= p["drift_band"],
                           threshold=p["drift_band"], comparator=">="))
        if worst < p["drift_band"]:
            return {"signal": False, "signal_checks": checks, "opportunities": [], "explanation": f"Largest drift {worst:.1%} inside the band"}
        opps = []
        for s in tw:
            target_qty = math.floor(tw[s] * capital / prices[s])
            dq = target_qty - held.get(s, 0)
            val = abs(dq) * prices[s]
            if dq == 0:
                continue
            side = "BUY" if dq > 0 else "SELL"
            turnover = val
            cost = cfg.value("economics.brokerage_per_order") + cfg.value("equity_costs.stt_rate") * turnover + \
                cfg.value("equity_costs.exchange_txn_rate") * turnover + (cfg.value("equity_costs.stamp_buy_rate") * turnover if side == "BUY" else 0) + \
                cfg.value("economics.gst_rate") * (cfg.value("economics.brokerage_per_order") + cfg.value("equity_costs.exchange_txn_rate") * turnover)
            qd = ms.stocks[s]["quote"]
            c2 = list(checks) + [fact("FW6", "Trade value >= minimum", "economics", round(val, 0), val >= p["min_trade_value_inr"],
                                      threshold=p["min_trade_value_inr"], comparator=">=")]
            opps.append(Opportunity(f"{self.sid}:{s}-{side}", self.sid, "EQUITIES", f"Rebalance {s}: {side} {abs(dq)} shares",
                                    [{"con_id": qd["con_id"], "sec_type": "STK", "symbol": s, "expiry": None, "strike": None, "right": None,
                                      "side": side, "ratio": 1, "bid": qd["bid"], "ask": qd["ask"], "quote_ts": qd["ts"]}],
                                    abs(dq), abs(dq), qd["ask"] if side == "BUY" else qd["bid"], None, None, val, None, None, None, False, c2,
                                    {"type": "rebalance"}, {"drift": drift[s], "target_weight": tw[s], "cost_inr": cost}, {}, side))
        return {"signal": True, "signal_checks": checks, "opportunities": opps, "explanation": f"Largest drift {worst:.1%}; {len(opps)} trades"}

    def manage(self, pos, ctx, marks):
        return None


####################################################################################################
# 14 RPS OPTIONS AUTO SELECTOR (existing RPS / IV score / TQS from the Options Lab engine)
####################################################################################################
class RPSAutoSelector(Strategy):
    """Chooses ONE structure among the validated put spread, call spread, iron condor, iron butterfly and calendar
    candidates. Order of decision: (1) the existing engine's RPS and IV score must be available and pass the
    profile thresholds (RPS gate retired to ranking from stage 2, as in the board); (2) only structures the regime
    engine rates SUITABLE are considered; (3) the existing TQS routing applies to each - below 50 = no trade,
    50-70 = watch (shadow only), >= 70 = full; (4) the existing routing rule 'IV rank >= 60 favours condors and
    butterflies' uses the IBKR IV percentile when available; (5) the remaining candidate with the highest net EV
    per rupee of maximum loss is chosen. The explanation names every alternative and why it lost."""
    sid = "rps_auto_selector"

    def evaluate(self, ctx):
        cfg, ms = ctx.cfg, ctx.ms
        prof = cfg.profile(cfg.value("strategy_profiles.rps_auto_selector"))
        sc = ms.scores or {}
        rps, ivs = sc.get("rps"), sc.get("iv_score")
        sig = [CheckResult("P1", "RPS >= profile entry floor", "profile", rps, prof["rps_entry_floor"], ">=",
                           CheckStatus.UNAVAILABLE if rps is None else (CheckStatus.PASS if rps >= prof["rps_entry_floor"] else CheckStatus.FAIL),
                           RuleMode.ENFORCED if cfg.rollout_stage < 2 else RuleMode.RETIRED, "risk_profile_presets.json", "EXISTING_CONFIG"),
               CheckResult("P2", "IV score >= profile threshold", "profile", ivs, prof["rps_iv_score_threshold"], ">=",
                           CheckStatus.UNAVAILABLE if ivs is None else (CheckStatus.PASS if ivs >= prof["rps_iv_score_threshold"] else CheckStatus.FAIL),
                           RuleMode.ENFORCED, "risk_profile_presets.json", "EXISTING_CONFIG")]
        peers = getattr(ctx, "peer_results", {})
        pool, rejected = [], []
        for sid in ("put_credit_spread", "call_credit_spread", "iron_condor", "iron_butterfly", "calendar_call"):
            fit = regime_fit(sid, ctx.regime["confirmed"])
            for o in (peers.get(sid) or {}).get("opportunities", []):
                st = status_from_checks(o.checks)
                if fit["fit"] != "SUITABLE":
                    rejected.append(f"{o.candidate_id}: regime fit {fit['fit']}")
                elif st != DecisionStatus.ELIGIBLE:
                    rejected.append(f"{o.candidate_id}: own rules {st.value}")
                else:
                    pool.append(o)
        iv_hist = [b.close for b in ms.iv_history]
        iv_pct = percentile_rank(iv_hist, iv_hist[-1]) if iv_hist else None
        prefer_wings = iv_pct is not None and iv_pct >= 0.60
        scored = []
        for o in pool:
            proxy = Candidate(o.candidate_id, self.sid, Structure.IRON_CONDOR if "condor" in o.strategy else
                              Structure.CALL_CREDIT_SPREAD if o.strategy == "call_credit_spread" else Structure.PUT_CREDIT_SPREAD,
                              o.legs[0]["expiry"], 0, 0, [board_leg(l) for l in o.legs], o.strategy)
            t = ctx.scores.get_tqs(proxy)
            tq = None if t is None else t["value"]
            band = None if tq is None else ("FULL" if tq >= 70 else "WATCH" if tq >= 50 else "NO_TRADE")
            scored.append((o, tq, band))
        chosen, why = None, []
        eligible = [(o, tq, b) for o, tq, b in scored if b == "FULL" and (tq or 0) >= prof["rps_tqs_threshold"]]
        if prefer_wings and any(o.strategy in ("iron_condor", "iron_butterfly") for o, _, _ in eligible):
            eligible = [x for x in eligible if x[0].strategy in ("iron_condor", "iron_butterfly")]
            why.append(f"IV percentile {iv_pct:.0%} >= 60%: condors and butterflies preferred (existing routing)")
        if eligible:
            chosen = max(eligible, key=lambda x: x[0].rank_key or -1e9)[0]
            why.append(f"Chosen {chosen.candidate_id}: highest net EV / max loss ({chosen.rank_key:.4f}) among FULL-band candidates")
        for o, tq, b in scored:
            if chosen is None or o.candidate_id != chosen.candidate_id:
                why.append(f"{o.candidate_id}: TQS {tq if tq is not None else 'unavailable'} band {b or 'UNAVAILABLE'}")
        why += rejected[:12]
        checks_sel = sig + [fact("AS1", "Existing engine TQS available for candidates", "quality",
                                 sum(1 for _, t, _ in scored if t is not None), None if not scored else any(t is not None for _, t, _ in scored),
                                 "FINFLOCK_SCORES_URL" if not ctx.scores.configured else ""),
                            fact("AS2", "A candidate in the FULL TQS band (>= 70)", "quality", None if chosen is None else "yes", chosen is not None
                                 if any(t is not None for _, t, _ in scored) else None, source="Existing TQS routing: full-size at 70, watch at 50",
                                 value_status="EXISTING_CONFIG")]
        if chosen is None:
            return {"signal": False, "signal_checks": checks_sel, "opportunities": [], "explanation": "; ".join(why) or "No validated structure"}
        o = copy.deepcopy(chosen)
        o.candidate_id = f"{self.sid}:{chosen.candidate_id}"
        o.strategy = self.sid
        o.description = f"Auto Selector -> {chosen.description}"
        o.checks = list(chosen.checks) + checks_sel
        o.metrics["selection_explanation"] = why
        return {"signal": True, "signal_checks": checks_sel, "opportunities": [o], "explanation": why[0] if why else ""}

    def manage(self, pos, ctx, marks):
        legs = json.loads(pos["legs"])
        return manage_credit_position(pos, ctx, marks) if pos["entry_net"] and pos["entry_net"] > 0 else manage_debit_position(pos, ctx, marks)


STRATEGIES = [RPSAutoSelector(), PutCreditSpread(), CallCreditSpread(), DeltaPutCreditSpread(), IronCondor(), IronButterfly(),
              CashSecuredPut(), CalendarCall(), LongATMStraddle(), DonchianBreakout(), SMACrossover(), RSIMeanReversion(),
              VolTargetMomentum(), FixedWeightRebalance()]
STRATEGY_BY_ID = {s.sid: s for s in STRATEGIES}
assert len(STRATEGIES) == 14


####################################################################################################
# 15 RISK MANAGER AND UNIFIED EVALUATION PIPELINE
####################################################################################################
STAGES = ["UNSUITABLE", "NO_SIGNAL", "REJECTED", "AWAITING_DATA", "VALIDATED", "APPROVED_FOR_REVIEW", "EXECUTION_ELIGIBLE"]


class RiskManager:
    """Portfolio-level controls (capital plan). Every check is ENFORCED; missing risk information fails safe."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def c(self, name):
        return self.cfg.value("capital." + name)

    def check(self, opp: Opportunity, ctx: EvalContext, open_pos: list, day_pnl: float) -> list:
        cfg, B = self.cfg, ctx.budget_nlv
        src = "Capital plan (EXISTING_CONFIG)"
        out = [fact("R0", "Maximum loss is known", "risk", None if opp.max_loss is None else round(opp.max_loss, 2),
                    None if opp.max_loss is None else True, "A candidate without a computable maximum loss is never approved", source=src)]
        out.append(fact("R1", "Defined-risk only policy", "risk", "defined" if opp.defined_risk else "open-ended",
                        opp.defined_risk or not self.c("defined_risk_only"), cfg.param("capital.defined_risk_only").source,
                        source=src, value_status="EXISTING_CONFIG"))
        live = [p for p in open_pos if p["status"] in ("OPEN", "PENDING_ENTRY", "PENDING_EXIT")]
        out.append(fact("R2", "Open + pending positions below the maximum", "risk", len(live), len(live) < self.c("max_positions"),
                        source=src, value_status="EXISTING_CONFIG", threshold=self.c("max_positions"), comparator="<"))
        mine = [p for p in live if p["strategy"] == opp.strategy]
        out.append(fact("R3", "Strategy instance is flat (no open or pending position)", "risk", len(mine), not mine,
                        "State machine: only FLAT instances may enter; prevents stacking and duplicates", value_status="PROPOSAL_FIXED"))
        if B is None:
            out.append(fact("R4", "Combined maximum loss within limit", "risk", None, None, "Account value unavailable"))
        else:
            used = sum((p["max_loss"] or 0) for p in live)
            lim = self.c("combined_max_loss_pct_nlv") * B
            new = used + (opp.max_loss or 0)
            out.append(fact("R4", f"Combined maximum loss <= {self.c('combined_max_loss_pct_nlv'):.0%} of NLV", "risk", round(new, 0),
                            None if opp.max_loss is None else new <= lim, source=src, value_status="EXISTING_CONFIG", threshold=round(lim, 0), comparator="<="))
            if opp.direction in ("LONG", "SHORT"):
                same = sum((p["max_loss"] or 0) for p in live if (json.loads(p["detail"] or "{}").get("direction") == opp.direction))
                lim1 = self.c("one_sided_max_loss_pct_nlv") * B
                out.append(fact("R5", f"One-sided maximum loss <= {self.c('one_sided_max_loss_pct_nlv'):.0%} of NLV", "risk",
                                round(same + (opp.max_loss or 0), 0), None if opp.max_loss is None else same + opp.max_loss <= lim1,
                                source=src, value_status="EXISTING_CONFIG", threshold=round(lim1, 0), comparator="<="))
            dl = -self.c("daily_loss_limit_pct_nlv") * B
            out.append(fact("R6", "Today's realised P&L above the daily loss limit", "risk", round(day_pnl, 0), day_pnl > dl,
                            source=cfg.param("capital.daily_loss_limit_pct_nlv").source, threshold=round(dl, 0), comparator=">"))
        mine_ids = {lg.get("con_id") for lg in opp.legs if lg.get("con_id")}
        clash = []
        for p in live:
            for lg in json.loads(p["legs"]):
                if lg.get("con_id") in mine_ids:
                    clash.append(f"{p['strategy']} holds contract {lg.get('con_id')}")
        out.append(fact("R7", "No conflicting or duplicate contract already held", "risk", clash or "none", not clash,
                        "Prevents two strategies stacking the same legs or offsetting each other"))
        avail = (ctx.ms.account or {}).get("AvailableFunds")
        need = opp.capital_required
        out.append(fact("R8", "Available funds cover the capital requirement", "risk",
                        None if avail is None else round(avail, 0), None if (avail is None or need is None) else avail >= need,
                        "Exact margin is re-checked with IBKR what-if immediately before submission",
                        source="IBKR AvailableFunds", threshold=None if need is None else round(need, 0), comparator=">="))
        return out


def stage_of(opp, fit, risk_checks, strat_mode, exec_allowed):
    own = status_from_checks(opp.checks)
    if own == DecisionStatus.REJECTED:
        return "REJECTED", [c.label for c in opp.checks if c.blocks]
    if own == DecisionStatus.AWAITING_CONFIRMATION:
        return "AWAITING_DATA", [c.label for c in opp.checks if c.awaits]
    r = status_from_checks(risk_checks)
    if r == DecisionStatus.REJECTED:
        return "VALIDATED", ["Risk: " + c.label for c in risk_checks if c.blocks]
    if r == DecisionStatus.AWAITING_CONFIRMATION:
        return "VALIDATED", ["Risk input missing: " + c.label for c in risk_checks if c.awaits]
    blockers = []
    if fit["fit"] != "SUITABLE":
        blockers.append(f"Regime fit {fit['fit']} (auto-execution needs SUITABLE)")
    if strat_mode != "AUTO":
        blockers.append(f"Strategy mode {strat_mode}")
    blockers += exec_allowed
    return ("EXECUTION_ELIGIBLE" if not blockers else "APPROVED_FOR_REVIEW"), blockers


class Engine:
    """Owns configuration, data, regime, strategies, risk, execution and the audit trail."""

    def __init__(self, store: Store, gateway: Optional[BrokerGateway], scores: EngineScoreSource, events: EventSource,
                 desk_settings_path: Optional[str] = None):
        self.store, self.gw, self.scores, self.events = store, gateway, scores, events
        self.registry = copy.deepcopy(DEFAULT_REGISTRY)
        self.desk_settings_path = desk_settings_path
        if desk_settings_path:
            apply_desk_settings(self.registry, desk_settings_path)
        self.last_run: Optional[dict] = None
        self.last_ms: Optional[MarketState] = None
        self._lock = threading.RLock()
        self.execution = ExecutionEngine(self)

    def config(self) -> Config:
        stage = self.store.get_setting("rollout_stage", self.registry.get("rollout_stage_default", 1))
        cfg = Config(self.registry, rollout_stage=stage, run_mode="SHADOW", overrides=self.store.get_setting("overrides", {}) or {})
        return cfg

    def strategy_mode(self, sid) -> str:
        return (self.store.get_setting("strategy_modes", {}) or {}).get(sid, "SHADOW")

    def budget(self, ms: MarketState, cfg: Config) -> Optional[float]:
        nlv = (ms.account or {}).get("NetLiquidation")
        return None if nlv is None else min(nlv, cfg.value("capital.policy_capital_inr"))

    def open_positions(self):
        return self.store.query("SELECT * FROM positions WHERE status IN ('OPEN','PENDING_ENTRY','PENDING_EXIT')")

    def day_pnl(self):
        today = now_ist().date().isoformat()
        r = self.store.query("SELECT COALESCE(SUM(realised_pnl),0) s FROM positions WHERE closed_at LIKE ?", (today + "%",))
        return float(r[0]["s"] or 0)

    def evaluate(self, trigger="scheduled") -> dict:
        with self._lock:
            cfg = self.config()
            tw = cfg.value("strategies.fixed_weight_rebalance.target_weights") or {}
            ms = DataHub(self.gw, cfg.registry, self.scores, self.events).collect(with_options=True, stock_symbols=list(tw))
            self.last_ms = ms
            reng = MarketRegimeEngine(cfg, self.store)
            regime = reng.assess(ms)
            regime["legacy_dict"] = reng.legacy_regime_dict(regime, ms)
            run_id = "RUN-" + uuid.uuid4().hex[:10].upper()
            open_pos = self.open_positions()
            ctx = EvalContext(cfg, ms, regime, self.store, self.scores, self.budget(ms, cfg), open_pos, run_id)
            gates = self.execution.entry_gates(ms, cfg)
            results, raw = {}, {}
            order = [s for s in STRATEGIES if s.sid != "rps_auto_selector"] + [STRATEGY_BY_ID["rps_auto_selector"]]
            for s in order:
                if s.sid == "rps_auto_selector":
                    ctx.peer_results = raw
                raw[s.sid], results[s.sid] = self._evaluate_strategy(s, ctx, open_pos, gates)
            LEGACY_CACHE.clear()
            ranked = []
            for sid, r in results.items():
                ranked += [o for o in r["opportunities"] if o["stage"] == "EXECUTION_ELIGIBLE"]
            ranked.sort(key=lambda o: (-o["regime_fit_score"], -(o["rank_key"] if o["rank_key"] is not None else -1e9)))
            for i, o in enumerate(ranked, 1):
                o["exec_rank"] = i
            payload = {"run_id": run_id, "trigger": trigger, "as_of": ms.as_of, "engine_version": ENGINE_VERSION,
                       "connected": ms.connected, "spot": ms.spot, "spot_ts": ms.spot_ts, "inputs": {k: asdict(v) for k, v in ms.inputs.items()},
                       "account": ms.account, "regime": {k: v for k, v in regime.items() if k != "legacy_dict"},
                       "config": {"version": cfg.version, "rollout_stage": cfg.rollout_stage},
                       "execution": {"mode": self.execution.mode()[0], "entry_gates": gates},
                       "strategies": results, "execution_queue": [o["candidate_id"] for o in ranked],
                       "budget_nlv": ctx.budget_nlv, "lot_size": ms.lot_size()}
            payload = jsonable(payload)
            n_c = sum(len(r["opportunities"]) for r in results.values())
            self.store.execute("INSERT INTO evaluation_runs(run_id,ts,regime,data_status,n_candidates,n_eligible,payload) VALUES(?,?,?,?,?,?,?)",
                               (run_id, ms.as_of.isoformat(timespec="seconds"), regime["confirmed"],
                                "CONNECTED" if ms.connected else "DISCONNECTED", n_c, len(ranked), json.dumps(payload)))
            self.store.execute("DELETE FROM evaluation_runs WHERE run_id NOT IN (SELECT run_id FROM evaluation_runs ORDER BY ts DESC LIMIT 500)")
            self.last_run = payload
            return payload

    def _evaluate_strategy(self, s: Strategy, ctx: EvalContext, open_pos, gates):
        cfg, sid = ctx.cfg, s.sid
        fit = regime_fit(sid, ctx.regime["confirmed"])
        mode = self.strategy_mode(sid)
        missing = s.missing_inputs(ctx.ms)
        base = {"id": sid, "name": s.name, "family": s.family, "mode": mode, "regime_fit": fit, "missing_inputs": missing,
                "signal": False, "signal_checks": [], "opportunities": [], "explanation": ""}
        raw = {"opportunities": []}
        if mode == "OFF":
            base["explanation"] = "Strategy disabled"
            self.store.log_decision(ctx.run_id, sid, None, "SUITABILITY", "DISABLED", "Strategy mode OFF")
            return raw, base
        if not ctx.ms.connected:
            base["explanation"] = "IBKR disconnected: not evaluated"
            return raw, base
        if fit["fit"] == "UNSUITABLE":
            base["explanation"] = fit["reason"]
            self.store.log_decision(ctx.run_id, sid, None, "SUITABILITY", "UNSUITABLE", fit["reason"])
            return raw, base
        if missing and sid != "fixed_weight_rebalance":
            base["explanation"] = "Unavailable: " + "; ".join(missing)
            self.store.log_decision(ctx.run_id, sid, None, "DATA", "UNAVAILABLE", base["explanation"])
            return raw, base
        try:
            r = s.evaluate(ctx)
        except Exception as e:  # a strategy failure must never stop the others
            LOG.exception("strategy %s failed", sid)
            base["explanation"] = f"Evaluation error: {type(e).__name__}: {e}"
            self.store.log_decision(ctx.run_id, sid, None, "SIGNAL", "ERROR", base["explanation"])
            return raw, base
        raw = r
        base.update({"signal": r["signal"], "signal_checks": [c.to_dict() for c in r["signal_checks"]], "explanation": r["explanation"]})
        rm = RiskManager(cfg)
        dp = self.day_pnl()
        out = []
        for o in r["opportunities"]:
            risk = rm.check(o, ctx, open_pos, dp)
            stage, blockers = stage_of(o, fit, risk, mode, gates)
            o.stage = stage
            d = o.to_dict()
            d.update({"stage": stage, "blockers": blockers, "risk_checks": [c.to_dict() for c in risk], "regime_fit": fit["fit"],
                      "regime_fit_score": fit["score"], "mode": mode})
            out.append(d)
            self.store.log_decision(ctx.run_id, sid, o.candidate_id, stage, "PASS" if stage in ("APPROVED_FOR_REVIEW", "EXECUTION_ELIGIBLE") else "STOP",
                                    "; ".join(blockers) or "All conditions met", {"net_ev": o.net_ev, "max_loss": o.max_loss})
        within = sorted(out, key=lambda x: -(x["rank_key"] if x["rank_key"] is not None else -1e9))
        for i, d in enumerate([x for x in within if x["stage"] in ("APPROVED_FOR_REVIEW", "EXECUTION_ELIGIBLE")], 1):
            d["rank"] = i
            d["rank_reason"] = ("Highest" if i == 1 else f"#{i}") + " net EV per rupee of maximum loss within the strategy" \
                if d["rank_key"] is not None else "No model EV (futures / allocation): ordered by regime fit only"
        base["opportunities"] = within
        if not r["signal"]:
            self.store.log_decision(ctx.run_id, sid, None, "SIGNAL", "NO_SIGNAL", r["explanation"])
        return raw, base


def apply_desk_settings(registry: dict, path: str):
    """Desk-owned values (e.g. the fixed-weight target portfolio) from a JSON file {"param.path": value}.
    Recorded with status DESK_SETTING so the board shows they came from the desk, not from the proposal."""
    with open(path, encoding="utf-8") as f:
        settings = json.load(f)
    for p, v in settings.items():
        node = registry
        for part in p.split("."):
            node = node[part]
        node["value"] = v
        node["status"] = "DESK_SETTING"
        node["source"] = f"Desk settings file {os.path.basename(path)}"


####################################################################################################
# 16 EXECUTION ENGINE (automatic; paper first; idempotent; reconciled with IBKR) AND POSITION MANAGER
####################################################################################################
OPEN_ORDER_STATES = ("SUBMITTED", "PARTIAL", "UNCERTAIN", "CANCEL_REQUESTED")


class ExecutionEngine:
    def __init__(self, engine: Engine):
        self.e = engine
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ mode and gates
    def mode(self) -> tuple:
        """-> (effective mode, [reasons it is lower than requested])."""
        want = os.environ.get("FINFLOCK_EXECUTION_MODE", self.e.store.get_setting("execution_mode", "DISABLED")).upper()
        if want not in ("DISABLED", "PAPER", "LIVE"):
            return "DISABLED", [f"Unknown execution mode {want}"]
        if want == "DISABLED":
            return "DISABLED", []
        st = self.e.gw.status() if self.e.gw else {"connected": False}
        problems = []
        if not st.get("connected"):
            problems.append("IBKR not connected")
        if st.get("readonly"):
            problems.append("IBKR session is read-only (IB_READONLY=true)")
        if want == "PAPER" and st.get("connected") and not (st.get("paper_account") and st.get("paper_port")):
            problems.append("PAPER mode requires a paper account (DU...) on a paper port (7497 / 4002)")
        if want == "LIVE":
            if os.environ.get("FINFLOCK_ALLOW_LIVE") != "YES":
                problems.append("LIVE requires FINFLOCK_ALLOW_LIVE=YES")
            if not self.e.store.get_setting("paper_lifecycle_verified"):
                problems.append("LIVE requires a recorded paper lifecycle verification (verify-paper command)")
            if st.get("paper_account"):
                problems.append("LIVE mode but the connected account is a paper account")
        return ("DISABLED", problems) if problems else (want, [])

    def entry_gates(self, ms: MarketState, cfg: Config) -> list:
        g = []
        mode, why = self.mode()
        if mode == "DISABLED":
            g.append("Execution mode DISABLED" + (": " + "; ".join(why) if why else ""))
        if self.e.store.get_setting("kill_switch", False):
            g.append("Global kill switch ON")
        if not ms.connected:
            g.append("IBKR disconnected")
        if ms.market_data_type not in (None, 1):
            g.append("Market data not live")
        if ms.calendar and not ms.calendar.is_open(ms.as_of, cfg.value("market.session_open")):
            g.append("Market closed")
        if ms.as_of.time() > _hhmm(cfg.value("execution.entry_window_end")):
            g.append(f"After the {cfg.value('execution.entry_window_end')} entry cut-off")
        unc = self.e.store.query("SELECT order_ref FROM orders WHERE status='UNCERTAIN'")
        if unc:
            g.append("Unreconciled order status: " + ", ".join(u["order_ref"] for u in unc))
        b = self.e.budget(ms, cfg)
        if b is not None and self.e.day_pnl() <= -cfg.value("capital.daily_loss_limit_pct_nlv") * b:
            g.append("Daily loss limit reached")
        return g

    # ------------------------------------------------------------------ helpers
    def _order_row(self, ref, strategy, cand, purpose, mode, status, legs, limit, qty, detail=""):
        t = now_ist().isoformat(timespec="seconds")
        self.e.store.execute("INSERT OR REPLACE INTO orders(order_ref,ts,strategy,candidate_id,purpose,mode,status,limit_price,quantity,legs,detail,updated_at)"
                             " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (ref, t, strategy, cand, purpose, mode, status, limit, qty,
                                                                  json.dumps(jsonable(legs)), detail, t))

    def _set_order(self, ref, **kw):
        kw["updated_at"] = now_ist().isoformat(timespec="seconds")
        sets = ", ".join(f"{k}=?" for k in kw)
        self.e.store.execute(f"UPDATE orders SET {sets} WHERE order_ref=?", (*kw.values(), ref))

    def _fresh_legs(self, legs, cfg):
        """Re-read quotes for every leg immediately before an order. -> (legs with fresh bid/ask, [problems])"""
        gw, probs, out = self.e.gw, [], []
        opt = [l for l in legs if l.get("sec_type") == "OPT"]
        fut = [l for l in legs if l.get("sec_type") == "FUT"]
        stk = [l for l in legs if l.get("sec_type") == "STK"]
        if opt:
            exps = sorted({l["expiry"] if isinstance(l["expiry"], date) else date.fromisoformat(str(l["expiry"])[:10]) for l in opt})
            ks = sorted({float(l["strike"]) for l in opt})
            qi = {(q.expiry, q.right, q.strike): q for q in gw.option_quotes(exps, ks)}
            for l in opt:
                e = l["expiry"] if isinstance(l["expiry"], date) else date.fromisoformat(str(l["expiry"])[:10])
                q = qi.get((e, l["right"], float(l["strike"])))
                if q is None:
                    probs.append(f"No quote for {l['strike']}{l['right']} {e}")
                    continue
                out.append({**l, "bid": q.bid, "ask": q.ask, "quote_ts": q.quote_ts, "con_id": q.con_id or l.get("con_id")})
        if fut:
            f = gw.future_front()
            for l in fut:
                out.append({**l, "bid": f["bid"], "ask": f["ask"], "quote_ts": f["ts"]})
        if stk:
            qs = gw.stock_quotes([l["symbol"] for l in stk])
            for l in stk:
                q = qs.get(l["symbol"], {})
                out.append({**l, "bid": q.get("bid"), "ask": q.get("ask"), "quote_ts": q.get("ts")})
        mx, sp = cfg.value("execution.max_quote_age_at_submit_seconds"), cfg.value("execution.max_spread_pct_at_submit")
        for l in out:
            if not (l["bid"] and l["ask"] and l["ask"] >= l["bid"]):
                probs.append(f"No two-sided quote for {l.get('strike') or l.get('symbol')}")
                continue
            age = (now_ist() - l["quote_ts"]).total_seconds() if l.get("quote_ts") else None
            if age is None or age > mx:
                probs.append(f"Quote for {l.get('strike') or l.get('symbol')} is {age if age is None else round(age)} s old (> {mx})")
            mid = (l["bid"] + l["ask"]) / 2
            if mid > 0 and (l["ask"] - l["bid"]) / mid > sp:
                probs.append(f"Spread {(l['ask'] - l['bid']) / mid:.1%} > {sp:.0%} on {l.get('strike') or l.get('symbol')}")
        if len(out) != len(legs):
            probs.append("Not every leg could be re-quoted")
        return out, probs

    @staticmethod
    def _spec(ref, legs, opp_instrument, qty, net_per_unit, closing=False):
        """Combos: action BUY, limit = net debit (positive) or -credit (negative). Single legs: positive price."""
        if len(legs) == 1:
            l = legs[0]
            px = l["ask"] if l["side"] == "BUY" else l["bid"]
            return OrderSpec(ref, legs, qty, px, action=l["side"])
        return OrderSpec(ref, legs, qty, round(-net_per_unit, 2), action="BUY")

    # ------------------------------------------------------------------ entries
    def enter(self, run: dict, ms: MarketState, cfg: Config) -> list:
        mode, _ = self.mode()
        results = []
        if run["execution"]["entry_gates"]:
            return results
        queue_ = [o for sid, r in run["strategies"].items() for o in r["opportunities"] if o["stage"] == "EXECUTION_ELIGIBLE"]
        queue_.sort(key=lambda o: o.get("exec_rank", 99))
        for o in queue_[:cfg.value("execution.max_new_entries_per_cycle")]:
            results.append(self.submit_entry(o, run, ms, cfg, mode))
        return results

    def submit_entry(self, o: dict, run: dict, ms: MarketState, cfg: Config, mode: str) -> dict:
        with self._lock:
            sid = o["strategy"]
            legs_key = "|".join(f"{l.get('con_id')}:{l['side']}" for l in o["legs"])
            ref = "FF-" + sid[:10] + "-" + now_ist().strftime("%Y%m%d") + "-" + hashlib.sha256(legs_key.encode()).hexdigest()[:10]
            if self.e.store.query("SELECT order_ref FROM orders WHERE order_ref=?", (ref,)):
                return self._skip(run, o, "DUPLICATE", f"Order {ref} already exists today")
            try:
                ibkr_open = self.e.gw.open_orders()
            except Exception as ex:
                return self._skip(run, o, "BROKER_STATE_UNKNOWN", f"Cannot read IBKR open orders: {ex}")
            if any(x["order_ref"] == ref for x in ibkr_open) or any(x["order_ref"].startswith("FF-" + sid[:10]) for x in ibkr_open):
                return self._skip(run, o, "DUPLICATE", "An order for this strategy is already working at IBKR")
            if any(p["strategy"] == sid for p in self.e.open_positions()):
                return self._skip(run, o, "INSTANCE_NOT_FLAT", "Strategy already has an open or pending position")
            try:
                legs, probs = self._fresh_legs(o["legs"], cfg)
            except Exception as ex:
                return self._skip(run, o, "QUOTE_REFRESH_FAILED", str(ex))
            if probs:
                return self._skip(run, o, "PRE_TRADE_DATA", "; ".join(probs))
            if o["instrument"] == "OPTIONS":
                net = natural_net(legs)
                if net is None or o["entry_net"] is None or net < o["entry_net"] - 1e-9:
                    return self._skip(run, o, "PRICE_MOVED", f"Executable net {net} is worse than the evaluated {o['entry_net']}; re-evaluate next cycle")
            else:
                net = None
            spec = self._spec(ref, legs, o["instrument"], o["quantity"], net if net is not None else 0)
            try:
                wi = self.e.gw.what_if(spec)
                acct = self.e.gw.account()
            except Exception as ex:
                return self._skip(run, o, "WHAT_IF_FAILED", str(ex))
            nlv, avail, im = acct.get("NetLiquidation"), acct.get("AvailableFunds"), acct.get("InitMarginReq") or 0
            chg = wi.get("init_margin_change")
            if chg is None or avail is None or nlv is None:
                return self._skip(run, o, "MARGIN_UNKNOWN", "IBKR what-if did not return a margin change; not submitting")
            if chg > avail or (im + chg) > cfg.value("capital.margin_use_max_pct_nlv") * nlv:
                return self._skip(run, o, "MARGIN", f"Margin change {chg:,.0f}: available {avail:,.0f}, cap {cfg.value('capital.margin_use_max_pct_nlv'):.0%} of NLV")
            self._order_row(ref, sid, o["candidate_id"], "ENTRY", mode, "SUBMITTING", legs, spec.limit_price, spec.quantity)
            pos_id = "POS-" + uuid.uuid4().hex[:10].upper()
            self.e.store.execute("INSERT INTO positions(position_id,strategy,opened_at,status,entry_order_ref,legs,entry_net,quantity,exit_plan,max_loss,detail)"
                                 " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                 (pos_id, sid, now_ist().isoformat(timespec="seconds"), "PENDING_ENTRY", ref, json.dumps(jsonable(legs)),
                                  net if net is not None else o["entry_net"], spec.quantity, json.dumps(jsonable(o["exit_plan"])), o["max_loss"],
                                  json.dumps(jsonable({"direction": o.get("direction"), "candidate": o["candidate_id"], "lots": o["lots"],
                                                       "instrument": o["instrument"], "run_id": run["run_id"]}))))
            try:
                res = self.e.gw.place(spec)
                self._set_order(ref, status="SUBMITTED", ib_order_id=res.get("order_id"), perm_id=res.get("perm_id"),
                                detail=f"IBKR status {res.get('status')}")
                self.e.store.log_decision(run["run_id"], sid, o["candidate_id"], "EXECUTION", "SUBMITTED",
                                          f"{mode} order {ref} limit {spec.limit_price} x {spec.quantity}", {"what_if": wi})
                return {"order_ref": ref, "status": "SUBMITTED"}
            except Exception as ex:
                self._set_order(ref, status="UNCERTAIN", detail=f"Submission raised {type(ex).__name__}: {ex}; reconcile before any retry")
                self.e.store.log_decision(run["run_id"], sid, o["candidate_id"], "EXECUTION", "UNCERTAIN", str(ex))
                return {"order_ref": ref, "status": "UNCERTAIN"}

    def _skip(self, run, o, code, reason):
        self.e.store.log_decision(run["run_id"], o["strategy"], o["candidate_id"], "EXECUTION", "SKIPPED", f"{code}: {reason}")
        return {"candidate_id": o["candidate_id"], "status": "SKIPPED", "code": code, "reason": reason}

    # ------------------------------------------------------------------ reconciliation
    def reconcile(self, cfg: Config) -> list:
        out = []
        with self._lock:
            for od in self.e.store.query(f"SELECT * FROM orders WHERE status IN ({','.join('?' * len(OPEN_ORDER_STATES))})", OPEN_ORDER_STATES):
                try:
                    st = self.e.gw.order_status(od["order_ref"])
                except Exception as ex:
                    out.append({"order_ref": od["order_ref"], "error": str(ex)})
                    continue
                age = (now_ist() - datetime.fromisoformat(od["ts"])).total_seconds()
                if st is None:
                    if od["status"] == "UNCERTAIN" and age > 3 * cfg.value("execution.order_timeout_seconds"):
                        try:
                            ex_refs = {x["order_ref"] for x in self.e.gw.executions()}
                        except Exception:
                            continue
                        if od["order_ref"] not in ex_refs:
                            self._set_order(od["order_ref"], status="NOT_SUBMITTED", detail="Not found at IBKR (orders and executions) after the timeout")
                            self._discard_pending(od)
                    continue
                s = st["status"]
                self._set_order(od["order_ref"], ib_order_id=st["order_id"], perm_id=st["perm_id"], filled=st["filled"],
                                avg_fill_price=st["avg_fill_price"])
                if s == "Filled":
                    self._set_order(od["order_ref"], status="FILLED")
                    self._on_fill(od, st)
                elif s in ("Cancelled", "ApiCancelled", "Inactive"):
                    self._set_order(od["order_ref"], status="CANCELLED" if s != "Inactive" else "REJECTED",
                                    detail="; ".join(st.get("log") or []))
                    if st["filled"] > 0:
                        self._on_fill(od, st, partial=True)
                    else:
                        self._discard_pending(od)
                else:
                    if st["filled"] > 0:
                        self._set_order(od["order_ref"], status="PARTIAL")
                    if age > cfg.value("execution.order_timeout_seconds") and od["status"] != "CANCEL_REQUESTED":
                        try:
                            self.e.gw.cancel(od["order_ref"])
                            self._set_order(od["order_ref"], status="CANCEL_REQUESTED", detail="Timeout: cancelling unfilled remainder")
                        except Exception as ex:
                            out.append({"order_ref": od["order_ref"], "error": f"cancel failed: {ex}"})
                out.append({"order_ref": od["order_ref"], "status": s, "filled": st["filled"]})
            try:
                for f in self.e.gw.executions():
                    self.e.store.execute("INSERT OR IGNORE INTO fills(exec_id,order_ref,ts,symbol,side,quantity,price,commission,payload) VALUES(?,?,?,?,?,?,?,?,?)",
                                         (f["exec_id"], f["order_ref"], to_ist_naive(f["ts"]).isoformat(timespec="seconds"), f["symbol"],
                                          f["side"], f["shares"], f["price"], f["commission"], json.dumps(jsonable(f))))
            except Exception:
                pass
        return out

    def _discard_pending(self, od):
        if od["purpose"] == "ENTRY":
            self.e.store.execute("UPDATE positions SET status='DISCARDED', closed_at=? WHERE entry_order_ref=? AND status='PENDING_ENTRY'",
                                 (now_ist().isoformat(timespec="seconds"), od["order_ref"]))
        else:
            self.e.store.execute("UPDATE positions SET status='OPEN', exit_order_ref=NULL WHERE exit_order_ref=? AND status='PENDING_EXIT'",
                                 (od["order_ref"],))

    def _signed_unit(self, od, avg):
        """Fill price -> signed cash per unit (+ received, - paid)."""
        legs = json.loads(od["legs"])
        if len(legs) > 1:
            return -avg                                    # combo bought at a negative price = credit received
        return avg if legs[0]["side"] == "SELL" else -avg

    def _on_fill(self, od, st, partial=False):
        cash = self._signed_unit(od, st["avg_fill_price"])
        if od["purpose"] == "ENTRY":
            pos = self.e.store.query("SELECT * FROM positions WHERE entry_order_ref=?", (od["order_ref"],))
            if pos:
                p = pos[0]
                inst = json.loads(p["detail"] or "{}").get("instrument")
                entry = st["avg_fill_price"] if inst in ("FUTURES", "EQUITIES") else cash
                self.e.store.execute("UPDATE positions SET status='OPEN', entry_net=?, quantity=? WHERE position_id=?",
                                     (entry, st["filled"], p["position_id"]))
        else:
            pos = self.e.store.query("SELECT * FROM positions WHERE exit_order_ref=?", (od["order_ref"],))
            if pos:
                p = pos[0]
                ms = self.e.last_ms
                lot = (ms.lot_size() if ms else None) or 1
                inst = json.loads(p["detail"] or "{}").get("instrument")
                comm = self.e.store.query("SELECT COALESCE(SUM(commission),0) c FROM fills WHERE order_ref IN (?,?)",
                                          (p["entry_order_ref"], od["order_ref"]))[0]["c"]
                if inst == "FUTURES":
                    lg = json.loads(p["legs"])[0]
                    mult = (ms.future or {}).get("multiplier") if ms and ms.future else 1
                    sign = 1 if lg["side"] == "BUY" else -1
                    pnl = (st["avg_fill_price"] - p["entry_net"]) * sign * (mult or 1) * (p["quantity"] if (mult or 1) > 1 else 1) - comm
                else:
                    units = lot if (ms and ms.chain and (ms.chain.get("multiplier") or 0) > 1) else 1
                    pnl = (p["entry_net"] + cash) * units * p["quantity"] - comm
                self.e.store.execute("UPDATE positions SET status=?, closed_at=?, realised_pnl=? WHERE position_id=?",
                                     ("CLOSED" if not partial else "PARTIALLY_CLOSED", now_ist().isoformat(timespec="seconds"), pnl, p["position_id"]))

    # ------------------------------------------------------------------ position management (exits)
    def marks_for(self, pos, cfg) -> dict:
        legs = json.loads(pos["legs"])
        fresh_legs, probs = self._fresh_legs(legs, cfg)
        ms = self.e.last_ms
        lot = (ms.lot_size() if ms else None) or 1
        if probs or len(fresh_legs) != len(legs):
            return {"fresh": False, "problems": probs, "lot": lot}
        close_cost = sum(l["ask"] if l["side"] == "SELL" else -l["bid"] for l in fresh_legs)    # buy back shorts, sell longs
        close_value = sum(l["bid"] if l["side"] == "BUY" else -l["ask"] for l in fresh_legs)
        price = None
        if fresh_legs and fresh_legs[0].get("sec_type") == "FUT":
            price = (fresh_legs[0]["bid"] + fresh_legs[0]["ask"]) / 2
        return {"fresh": True, "close_cost": close_cost, "close_value": close_value, "price": price, "lot": lot, "legs": fresh_legs}

    def manage(self, ctx: EvalContext, force_rule: Optional[str] = None) -> list:
        out = []
        mode, _ = self.mode()
        for p in self.e.store.query("SELECT * FROM positions WHERE status='OPEN'"):
            strat = STRATEGY_BY_ID.get(p["strategy"])
            try:
                marks = self.marks_for(p, ctx.cfg)
            except Exception as ex:
                out.append({"position_id": p["position_id"], "error": str(ex)})
                continue
            if not marks["fresh"]:
                self.e.store.log_decision(ctx.run_id, p["strategy"], p["position_id"], "MANAGEMENT", "STALE_QUOTES", "; ".join(marks.get("problems", [])))
                out.append({"position_id": p["position_id"], "status": "STALE_QUOTES"})
                continue
            decision = {"rule": force_rule, "reason": "Emergency flatten requested"} if force_rule else strat.manage(p, ctx, marks)
            if not decision:
                continue
            if mode == "DISABLED" and not force_rule:
                self.e.store.log_decision(ctx.run_id, p["strategy"], p["position_id"], "MANAGEMENT", "EXIT_DUE_NOT_SENT",
                                          f"{decision['rule']}: {decision['reason']} (execution DISABLED)")
                continue
            out.append(self.submit_exit(p, marks, decision, ctx, mode))
        return out

    def submit_exit(self, p, marks, decision, ctx, mode):
        with self._lock:
            n = len(self.e.store.query("SELECT order_ref FROM orders WHERE order_ref LIKE ?", (p["position_id"] + "-X%",)))
            ref = f"{p['position_id']}-X{n + 1}"
            legs = [{**l, "side": "BUY" if l["side"] == "SELL" else "SELL"} for l in marks["legs"]]
            net = natural_net(legs)
            spec = self._spec(ref, legs, None, int(p["quantity"]), net if net is not None else 0)
            self._order_row(ref, p["strategy"], p["position_id"], "EXIT", mode, "SUBMITTING", legs, spec.limit_price, spec.quantity,
                            f"{decision['rule']}: {decision['reason']}")
            self.e.store.execute("UPDATE positions SET status='PENDING_EXIT', exit_order_ref=? WHERE position_id=?", (ref, p["position_id"]))
            try:
                res = self.e.gw.place(spec)
                self._set_order(ref, status="SUBMITTED", ib_order_id=res.get("order_id"), perm_id=res.get("perm_id"))
                self.e.store.log_decision(ctx.run_id, p["strategy"], p["position_id"], "MANAGEMENT", "EXIT_SUBMITTED",
                                          f"{decision['rule']}: {decision['reason']}; order {ref}")
                return {"position_id": p["position_id"], "order_ref": ref, "rule": decision["rule"]}
            except Exception as ex:
                self._set_order(ref, status="UNCERTAIN", detail=str(ex))
                return {"position_id": p["position_id"], "order_ref": ref, "status": "UNCERTAIN"}

    def cancel_all(self) -> list:
        out = []
        for od in self.e.store.query(f"SELECT order_ref FROM orders WHERE status IN ({','.join('?' * len(OPEN_ORDER_STATES))})", OPEN_ORDER_STATES):
            try:
                out.append({od["order_ref"]: self.e.gw.cancel(od["order_ref"])})
                self._set_order(od["order_ref"], status="CANCEL_REQUESTED", detail="Emergency cancel-all")
            except Exception as ex:
                out.append({od["order_ref"]: str(ex)})
        return out


####################################################################################################
# 17a SCHEDULER (5-minute evaluation + execution cycle, 60-second position monitoring)
####################################################################################################
class Scheduler:
    def __init__(self, engine: Engine):
        self.e = engine
        self.running = False
        self.last_cycle = self.last_monitor = None
        self.last_error = None
        self._t = None

    def start(self):
        if self.running:
            return
        self.running = True
        self._t = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._t.start()

    def stop(self):
        self.running = False

    def run_cycle(self, trigger="scheduled") -> dict:
        cfg = self.e.config()
        if self.e.gw and not self.e.gw.status().get("connected"):
            self.e.gw.connect()
        run = self.e.evaluate(trigger)
        ms = self.e.last_ms
        ctx = EvalContext(cfg, ms, run["regime"], self.e.store, self.e.scores, run["budget_nlv"], self.e.open_positions(), run["run_id"])
        rec = self.e.execution.reconcile(cfg) if ms.connected else []
        man = self.e.execution.manage(ctx) if ms.connected else []
        ent = self.e.execution.enter(run, ms, cfg) if ms.connected else []
        self.last_cycle = now_ist()
        return {"run_id": run["run_id"], "reconciled": rec, "exits": man, "entries": ent}

    def _loop(self):
        cfg = self.e.config()
        period = cfg.value("execution.entry_cycle_minutes") * 60
        mon = cfg.value("execution.monitor_seconds")
        next_cycle = 0.0
        while self.running:
            try:
                now = _systime.time()
                if now >= next_cycle:
                    self.run_cycle()
                    next_cycle = now + period
                elif self.last_monitor is None or (now_ist() - self.last_monitor).total_seconds() >= mon:
                    if self.e.gw and self.e.gw.status().get("connected") and self.e.last_ms is not None:
                        cfg = self.e.config()
                        self.e.execution.reconcile(cfg)
                        run = self.e.last_run or {}
                        ctx = EvalContext(cfg, self.e.last_ms, run.get("regime", {"confirmed": "UNCERTAIN"}), self.e.store,
                                          self.e.scores, run.get("budget_nlv"), self.e.open_positions(), run.get("run_id", "MONITOR"))
                        self.e.execution.manage(ctx)
                    self.last_monitor = now_ist()
                self.last_error = None
            except Exception as ex:
                LOG.exception("scheduler cycle failed")
                self.last_error = f"{type(ex).__name__}: {ex}"
            _systime.sleep(2)


####################################################################################################
# 17b HTTP API (stdlib) - serves the board and JSON. Control endpoints are token- or localhost-protected.
####################################################################################################
HERE = os.path.dirname(os.path.abspath(__file__))
FRONTEND = os.path.join(HERE, "frontend")


class App:
    def __init__(self, engine: Engine, scheduler: Scheduler, bind_host: str):
        self.e, self.s, self.bind_host = engine, scheduler, bind_host
        self.token = os.environ.get("FINFLOCK_ADMIN_TOKEN") or None

    # ------------------------------------------------------------------ read models
    def status(self):
        mode, why = self.e.execution.mode()
        gw = self.e.gw.status() if self.e.gw else {"connected": False}
        cfg = self.e.config()
        ms = self.e.last_ms
        gates = self.e.execution.entry_gates(ms, cfg) if ms else ["No evaluation yet"]
        return {"ok": True, "engine_version": ENGINE_VERSION, "now": now_ist(), "ibkr": gw, "execution_mode": mode,
                "execution_mode_problems": why, "requested_mode": os.environ.get("FINFLOCK_EXECUTION_MODE", self.e.store.get_setting("execution_mode", "DISABLED")),
                "kill_switch": self.e.store.get_setting("kill_switch", False), "entry_gates": gates,
                "scheduler": {"running": self.s.running, "last_cycle": self.s.last_cycle, "last_monitor": self.s.last_monitor,
                              "last_error": self.s.last_error},
                "paper_lifecycle_verified": self.e.store.get_setting("paper_lifecycle_verified"),
                "last_run": None if not self.e.last_run else {"run_id": self.e.last_run["run_id"], "as_of": self.e.last_run["as_of"]},
                "strategies_registered": len(STRATEGIES), "rollout_stage": cfg.rollout_stage,
                "sources": {"scores_url": bool(self.e.scores.configured), "events_url": bool(self.e.events.url)},
                "data_policy": "No sample or fallback data. Disconnected = nothing evaluated."}

    def regime(self):
        hist = self.e.store.query("SELECT ts, observed, confirmed, confidence, vol_state FROM regime_log ORDER BY id DESC LIMIT 200")
        cur = (self.e.last_run or {}).get("regime")
        transitions = []
        for a, b in zip(hist, hist[1:]):
            if a["confirmed"] != b["confirmed"]:
                transitions.append({"ts": a["ts"], "from": b["confirmed"], "to": a["confirmed"]})
        return {"ok": True, "current": cur, "history": hist, "transitions": transitions[:30],
                "matrix": {sid: {"name": m["name"], "family": m["family"], "suitable": m["suitable"],
                                 "conditional": m.get("conditional", []), "unsuitable": m["unsuitable"]} for sid, m in STRATEGY_MATRIX.items()}}

    def strategies(self):
        cfg = self.e.config()
        last = (self.e.last_run or {}).get("strategies", {})
        out = []
        for s in STRATEGIES:
            d = s.describe(cfg)
            r = last.get(s.sid, {})
            d.update({"mode": self.e.strategy_mode(s.sid), "last": {k: r.get(k) for k in ("regime_fit", "signal", "explanation", "missing_inputs")},
                      "n_opportunities": len(r.get("opportunities", [])),
                      "best_stage": max((STAGES.index(o["stage"]) for o in r.get("opportunities", [])), default=None),
                      "signal_checks": r.get("signal_checks", []),
                      "positions": self.e.store.query("SELECT position_id,status,opened_at,realised_pnl FROM positions WHERE strategy=? ORDER BY opened_at DESC LIMIT 20", (s.sid,))})
            if d["best_stage"] is not None:
                d["best_stage"] = STAGES[d["best_stage"]]
            out.append(d)
        return {"ok": True, "families": FAMILIES, "strategies": out}

    def opportunities(self):
        last = self.e.last_run or {}
        rows = [o for r in last.get("strategies", {}).values() for o in r.get("opportunities", [])]
        return {"ok": True, "run_id": last.get("run_id"), "as_of": last.get("as_of"), "opportunities": rows,
                "execution_queue": last.get("execution_queue", []), "entry_gates": (last.get("execution") or {}).get("entry_gates", [])}

    def execution(self):
        return {"ok": True, "orders": self.e.store.query("SELECT * FROM orders ORDER BY ts DESC LIMIT 200"),
                "decisions": self.e.store.query("SELECT ts,run_id,strategy,candidate_id,stage,outcome,reason FROM decisions ORDER BY id DESC LIMIT 400"),
                "fills": self.e.store.query("SELECT * FROM fills ORDER BY ts DESC LIMIT 200")}

    def portfolio(self):
        ms = self.e.last_ms
        pos = self.e.store.query("SELECT * FROM positions ORDER BY opened_at DESC LIMIT 300")
        by = {}
        for p in pos:
            mode = self.e.store.query("SELECT mode FROM orders WHERE order_ref=?", (p["entry_order_ref"],))
            p["mode"] = mode[0]["mode"] if mode else None
            if p["status"] in ("CLOSED", "PARTIALLY_CLOSED"):
                k = (p["strategy"], p["mode"])
                b = by.setdefault(k, {"strategy": p["strategy"], "mode": p["mode"], "trades": 0, "wins": 0, "net_pnl": 0.0})
                b["trades"] += 1
                b["wins"] += 1 if (p["realised_pnl"] or 0) > 0 else 0
                b["net_pnl"] += p["realised_pnl"] or 0
        return {"ok": True, "account": None if ms is None else ms.account, "broker_positions": [] if ms is None else ms.broker_positions,
                "engine_positions": pos, "performance": list(by.values()),
                "note": "Performance is from orders this engine placed (PAPER or LIVE, labelled). Backtest results are not imported."}

    def config_view(self):
        cfg = self.e.config()
        return {"ok": True, "version": cfg.version, "rollout_stage": cfg.rollout_stage, "parameters": cfg.describe(),
                "profiles": cfg.registry["profiles"]}

    # ------------------------------------------------------------------ controls
    def control(self, path, body):
        if path == "/api/evaluate":
            return {"ok": True, "run": self.e.evaluate("manual")}
        if path == "/api/cycle":
            return {"ok": True, **self.s.run_cycle("manual")}
        if path == "/api/ibkr/connect":
            return self.e.gw.connect() if self.e.gw else {"ok": False, "error": "No gateway configured"}
        if path == "/api/control/kill-switch":
            self.e.store.set_setting("kill_switch", bool(body.get("on")))
            self.e.store.log_decision(None, None, None, "CONTROL", "KILL_SWITCH", f"set to {bool(body.get('on'))}")
            return {"ok": True, "kill_switch": bool(body.get("on"))}
        if path == "/api/control/strategy":
            sid, mode = body.get("id"), str(body.get("mode", "")).upper()
            if sid not in STRATEGY_BY_ID or mode not in ("OFF", "SHADOW", "AUTO"):
                return {"ok": False, "error": "id must be a registered strategy and mode OFF / SHADOW / AUTO"}
            m = self.e.store.get_setting("strategy_modes", {}) or {}
            m[sid] = mode
            self.e.store.set_setting("strategy_modes", m)
            self.e.store.log_decision(None, sid, None, "CONTROL", "STRATEGY_MODE", mode)
            return {"ok": True, "id": sid, "mode": mode}
        if path == "/api/control/execution-mode":
            mode = str(body.get("mode", "")).upper()
            if mode not in ("DISABLED", "PAPER", "LIVE"):
                return {"ok": False, "error": "mode must be DISABLED / PAPER / LIVE"}
            if os.environ.get("FINFLOCK_EXECUTION_MODE"):
                return {"ok": False, "error": "FINFLOCK_EXECUTION_MODE is set in the environment and takes precedence"}
            self.e.store.set_setting("execution_mode", mode)
            return {"ok": True, "requested": mode, "effective": self.e.execution.mode()}
        if path == "/api/control/rollout-stage":
            st = int(body.get("stage", -1))
            if st not in (0, 1, 2, 3):
                return {"ok": False, "error": "stage must be 0-3"}
            self.e.store.set_setting("rollout_stage", st)
            return {"ok": True, "stage": st}
        if path == "/api/control/cancel-all":
            return {"ok": True, "cancelled": self.e.execution.cancel_all()}
        if path == "/api/control/flatten":
            if body.get("confirm") != "FLATTEN":
                return {"ok": False, "error": 'Send {"confirm": "FLATTEN"} to close every open engine position'}
            self.e.store.set_setting("kill_switch", True)
            cfg = self.e.config()
            if self.e.last_ms is None:
                self.e.evaluate("flatten")
            ctx = EvalContext(cfg, self.e.last_ms, (self.e.last_run or {}).get("regime", {"confirmed": "UNCERTAIN"}), self.e.store,
                              self.e.scores, None, self.e.open_positions(), "FLATTEN")
            return {"ok": True, "cancelled": self.e.execution.cancel_all(), "exits": self.e.execution.manage(ctx, force_rule="EMERGENCY_FLATTEN")}
        if path == "/api/control/scheduler":
            (self.s.start() if body.get("on") else self.s.stop())
            return {"ok": True, "running": self.s.running}
        return None

    def authorised(self, handler) -> bool:
        if self.token:
            return handler.headers.get("X-FinFlock-Token") == self.token
        return self.bind_host in ("127.0.0.1", "localhost")


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(jsonable(obj)).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            routes = {"/api/status": app.status, "/api/regime": app.regime, "/api/strategies": app.strategies,
                      "/api/opportunities": app.opportunities, "/api/execution": app.execution, "/api/portfolio": app.portfolio,
                      "/api/config": app.config_view}
            try:
                if u.path in routes:
                    return self._json(routes[u.path]())
                if u.path == "/api/run":
                    return self._json({"ok": True, "run": app.e.last_run})
            except Exception as ex:
                LOG.exception("GET %s", u.path)
                return self._json({"ok": False, "error": f"{type(ex).__name__}: {ex}"}, 500)
            p = "/index.html" if u.path in ("/", "") else u.path
            f = os.path.normpath(os.path.join(FRONTEND, p.lstrip("/")))
            if not f.startswith(FRONTEND) or not os.path.isfile(f):
                self.send_error(404)
                return
            data = open(f, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(f)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            u = urlparse(self.path)
            if not app.authorised(self):
                return self._json({"ok": False, "error": "Not authorised (X-FinFlock-Token)"}, 403)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._json({"ok": False, "error": "BAD_JSON"}, 400)
            try:
                res = app.control(u.path, body)
            except Exception as ex:
                LOG.exception("POST %s", u.path)
                return self._json({"ok": False, "error": f"{type(ex).__name__}: {ex}"}, 500)
            if res is None:
                return self._json({"ok": False, "error": "NOT_FOUND"}, 404)
            return self._json(res, 200 if res.get("ok") else 422)
    return Handler


####################################################################################################
# 17c CLI
####################################################################################################
def build_engine(db_path=None) -> Engine:
    reg = DEFAULT_REGISTRY
    und = os.environ.get("FINFLOCK_UNDERLYING")
    if und:
        reg["market"]["underlying_symbol"]["value"] = und
    gw = IBKRGateway(os.environ.get("IB_HOST", "127.0.0.1"), int(os.environ.get("IB_PORT", "7497")),
                     int(os.environ.get("IB_CLIENT_ID", "27")), os.environ.get("IB_ACCOUNT", ""),
                     reg["market"]["underlying_symbol"]["value"], reg["market"]["exchange"]["value"], reg["market"]["currency"]["value"],
                     readonly=os.environ.get("IB_READONLY", "true").lower() != "false")
    store = Store(db_path or os.environ.get("FINFLOCK_DB", os.path.join(HERE, "data", "finflock_engine.db")))
    return Engine(store, gw, EngineScoreSource(os.environ.get("FINFLOCK_SCORES_URL")), EventSource(os.environ.get("FINFLOCK_EVENTS_URL")),
                  os.environ.get("FINFLOCK_DESK_SETTINGS"))


def cmd_verify_paper(engine: Engine) -> int:
    """Places ONE non-marketable 1-unit limit order for a far out-of-the-money put on the PAPER account, confirms
    IBKR acknowledges it, cancels it, confirms the cancel, and records the result. Refuses on a non-paper account."""
    gw = engine.gw
    print(gw.connect())
    st = gw.status()
    if not (st.get("paper_account") and st.get("paper_port")):
        print("REFUSED: not a paper account on a paper port")
        return 2
    if st.get("readonly"):
        print("REFUSED: IB_READONLY=true")
        return 2
    ch = gw.option_chain()
    q = gw.index_quote()
    e = next(x for x in ch["expirations"] if x > now_ist().date())
    k = max(s for s in ch["strikes"] if s <= q["price"] * 0.85)
    quotes = gw.option_quotes([e], [k])
    put = next((x for x in quotes if x.right == "P"), None)
    if put is None or put.con_id is None:
        print("REFUSED: could not quote a far OTM put")
        return 2
    ref = "FF-VERIFY-" + uuid.uuid4().hex[:8].upper()
    spec = OrderSpec(ref, [{"con_id": put.con_id, "side": "BUY"}], 1, 0.05)
    print("placing", ref, "BUY 1 @ 0.05 on", put.strike, put.right, put.expiry)
    r = gw.place(spec)
    _systime.sleep(3)
    s1 = gw.order_status(ref)
    c = gw.cancel(ref)
    _systime.sleep(3)
    s2 = gw.order_status(ref)
    ok = s1 is not None and s1["status"] in ("Submitted", "PreSubmitted") and s2 is not None and s2["status"] in ("Cancelled", "ApiCancelled")
    print({"placed": r, "after_place": s1, "cancel": c, "after_cancel": s2, "verified": ok})
    if ok:
        engine.store.set_setting("paper_lifecycle_verified", {"ts": now_ist().isoformat(timespec="seconds"), "account": st["account"], "order_ref": ref})
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="FinFlock Market Regime & Strategy Selection Engine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="Run the board, API and scheduler")
    sv.add_argument("--host", default=os.environ.get("FINFLOCK_HOST", "127.0.0.1"))
    sv.add_argument("--port", type=int, default=int(os.environ.get("FINFLOCK_PORT", "8765")))
    sub.add_parser("check-ibkr", help="Connect and print account, chain and quote availability")
    sub.add_parser("list-strategies", help="Print the 14 registered strategies")
    sub.add_parser("evaluate-once", help="Run one evaluation (no orders) and print the summary")
    sub.add_parser("verify-paper", help="Paper order acknowledge/cancel lifecycle check (paper account only)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("FINFLOCK_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.cmd == "list-strategies":
        for s in STRATEGIES:
            print(f"{s.sid:26} {FAMILIES[s.family]:16} {s.instrument:9} {'defined' if s.defined_risk else 'open':8} {s.name}")
        print(f"{len(STRATEGIES)} strategies registered")
        return 0
    engine = build_engine()
    if a.cmd == "check-ibkr":
        print(json.dumps(jsonable(engine.gw.connect()), indent=1))
        st = engine.gw.status()
        print(json.dumps(jsonable(st), indent=1))
        if st["connected"]:
            ms = DataHub(engine.gw, engine.registry, engine.scores, engine.events).collect()
            print(json.dumps({k: asdict(v) for k, v in ms.inputs.items()}, indent=1, default=str))
            print("spot", ms.spot, "lot", ms.lot_size(), "quotes", len(ms.quotes), "account", ms.account)
        return 0 if st["connected"] else 1
    if a.cmd == "evaluate-once":
        engine.gw.connect()
        run = engine.evaluate("cli")
        print(json.dumps({"regime": run["regime"]["confirmed"], "connected": run["connected"],
                          "strategies": {k: (v["regime_fit"]["fit"], v["explanation"], [o["stage"] for o in v["opportunities"]])
                                         for k, v in run["strategies"].items()}}, indent=1, default=str))
        return 0
    if a.cmd == "verify-paper":
        return cmd_verify_paper(engine)
    sched = Scheduler(engine)
    if os.environ.get("FINFLOCK_AUTOCONNECT", "true").lower() != "false":
        threading.Thread(target=engine.gw.connect, daemon=True).start()
    if os.environ.get("FINFLOCK_SCHEDULER", "true").lower() != "false":
        sched.start()
    app = App(engine, sched, a.host)
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(app))
    LOG.info("FinFlock engine %s on http://%s:%d/ (execution %s)", ENGINE_VERSION, a.host, a.port, engine.execution.mode())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sched.stop()
        engine.gw.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
