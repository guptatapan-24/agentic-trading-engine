"""Weekly CAGR benchmarks from the benchmark notebook (plan Phase 7, docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8).

The Scorecard's tested rules stay (alpha = daily alpha x 252, NIFTY price index as the headline, weekly rows unchanged);
these blocks are added on top: risk, NIFTY TRI, passive NIFTY weekly indices from NSE's F&O bhavcopy, and peers.
The bhavcopy fixtures are real NSE files (8-15 Dec 2026), trimmed to NIFTY options near the money.
"""
import csv
import io
import json
import zipfile
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from apps.scorecard import benchmark as SB
from apps.scorecard import instances as I
from apps.scorecard import passive as P
from apps.scorecard import peers as PE
from apps.scorecard import scoring as S
from apps.scorecard.calendar_service import Calendar
from apps.scorecard.core import benchmark as B
from apps.scorecard.core import compare as C
from apps.scorecard.core import metrics as M
from apps.scorecard.core import passive_index as PI
from apps.scorecard.models import (ScBenchmarkClose, ScBhavDay, ScOptionBhav, ScPassiveIndexDay, ScPassiveIndexTrade, ScPeer,
                                   ScResult)

from .test_recording_and_runs import _snap, legacy  # noqa: F401  (fixture)

FIXTURES = Path(__file__).parent / "fixtures" / "bhavcopy"
API = "/api/v1/scorecard/benchmark/"
TH = {"min_days_cagr": 350, "min_days_any": 90, "min_returns": 60, "min_weeks_tail": 40}


def _bhav(day: str) -> str:
    return (FIXTURES / f"BhavCopy_NSE_FO_0_0_0_{day}_F_0000.csv").read_text()


def _zipped(day: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"BhavCopy_NSE_FO_0_0_0_{day}_F_0000.csv", _bhav(day))
    return buf.getvalue()


# ------------------------------------------------------------------------------------------- risk block
def _weeks(pairs):
    return [{"window": "Week", "state": "Complete", "return": r, "nifty_return": n} for r, n in pairs]


def test_risk_block_is_the_scorecards_own_measures():
    idx = pd.bdate_range("2026-01-05", periods=8)
    nav = pd.Series([200000, 206000, 212000, 203000, 196100, 201000, 209000, 214000], idx, dtype=float)
    r = nav.pct_change().dropna()
    measures, _dd, _ts = M.measures(nav, r, M.weekly_returns(nav), M.finish([]), 1, 0.053,
                                    {**TH, "min_trades": 20})
    risk = C.risk_block(measures, _weeks([(0.01, 0.02)]), TH)
    for k in ("calmar", "max_drawdown", "longest_underwater", "sharpe", "sortino", "volatility", "cvar_95_weekly"):
        assert risk[k] == {f: measures[k][f] for f in ("value", "status", "rating")}
    assert risk["max_drawdown"]["value"] == pytest.approx(-0.075)


def test_capture_and_winning_weeks_use_complete_weeks_only():
    weeks = _weeks([(0.02, 0.01), (-0.01, -0.02), (0.004, 0.02), (-0.003, -0.01), (0.001, None)])
    weeks.append({"window": "Last 7 days", "state": "Week to date", "return": 0.5, "nifty_return": 0.5})
    out = C.capture(weeks)
    assert out["weeks"] == 4 and out["up_weeks"] == 2 and out["down_weeks"] == 2
    assert out["up_capture"] == pytest.approx(((0.02 + 0.004) / 2) / ((0.01 + 0.02) / 2))
    assert out["down_capture"] == pytest.approx(((-0.01 - 0.003) / 2) / ((-0.02 - 0.01) / 2))
    assert out["win_weeks"] == pytest.approx(2 / 4)
    assert C.capture([])["up_capture"] is None and C.capture([])["win_weeks"] is None


# ------------------------------------------------------------------------------------------- NIFTY TRI
TRI_CSV = ('"Index Name","Date","Total Returns Index"\n'
           '"NIFTY 50","16 Nov 2026","38,120.55"\n'
           '"NIFTY 50","17-Nov-2026","38150.10"\n'
           '"NIFTY 50","2026-11-18","38190.00"\n')


def test_tri_import_reads_the_niftyindices_export(db):
    for d, c in [(date(2026, 11, 16), 26000.0), (date(2026, 11, 17), 26010.0), (date(2026, 11, 18), 26020.0)]:
        ScBenchmarkClose.objects.create(symbol="NIFTY50", date=d, close=c, source="test")
    out = P.import_tri(TRI_CSV, actor="tester")
    assert out["stored"] == 3 and out["rejected"] == []
    got = dict(ScBenchmarkClose.objects.filter(symbol=P.TRI_SYMBOL).values_list("date", "close"))
    assert got == {date(2026, 11, 16): 38120.55, date(2026, 11, 17): 38150.10, date(2026, 11, 18): 38190.0}
    assert ScBenchmarkClose.objects.filter(symbol=P.TRI_SYMBOL).first().source.startswith("niftyindices.com")


