"""Scorecard maths: the analyst's self-test, edge cases, every status / rating boundary, and the deliberate changes."""
import numpy as np
import pandas as pd
import pytest

from apps.scorecard.core import metrics as M
from apps.scorecard.core.backfill import parse_ledger, reject_example, trades_from_ledger_and_snapshots

TH = {"min_days_cagr": 350, "min_days_any": 90, "min_returns": 60, "min_weeks_tail": 40, "min_trades": 20}


def test_notebook_self_test_passes():
    assert M.self_test()


def test_edge_cases():
    t = M.finish([{"status": "closed", "entry_time": "2026-01-01", "exit_time": "2026-01-02", "pnl_gross": 100.0, "fees": 10.0}])
    assert M.m_trades(t)["profit_factor"] == np.inf                         # no losses
    flat = pd.Series([100.0, 100.0, 101.0], pd.bdate_range("2026-01-05", periods=3))
    assert M.m_drawdown(flat)["max_drawdown"] == 0 and M.m_drawdown(flat)["recovered"] is None
    assert np.isnan(M.m_cvar(pd.Series([0.01, -0.02, 0.0, 0.01])))          # fewer than 5 weeks
    assert M.rate("sortino", -0.5, 0.053, -0.2) == "Red flag" and M.rate("sortino", 0.5, 0.053, -0.2) == "n/a"


@pytest.mark.parametrize("measure,value,extra,expected", [
    ("cagr", 0.0531, None, "Healthy"), ("cagr", 0.053, None, "Red flag"),
    ("calmar", 2.01, None, "Healthy"), ("calmar", 2.0, None, "Look closer"), ("calmar", 1.0, None, "Look closer"), ("calmar", 0.99, None, "Red flag"),
    ("sharpe", 2.01, None, "Look closer"), ("sharpe", 2.0, None, "Healthy"), ("sharpe", 0.8, None, "Healthy"),
    ("sharpe", 0.79, None, "Look closer"), ("sharpe", 0.3, None, "Look closer"), ("sharpe", 0.29, None, "Red flag"),
    ("sortino", 1.31, 1.0, "Healthy"), ("sortino", 1.3, 1.0, "Look closer"), ("sortino", 1.0, 1.0, "Look closer"), ("sortino", 0.99, 1.0, "Red flag"),
    ("cvar", -0.029, 0.01, "Healthy"), ("cvar", -0.03, 0.01, "Look closer"), ("cvar", -0.06, 0.01, "Look closer"),
    ("cvar", -0.061, 0.01, "Red flag"), ("cvar", -0.01, 0.0, "Red flag"),
    ("profit_factor", 1.51, None, "Healthy"), ("profit_factor", 1.5, None, "Look closer"), ("profit_factor", 1.2, None, "Look closer"),
    ("profit_factor", 1.19, None, "Red flag"),
    ("cost_drag", 0.199, None, "Healthy"), ("cost_drag", 0.2, None, "Look closer"), ("cost_drag", 0.35, None, "Look closer"),
    ("cost_drag", 0.351, None, "Red flag"),
])
def test_rating_boundaries(measure, value, extra, expected):
    assert M.rate(measure, value, 0.053, extra) == expected


@pytest.mark.parametrize("n,ok,low,expected", [(60, 60, 20, "OK"), (59, 60, 20, "Low data: indicative only"),
                                               (20, 60, 20, "Low data: indicative only"), (19, 60, 20, "Insufficient data")])
def test_status_boundaries(n, ok, low, expected):
    assert M.status(n, ok, low) == expected


def _eq(days, start=200000.0, step=150.0):
    idx = pd.bdate_range("2025-01-01", periods=days)
    rng = [start + step * i + (300 if i % 7 == 0 else -120 if i % 5 == 0 else 0) for i in range(days)]
    return pd.Series(rng, idx, dtype=float)


def test_status_rules_by_period_and_tier():
    eq = _eq(400)
    r = eq.pct_change().dropna()
    wk = M.weekly_returns(eq)
    t = M.finish([])
    m, dd, _ = M.measures(eq, r, wk, t, 1, 0.053, TH)
    assert m["cagr"]["status"] == "OK" and m["sharpe"]["status"] == "OK" and m["cvar_95_weekly"]["status"] == "OK"
    assert m["profit_factor"]["status"] == "Insufficient data" and m["profit_factor"]["rating"] == "n/a"
    assert m["absolute_return"]["rating"] is None and m["max_drawdown"]["rating"] is None
    short = eq.iloc[:60]
    m2, _, _ = M.measures(short, short.pct_change().dropna(), M.weekly_returns(short), t, 1, 0.053, TH)
    assert m2["cagr"]["status"] == "Insufficient data" and m2["cagr"]["rating"] == "n/a"
    m3, _, _ = M.measures(eq, r, wk, t, 2, 0.053, TH)
    assert m3["max_drawdown"]["status"] == "Understated: closed trades only"
    assert m3["calmar"]["status"] == "Understated: closed trades only"
    m4, _, _ = M.measures(eq, r, wk, t, 3, 0.053, TH)
    assert m4["sharpe"]["status"] == m4["cvar_95_weekly"]["status"] == m4["max_drawdown"]["status"] == "Insufficient data"


