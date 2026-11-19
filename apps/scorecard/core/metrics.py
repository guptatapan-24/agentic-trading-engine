"""Strategy risk scorecard maths, ported from the analyst's `strategy_risk_scorecard.ipynb` (docs/scorecard/reference).

Formulas, status rules and rating rules are the analyst's, unchanged (`m_*`, `status`, `rate`, `clean`, the status
table in `measures`). Deliberate changes, each in docs/scorecard/CHANGES.md with a test:
  C1  trading days come from the NSE calendar passed in (no hard-coded holiday string);
  C4  capital changes are cash flows: daily return r_t = (E_t - flow_t) / E_{t-1} - 1 and every measure runs on the
      time-weighted NAV. With constant capital the NAV equals the notebook's equity exactly;
  C9  the opening credit of a multi-leg trade is the cash of the fills that build the position (until the first fill
      that reduces a leg), not only fills with the identical timestamp;
  C10 the starting point is the trading day before the first day (calendar), not BDay (which ignores holidays).
No example / synthetic data path exists here (C2).
"""
from __future__ import annotations

from typing import Callable, Optional

import numpy as np
import pandas as pd

PERIODS = 252
SCHEMA_VERSION = "1.0"


# ------------------------------------------------------------------------------------------- calendar helpers
def session_day(ts, is_trading_day: Callable) -> pd.Timestamp:
    """Weekend / holiday timestamps belong to the previous session's close (notebook `session_day`)."""
    d = pd.Timestamp(ts).normalize()
    while not is_trading_day(d.date()):
        d -= pd.Timedelta(days=1)
    return d


def daily_last(s: pd.Series, is_trading_day: Callable) -> pd.Series:
    return s.groupby(s.index.map(lambda t: session_day(t, is_trading_day))).last()


# ------------------------------------------------------------------------------------------- trades
TRADE_COLS = ["entry_time", "exit_time", "structure", "status", "pnl_gross", "fees", "pnl_net", "days_held", "credit",
              "exit_reason", "unrealized_at_last_snapshot", "note"]


def finish(out) -> pd.DataFrame:
    out = pd.DataFrame(out)
    for c in TRADE_COLS:
        if c not in out.columns:
            out[c] = np.nan
    if len(out):
        out["pnl_gross"] = out["pnl_gross"].astype(float)
        out["fees"] = out["fees"].astype(float)
        closed = out["status"] == "closed"
        out.loc[closed, "pnl_net"] = out.loc[closed, "pnl_gross"] - out.loc[closed, "fees"]
        out.loc[closed, "days_held"] = (pd.to_datetime(out.loc[closed, "exit_time"]) -
                                        pd.to_datetime(out.loc[closed, "entry_time"])).dt.total_seconds() / 86400
    return out[TRADE_COLS + [c for c in out.columns if c not in TRADE_COLS]]


def trades_from_fills(fills: pd.DataFrame) -> pd.DataFrame:
    """Flat-to-flat round trips across all legs (notebook `trades_from_fills`). Columns: time, symbol, side
    (BUY / SELL / EXPIRE), qty (units, positive), price, commission. EXPIRE settles a leg at `price`.
    C9: credit = net cash of the fills that open the position, until the first fill that reduces a leg."""
    pos, trades, cur = {}, [], None
    for f in fills.itertuples():
        q = pos.get(f.symbol, 0)
        signed = f.qty if f.side == "BUY" else (-f.qty if f.side == "SELL" else -q)
        if cur is None:
            cur = {"entry_time": f.time, "pnl_gross": 0.0, "fees": 0.0, "credit": 0.0, "status": "open", "_opening": True}
        cash = -signed * f.price
        reduces = q != 0 and np.sign(q) != np.sign(signed)
        if reduces:
            cur["_opening"] = False
        cur["pnl_gross"] += cash
        cur["fees"] += f.commission
        if cur["_opening"]:
            cur["credit"] += cash
        pos[f.symbol] = q + signed
        if all(v == 0 for v in pos.values()):
            cur.update(exit_time=f.time, status="closed")
            cur.pop("_opening", None)
            trades.append(cur)
            cur, pos = None, {}
    if cur is not None:
        cur.pop("_opening", None)
        cur["pnl_gross"] = np.nan
        trades.append(cur)
    return finish(trades)