def test_tri_import_refuses_values_that_are_not_above_the_price_index(db):
    ScBenchmarkClose.objects.create(symbol="NIFTY50", date=date(2026, 11, 16), close=26000.0, source="test")
    out = P.import_tri('Date,Close\n16 Nov 2026,25990.00\n17 Nov 2026,abc\n', actor="tester")
    assert out["stored"] == 0 and len(out["rejected"]) == 2
    assert not ScBenchmarkClose.objects.filter(symbol=P.TRI_SYMBOL).exists()


def test_tri_since_inception_uses_the_same_dates_as_the_price_figures():
    nav = pd.Series([100.0, 101.0, 103.0], index=[date(2026, 11, 13), date(2026, 11, 16), date(2026, 11, 17)])
    tri = pd.Series({date(2026, 11, 13): 38000.0, date(2026, 11, 17): 38190.0})
    out = C.tri_since_inception(nav, tri)
    assert out["nifty_tri_return"] == pytest.approx(38190 / 38000 - 1)
    assert out["nifty_tri_cagr"] == pytest.approx(B.annualise(38190 / 38000 - 1, 4))
    assert out["cagr_difference_tri"] == pytest.approx(B.annualise(0.03, 4) - B.annualise(38190 / 38000 - 1, 4))
    assert C.tri_since_inception(nav, None)["nifty_tri_return"] is None
    assert C.tri_since_inception(nav, pd.Series({date(2026, 11, 17): 38190.0}))["nifty_tri_return"] is None


# ------------------------------------------------------------------------------------------- bhavcopy
def test_parse_bhavcopy_keeps_nifty_index_options_from_the_real_file():
    text = _bhav("20261215")
    rows = PI.parse_bhavcopy(text, "NIFTY")
    raw = [x for x in csv.DictReader(io.StringIO(text)) if x["TckrSymb"] == "NIFTY" and x["FinInstrmTp"] == "IDO"]
    assert len(rows) == len(raw) and len(rows) > 100                     # futures and other symbols are dropped
    first = raw[0]
    r = rows[0]
    assert r["date"] == date(2026, 12, 15) and r["expiry"] == date.fromisoformat(first["FininstrmActlXpryDt"])
    assert r["strike"] == float(first["StrkPric"]) and r["right"] == first["OptnTp"]
    assert r["close"] == float(first["ClsPric"]) and r["settle"] == float(first["SttlmPric"])
    assert r["volume"] == float(first["TtlTradgVol"]) and r["lot_size"] == 65
    assert r["underlying_close"] == pytest.approx(25900.60)


def test_trim_keeps_the_nearest_expiries_near_the_money():
    rows = PI.parse_bhavcopy(_bhav("20261208"), "NIFTY")
    kept = PI.trim_chain(rows, keep_expiries=2, band=0.02)
    assert {r["expiry"] for r in kept} == {date(2026, 12, 8), date(2026, 12, 15)}
    assert all(abs(r["strike"] / r["underlying_close"] - 1) <= 0.02 for r in kept)


def test_leg_price_uses_the_settlement_price_when_a_contract_did_not_trade():
    assert PI.leg_price({"close": 12.5, "settle": 11.0, "volume": 10}) == 12.5
    assert PI.leg_price({"close": 12.5, "settle": 11.0, "volume": 0}) == 11.0      # stale close of an untraded contract
    assert PI.leg_price({"close": 12.5, "settle": 0.0, "volume": 0}) == 12.5


def test_choose_legs_follow_the_notebook_rules():
    strikes = [float(k) for k in range(24000, 28001, 50)]
    rules = PI.DEFAULT_RULES
    ic = PI.choose_legs("iron_condor", 25935.35, strikes, rules["iron_condor"], 50)
    assert ic == [("CE", 26500.0, -1), ("CE", 26650.0, 1), ("PE", 25400.0, -1), ("PE", 25250.0, 1)]
    fly = PI.choose_legs("iron_butterfly", 25935.35, strikes, rules["iron_butterfly"], 50)
    assert fly == [("CE", 25950.0, -1), ("CE", 26250.0, 1), ("PE", 25950.0, -1), ("PE", 25650.0, 1)]
    assert PI.choose_legs("call_credit_spread", 25935.35, strikes, rules["call_credit_spread"], 50) == \
        [("CE", 26350.0, -1), ("CE", 26550.0, 1)]
    assert PI.choose_legs("put_credit_spread", 25935.35, strikes, rules["put_credit_spread"], 50) == \
        [("PE", 25500.0, -1), ("PE", 25300.0, 1)]
    assert PI.choose_legs("short_strangle", 25935.35, strikes, rules["short_strangle"], 50) == \
        [("CE", 26500.0, -1), ("PE", 25400.0, -1)]
    assert PI.choose_legs("short_straddle", 25935.35, strikes, rules["short_straddle"], 50) == \
        [("CE", 25950.0, -1), ("PE", 25950.0, -1)]