def test_constant_capital_matches_the_notebook_exactly():
    """C4: with constant capital the time-weighted returns ARE the notebook's equity.pct_change()."""
    eq = _eq(30)
    cap = pd.Series(200000.0, index=eq.index)
    r, nav = M.time_weighted(eq, cap)
    pd.testing.assert_series_equal(r, eq.pct_change().dropna(), check_names=False)
    pd.testing.assert_series_equal(nav, eq, check_names=False, check_freq=False)


def test_capital_increase_is_a_cash_flow_not_a_return():
    idx = pd.bdate_range("2026-01-05", periods=4)
    pnl = pd.Series([0.0, 1000.0, 1000.0, 2000.0], idx)
    cap = pd.Series([200000.0, 200000.0, 300000.0, 300000.0], idx)
    eq = cap + pnl
    r, nav = M.time_weighted(eq, cap)
    assert r.iloc[1] == pytest.approx(0.0)                       # +1,00,000 capital, no P&L change
    assert r.iloc[2] == pytest.approx(1000 / 301000)
    assert nav.iloc[-1] == pytest.approx(200000 * (1 + 1000 / 200000) * (1 + 1000 / 301000))


def test_credit_counts_legs_filled_seconds_apart():
    """C9: the notebook only counted fills with the identical timestamp as the opening credit."""
    f = pd.DataFrame({"time": pd.to_datetime(["2026-01-01 14:50:00", "2026-01-01 14:50:03", "2026-01-05 12:00:00", "2026-01-05 12:00:02"]),
                      "symbol": ["S", "L", "S", "L"], "side": ["SELL", "BUY", "BUY", "SELL"], "qty": [65] * 4,
                      "price": [100.0, 40.0, 30.0, 5.0], "commission": [36] * 4})
    t = M.trades_from_fills(f)
    assert t["credit"].iloc[0] == pytest.approx((100 - 40) * 65)
    assert t["pnl_gross"].iloc[0] == pytest.approx((100 - 40 - 30 + 5) * 65)


GOLDEN_LEDGER = pd.DataFrame([
    ["06/11/2026, 13:45:00", "Trade entered", "Entered CALL CREDIT SPREAD; RPS 41.51 >= 35.00", "2 filled"],
    ["09/11/2026, 11:50:00", "Trade exited", "Contract expiry exit", "2 filled"],
    ["09/11/2026, 11:55:00", "Trade entered", "Entered PUT CREDIT SPREAD; RPS 56.05 >= 35.00", "2 filled"],
    ["16/11/2026, 09:55:00", "Trade exited", "Approved soft exit: SOFT_VOLUME_IV_EXPANSION", "2 filled"],
    ["16/11/2026, 10:10:00", "Trade entered", "Entered PUT CREDIT SPREAD; RPS 49.87 >= 35.00", "2 filled"],
], columns=["Bar", "Decision", "Why", "Orders"]).assign(RPS="", **{"IV score": "", "TQS": "", "Spot": "", "ATR band": ""})
GOLDEN_SNAPS = pd.DataFrame([
    ["rps", pd.Timestamp("2026-11-14 15:34:35"), -588.04, -1215.29, -984.75, 627.25, 230.54, 6],
    ["rps", pd.Timestamp("2026-11-16 14:54:54"), -507.74, -111.24, 227.50, -396.50, 338.74, 10],
], columns=["strategy", "time", "running_pnl", "realized_net", "realized_gross", "unrealized", "commissions", "fills"])


def test_golden_rps_test_instance_6_to_16_nov_2026():
    """Real figures of the analyst's RPS Test Instance: realised gross 227.50, commissions 338.74, realised net -111.24."""
    t = trades_from_ledger_and_snapshots(parse_ledger(GOLDEN_LEDGER), GOLDEN_SNAPS)
    closed = t[t["status"] == "closed"]
    assert len(closed) == 2 and (t["status"] == "open").sum() == 1
    assert closed["pnl_gross"].sum() == pytest.approx(227.50)
    assert t["fees"].sum() == pytest.approx(338.74)
    assert closed["pnl_gross"].sum() - t["fees"].sum() == pytest.approx(-111.24)


def test_example_data_is_rejected():
    with pytest.raises(ValueError):
        reject_example(["example_condor", "real_one"])
