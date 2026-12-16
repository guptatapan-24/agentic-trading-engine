"""Weekly CAGR, NIFTY 50 comparison and alpha (docs/scorecard/WEEKLY_CAGR_ALPHA.md).

The analyst's sheet `Strategy vs NIFTY CAGR (1).xlsx` (8 Dec 2026) is the reference for the CAGR formula and the
capital table: its cell values are asserted here exactly.
"""
import importlib.util
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from django.utils import timezone

from apps.scorecard import benchmark as SB
from apps.scorecard import instances as I
from apps.scorecard import recorder as R
from apps.scorecard import scoring as S
from apps.scorecard.calendar_service import Calendar
from apps.scorecard.core import benchmark as B
from apps.scorecard.core import metrics as M
from apps.scorecard.models import ScBenchmarkClose, ScPnlSnapshot, ScResult

from .test_recording_and_runs import IST, _snap, legacy  # noqa: F401  (fixture)

TH = {"min_days_cagr": 350, "min_days_any": 90, "min_returns": 60}


# ------------------------------------------------------------------------------------------- the analyst's sheet
def test_weekly_cagr_matches_the_sheet():
    # CAGR!C19..C25: P&L 932.20 on 5,00,000 over the 7-day window; NIFTY 25,893.25 -> 25,935.35
    s = B.annualise(932.2 / 500000, 7)
    n = B.annualise(25935.35 / 25893.25 - 1, 7)
    assert s == pytest.approx(0.10199770856145984, rel=1e-12)
    assert n == pytest.approx(0.088401989978033502, rel=1e-12)
    assert s - n == pytest.approx(0.013595718583426342, rel=1e-9)


def test_capital_table_matches_the_sheet():
    t = SB.capital_table(932.2, 7, 25935.35 / 25893.25 - 1, None)
    got = {r["capital"]: r["strategy_cagr"] for r in t["rows"]}
    # CAGR!B30..B34
    assert got[100000] == pytest.approx(0.62226626004383823, rel=1e-12)
    assert got[250000] == pytest.approx(0.21417968026483791, rel=1e-12)
    assert got[500000] == pytest.approx(0.10199770856145984, rel=1e-12)
    assert got[1000000] == pytest.approx(0.049784525719366313, rel=1e-12)
    assert got[2500000] == pytest.approx(0.019629580038781569, rel=1e-12)
    # CAGR!E30: "beats NIFTY's one-week CAGR at any capital up to about 5.7 lakh"
    assert 570000 < t["break_even_capital"] < 575000
    assert "up to about" in t["text"]


def test_capital_table_cases():
    assert SB.capital_table(-500, 7, 0.01, None)["break_even_capital"] is None
    assert "any starting capital" in SB.capital_table(500, 7, -0.01, None)["text"]
    assert SB.capital_table(None, 7, 0.01, None)["rows"] == []
    rows = SB.capital_table(500, 7, 0.01, 300000)["rows"]
    assert [r["capital"] for r in rows if r["configured"]] == [300000]


def test_annualise_edges():
    assert B.annualise(0.1, 0) is None and B.annualise(None, 7) is None and B.annualise(-1.0, 7) is None
    assert B.annualise(0.21, 730) == pytest.approx(M.m_cagr(pd.Series([100.0, 121.0], pd.to_datetime(["2024-01-01", "2025-12-31"]))))


# ------------------------------------------------------------------------------------------- alpha / beta
def test_alpha_beta_recovers_an_exact_line():
    rf = 0.053
    rfd = M.rf_daily(rf)
    x = pd.Series([0.010, -0.004, 0.006, -0.012, 0.003, 0.008, -0.002, 0.000, 0.005, -0.007])
    y = rfd + 0.0004 + 0.5 * (x - rfd)                       # alpha 4 bp a day, beta 0.5, no noise
    a = B.alpha_beta(y, x, rf)
    assert a["n"] == 10 and a["beta"] == pytest.approx(0.5) and a["alpha_daily"] == pytest.approx(0.0004)
    assert a["alpha_annual"] == pytest.approx(0.0004 * 252) and a["r_squared"] == pytest.approx(1.0)