def _row(d, e, k, right, px, S=1000.0, vol=1):
    return {"date": d, "expiry": e, "strike": float(k), "right": right, "close": px, "settle": px, "volume": vol,
            "underlying_close": S, "lot_size": 10}


def test_index_arithmetic_on_a_small_chain():
    """Call credit spread 1 lot of 10, no costs: open day 1 at 5 - 2 = 3 credit, mark day 2, settle day 3 at S_T."""
    d1, d2, d3, e1, e2 = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 7), date(2026, 1, 14)
    chain = {
        d1: [_row(d1, e1, 1050, "CE", 5.0), _row(d1, e1, 1100, "CE", 2.0), _row(d1, e2, 1050, "CE", 9.0),
             _row(d1, e2, 1100, "CE", 4.0)],
        d2: [_row(d2, e1, 1050, "CE", 8.0), _row(d2, e1, 1100, "CE", 3.0), _row(d2, e2, 1050, "CE", 9.0),
             _row(d2, e2, 1100, "CE", 4.0)],
        d3: [_row(d3, e1, 1050, "CE", 20.0, S=1070.0), _row(d3, e1, 1100, "CE", 0.0, S=1070.0),
             _row(d3, e2, 1150, "CE", 6.0, S=1070.0), _row(d3, e2, 1200, "CE", 2.5, S=1070.0)],
    }
    rule = {"short_otm_pct": 0.05, "wing_pts": 50}
    out = PI.build_index(chain, lambda e: (1070.0, "test"), "call_credit_spread", rule, capital=10000.0, step=50,
                         slippage_bps=0, charges=lambda *a, **k: 0.0, start_day=date(2026, 1, 2))
    eq = out["equity"]
    assert eq[date(2026, 1, 2)] == 10000.0
    assert eq[d1] == 10000.0                                        # opened at the close: marked at the same prices
    assert eq[d2] == pytest.approx(10000.0 + (-(8 - 5) + (3 - 2)) * 10)
    # settle at S_T 1070: short 1050 call pays 20, long 1100 call worth 0 -> (5 - 20) + (0 - 2) = -17 a unit
    t = out["trades"][0]
    assert t["expiry"] == e1 and t["spot_expiry"] == 1070.0 and t["net_pnl"] == pytest.approx(-17 * 10)
    # the next position opens on the same close (1150 / 1200 calls of the 14 Jan expiry), marked at those prices
    assert eq[d3] == pytest.approx(10000.0 - 170.0)
    last = out["trades"][-1]
    assert last["expiry"] == e2 and last["status"] == "open" and last["legs"] == [["CE", 1150.0, -1], ["CE", 1200.0, 1]]


def test_index_charges_and_slippage_reduce_the_result():
    d1, e1 = date(2026, 1, 5), date(2026, 1, 7)
    chain = {d1: [_row(d1, e1, 1050, "CE", 5.0), _row(d1, e1, 1100, "CE", 2.0)],
             e1: [_row(e1, e1, 1050, "CE", 0.0), _row(e1, e1, 1100, "CE", 0.0)]}
    rule = {"short_otm_pct": 0.05, "wing_pts": 50}
    calls = []

    def charges(day, side, price, qty, exercise=False):
        calls.append((day, side, price, qty, exercise))
        return 7.0

    out = PI.build_index(chain, lambda e: (1000.0, "test"), "call_credit_spread", rule, capital=10000.0, step=50,
                         slippage_bps=100, charges=charges, start_day=date(2026, 1, 2))
    t = out["trades"][0]
    credit = (5.0 * 0.99 - 2.0 * 1.01) * 10                        # 1% slippage against us on each leg
    assert t["credit"] == pytest.approx(credit)
    assert t["charges"] == pytest.approx(14.0)                      # two opening orders; nothing exercised (OTM)
    assert t["net_pnl"] == pytest.approx(credit - 14.0)
    assert [c[1] for c in calls[:2]] == ["SELL", "BUY"]


