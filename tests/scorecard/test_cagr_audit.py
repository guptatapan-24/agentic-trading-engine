"""Regression tests for the Weekly CAGR audit findings C1, C2b, C4, C5, C8 (docs/audit/broker_and_CAGR_Audit.md)."""
from datetime import date, datetime, timedelta

import pandas as pd
import pytest
from django.utils import timezone

from apps.scorecard import benchmark as SB
from apps.scorecard.calendar_service import Calendar
from apps.scorecard.core import benchmark as B
from apps.scorecard.models import ScBenchmarkClose, ScDailyEquity, ScResult, ScRun

from .test_benchmark import TH, _Session, _fake_client


# C1: what-if table when the window's P&L is exactly 0 ---------------------------------------------------
def test_c1_zero_pnl_when_nifty_fell_beats_it_at_any_capital():
    t = SB.capital_table(0.0, 7, -0.02, 500000)
    assert t["break_even_capital"] is None
    assert "any starting capital" in t["text"] and "NIFTY fell" in t["text"]
    assert "-0" not in t["text"]


def test_c1_zero_pnl_when_nifty_rose_does_not_beat_it_and_did_not_lose():
    t = SB.capital_table(0.0, 7, 0.02, 500000)
    assert t["break_even_capital"] is None
    assert "lost money" not in t["text"] and "does not beat" in t["text"].lower()


def test_c1_zero_pnl_when_nifty_flat_ties():
    t = SB.capital_table(0.0, 7, 0.0, 500000)
    assert t["break_even_capital"] is None and "ties" in t["text"].lower()


# C2b: since-inception NIFTY start uses the last close on or before the start point -------------------------
def _since_inception_inputs():  # needs the db fixture (Calendar reads the calendar table)
    cal = Calendar()
    days = cal.trading_days(date(2026, 12, 28), date(2027, 1, 8))
    idx = [date(2026, 12, 25)] + days                       # start point has no NIFTY close
    nav = pd.Series([100000.0 + 50 * i for i in range(len(idx))], index=idx)
    bench = pd.Series({d: 26000.0 + 10 * i for i, d in enumerate(idx) if d != date(2026, 12, 25)})
    bench[date(2026, 12, 24)] = 25990.0
    return nav, bench


def test_c2b_since_inception_uses_last_close_on_or_before_the_start(db):
    nav, bench = _since_inception_inputs()
    si = B.since_inception(nav, bench)
    assert si["nifty_start"] == 25990.0 and si["nifty_return"] is not None and si["nifty_cagr"] is not None


def test_c2b_a_stale_start_close_stays_blank(db):
    nav, _ = _since_inception_inputs()
    old = pd.Series({date(2026, 12, 1): 25000.0, date(2027, 1, 8): 26100.0})      # last close 24 days before start
    assert B.since_inception(nav, old)["nifty_start"] is None


# C4: an old gap in the NIFTY closes is requested again ------------------------------------------------------
def _equity_from(start, db_user_days=1):
    run = ScRun.objects.create(run_id="r1", as_of=date(2026, 12, 8), trigger="t", status="COMPLETED",
                               started_at=timezone.now())
    ScDailyEquity.objects.create(run=run, instance_key="k", mode="PAPER", date=start, pnl=0.0, capital=1.0, nav=1.0)


def test_c4_old_gap_is_requested_again(db, monkeypatch):
    cal = Calendar()
    gap = set(cal.trading_days(date(2026, 9, 1), date(2026, 9, 30)))
    for d in cal.trading_days(date(2025, 12, 20), date(2026, 12, 8)):
        if d not in gap:
            ScBenchmarkClose.objects.create(symbol="NIFTY50", date=d, close=26000.0, source="t")
    _equity_from(date(2026, 8, 20))                         # a strategy that started before the gap
    calls = []
    _fake_client(monkeypatch, [{"date": "2026-12-09", "close": "26010"}], calls)
    SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("ZERODHA")])
    unit = calls[0][1]["duration"].split()[1]
    amount = int(calls[0][1]["duration"].split()[0])
    assert unit == "Y" or (unit == "M" and amount >= 4)     # reaches back to 1 Sep from 9 Dec


def test_c4_no_old_gap_keeps_the_one_month_request(db, monkeypatch):
    cal = Calendar()
    for d in cal.trading_days(date(2025, 12, 20), date(2026, 12, 8)):
        ScBenchmarkClose.objects.create(symbol="NIFTY50", date=d, close=26000.0, source="t")
    _equity_from(date(2026, 8, 20))
    calls = []
    _fake_client(monkeypatch, [{"date": "2026-12-09", "close": "26010"}], calls)
    SB.sync_benchmark(now=datetime(2026, 12, 9, 16, 0), sessions=[_Session("ZERODHA")])
    assert calls[0][1]["duration"] == "1 M"


# C5: weekly alpha counts the risk-free days from the start point only --------------------------------------
def test_c5_weekly_alpha_charges_rf_from_the_start_point_only(db):
    cal = Calendar()
    idx = [date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11)]
    nav = pd.Series([100000.0] * 3, index=idx)
    bench = pd.Series({date(2026, 12, 4): 26000.0, date(2026, 12, 9): 26000.0, date(2026, 12, 10): 26000.0,
                       date(2026, 12, 11): 26000.0})
    (w,) = B.weekly_rows(nav, nav - 100000, bench, 0.053, 0.0, date(2026, 12, 11), SB.week_end_fn(cal),
                         cal.previous_trading_day)
    rfd = B.M.rf_daily(0.053)
    assert w["trading_days"] == 5                           # the window is unchanged
    assert w["risk_free_return"] == pytest.approx((1 + rfd) ** 2 - 1)
    assert w["alpha"] == pytest.approx(-((1 + rfd) ** 2 - 1))