def test_alpha_beta_matches_ols():
    rf = 0.053
    rfd = M.rf_daily(rf)
    x = pd.Series([0.010, -0.004, 0.006, -0.012, 0.003, 0.008, -0.002, 0.000, 0.005, -0.007])
    e = pd.Series([0.001, -0.002, 0.0005, 0.0015, -0.001, 0.0, 0.002, -0.0015, 0.0005, -0.0005])
    y = rfd + 0.0002 + 0.3 * (x - rfd) + e
    a = B.alpha_beta(y, x, rf)
    slope, intercept = np.polyfit(x - rfd, y - rfd, 1)
    assert a["beta"] == pytest.approx(slope) and a["alpha_daily"] == pytest.approx(intercept)
    X = np.column_stack([np.ones(10), x - rfd])
    res = (y - rfd) - X @ np.array([intercept, slope])
    se = np.sqrt((res @ res) / 8 * np.linalg.inv(X.T @ X)[0, 0])
    assert a["alpha_t"] == pytest.approx(intercept / se)


def test_alpha_needs_data_and_a_rate():
    x = pd.Series([0.01, 0.02])
    assert B.alpha_beta(x, x, 0.05)["beta"] is None                     # n < 3
    assert B.alpha_beta(pd.Series([0.01] * 5), pd.Series([0.01] * 5), 0.05)["beta"] is None   # flat benchmark
    assert B.alpha_beta(x, x, None)["n"] == 0                            # no risk-free rate, nothing assumed
    assert B.alpha_status(10, TH) == "Insufficient data" and B.alpha_status(25, TH).startswith("Low data")


# ------------------------------------------------------------------------------------------- weeks
def _week_end(d):
    cal = Calendar()
    return SB.week_end_fn(cal)(d)


def test_weekly_rows_reference_days_and_state(db):
    # starting point Fri 4 Dec; trades Mon 7 .. Fri 11 Dec and Mon 14 .. Tue 15 Dec (week to date)
    cal = Calendar()
    days = cal.trading_days(date(2026, 12, 7), date(2026, 12, 15))
    start = cal.previous_trading_day(days[0])
    idx = [start] + days
    nav = pd.Series([500000.0] + [500000.0 + 100 * (i + 1) for i in range(len(days))], index=idx)
    pnl = nav - 500000.0
    bench = pd.Series([26000.0 + 10 * i for i in range(len(idx))], index=idx)
    rows = B.weekly_rows(nav, pnl, bench, 0.053, 0.0, date(2026, 12, 15), SB.week_end_fn(cal))
    assert [r["state"] for r in rows] == ["Complete", "Week to date"]
    w1, w2 = rows
    assert w1["reference"] == start and w1["end"] == date(2026, 12, 11) and w1["days"] == 7
    assert w1["return"] == pytest.approx(nav[date(2026, 12, 11)] / 500000.0 - 1)
    assert w1["pnl"] == pytest.approx(500.0)
    assert w1["nifty_return"] == pytest.approx(bench[date(2026, 12, 11)] / bench[start] - 1)
    assert w1["cagr"] == pytest.approx(B.annualise(w1["return"], 7))
    assert w1["excess_return"] == pytest.approx(w1["return"] - w1["nifty_return"])
    # beta 0: weekly alpha is the return above the risk-free rate for the week's 5 trading days
    assert w1["alpha"] == pytest.approx(w1["return"] - ((1 + M.rf_daily(0.053)) ** 5 - 1))
    # week to date: the analyst's one-week window, 7 calendar days ending on the last scored day (never a part-week)
    assert w2["reference"] == date(2026, 12, 8) and w2["days"] == 7 and w2["trading_days"] == 5
    assert w2["window"] == "Last 7 days" and w2["return"] == pytest.approx(nav[date(2026, 12, 15)] / nav[date(2026, 12, 8)] - 1)