def test_index_on_the_real_week_of_8_to_15_december():
    chain = {}
    for d in ("20261208", "20261209", "20261210", "20261211", "20261214", "20261215"):
        for r in PI.trim_chain(PI.parse_bhavcopy(_bhav(d), "NIFTY"), keep_expiries=2, band=0.04):
            chain.setdefault(r["date"], []).append(r)
    out = PI.build_index(chain, lambda e: (25900.60, "bhavcopy"), "iron_condor", PI.DEFAULT_RULES["iron_condor"],
                         capital=100000.0, step=50, slippage_bps=0, charges=lambda *a, **k: 0.0,
                         start_day=date(2026, 12, 7))
    # 8 Dec is an expiry day: the first position opens at its close into the 15 Dec expiry
    t = out["trades"][0]
    assert t["opened"] == date(2026, 12, 8) and t["expiry"] == date(2026, 12, 15)
    assert t["legs"] == [["CE", 26500.0, -1], ["CE", 26650.0, 1], ["PE", 25400.0, -1], ["PE", 25250.0, 1]]
    prices = {(r["expiry"], r["right"], r["strike"]): PI.leg_price(r) for r in chain[date(2026, 12, 8)]}
    credit = sum(-q * prices[(date(2026, 12, 15), right, k)] for right, k, q in t["legs"]) * 65
    assert t["credit"] == pytest.approx(credit) and t["lot_size"] == 65
    assert t["net_pnl"] == pytest.approx(credit)                    # 25,900.60 at expiry: every leg expires worthless
    assert out["equity"].index[0] == date(2026, 12, 7) and out["equity"].index[-1] == date(2026, 12, 15)


def test_mix_is_the_equal_weight_of_the_four_defined_risk_indices():
    idx = [date(2026, 1, 2), date(2026, 1, 5), date(2026, 1, 6)]
    eqs = {"iron_condor": pd.Series([100.0, 102.0, 101.0], idx), "iron_butterfly": pd.Series([100.0, 98.0, 99.0], idx),
           "put_credit_spread": pd.Series([100.0, 101.0, 101.0], idx), "call_credit_spread": pd.Series([100.0, 100.0, 103.0], idx)}
    mix = PI.mix_index(eqs, 1000.0)
    r1 = (0.02 - 0.02 + 0.01 + 0.0) / 4
    r2 = (101 / 102 - 1 + 99 / 98 - 1 + 0.0 + 0.03) / 4
    assert mix.tolist() == pytest.approx([1000.0, 1000.0 * (1 + r1), 1000.0 * (1 + r1) * (1 + r2)])


# ------------------------------------------------------------------------------------------- sync
def test_sync_fetches_missing_days_outside_market_hours_with_an_honest_user_agent(db, settings, monkeypatch):
    seen = []

    def fake_get(url, headers=None, timeout=None):
        seen.append((url, headers))
        day = url.split("_F_0000")[0][-8:]
        ok = (FIXTURES / f"BhavCopy_NSE_FO_0_0_0_{day}_F_0000.csv").exists()
        return type("R", (), {"status_code": 200 if ok else 404, "content": _zipped(day) if ok else b""})()

    monkeypatch.setattr(P, "_http_get", fake_get)
    I.set_setting("passive_index", {**I.DEFAULT_SETTINGS["passive_index"], "start": "2026-12-08",
                                    "max_files_per_run": 4}, "tester")
    assert P.sync_bhavcopy(now=datetime(2026, 12, 15, 11, 0))["skipped"].startswith("market open")
    out = P.sync_bhavcopy(now=datetime(2026, 12, 15, 20, 0))                  # 8 to 15 Dec: six sessions
    assert out["fetched"] == 4 and out["remaining"] == 2                    # capped per run
    assert all("Mozilla" not in h["User-Agent"] and "Finflock" in h["User-Agent"] for _u, h in seen)
    out = P.sync_bhavcopy(now=datetime(2026, 12, 15, 20, 30))
    assert out["fetched"] == 2 and out["remaining"] == 0
    assert ScBhavDay.objects.filter(status="OK").count() == 6
    assert ScOptionBhav.objects.filter(date=date(2026, 12, 15)).exists()
    assert ScPassiveIndexDay.objects.filter(key="iron_condor").exists()          # indices rebuilt after new days
    assert P.sync_bhavcopy(now=datetime(2026, 12, 15, 21, 0))["fetched"] == 0   # nothing fetched twice