def test_c5_full_weeks_are_unchanged(db):
    cal = Calendar()
    days = cal.trading_days(date(2026, 12, 7), date(2026, 12, 18))
    idx = [cal.previous_trading_day(days[0])] + days
    nav = pd.Series([100000.0 + 100 * i for i in range(len(idx))], index=idx)
    bench = pd.Series({d: 26000.0 + 5 * i for i, d in enumerate(idx)})
    rows = B.weekly_rows(nav, nav - 100000, bench, 0.053, 0.5, date(2026, 12, 18), SB.week_end_fn(cal),
                         cal.previous_trading_day)
    rfd = B.M.rf_daily(0.053)
    assert rows[-1]["risk_free_return"] == pytest.approx((1 + rfd) ** 5 - 1)       # the second week is a full week


# C8: carried-forward days are noted and left out of the alpha regression ----------------------------------
def _stored_result(carried):
    cal = Calendar()
    days = cal.trading_days(date(2026, 11, 2), date(2026, 12, 8))
    run = ScRun.objects.create(run_id="r8", as_of=date(2026, 12, 8), trigger="t", status="COMPLETED",
                               started_at=timezone.now())
    res = ScResult.objects.create(run=run, instance_key="k8", name="S", kind="x", mode="PAPER", currency="INR",
                                  data_tier=1, capital=100000.0)
    nav, rows = 100000.0, []
    for i, d in enumerate(days):
        c = i in carried
        r = 0.0 if c else (0.004 if i % 2 else -0.003)
        nav *= 1 + r
        rows.append(ScDailyEquity(run=run, instance_key="k8", mode="PAPER", date=d, pnl=nav - 100000.0, capital=100000.0,
                                  equity=nav, nav=nav, daily_return=r, carried_forward=c))
    ScDailyEquity.objects.bulk_create(rows)
    for i, d in enumerate([cal.previous_trading_day(days[0])] + days):
        ScBenchmarkClose.objects.create(symbol="NIFTY50", date=d, close=26000.0 + 30 * i + (-40) ** (i % 2), source="t")
    return res


def test_c8_carried_forward_days_are_noted_and_left_out_of_alpha(db):
    clean = SB.instance_report(_stored_result(set()))
    ScBenchmarkClose.objects.all().delete(); ScResult.objects.all().delete(); ScDailyEquity.objects.all().delete(); ScRun.objects.all().delete()
    carried = SB.instance_report(_stored_result({5, 6, 7}))
    assert carried["alpha_since_inception"]["n"] == clean["alpha_since_inception"]["n"] - 3
    note = [n for n in carried["notes"] if "carried" in n.lower()]
    assert note and "3" in note[0]
    assert not [n for n in clean["notes"] if "carried" in n.lower()]


# C6 / C7 support for the page: Monday-to-date row, beta status on each week, data-quality counts ------------------
def _two_weeks():
    cal = Calendar()
    days = cal.trading_days(date(2026, 12, 7), date(2026, 12, 16))
    idx = [cal.previous_trading_day(days[0])] + days
    nav = pd.Series([100000.0 + 100 * i for i in range(len(idx))], index=idx)
    return cal, nav


def test_c6_monday_to_date_row_makes_the_weeks_add_up(db):
    cal, nav = _two_weeks()
    daily_r = nav.pct_change().dropna()
    rep = B.report(nav, nav - 100000, daily_r, None, None, date(2026, 12, 16), SB.week_end_fn(cal), TH,
                   cal.previous_trading_day)
    mtd = rep["monday_to_date"]
    assert mtd["week"] == "2026-W51" and mtd["reference"] == date(2026, 12, 11) and mtd["state"] == "Week to date"
    assert mtd["cagr"] is None                                  # a part-week is never annualised
    table = [w for w in rep["weeks"] if w["window"] != "Last 7 days"] + [mtd]
    assert sum(w["pnl"] for w in table) == pytest.approx(float(nav.iloc[-1] - 100000))
    assert any(w["window"] == "Last 7 days" for w in rep["weeks"])       # the sheet's figure is still there


def test_c6_no_monday_to_date_row_when_the_week_is_complete(db):
    cal, nav = _two_weeks()
    nav = nav[nav.index <= date(2026, 12, 11)]
    rep = B.report(nav, nav - 100000, nav.pct_change().dropna(), None, None, date(2026, 12, 11), SB.week_end_fn(cal), TH,
                   cal.previous_trading_day)
    assert rep["monday_to_date"] is None


def test_c7_every_week_carries_the_beta_status(db):
    cal, nav = _two_weeks()
    rep = B.report(nav, nav - 100000, nav.pct_change().dropna(), None, 0.053, date(2026, 12, 16), SB.week_end_fn(cal), TH,
                   cal.previous_trading_day)
    status = rep["alpha_since_inception"]["status"]
    assert status != "OK"                                       # 7 daily returns
    assert all(w["alpha_status"] == status for w in rep["weeks"] + [rep["monday_to_date"]])


def test_report_data_quality_counts(db):
    r = SB.instance_report(_stored_result({5, 6, 7}))
    assert r["data_quality"]["carried_forward_days"] == 3
    assert "nifty_missing_days" in r["data_quality"]
    assert r["monday_to_date"] is None or r["monday_to_date"]["state"] == "Week to date"