def test_first_week_is_never_a_part_week_annualised(db):
    """The screen showed 410.80% for Iron Condor 2 Test: Rs 897.60 on Rs 1 lakh from its start point Mon 7 Dec to
    Wed 9 Dec annualised over 2 days. The window is 7 days, with the capital before the first trade."""
    cal = Calendar()
    idx = [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)]
    nav = pd.Series([100000.0, 100400.0, 100897.6], index=idx)
    rows = B.weekly_rows(nav, nav - 100000.0, None, None, None, date(2026, 12, 9), SB.week_end_fn(cal), cal.previous_trading_day)
    (w,) = rows
    assert w["reference"] == date(2026, 12, 2) and w["days"] == 7 and w["before_first_day"] is True
    assert w["pnl"] == pytest.approx(897.6) and w["return"] == pytest.approx(0.008976)
    assert w["cagr"] == pytest.approx(1.008976 ** (365 / 7) - 1) and w["cagr"] < 0.6        # was 4.108 (410.80%)


def test_week_to_date_reproduces_the_sheet_one_week_column(db):
    """Sheet CAGR!C15..C25: strategy first fill 7 Dec, as of 8 Dec, Rs 932.20 on Rs 5 lakh; NIFTY 1 Dec -> 8 Dec."""
    cal = Calendar()
    idx = [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]
    nav = pd.Series([500000.0, 499700.0, 500932.2], index=idx)
    bench = pd.Series({date(2026, 12, 1): 25893.25, date(2026, 12, 4): 25810.0, date(2026, 12, 7): 25790.0,
                       date(2026, 12, 8): 25935.35})
    (w,) = B.weekly_rows(nav, nav - 500000.0, bench, None, None, date(2026, 12, 8), SB.week_end_fn(cal), cal.previous_trading_day)
    assert (w["reference"], w["days"]) == (date(2026, 12, 1), 7)
    assert w["cagr"] == pytest.approx(0.10199770856145984, rel=1e-12)
    assert w["nifty_cagr"] == pytest.approx(0.088401989978033502, rel=1e-12)
    assert w["cagr_difference"] == pytest.approx(0.013595718583426342, rel=1e-9)


def test_complete_week_starts_at_the_previous_weeks_close_even_before_the_first_trade(db):
    cal = Calendar()
    idx = [date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11)]   # start point Tue 8 Dec
    nav = pd.Series([100000.0, 100100.0, 100200.0, 100300.0], index=idx)
    (w,) = B.weekly_rows(nav, nav - 100000.0, None, None, None, date(2026, 12, 11), SB.week_end_fn(cal), cal.previous_trading_day)
    assert w["state"] == "Complete" and w["reference"] == date(2026, 12, 4) and w["days"] == 7
    assert w["return"] == pytest.approx(0.003)


def test_since_inception_under_90_days_is_indicative_only():
    idx = [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]
    nav = pd.Series([100.0, 101.0, 102.0], index=idx)
    rep = B.report(nav, nav - 100, pd.Series({idx[1]: 0.01, idx[2]: 102 / 101 - 1}), None, 0.053, idx[-1],
                   lambda d: date(2026, 12, 11), TH)
    assert rep["since_inception"]["status"] == "Insufficient data" and rep["since_inception"]["indicative_only"] is True


def test_weekly_return_ignores_added_capital():
    """Capital added mid-week is a cash flow (scorecard C4), so the weekly return comes from the time-weighted NAV."""
    idx = pd.to_datetime(["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"])
    equity = pd.Series([500000.0, 501000.0, 701000.0, 702000.0], idx)          # +2 lakh capital on the 8th
    capital = pd.Series([500000.0, 500000.0, 700000.0, 700000.0], idx)
    _r, nav = M.time_weighted(equity, capital)
    nav.index = [d.date() for d in nav.index]
    rows = B.weekly_rows(nav, nav * 0, None, None, None, date(2026, 12, 9), lambda d: date(2026, 12, 11))
    expected = (501000 / 500000) * (701000 - 200000) / 501000 * (702000 / 701000) - 1
    assert rows[0]["return"] == pytest.approx(expected) and rows[0]["return"] < 0.01