def test_a_missing_file_is_final_only_once_the_day_is_two_days_old(db, monkeypatch):
    calls = []
    monkeypatch.setattr(P, "_http_get", lambda url, headers=None, timeout=None:
                        calls.append(url) or type("R", (), {"status_code": 404, "content": b""})())
    I.set_setting("passive_index", {**I.DEFAULT_SETTINGS["passive_index"], "start": "2026-12-14"}, "tester")
    P.sync_bhavcopy(now=datetime(2026, 12, 17, 20, 0))                      # 14, 15, 16, 17 Dec
    st = dict(ScBhavDay.objects.values_list("date", "status"))
    assert st == {date(2026, 12, 14): "MISSING", date(2026, 12, 15): "MISSING",
                  date(2026, 12, 16): "NOT_YET", date(2026, 12, 17): "NOT_YET"} and len(calls) == 4
    P.sync_bhavcopy(now=datetime(2026, 12, 17, 21, 0))
    assert len(calls) == 6                                                     # only the two recent days again


def test_file_import_fallback_stores_the_same_rows(db):
    out = P.import_bhavcopy(_bhav("20261215"), source="file import")
    assert out["date"] == "2026-12-15" and out["stored"] > 0
    assert ScBhavDay.objects.get(date=date(2026, 12, 15)).source == "file import"


def test_rebuild_stores_every_index_with_its_positions(db, monkeypatch):
    for d in ("20261208", "20261209", "20261210", "20261211", "20261214", "20261215"):
        P.import_bhavcopy(_bhav(d), source="test")
    out = P.rebuild_indices()
    assert set(out["keys"]) == set(PI.STRUCTURES) | {"mix"}
    assert ScPassiveIndexDay.objects.filter(key="iron_condor").order_by("date").first().equity == 100000.0
    t = ScPassiveIndexTrade.objects.filter(key="iron_condor").order_by("opened").first()
    assert t.opened == date(2026, 12, 8) and t.expiry == date(2026, 12, 15) and t.lot_size == 65
    s = ScPassiveIndexDay.objects.filter(key="short_strangle").order_by("date").first()
    assert s.capital == 250000.0                                                   # unhedged: more capital per lot


# ------------------------------------------------------------------------------------------- vs index
def test_vs_index_measures_the_index_over_the_strategys_own_window():
    days = [date(2026, 11, 13), date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)]
    nav = pd.Series([100000.0, 100500.0, 100200.0, 101000.0], index=days)
    daily_r = nav.pct_change().dropna()
    idx = pd.Series([99000.0, 100000.0, 100300.0, 100100.0, 100600.0],
                    index=[date(2026, 11, 12)] + days)
    out = C.vs_index(nav, daily_r, idx, 0.053, TH)
    r_i = 100600 / 100000 - 1
    assert out["index_return"] == pytest.approx(r_i)
    assert out["index_cagr"] == pytest.approx(B.annualise(r_i, 5))
    assert out["excess_cagr"] == pytest.approx(B.annualise(0.01, 5) - B.annualise(r_i, 5))
    ab = B.alpha_beta(daily_r, B.bench_daily_returns(days, idx), 0.053)
    assert out["alpha_annual"] == pytest.approx(ab["alpha_annual"]) and out["beta"] == pytest.approx(ab["beta"])
    assert out["alpha_status"] == "Insufficient data"
    assert out["cagr_status"] == "Insufficient data" and out["indicative_only"] is True       # 5 days annualised
    assert C.vs_index(nav, daily_r, pd.Series(dtype=float), 0.053, TH)["index_return"] is None


def test_index_cagr_over_a_short_history_is_marked_like_the_scorecards():
    """Found on the live run: two weeks of an index annualise to thousands of percent (Scorecard CAGR status rule)."""
    short = pd.Series([100000.0, 101000.0], index=[date(2026, 12, 1), date(2026, 12, 15)])
    m = PI.index_metrics(short, 0.053, TH)
    assert m["status"] == "Insufficient data" and m["indicative_only"] is True
    year = pd.Series([100000.0, 105000.0, 108000.0], index=[date(2025, 12, 1), date(2026, 6, 1), date(2026, 12, 1)])
    m = PI.index_metrics(year, 0.053, TH)
    assert m["status"] == "OK" and m["indicative_only"] is False and m["cagr"] == pytest.approx(0.08)


# ------------------------------------------------------------------------------------------- peers
def test_peers_are_seeded_once_and_staff_edits_are_kept(db):
    PE.ensure_seed()
    assert ScPeer.objects.filter(peer_id="thetarules_iron_condor", cagr=0.108).exists()
    assert ScPeer.objects.get(peer_id="crisil_aif_cat3").cagr == pytest.approx(0.127)
    PE.update_peer({"peer_id": "thetarules_iron_condor", "cagr": 0.11, "checked_on": "2026-12-20"}, actor="desk")
    PE.ensure_seed()
    p = ScPeer.objects.get(peer_id="thetarules_iron_condor")
    assert p.cagr == pytest.approx(0.11) and p.updated_by == "desk" and p.checked_on == date(2026, 12, 20)


