"""Weekly CAGR, NIFTY 50 comparison and Jensen's alpha (docs/scorecard/WEEKLY_CAGR_ALPHA.md). Pure functions, no I/O.

Inputs are the scorecard's own series: the time-weighted NAV per trading day (with the starting point first), the
cumulative P&L per day and the daily returns; and the benchmark's daily closes. Nothing here assumes a capital, a
price or a return: a missing input gives None with the reason, never a filled-in value.
"""
from __future__ import annotations

from datetime import date
from typing import Callable, Optional

import numpy as np
import pandas as pd

from . import metrics as M

YEAR_DAYS = 365                      # the analyst's CAGR year (metrics.m_cagr)
ALPHA_WINDOW = 60                    # trading days in the recent alpha window (about 12 weeks)


def annualise(r, days) -> Optional[float]:
    """(1 + r) ** (365 / days) - 1, the analyst's CAGR applied to any window. None when undefined."""
    if r is None or days is None or days <= 0 or not np.isfinite(r) or r <= -1:
        return None
    return float((1.0 + r) ** (YEAR_DAYS / days) - 1.0)


def _num(x):
    return None if x is None or (isinstance(x, float) and not np.isfinite(x)) else float(x)


def _ret(series: pd.Series, a, b) -> Optional[float]:
    if a not in series.index or b not in series.index:
        return None
    va, vb = series.get(a), series.get(b)
    if va is None or vb is None or not np.isfinite(va) or not np.isfinite(vb) or va == 0:
        return None
    return float(vb / va - 1.0)


def _diff(a, b):
    return None if a is None or b is None else float(a - b)


# ------------------------------------------------------------------------------------------- alpha / beta
def alpha_beta(strategy_r: pd.Series, bench_r: pd.Series, rf_annual: Optional[float]) -> dict:
    """Jensen: (r_s - rf_d) = a_d + b (r_n - rf_d) + e, OLS on the dates both series have. Annual alpha = a_d * 252
    (the scorecard's period convention). Returns n, alpha (daily and annual), beta, R squared, alpha t-statistic."""
    out = {"n": 0, "alpha_daily": None, "alpha_annual": None, "beta": None, "r_squared": None, "alpha_t": None,
           "correlation": None}
    if rf_annual is None:
        return out
    j = pd.concat([strategy_r.rename("s"), bench_r.rename("n")], axis=1, join="inner").dropna()
    n = len(j)
    out["n"] = n
    if n < 3:
        return out
    rfd = M.rf_daily(rf_annual)
    y = j["s"].to_numpy(float) - rfd
    x = j["n"].to_numpy(float) - rfd
    xbar, ybar = x.mean(), y.mean()
    sxx = float(((x - xbar) ** 2).sum())
    if sxx <= 0:
        return out
    beta = float(((x - xbar) * (y - ybar)).sum() / sxx)
    a = float(ybar - beta * xbar)
    resid = y - a - beta * x
    sse = float((resid ** 2).sum())
    sst = float(((y - ybar) ** 2).sum())
    se_a = np.sqrt(sse / (n - 2) * (1.0 / n + xbar ** 2 / sxx)) if n > 2 else np.nan
    out.update(alpha_daily=a, alpha_annual=a * M.PERIODS, beta=beta,
               r_squared=(1.0 - sse / sst) if sst > 0 else None,
               alpha_t=float(a / se_a) if se_a and np.isfinite(se_a) and se_a > 0 else None,
               correlation=float(np.corrcoef(x, y)[0, 1]) if sst > 0 else None)
    return out


def bench_daily_returns(dates: list, bench: pd.Series) -> pd.Series:
    """NIFTY close-to-close return for each strategy date d against the previous date of the strategy's own index
    (dates[0] is the starting point). Dates without both closes are left out (counted by the caller)."""
    out = {}
    for prev, d in zip(dates[:-1], dates[1:]):
        r = _ret(bench, prev, d)
        if r is not None:
            out[d] = r
    return pd.Series(out, dtype=float)


# ------------------------------------------------------------------------------------------- weeks
def iso_week(d) -> tuple:
    y, w, _ = pd.Timestamp(d).isocalendar()
    return int(y), int(w)