def test_missing_nifty_close_is_left_blank():
    idx = [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]
    nav = pd.Series([100.0, 101.0, 102.0], index=idx)
    bench = pd.Series({date(2026, 12, 4): 26000.0, date(2026, 12, 7): 26100.0})          # no close for the 8th
    rep = B.report(nav, nav - 100, pd.Series({idx[1]: 0.01, idx[2]: 102 / 101 - 1}), bench, 0.053, idx[-1],
                   lambda d: date(2026, 12, 11), TH)
    assert rep["weeks"][0]["nifty_return"] is None and rep["weeks"][0]["return"] == pytest.approx(0.02)
    assert rep["since_inception"]["nifty_cagr"] is None and rep["benchmark_missing_dates"] == [date(2026, 12, 8)]
    assert rep["alpha_since_inception"]["n"] == 1


# ------------------------------------------------------------------------------------------- NIFTY closes
def test_kite_conid_is_the_gateways_own():
    path = Path(__file__).resolve().parents[2] / "gateway" / "finflock_broker" / "broker" / "finflock" / "conids.py"
    spec = importlib.util.spec_from_file_location("finflock_conids_for_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert SB.kite_conid("NSE", "NIFTY 50") == mod.kite_conid("NSE", "NIFTY 50")


class _Session:
    def __init__(self, broker):
        self.broker, self.pk = broker, broker


def _fake_client(monkeypatch, bars, calls, keys=None):
    keys = [] if keys is None else keys

    class Client:
        def __init__(self, session, require_commands=False):
            self.session = session

        def historical_bars(self, payload, timeout=None, idempotency_key=None):
            calls.append((str(self.session.broker), payload))
            keys.append(idempotency_key)
            if isinstance(bars, Exception):
                raise bars
            return {"provider": "KITE" if self.session.broker == "ZERODHA" else "IBKR", "bars": bars}
    monkeypatch.setattr("apps.broker_gateway.client.GatewayClient", Client)


def test_sync_stores_closes_and_skips_todays_unfinished_bar(db, monkeypatch):
    calls = []
    bars = [{"date": "2026-12-07", "close": "25960.55"}, {"date": "2026-12-08", "close": "25935.35"},
            {"date": "2026-12-09", "close": "25901.10"}]
    _fake_client(monkeypatch, bars, calls)
    out = SB.sync_benchmark(now=datetime(2026, 12, 9, 12, 0), sessions=[_Session("ZERODHA")])
    assert out["stored"] == 2 and "KITE" in out["source"]
    assert calls[0][1]["conid"] == SB.kite_conid("NSE", "NIFTY 50") and calls[0][1]["duration"] == "1 Y"
    assert list(ScBenchmarkClose.objects.order_by("date").values_list("date", "close")) == \
        [(date(2026, 12, 7), 25960.55), (date(2026, 12, 8), 25935.35)]
    SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("IBKR")])          # after the close
    assert calls[1][1]["conid"] == 51497778 and calls[1][1]["duration"] == "1 Y"            # 2 closes: still a year
    assert all("asset_class" not in p for _b, p in calls)        # deployed IBKR gateways reject the field
    for i in range(SB.FULL_YEAR_CLOSES):
        ScBenchmarkClose.objects.get_or_create(symbol="NIFTY50", date=date(2026, 1, 1) + timedelta(days=i),
                                               defaults={"close": 25000.0, "source": "test"})
    SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("IBKR")])
    assert calls[2][1]["duration"] == "1 M"                                                  # a year stored: a month
    assert ScBenchmarkClose.objects.get(date=date(2026, 12, 9)).close == 25901.10


def _per_broker_client(monkeypatch, replies, calls):
    """replies: broker -> list of bars (or an Exception) for that session."""
    class Client:
        def __init__(self, session, require_commands=False):
            self.session = session

        def historical_bars(self, payload, timeout=None, idempotency_key=None):
            broker = str(self.session.broker)
            calls.append(broker)
            if isinstance(replies[broker], Exception):
                raise replies[broker]
            return {"provider": "KITE" if broker == "ZERODHA" else "IBKR", "bars": replies[broker]}
    monkeypatch.setattr("apps.broker_gateway.client.GatewayClient", Client)