def test_peer_edit_refuses_unknown_fields_and_implausible_values(db):
    PE.ensure_seed()
    with pytest.raises(ValueError, match="Unknown"):
        PE.update_peer({"peer_id": "crisil_aif_cat3", "colour": "red"}, actor="desk")
    with pytest.raises(ValueError, match="max_dd"):
        PE.update_peer({"peer_id": "crisil_aif_cat3", "max_dd": 0.2}, actor="desk")       # a drawdown is never positive
    with pytest.raises(ValueError, match="win_rate"):
        PE.update_peer({"peer_id": "quantsapp_ic_2pct_otm", "win_rate": 85}, actor="desk")  # 85, not 0.85


def test_a_peer_is_stale_once_its_review_interval_has_passed(db):
    PE.ensure_seed()
    p = PE.as_dict(ScPeer.objects.get(peer_id="thetarules_iron_condor"))
    assert PE.is_stale(p, date.fromisoformat(p["checked_on"]))  is False
    assert PE.is_stale(p, date.fromisoformat(p["checked_on"]) + pd.Timedelta(days=p["review_days"] + 1).to_pytimedelta())


def _peer(**k):
    base = {"peer_id": "x", "enabled": True, "provider": "ThetaRules", "name": "x", "structure": "iron_condor",
            "underlying": "NIFTY", "data_kind": "backtest", "cagr": None, "max_dd": None, "calmar": None,
            "ytd_return": None, "ytd_year": None, "pnl_inr": None, "pnl_inr_after_costs": None, "period_start": None,
            "period_end": None, "lots": None, "holding": None, "expiry_cycle": None, "stale": False}
    return {**base, **k}


def test_peer_block_compares_the_same_structure_only():
    peers = [_peer(peer_id="tr_ic", cagr=0.108, max_dd=-0.144, ytd_return=0.104, ytd_year=2026),
             _peer(peer_id="tr_fly", structure="iron_butterfly", cagr=-0.044, max_dd=-0.345),
             _peer(peer_id="crisil", provider="CRISIL", structure="aggregate", data_kind="aggregate", cagr=0.127),
             _peer(peer_id="live1", provider="(any)", data_kind="live", cagr=0.05),
             _peer(peer_id="live2", provider="(any)", data_kind="live", cagr=0.20)]
    ours = {"cagr": 0.12, "max_drawdown": -0.06, "calmar": 2.0, "ytd": 0.08, "ytd_partial": False,
            "pnl_per_year": None, "lots": None}
    out = C.peer_block("iron_condor", "NIFTY", ours, peers, date(2026, 12, 16))
    assert out["thetarules"]["peer_id"] == "tr_ic" and out["thetarules"]["cagr_gap"] == pytest.approx(0.012)
    assert out["thetarules"]["calmar_gap"] == pytest.approx(2.0 - 0.108 / 0.144)
    assert out["thetarules"]["ytd_gap"] == pytest.approx(0.08 - 0.104)
    assert out["crisil_cat3"]["gap"] == pytest.approx(0.12 - 0.127)
    assert out["live_peers"] == {"count": 2, "median_cagr": pytest.approx(0.125), "percentile": 0.5}
    assert out["published_backtests"]["percentile"] == 1.0                     # backtests ranked apart from live
    assert C.peer_block("iron_condor", "BANKNIFTY", ours, peers, date(2026, 12, 16))["thetarules"] is None
    assert C.peer_block("multi", "NIFTY", ours, peers, date(2026, 12, 16))["thetarules"]["peer_id"] == "tr_ic"


def test_quantsapp_is_compared_per_lot_and_year_only_when_the_lots_are_known():
    qs = [_peer(peer_id="q1", provider="Quantsapp", pnl_inr=26215, pnl_inr_after_costs=14223, holding="Positional",
                period_start="2025-10-01", period_end="2026-09-30", lots=1),
          _peer(peer_id="q2", provider="Quantsapp", pnl_inr=-19200, holding="Intraday",
                period_start="2025-10-01", period_end="2026-09-30", lots=1)]
    ours = {"cagr": 0.12, "max_drawdown": -0.06, "calmar": 2.0, "ytd": None, "ytd_partial": True,
            "pnl_per_year": 30000.0, "lots": None}
    out = C.peer_block("iron_condor", "NIFTY", ours, qs, date(2026, 12, 16))
    assert out["quantsapp"]["median_per_lot_year"] == pytest.approx(14223 * 365 / 365)
    assert out["quantsapp"]["ours_per_lot_year"] is None and out["quantsapp"]["gap"] is None   # lots unknown
    out = C.peer_block("iron_condor", "NIFTY", {**ours, "lots": 2.0}, qs, date(2026, 12, 16))
    assert out["quantsapp"]["ours_per_lot_year"] == pytest.approx(15000.0)
    assert out["quantsapp"]["gap"] == pytest.approx(15000.0 - 14223.0)
    assert out["quantsapp"]["basis"] == "after costs" and out["quantsapp"]["count"] == 1        # intraday left out