# ------------------------------------------------------------------------------------------- equity
def with_start(daily: pd.Series, capital: pd.Series, start_day: pd.Timestamp) -> pd.Series:
    """Equity = capital in force + cumulative P&L, with a starting point equal to the first capital on the trading
    day before the first day (notebook `_with_start`, C10)."""
    eq = capital.reindex(daily.index).astype(float) + daily.astype(float)
    return pd.concat([pd.Series([float(capital.iloc[0])], index=[start_day]), eq])


def time_weighted(equity: pd.Series, capital: pd.Series) -> tuple:
    """C4: returns net of capital flows and the NAV they compound to. Identical to equity / pct_change() when capital
    is constant. `capital` is aligned to equity's index (including the start point)."""
    flows = capital.diff().fillna(0.0)
    r = ((equity - flows) / equity.shift(1) - 1).iloc[1:]
    nav = pd.concat([equity.iloc[:1], equity.iloc[0] * (1 + r).cumprod()])
    return r, nav


def weekly_returns(nav: pd.Series) -> pd.Series:
    return nav.resample("W-FRI").last().dropna().pct_change().dropna()


# ------------------------------------------------------------------------------------------- measures (notebook)
def rf_daily(rf_annual: float) -> float:
    return (1 + rf_annual) ** (1 / PERIODS) - 1


def m_cagr(eq):
    days = (eq.index[-1] - eq.index[0]).days
    return float((eq.iloc[-1] / eq.iloc[0]) ** (365 / days) - 1) if days > 0 else np.nan


def m_drawdown(eq):
    dd = eq / eq.cummax() - 1
    trough = dd.idxmin()
    peak = eq.loc[:trough].idxmax()
    rec = eq.loc[trough:][eq.loc[trough:] >= eq.loc[peak]]
    under = (dd < 0).astype(int)
    return {"max_drawdown": float(dd.min()), "peak": peak, "trough": trough,
            "recovered": rec.index[0] if len(rec) and dd.min() < 0 else None,
            "longest_underwater_days": int(under.groupby((under == 0).cumsum()).sum().max())}


def m_sharpe(r, rf):
    sd = r.std(ddof=1)
    return float((r - rf).mean() / sd * np.sqrt(PERIODS)) if sd > 0 else np.nan


def m_sortino(r, rf):
    ex = r - rf
    dd = np.sqrt(np.mean(np.minimum(ex, 0) ** 2))
    return float(ex.mean() / dd * np.sqrt(PERIODS)) if dd > 0 else np.nan


def m_vol(r):
    return float(r.std(ddof=1) * np.sqrt(PERIODS)) if len(r) > 1 else np.nan


def m_cvar(r, level=0.95):
    if len(r) < 5:
        return np.nan
    var = np.percentile(r, 100 * (1 - level))
    return float(r[r <= var].mean())


def m_trades(trades):
    c = trades[trades["status"] == "closed"]
    net = c["pnl_net"].astype(float)
    wins, losses = net[net > 0], net[net <= 0]
    gross = c["pnl_gross"].astype(float).sum()
    return {"closed_trades": int(len(c)),
            "profit_factor": float(wins.sum() / -losses.sum()) if losses.sum() < 0 else (np.inf if len(wins) else np.nan),
            "win_rate": float(len(wins) / len(net)) if len(net) else np.nan,
            "expectancy": float(net.mean()) if len(net) else np.nan,
            "cost_drag": float(c["fees"].astype(float).sum() / gross) if gross > 0 else np.nan}


def status(n, ok, low):
    return "OK" if n >= ok else ("Low data: indicative only" if n >= low else "Insufficient data")