TO_YESTERDAY = [{"date": "2026-12-08", "close": "25935.35"}, {"date": "2026-12-09", "close": "25963.35"}]
WITH_TODAY = TO_YESTERDAY + [{"date": "2026-12-10", "close": "26010.20"}]


def test_after_the_close_todays_missing_close_comes_from_ibkr(db, monkeypatch):
    """The Zerodha gateway publishes a daily candle only after 05:30 IST next day; IBKR has it after the close."""
    from apps.scorecard.models import ScBenchmarkSync
    calls = []
    _per_broker_client(monkeypatch, {"ZERODHA": TO_YESTERDAY, "IBKR": WITH_TODAY}, calls)
    out = SB.sync_benchmark(now=datetime(2026, 12, 10, 16, 10), sessions=[_Session("ZERODHA"), _Session("IBKR")])
    assert calls == ["ZERODHA", "IBKR"]
    assert out["stored"] == 3 and out["last"] == "2026-12-10" and "note" not in out
    assert out["source"] == "KITE via ZERODHA session + IBKR via IBKR session"
    rows = {r.date: (r.close, r.source) for r in ScBenchmarkClose.objects.all()}
    assert rows[date(2026, 12, 9)] == (25963.35, "KITE via ZERODHA session")    # Zerodha's bars are kept
    assert rows[date(2026, 12, 10)] == (26010.20, "IBKR via IBKR session")      # only today from IBKR
    assert ScBenchmarkSync.objects.get().status == "OK"


def test_without_ibkr_todays_close_is_reported_as_not_yet_available(db, monkeypatch):
    from apps.scorecard.models import ScBenchmarkSync
    calls = []
    _per_broker_client(monkeypatch, {"ZERODHA": TO_YESTERDAY, "IBKR": RuntimeError("IBKR session not logged in")}, calls)
    out = SB.sync_benchmark(now=datetime(2026, 12, 10, 16, 10), sessions=[_Session("ZERODHA"), _Session("IBKR")])
    assert out["stored"] == 2 and out["last"] == "2026-12-09"
    assert "2026-12-10" in out["note"] and "not logged in" in out["note"] and "05:30 IST" in out["note"]
    a = ScBenchmarkSync.objects.get()
    assert a.status == "OK" and a.stored == 2 and "05:30 IST" in a.error           # OK, with the note kept
    assert not ScBenchmarkClose.objects.filter(date=date(2026, 12, 10)).exists()   # never filled in


def test_no_second_session_when_the_first_reply_is_complete(db, monkeypatch):
    calls = []
    _per_broker_client(monkeypatch, {"ZERODHA": WITH_TODAY, "IBKR": WITH_TODAY}, calls)
    out = SB.sync_benchmark(now=datetime(2026, 12, 10, 16, 10), sessions=[_Session("ZERODHA"), _Session("IBKR")])
    assert calls == ["ZERODHA"] and out["last"] == "2026-12-10"
    calls.clear()                                                                   # during the session: no fallback
    SB.sync_benchmark(now=datetime(2026, 12, 10, 12, 0), sessions=[_Session("ZERODHA"), _Session("IBKR")])
    assert calls == ["ZERODHA"]


def test_sync_refuses_a_reply_that_is_not_the_index(db, monkeypatch):
    _fake_client(monkeypatch, [{"date": "2026-12-08", "close": "100.4"}], [])                # a mock adapter's price
    out = SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("IBKR")])
    assert "not the NIFTY 50 index" in out["error"] and not ScBenchmarkClose.objects.exists()


def test_sync_failure_is_reported_not_filled(db, monkeypatch):
    _fake_client(monkeypatch, RuntimeError("gateway down"), [])
    out = SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("ZERODHA"), _Session("IBKR")])
    assert "gateway down" in out["error"] and not ScBenchmarkClose.objects.exists()
    assert SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[])["error"].startswith("no connected")