def test_lots_per_position_from_the_strategys_own_fills():
    from decimal import Decimal

    def ev(t, iid, q):
        return {"time": datetime(2026, 11, 16, 10, t), "instrument_id": iid, "quantity": Decimal(q)}
    events = [ev(0, 1, -130), ev(1, 2, 130), ev(5, 1, 130), ev(6, 2, -130),        # 2 lots
              ev(10, 1, -65), ev(11, 2, 65), ev(15, 1, 65), ev(16, 2, -65)]          # 1 lot
    assert C.lots_per_position(events, 65) == pytest.approx(1.5)
    assert C.lots_per_position(events, None) is None and C.lots_per_position([], 65) is None


def test_ytd_uses_the_last_close_of_last_year_or_says_partial():
    nav = pd.Series([100.0, 110.0, 121.0], index=[date(2025, 12, 30), date(2025, 12, 31), date(2026, 6, 1)])
    assert C.ytd(nav, date(2026, 6, 1)) == (pytest.approx(0.1), False)
    assert C.ytd(nav.iloc[2:], date(2026, 6, 1)) == (pytest.approx(0.0), True)


# ------------------------------------------------------------------------------------------- report and API
def _scored(legacy, monkeypatch):
    inst, _ = legacy
    inst.extra["underlying"] = "NIFTY"
    monkeypatch.setattr(I, "all_instances", lambda: [inst])
    I.set_capital(inst.key, 500000, date(2026, 11, 2), "tester", "INR")
    cal = Calendar()
    days = cal.trading_days(date(2026, 11, 16), date(2026, 11, 25))
    for i, d in enumerate(days):
        _snap(inst.key, d, -72.0 + 150 * i)
    for i, d in enumerate([cal.previous_trading_day(days[0])] + days):
        ScBenchmarkClose.objects.create(symbol="NIFTY50", date=d, close=26000.0 + 20 * i, source="test")
    S.run(as_of=date(2026, 11, 25), trigger="test")
    return inst, [cal.previous_trading_day(days[0])] + days


def _strip_new(rep):
    rep = json.loads(json.dumps(rep, default=str))
    for k in ("risk", "vs_index", "vs_peers", "structure", "underlying"):
        rep.pop(k, None)
    for k in ("nifty_tri_start", "nifty_tri_end", "nifty_tri_return", "nifty_tri_cagr", "cagr_difference_tri"):
        (rep.get("since_inception") or {}).pop(k, None)
    return rep


def test_existing_report_fields_do_not_change(legacy, monkeypatch):
    inst, days = _scored(legacy, monkeypatch)
    r = ScResult.objects.get(instance_key=inst.key)
    before = _strip_new(SB.instance_report(r, inst, full=True))
    PE.ensure_seed()
    for i, d in enumerate(days):
        ScBenchmarkClose.objects.create(symbol=P.TRI_SYMBOL, date=d, close=38000.0 + 30 * i, source="test")
        ScPassiveIndexDay.objects.create(key="iron_condor", date=d, equity=100000.0 + 50 * i, capital=100000.0)
    rep = SB.instance_report(r, inst, full=True)
    assert _strip_new(rep) == before
    assert rep["structure"] == "iron_condor" and rep["underlying"] == "NIFTY"
    assert rep["risk"]["calmar"]["status"] == r.measures["calmar"]["status"]
    si = rep["since_inception"]
    i0, i1 = days.index(si["start"]), days.index(si["end"])                  # the same dates as the price figures
    assert si["nifty_tri_return"] == pytest.approx((38000 + 30 * i1) / (38000 + 30 * i0) - 1)
    assert rep["vs_index"]["index_key"] == "iron_condor" and rep["vs_index"]["index_return"] is not None
    assert rep["vs_peers"]["thetarules"]["peer_id"] == "thetarules_iron_condor"


def test_nifty50_instrument_is_the_nifty_underlying():
    """Deployed NIFTY strategies trade the instrument `NIFTY50`; NSE's F&O files and the peer table call it NIFTY."""
    def inst(symbol):
        return I.Instance(key="legacy:26", name="RPS", kind="Iron Condor", source="LEGACY", modes=["PAPER"],
                          currency="INR", obj=SimpleNamespace(instrument=SimpleNamespace(symbol=symbol)))
    assert SB.underlying_of(inst("NIFTY50")) == "NIFTY"
    assert SB.underlying_of(inst("NIFTY 50")) == "NIFTY"
    assert SB.underlying_of(inst("NIFTY")) == "NIFTY"
    assert SB.underlying_of(inst("BANKNIFTY")) == "BANKNIFTY"