def rate(measure, v, risk_free, extra=None):
    """Analyst's rating rules, unchanged (including Sharpe > 2 = Look closer, Sortino vs Sharpe, CVaR vs average week)."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "n/a"
    if measure == "cagr":
        if risk_free is None:
            return "n/a"
        return "Healthy" if v > risk_free else "Red flag"
    if measure == "calmar":
        return "Healthy" if v > 2 else ("Look closer" if v >= 1 else "Red flag")
    if measure == "sharpe":
        return "Look closer" if v > 2 else ("Healthy" if v >= 0.8 else ("Look closer" if v >= 0.3 else "Red flag"))
    if measure == "sortino":
        if extra is None or (isinstance(extra, float) and np.isnan(extra)) or extra <= 0:
            return "Red flag" if v < 0 else "n/a"
        k = v / extra
        return "Healthy" if k > 1.3 else ("Look closer" if k >= 1 else "Red flag")
    if measure == "cvar":
        if extra is None or extra <= 0:
            return "Red flag"
        k = abs(v) / extra
        return "Healthy" if k < 3 else ("Look closer" if k <= 6 else "Red flag")
    if measure == "profit_factor":
        return "Healthy" if v > 1.5 else ("Look closer" if v >= 1.2 else "Red flag")
    if measure == "cost_drag":
        return "Healthy" if v < 0.20 else ("Look closer" if v <= 0.35 else "Red flag")
    return None


def clean(v):
    if v is None:
        return None
    if isinstance(v, (float, np.floating)):
        if np.isnan(v):
            return None
        if np.isinf(v):
            return "inf" if v > 0 else "-inf"
        return float(v)
    if isinstance(v, (int, np.integer)):
        return int(v)
    return v


RULES = {
    "cagr": "Healthy above the risk-free rate, Red flag at or below it.",
    "calmar": "Healthy above 2, Look closer 1 to 2, Red flag below 1.",
    "sharpe": "Healthy 0.8 to 2, Look closer 0.3 to 0.8 or above 2 (too good: check), Red flag below 0.3.",
    "sortino": "k = Sortino / Sharpe: Healthy above 1.3, Look closer 1 to 1.3, Red flag below 1; if Sharpe <= 0, Red flag when Sortino < 0.",
    "cvar_95_weekly": "k = |CVaR| / average weekly return: Healthy below 3, Look closer 3 to 6, Red flag above 6 or when the average week <= 0.",
    "profit_factor": "Healthy above 1.5, Look closer 1.2 to 1.5, Red flag below 1.2.",
    "cost_drag": "Healthy below 20%, Look closer 20% to 35%, Red flag above 35%.",
}


def measures(eq_nav: pd.Series, r: pd.Series, wk: pd.Series, trades: pd.DataFrame, tier: int, risk_free: Optional[float],
             th: dict, capital_known: bool = True) -> tuple:
    """The 13 measures with the notebook's status and rating rules. Returns (measures dict, drawdown dict).
    Without capital (C4) or a risk-free rate the dependent measures are not computed, never defaulted."""
    ts = m_trades(trades)
    st_tr = status(ts["closed_trades"], th["min_trades"], 5)
    rows = []
    dd = None
    if capital_known and eq_nav is not None and len(eq_nav) > 1:
        days = (eq_nav.index[-1] - eq_nav.index[0]).days
        dd = m_drawdown(eq_nav)
        rfd = None if risk_free is None else rf_daily(risk_free)
        cagr = m_cagr(eq_nav)
        sharpe = m_sharpe(r, rfd) if rfd is not None and len(r) > 1 else np.nan
        sortino = m_sortino(r, rfd) if rfd is not None and len(r) else np.nan
        vol, cvar = m_vol(r), m_cvar(wk)
        calmar = cagr / abs(dd["max_drawdown"]) if dd["max_drawdown"] < 0 else np.nan
        avg_week = float(wk.mean()) if len(wk) else None
        st_cagr = "Insufficient data" if days < th["min_days_any"] else ("OK" if days >= th["min_days_cagr"] else "Low data: annualised from < 1 year")
        st_ret = "Insufficient data" if tier == 3 else status(len(r), th["min_returns"], 20)
        st_dd = {1: status(len(r), th["min_returns"], 20), 2: "Understated: closed trades only", 3: "Insufficient data"}[tier]
        st_cvar = "Insufficient data" if tier == 3 else status(len(wk), th["min_weeks_tail"], 20)
        st_calmar = st_cagr if st_dd == "OK" else ("Insufficient data" if st_cagr == "Insufficient data" else st_dd)
        no_rf = "Risk-free rate not configured for this currency"
        rows += [
            ("cagr", "CAGR", cagr, "fraction", st_cagr, rate("cagr", cagr, risk_free)),
            ("absolute_return", "Absolute return", eq_nav.iloc[-1] / eq_nav.iloc[0] - 1, "fraction", "OK", None),
            ("calmar", "Calmar ratio", calmar, "ratio", st_calmar, rate("calmar", calmar, risk_free)),
            ("max_drawdown", "Maximum drawdown", dd["max_drawdown"], "fraction", st_dd, None),
            ("longest_underwater", "Longest time under water", dd["longest_underwater_days"], "trading days", st_dd, None),
            ("sharpe", "Sharpe ratio", sharpe, "ratio", st_ret if rfd is not None else no_rf, rate("sharpe", sharpe, risk_free)),
            ("sortino", "Sortino ratio", sortino, "ratio", st_ret if rfd is not None else no_rf, rate("sortino", sortino, risk_free, sharpe)),
            ("volatility", "Annualised volatility", vol, "fraction", st_ret, None),
            ("cvar_95_weekly", "CVaR 95% (weekly)", cvar, "fraction", st_cvar, rate("cvar", cvar, risk_free, avg_week)),
        ]
    else:
        why = "Capital not configured" if not capital_known else "Insufficient data"
        for k, lab, u, rated in [("cagr", "CAGR", "fraction", True), ("absolute_return", "Absolute return", "fraction", False),
                                 ("calmar", "Calmar ratio", "ratio", True), ("max_drawdown", "Maximum drawdown", "fraction", False),
                                 ("longest_underwater", "Longest time under water", "trading days", False),
                                 ("sharpe", "Sharpe ratio", "ratio", True), ("sortino", "Sortino ratio", "ratio", True),
                                 ("volatility", "Annualised volatility", "fraction", False),
                                 ("cvar_95_weekly", "CVaR 95% (weekly)", "fraction", True)]:
            rows.append((k, lab, None, u, why, "n/a" if rated else None))
    rows += [
        ("profit_factor", "Profit factor", ts["profit_factor"], "ratio", st_tr, rate("profit_factor", ts["profit_factor"], risk_free)),
        ("win_rate", "Win rate", ts["win_rate"], "fraction", st_tr, None),
        ("expectancy", "Expectancy per trade", ts["expectancy"], "money", st_tr, None),
        ("cost_drag", "Cost drag (fees / gross P&L)", ts["cost_drag"], "fraction", st_tr, rate("cost_drag", ts["cost_drag"], risk_free)),
    ]
    out = {k: {"label": lab, "value": clean(v), "unit": u, "status": st,
               "rating": (rt if st == "OK" else "n/a") if rt is not None else None, "rule": RULES.get(k)}
           for k, lab, v, u, st, rt in rows}
    return out, dd, ts


def self_test():
    """The notebook's self_test, unchanged numbers. Raises AssertionError when the maths is wrong."""
    idx = pd.bdate_range("2026-01-05", periods=8)
    eq = pd.Series([200000, 206000, 212000, 203000, 196100, 201000, 209000, 214000], idx, dtype=float)
    d = m_drawdown(eq)
    assert abs(d["max_drawdown"] - (-0.075)) < 1e-9 and d["longest_underwater_days"] == 4, d
    two_years = pd.Series([100.0, 121.0], pd.to_datetime(["2024-01-01", "2025-12-31"]))
    assert abs(m_cagr(two_years) - (1.21 ** (365 / 730) - 1)) < 1e-12
    r = pd.Series([0.01, -0.02, 0.015, 0.005, -0.01, 0.02])
    rfd = rf_daily(0.053)
    assert abs(m_sharpe(r, rfd) - (r - rfd).mean() / r.std(ddof=1) * np.sqrt(252)) < 1e-12
    assert abs(m_sortino(r, 0.0) - r.mean() / np.sqrt(np.mean(np.minimum(r, 0) ** 2)) * np.sqrt(252)) < 1e-12
    t = finish([{"status": "closed", "entry_time": "2026-01-01", "exit_time": "2026-01-05", "pnl_gross": g, "fees": 288.0}
                for g in [1800, -900, 2100, 1500, -2600, 1900]])
    ts = m_trades(t)
    assert abs(ts["profit_factor"] - 6148 / 4076) < 1e-9 and abs(ts["win_rate"] - 4 / 6) < 1e-12
    f = pd.DataFrame({"time": pd.to_datetime(["2026-01-01 14:50"] * 2 + ["2026-01-05 12:00", "2026-01-06 15:30"]),
                      "symbol": ["S", "L", "S", "L"], "side": ["SELL", "BUY", "BUY", "EXPIRE"],
                      "qty": [65] * 4, "price": [100.0, 40.0, 30.0, 0.0], "commission": [36, 36, 36, 0]})
    tf = trades_from_fills(f)
    assert len(tf) == 1 and abs(tf["pnl_gross"].iloc[0] - (100 - 40 - 30) * 65) < 1e-9 and tf["fees"].iloc[0] == 108
    return True
