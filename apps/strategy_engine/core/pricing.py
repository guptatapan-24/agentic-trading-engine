"""Probability and payoff maths: Black-Scholes, settlement grid, seeded breach Monte Carlo, general payoff."""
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


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/risk.py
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


# 8c GENERAL PAYOFF (any combination of long/short calls and puts; extends the board's short-premium maths)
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