def weekly_rows(nav: pd.Series, pnl: pd.Series, bench: Optional[pd.Series], rf_annual: Optional[float],
                beta: Optional[float], as_of: date, week_last_trading_day: Callable[[date], date]) -> list:
    """One row per ISO week, newest last. `nav` and `pnl` are indexed by date (datetime.date) with the scorecard's
    starting point first (pnl 0 there). The week's reference is the last date before its first trading day."""
    dates = list(nav.index)
    if len(dates) < 2:
        return []
    groups: dict = {}
    for d in dates[1:]:
        groups.setdefault(iso_week(d), []).append(d)
    rfd = None if rf_annual is None else M.rf_daily(rf_annual)
    rows = []
    for (y, w), ds in groups.items():
        first, end = ds[0], ds[-1]
        ref = dates[dates.index(first) - 1]
        days = (end - ref).days
        r_s = _ret(nav, ref, end)
        r_n = None if bench is None else _ret(bench, ref, end)
        cagr_s, cagr_n = annualise(r_s, days), annualise(r_n, days)
        rf_w = None if rfd is None else float((1 + rfd) ** len(ds) - 1)
        alpha_w = None
        if r_s is not None and r_n is not None and rf_w is not None and beta is not None:
            alpha_w = float(r_s - (rf_w + beta * (r_n - rf_w)))
        # complete when the week's last NSE trading day is in the data (and so on or before the as-of date)
        complete = end <= as_of and end == week_last_trading_day(end)
        rows.append({
            "week": f"{y}-W{w:02d}", "start": first, "end": end, "reference": ref, "days": days, "trading_days": len(ds),
            "state": "Complete" if complete else "Week to date",
            "pnl": _num(pnl.get(end) - pnl.get(ref)) if end in pnl.index and ref in pnl.index else None,
            "nav_start": _num(nav.get(ref)), "nav_end": _num(nav.get(end)),
            "return": r_s, "cagr": cagr_s,
            "nifty_start": None if bench is None else _num(bench.get(ref)),
            "nifty_end": None if bench is None else _num(bench.get(end)),
            "nifty_return": r_n, "nifty_cagr": cagr_n,
            "excess_return": _diff(r_s, r_n), "cagr_difference": _diff(cagr_s, cagr_n),
            "risk_free_return": rf_w, "alpha": alpha_w,
        })
    return rows


# ------------------------------------------------------------------------------------------- since inception
def since_inception(nav: pd.Series, bench: Optional[pd.Series]) -> dict:
    start, end = nav.index[0], nav.index[-1]
    days = (end - start).days
    r_s, r_n = _ret(nav, start, end), (None if bench is None else _ret(bench, start, end))
    cagr_s, cagr_n = annualise(r_s, days), annualise(r_n, days)
    return {"start": start, "end": end, "days": days, "return": r_s, "cagr": cagr_s,
            "nifty_start": None if bench is None else _num(bench.get(start)),
            "nifty_end": None if bench is None else _num(bench.get(end)),
            "nifty_return": r_n, "nifty_cagr": cagr_n, "excess_return": _diff(r_s, r_n),
            "cagr_difference": _diff(cagr_s, cagr_n)}


def cagr_status(days: int, th: dict) -> str:
    """The scorecard's CAGR status rule (metrics.measures)."""
    if days < th["min_days_any"]:
        return "Insufficient data"
    return "OK" if days >= th["min_days_cagr"] else "Low data: annualised from < 1 year"


def alpha_status(n: int, th: dict) -> str:
    return M.status(n, th["min_returns"], 20)


def report(nav: pd.Series, pnl: pd.Series, daily_r: pd.Series, bench: Optional[pd.Series], rf_annual: Optional[float],
           as_of: date, week_last_trading_day: Callable[[date], date], th: dict) -> dict:
    """Everything the screen shows for one strategy and mode. `nav`/`pnl` carry the starting point first; `daily_r`
    is the scorecard's time-weighted daily return for every date after it."""
    dates = list(nav.index)
    b_r = bench_daily_returns(dates, bench) if bench is not None else pd.Series(dtype=float)
    missing_bench = [d for d in dates if bench is None or d not in bench.index]
    incep = alpha_beta(daily_r, b_r, rf_annual)
    recent_dates = list(daily_r.index)[-ALPHA_WINDOW:]
    recent = alpha_beta(daily_r.loc[recent_dates], b_r, rf_annual)
    for a in (incep, recent):
        a["status"] = alpha_status(a["n"], th)
    weeks = weekly_rows(nav, pnl, bench, rf_annual, incep["beta"], as_of, week_last_trading_day)
    si = since_inception(nav, bench)
    si["status"] = cagr_status(si["days"], th)
    return {"since_inception": si, "alpha_since_inception": incep, "alpha_recent": recent, "weeks": weeks,
            "benchmark_missing_dates": missing_bench}