def test_a_nifty50_strategy_gets_its_passive_index_and_peers(legacy, monkeypatch):
    inst, days = _scored(legacy, monkeypatch)
    inst.extra.pop("underlying")
    inst.obj = SimpleNamespace(instrument=SimpleNamespace(symbol="NIFTY50"))
    PE.ensure_seed()
    for i, d in enumerate(days):
        ScPassiveIndexDay.objects.create(key="iron_condor", date=d, equity=100000.0 + 50 * i, capital=100000.0)
    rep = SB.instance_report(ScResult.objects.get(instance_key=inst.key), inst)
    assert rep["underlying"] == "NIFTY"
    assert rep["vs_index"]["index_key"] == "iron_condor" and rep["vs_index"]["note"] is None
    assert rep["vs_index"]["index_return"] is not None
    assert rep["vs_peers"]["thetarules"]["peer_id"] == "thetarules_iron_condor"


def test_peer_gaps_carry_the_strategys_cagr_status(legacy, monkeypatch):
    """A CAGR annualised from a few days is not comparable with a peer's multi-year figure: say so, as vs_index does."""
    inst, _days = _scored(legacy, monkeypatch)
    PE.ensure_seed()
    r = ScResult.objects.get(instance_key=inst.key)
    rep = SB.instance_report(r, inst)
    assert rep["since_inception"]["days"] < 90
    assert rep["vs_peers"]["cagr_status"] == "Insufficient data" and rep["vs_peers"]["indicative_only"] is True
    st = {**I.get_settings(), "min_days_any": 1, "min_days_cagr": 5}
    rep = SB.instance_report(r, inst, st=st)
    assert rep["vs_peers"]["cagr_status"] == "OK" and rep["vs_peers"]["indicative_only"] is False


def test_api_summary_carries_benchmarks_and_peers(legacy, client, monkeypatch):
    _scored(legacy, monkeypatch)
    j = client.get(API + "summary/", {"mode": "PAPER"}).json()["data"]
    assert {p["peer_id"] for p in j["peers"]} >= {"thetarules_iron_condor", "crisil_aif_cat3"}
    assert all("stale" in p for p in j["peers"])
    assert [b["key"] for b in j["benchmarks"]["indices"]] == list(PI.STRUCTURES) + ["mix"]
    rep = j["rows"][0]["report"]
    assert {"risk", "vs_index", "vs_peers"} <= set(rep)


def test_api_peers_tri_and_index_endpoints(db, client, monkeypatch):
    assert client.get(API + "peers/").json()["data"]["peers"]
    body = json.dumps({"peer_id": "crisil_aif_cat3", "cagr": 0.13})
    assert client.post(API + "peers/", data=body, content_type="application/json").status_code == 400   # no key
    r = client.post(API + "peers/", data=body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="p1")
    assert r.status_code == 200 and ScPeer.objects.get(peer_id="crisil_aif_cat3").cagr == pytest.approx(0.13)
    bad = json.dumps({"peer_id": "crisil_aif_cat3", "max_dd": 0.5})
    assert client.post(API + "peers/", data=bad, content_type="application/json",
                       HTTP_IDEMPOTENCY_KEY="p2").json()["error"]["code"] == "INVALID_PEER"
    ScBenchmarkClose.objects.create(symbol="NIFTY50", date=date(2026, 11, 16), close=26000.0, source="test")
    r = client.post(API + "tri/", data=json.dumps({"csv": "Date,Total Returns Index\n16 Nov 2026,38120.55\n"}),
                    content_type="application/json", HTTP_IDEMPOTENCY_KEY="t1")
    assert r.status_code == 200 and r.json()["data"]["stored"] == 1
    j = client.get(API + "indices/").json()["data"]
    assert [x["key"] for x in j["indices"]] == list(PI.STRUCTURES) + ["mix"] and "chain" in j
    queued = []
    monkeypatch.setattr("apps.scorecard.tasks.passive_index_sync.apply_async",
                        lambda **k: queued.append(k) or type("R", (), {"id": "t9"})())
    r = client.post(API + "indices/sync/", data="{}", content_type="application/json", HTTP_IDEMPOTENCY_KEY="s9")
    assert r.status_code == 202 and len(queued) == 1


def test_beat_schedules_the_passive_index_sync(settings):
    beat = settings.CELERY_BEAT_SCHEDULE["scorecard-passive-index-sync"]
    assert beat["task"] == "apps.scorecard.tasks.passive_index_sync" and beat["schedule"] == 1800.0