def test_every_sync_attempt_asks_the_gateway_again(db, monkeypatch):
    """The gateway replays the stored command for a reused Idempotency-Key. The payload is the same every time (no
    end date), so a payload-hash key returned the first reply (e.g. a failure) for ever: the button did nothing."""
    calls, keys = [], []
    _fake_client(monkeypatch, RuntimeError("no data"), calls, keys)
    SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("IBKR")])
    SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0, 1), sessions=[_Session("IBKR")])
    assert calls[0][1] == calls[1][1]                                  # same request ...
    assert all(keys) and keys[0] != keys[1]                            # ... a new gateway command each time
    assert all(k.startswith("scorecard-nifty:IBKR:") for k in keys)


def test_sync_attempts_are_recorded_and_shown(db, monkeypatch, client):
    from apps.scorecard.models import ScBenchmarkSync
    _fake_client(monkeypatch, RuntimeError("IBKR error 162: no market data permissions"), [])
    SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("IBKR")], trigger="manual")
    a = ScBenchmarkSync.objects.get()
    assert a.status == "FAILED" and "no market data permissions" in a.error and a.finished_at and a.trigger == "manual"
    status = client.get(API + "summary/").json()["data"]["benchmark"]
    assert status["last_sync"]["status"] == "FAILED" and "error 162" in status["last_sync"]["error"]
    _fake_client(monkeypatch, [{"date": "2026-12-08", "close": "25935.35"}], [])
    SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("IBKR")])
    last = SB.benchmark_status()["last_sync"]
    assert last["status"] == "OK" and last["stored"] == 1 and str(last["last_date"]) == "2026-12-08" \
        and "2026-12-09" in last["error"]                      # after the close without today's bar: a note


def test_sync_that_raises_is_recorded_as_failed(db, monkeypatch):
    from apps.scorecard.models import ScBenchmarkSync
    monkeypatch.setattr(SB, "candidate_sessions", lambda: 1 / 0)
    out = SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0))
    assert "ZeroDivisionError" in out["error"] and ScBenchmarkSync.objects.get().status == "FAILED"


# ------------------------------------------------------------------------------------------- recorder legs
def test_snapshot_keeps_per_leg_marks(legacy, monkeypatch):
    now = timezone.now()
    monkeypatch.setattr(R, "_quote_legs", lambda i, b: {1: {"bid": 79.0, "ask": 80.0, "observed_at": now.isoformat()},
                                                        2: {"bid": 30.0, "ask": 31.0, "observed_at": now.isoformat()}})
    R.record(close=False, now=datetime(2026, 11, 16, 11, 0))
    s = ScPnlSnapshot.objects.get()
    legs = {x["instrument_id"]: x for x in s.detail["legs"]}
    assert legs[1]["mark"] == 80.0 and legs[1]["unrealised"] == pytest.approx(20 * 65)        # short at the ask
    assert legs[2]["mark"] == 30.0 and legs[2]["unrealised"] == pytest.approx(-10 * 65)       # long at the bid
    assert sum(x["unrealised"] for x in legs.values()) == pytest.approx(s.unrealised)


def test_stale_leg_is_kept_but_totals_unchanged(legacy, monkeypatch):
    now = timezone.now()
    monkeypatch.setattr(R, "_quote_legs", lambda i, b: {1: {"bid": None, "ask": None, "observed_at": None},
                                                        2: {"bid": 30.0, "ask": 31.0, "observed_at": now.isoformat()}})
    R.record(close=False, now=datetime(2026, 11, 16, 11, 0))
    s = ScPnlSnapshot.objects.get()
    assert s.mark_quality == "STALE" and s.mark_source == "NONE" and s.unrealised == 0.0 and s.quote_age_max_s is None
    assert [x["fresh"] for x in s.detail["legs"]] == [False, True]


