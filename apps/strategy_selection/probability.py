"""Explicit, reproducible probabilities for one candidate (board view; the engine's own figures are computed
separately in engine_view.py and shown alongside).

* Settlement distribution: lognormal with forward drift r - q, integrated on a fixed 4,001-point grid.
  POP gross = P(credit > settlement loss); POP net = P(P&L after round-trip cost > 0); E[settlement loss].
* Breach per side and either side, two measures (gap G1):
    itm_expiry : settlement beyond the short strike (analytic)
    touch      : any 5-minute step at or beyond the short strike before expiry (seeded Monte Carlo)
numpy is imported lazily (codebase convention: about 80 MB per process otherwise).
"""
from __future__ import annotations

import hashlib
import math
from functools import lru_cache
from typing import Optional

from apps.core.lazy_imports import lazy_module

np = lazy_module("numpy")


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_delta(S, K, T, sigma, r, q, right) -> Optional[float]:
    if None in (S, K, T, sigma) or min(S, K, T, sigma) <= 0:
        return None
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return math.exp(-q * T) * (norm_cdf(d1) if right == "C" else norm_cdf(d1) - 1.0)


@lru_cache(maxsize=1)
def _grid():
    z = np.linspace(-8.0, 8.0, 4001)
    w = np.exp(-0.5 * z ** 2) / math.sqrt(2 * math.pi) * (z[1] - z[0])
    return z, w


def settlement_loss(st, legs):
    """Per-unit amount owed at expiry by a short-premium structure (>= 0). legs: [(right, strike, side)]."""
    owed = np.zeros_like(st)
    for right, strike, side in legs:
        intrinsic = np.maximum(st - strike, 0.0) if right == "C" else np.maximum(strike - st, 0.0)
        owed = owed + (intrinsic if side == "SELL" else -intrinsic)
    return np.maximum(owed, 0.0)


def payoff_stats(S, T, sigma, r, q, legs, credit_per_unit, units, round_trip_cost) -> Optional[dict]:
    if None in (S, T, sigma, credit_per_unit) or T <= 0 or sigma <= 0:
        return None
    z, w = _grid()
    forward = S * math.exp((r - q) * T)
    st = forward * np.exp(-0.5 * sigma ** 2 * T + sigma * math.sqrt(T) * z)
    loss = settlement_loss(st, legs)
    pnl_net = (credit_per_unit - loss) * units - round_trip_cost
    return {
        "expected_loss_per_unit": float(np.sum(w * loss)),
        "pop": float(np.sum(w[(credit_per_unit - loss) > 0])),
        "pop_net_of_cost": float(np.sum(w[pnl_net > 0])),
        "prob_max_loss": float(np.sum(w[loss >= loss.max() - 1e-9])) if loss.max() > 0 else 0.0,
    }


def itm_breach(S, T, sigma, r, q, short_call, short_put) -> Optional[dict]:
    if None in (S, T, sigma) or T <= 0 or sigma <= 0 or (short_call is None and short_put is None):
        return None
    mu = r - q - 0.5 * sigma ** 2
    sd = sigma * math.sqrt(T)
    pc = None if short_call is None else 1 - norm_cdf((math.log(short_call / S) - mu * T) / sd)
    pp = None if short_put is None else norm_cdf((math.log(short_put / S) - mu * T) / sd)
    return {"measure": "itm_expiry", "call_side": pc, "put_side": pp,
            "either_side": (pc or 0.0) + (pp or 0.0), "method": "analytic", "std_error": 0.0}


def _seed(base, *parts) -> int:
    return int(hashlib.sha256("|".join(map(str, (base,) + parts)).encode()).hexdigest()[:8], 16)


@lru_cache(maxsize=256)
def touch_breach(S, T, trading_dte, sigma, r, q, short_call, short_put, paths, steps_per_day, seed) -> Optional[dict]:
    if None in (S, T, sigma) or T <= 0 or sigma <= 0 or (short_call is None and short_put is None):
        return None
    mu = r - q - 0.5 * sigma ** 2
    n_steps = max(1, int(round(max(trading_dte or 1, 1) * steps_per_day)))
    dt = T / n_steps
    rng = np.random.default_rng(_seed(seed, S, short_call, short_put, round(T, 8), sigma))
    log_s = np.full(paths, math.log(S))
    hit_c = np.zeros(paths, dtype=bool)
    hit_p = np.zeros(paths, dtype=bool)
    lc = None if short_call is None else math.log(short_call)
    lp = None if short_put is None else math.log(short_put)
    vol_step = sigma * math.sqrt(dt)
    for _ in range(n_steps):
        log_s += mu * dt + vol_step * rng.standard_normal(paths)
        if lc is not None:
            hit_c |= log_s >= lc
        if lp is not None:
            hit_p |= log_s <= lp
    either = float((hit_c | hit_p).mean())
    return {"measure": "touch", "call_side": float(hit_c.mean()) if lc is not None else None,
            "put_side": float(hit_p.mean()) if lp is not None else None, "either_side": either,
            "method": f"monte_carlo {paths} paths x {n_steps} steps",
            "std_error": math.sqrt(either * (1 - either) / paths)}
