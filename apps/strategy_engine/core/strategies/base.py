"""Strategy-regime matrix (the central relationship), Opportunity, EvalContext and the Strategy base."""
# Ported from the analysts' reference implementation finflock_strategy_engine.py (Strategy Engine v2.0.0).
# Quant logic is copied unchanged; every deliberate change is listed in docs/strategy-engine/QUANT_CHANGES.md.
from __future__ import annotations

import abc
import copy
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Optional

import numpy as np
from ..checks import compare, make
from ..config import Config
from ..data_hub import MarketState
from ..legacy_board import status_from_checks
from ..models import CheckResult, CheckStatus, RuleMode, jsonable
from ..regime import REGIMES
from ..sources import ScoreSource


# 10 STRATEGY-REGIME MATRIX (central relationship) AND STRATEGY BASE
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
    source_strategy: Optional[str] = None   # selector clones: the peer strategy whose candidate was chosen (B1)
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
    store: Any
    scores: ScoreSource
    budget_nlv: Optional[float]
    open_positions: list
    run_id: str
    peer_results: dict = field(default_factory=dict)
    legacy_result: Optional[dict] = None
    bar_end: Optional[datetime] = None        # set on scheduled 5-minute cycles: credit exits run once per bar
    exit_gate: Any = None                     # existing-engine exit gate adapter (credit structures)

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