def test_legs_table_from_attributed_fills(legacy):
    inst, events = legacy
    d = date(2026, 11, 16)
    snap = ScPnlSnapshot.objects.create(
        instance_key=inst.key, mode="PAPER", ts=datetime.combine(d, time(15, 45)).replace(tzinfo=IST), session_date=d,
        running_pnl=578.0, realised_gross=0, realised_net=-72.0, unrealised=650.0, commissions_cum=72, fills_cum=2,
        open_positions=2, mark_source="BID_ASK", mark_quality="FRESH", is_close=True,
        detail={"legs": [{"instrument_id": 1, "mark": 80.0, "fresh": True, "unrealised": 1300.0},
                         {"instrument_id": 2, "mark": 30.0, "fresh": True, "unrealised": -650.0}]})
    out = SB.legacy_legs(inst, datetime(2026, 11, 16, 16, 30, tzinfo=IST), snap)
    rows = {r["instrument_id"]: r for r in out["rows"]}
    assert rows[1]["quantity"] == -65 and rows[1]["average"] == 100.0 and rows[1]["status"] == "Open"
    assert rows[1]["realised_net"] == pytest.approx(-36.0) and rows[1]["unrealised"] == 1300.0
    assert out["running_pnl"] == 578.0 and out["realised_net"] == pytest.approx(-72.0)
    assert out["first_fill"] == events[0]["time"] and out["marks_per_leg"] is True


# ------------------------------------------------------------------------------------------- end to end + API
API = "/api/v1/scorecard/benchmark/"


def _scored(legacy, monkeypatch, capital=True):
    inst, _ = legacy
    monkeypatch.setattr(I, "all_instances", lambda: [inst])
    if capital:
        I.set_capital(inst.key, 500000, date(2026, 11, 2), "tester", "INR")
    cal = Calendar()
    days = cal.trading_days(date(2026, 11, 16), date(2026, 11, 25))
    for i, d in enumerate(days):
        _snap(inst.key, d, -72.0 + 150 * i)
    for i, d in enumerate([cal.previous_trading_day(days[0])] + days):
        ScBenchmarkClose.objects.create(symbol="NIFTY50", date=d, close=26000.0 + 20 * i, source="test")
    S.run(as_of=date(2026, 11, 25), trigger="test")
    return inst


def test_api_summary_and_detail(legacy, client, monkeypatch):
    inst = _scored(legacy, monkeypatch)
    j = client.get(API + "summary/", {"mode": "PAPER"}).json()
    assert j["ok"] and j["data"]["benchmark"]["closes"] == 8
    rep = j["data"]["rows"][0]["report"]
    assert rep["status"] == "OK" and rep["capital"] == 500000
    assert rep["week"]["end"] == "2026-11-25" and rep["week"]["state"] == "Week to date"
    assert rep["since_inception"]["status"] == "Insufficient data" and rep["alpha_since_inception"]["n"] == 7
    eq = ScResult.objects.get(instance_key=inst.key).run.equity.order_by("date")
    last_nav = eq.last().nav
    assert rep["since_inception"]["return"] == pytest.approx(last_nav / 500000 - 1)
    d = client.get(API + f"instance/{inst.key}/", {"mode": "PAPER"}).json()["data"]["report"]
    assert [w["state"] for w in d["weeks"]] == ["Complete", "Week to date"]
    assert d["series"][0]["strategy_index"] == 100.0 and d["series"][0]["nifty_index"] == 100.0
    assert d["what_if_capital"]["week"]["rows"] and d["what_if_capital"]["since_inception"]["rows"]


def test_api_without_capital_says_so(legacy, client, monkeypatch):
    _scored(legacy, monkeypatch, capital=False)
    rep = client.get(API + "summary/").json()["data"]["rows"][0]["report"]
    assert rep["status"] == "Capital not configured" and rep["week"] is None


def test_api_sync_needs_an_idempotency_key(client, db, monkeypatch):
    queued = []
    monkeypatch.setattr("apps.scorecard.tasks.benchmark_sync.apply_async", lambda **k: queued.append(k) or type("R", (), {"id": "t1"})())
    assert client.post(API + "sync/", data=json.dumps({}), content_type="application/json").status_code == 400
    r = client.post(API + "sync/", data=json.dumps({}), content_type="application/json", HTTP_IDEMPOTENCY_KEY="s1")
    assert r.status_code == 202 and len(queued) == 1


