"""Explicit indicator formulas; every function returns None when history is too short."""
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


# 8b INDICATORS (explicit formulas; all return None when history is too short)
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