def test_scoring_run_is_unchanged_by_the_benchmark(legacy, monkeypatch):
    """The analyst's 13 measures do not depend on NIFTY data."""
    inst = _scored(legacy, monkeypatch)
    before = ScResult.objects.get(instance_key=inst.key).measures
    ScBenchmarkClose.objects.all().delete()
    S.run(as_of=date(2026, 11, 25), trigger="test")
    after = ScResult.objects.filter(instance_key=inst.key).order_by("-id").first().measures
    assert json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)


def test_scheduled_sync_only_requests_a_missing_close(db, monkeypatch):
    from apps.scorecard import tasks as T
    calls = []
    monkeypatch.setattr(T, "_sync_benchmark_safely", lambda now=None, trigger=None: calls.append(1) or {"stored": 1})
    monkeypatch.setattr(R, "now_ist", lambda: datetime(2026, 12, 9, 12, 0))
    last = Calendar().last_completed_session(datetime(2026, 12, 9, 12, 0))
    assert T.benchmark_sync(force=False) == {"stored": 1} and len(calls) == 1          # nothing stored: fetch
    ScBenchmarkClose.objects.create(symbol="NIFTY50", date=last, close=25935.35, source="test")
    assert "skipped" in T.benchmark_sync(force=False) and len(calls) == 1              # stored: no request
    T.benchmark_sync()                                                                   # the button always fetches
    assert len(calls) == 2


def test_beat_schedules_the_benchmark_sync(settings):
    entry = settings.CELERY_BEAT_SCHEDULE["scorecard-benchmark-sync"]
    assert entry["task"] == "apps.scorecard.tasks.benchmark_sync" and entry["kwargs"] == {"force": False}


def _attempts(n, at):
    from apps.scorecard.models import ScBenchmarkSync
    for _ in range(n):
        a = ScBenchmarkSync.objects.create(trigger="scheduled", status="OK")
        ScBenchmarkSync.objects.filter(pk=a.pk).update(started_at=timezone.make_aware(at, IST))


def test_c3_scheduled_sync_backs_off_after_repeated_attempts_for_the_same_missing_close(db, monkeypatch):
    from apps.scorecard import tasks as T
    calls = []
    monkeypatch.setattr(T, "_sync_benchmark_safely", lambda now=None, trigger=None: calls.append(1) or {"stored": 0})
    monkeypatch.setattr(R, "now_ist", lambda: datetime(2026, 12, 12, 12, 0))            # Saturday: last session Fri 11 Dec
    _attempts(T.MAX_ATTEMPTS_PER_SESSION - 1, datetime(2026, 12, 11, 20, 0))
    T.benchmark_sync(force=False)
    assert len(calls) == 1                                                              # still under the limit
    _attempts(1, datetime(2026, 12, 11, 21, 0))
    assert "backed off" in T.benchmark_sync(force=False)["skipped"] and len(calls) == 1
    T.benchmark_sync()                                                                  # the button always fetches
    assert len(calls) == 2


def test_c3_attempts_before_the_session_close_do_not_count(db, monkeypatch):
    from apps.scorecard import tasks as T
    calls = []
    monkeypatch.setattr(T, "_sync_benchmark_safely", lambda now=None, trigger=None: calls.append(1) or {"stored": 0})
    monkeypatch.setattr(R, "now_ist", lambda: datetime(2026, 12, 12, 12, 0))
    _attempts(T.MAX_ATTEMPTS_PER_SESSION + 3, datetime(2026, 12, 10, 12, 0))
    T.benchmark_sync(force=False)
    assert len(calls) == 1


def test_c2_calendar_sync_marks_a_settings_holiday_without_finnhub_or_ibkr(db, settings, monkeypatch):
    from apps.scorecard import calendar_service as CS
    settings.NSE_TRADING_HOLIDAYS = ["2026-12-25"]
    monkeypatch.setattr(CS, "_ibkr_hours", lambda: {})
    monkeypatch.setattr(CS, "_feed_holidays", lambda: {})
    CS.sync(days_back=30, days_ahead=30)
    from apps.scorecard.models import NseTradingDay
    row = NseTradingDay.objects.get(date=date(2026, 12, 25))
    assert row.kind == "HOLIDAY" and not row.is_trading_day and row.source == "settings"
    assert not Calendar().is_trading_day(date(2026, 12, 25))
