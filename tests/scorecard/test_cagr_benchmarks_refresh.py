"""The rest of the benchmark notebook on the Weekly CAGR page (plan Phase 8, docs/scorecard/WEEKLY_CAGR_ALPHA.md 8.6-8.9).

Daily refresh of the published peers (ThetaRules, Quantsapp, CRISIL) with the notebook's parsers, safeguards and value
history; peer series recomputed with the Scorecard formulas; NIFTY 50 price and TRI benchmark rows; NIFTY TRI from
niftyindices.com; NSE's daily index file as a fallback for missing NIFTY closes; the CAGR rating in the risk block.
The ThetaRules fixture is the real page of 17 Dec 2026; the others are the notebook's saved copies of the real pages.
"""
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from apps.scorecard import benchmark as SB
from apps.scorecard import passive as P
from apps.scorecard import peer_refresh as R
from apps.scorecard import peers as PE
from apps.scorecard.core import compare as C
from apps.scorecard.core import metrics as M
from apps.scorecard.core import peer_scrape as PS
from apps.scorecard.models import (ScBenchmarkClose, ScBenchmarkRefresh, ScPeer, ScPeerHistory, ScPeerSeries)
from apps.scorecard.recorder import IST

from .test_cagr_benchmarks import TH, _scored
from .test_recording_and_runs import _snap, legacy  # noqa: F401  (fixture)

PAGES = Path(__file__).parent / "fixtures" / "peers"
API = "/api/v1/scorecard/benchmark/"
QS = "https://www.quantsapp.com/backtesting/strategies/"
NOW = datetime(2026, 12, 17, 16, 30, tzinfo=IST)


def _page(name):
    return (PAGES / name).read_text(encoding="utf-8")


class _Resp:
    def __init__(self, status, text="", content=None, headers=None):
        self.status_code, self.text = status, text
        self.content = content if content is not None else text.encode("utf-8")
        self.headers = headers or {"content-type": "text/html; charset=utf-8"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return json.loads(self.text)


def _site(overrides=None, calls=None):
    """The three sites as they were on 16-17 Dec 2026; robots.txt allows everything."""
    pages = {R.THETARULES_URL: _page("thetarules_in_strategies_20261217.html"),
             R.QUANTSAPP_LISTING_URL: _page("quantsapp_listing.html"),
             R.CRISIL_URL: _page("crisil.html"),
             QS + "weekly-iron-condor-pct-otm-tp-sl-credit-multiple": _page("quantsapp_ic_2pct.html"),
             QS + "weekly-iron-condor-2dte-350pt-shorts-move-untested": _page("quantsapp_2dte_untested.html")}
    pages.update(overrides or {})

    def get(url, headers=None, timeout=None):
        if calls is not None:
            calls.append((url, dict(headers or {})))
        if url.endswith("/robots.txt"):
            return _Resp(200, "User-agent: *\nAllow: /\n")
        v = pages.get(url)
        if v is None and url.startswith(QS):                   # every other Quantsapp backtest page: same layout
            v = pages[QS + "weekly-iron-condor-pct-otm-tp-sl-credit-multiple"]
        if isinstance(v, _Resp):
            return v
        return _Resp(404, "not found") if v is None else _Resp(200, v)
    return get


@pytest.fixture
def site(monkeypatch):
    calls = []
    monkeypatch.setattr(R, "_http_get", _site(calls=calls))
    monkeypatch.setattr(R, "_sleep", lambda s: None)
    monkeypatch.setattr(R, "_post_alert", lambda url, msg: calls.append(("ALERT", msg)))
    monkeypatch.setattr(R, "_http_post", lambda url, data=None, headers=None, timeout=None:
                        _Resp(200, json.dumps({"d": "[]"}), headers={"content-type": "application/json"}))
    return calls


# ------------------------------------------------------------------------------------------- parsers (real pages)
def test_thetarules_parser_on_the_real_page():
    rows = {r["name"]: r for r in PS.parse_thetarules(_page("thetarules_in_strategies_20261217.html"))}
    ic = rows["Iron condor"]
    assert (ic["cagr"], ic["max_dd"], ic["ytd_year"], ic["ytd_return"], ic["worst_year"]) == (0.108, -0.144, 2026, 0.104, -0.044)
    # The notebook seeded "worst year -10.7%" for the iron butterfly: that is its 2026 YTD; the worst full year is -8.8%
    ib = rows["Iron butterfly"]
    assert ib["ytd_return"] == -0.107 and ib["worst_year"] == -0.088
    assert set(rows) == {"Index only", "Short strangle", "Iron condor", "Bull put spread", "Bear call spread",
                         "Short straddle → iron fly", "Iron butterfly"}


def test_quantsapp_crisil_and_listing_parsers():
    q = PS.parse_quantsapp(_page("quantsapp_ic_2pct.html"))
    assert (q["trades"], q["pnl_inr"], q["pnl_inr_after_costs"], q["max_dd_inr"], q["holding"]) == (53, 26215, 14223, -6669, "Positional")
    assert q["win_rate"] == 0.85 and q["profit_factor"] == 2.28 and q["period_start"] == "2025-10-01"
    q2 = PS.parse_quantsapp(_page("quantsapp_2dte_untested.html"))
    assert q2["pnl_inr"] == 2010 and q2["pnl_inr_after_costs"] == -21156 and q2["expiry_cycle"] == "weekly"
    cases = {"backtested Oct 2025 to Sep 2026: ₹26,215 before costs, ₹14,223 after costs.": 14223,
             "₹2,010 before costs, ₹21,156 loss after, Oct 2025–Sep 2026.": -21156,
             "it made ₹2,010 before costs but lost ₹21,156 after ₹20 per order": -21156,
             "held to expiry day: ₹19,152 loss before costs, ₹29,648 after, Oct 2025–Sep 2026.": -29648,
             "only 2 trades, −₹3,172 before costs, −₹3,116 after.": -3116,
             "it lost ₹9,066 before costs and ₹32,969 after ₹20 per order": -32969}
    for txt, want in cases.items():
        assert PS.parse_after_costs(txt) == want, txt
    d = {x["slug"]: x for x in PS.discover_quantsapp(_page("quantsapp_listing.html"))}
    assert d["regime-scored-intraday-iron-fly"]["structure"] == "iron_butterfly"
    assert d["expiry-day-midday-otm-call-credit-spread"]["structure"] == "call_credit_spread"
    assert not d["monthly-iron-condor-vix-sqrt12-bounds"]["enabled"] and "rsi2-pullback" not in d
    c = PS.parse_crisil(_page("crisil.html"))
    assert c["10y"] == 0.127 and c["1y"] == -0.037 and c["as_of"] == "2025-09-30"
    with pytest.raises(ValueError):
        PS.parse_thetarules("<html>new layout</html>")


# ------------------------------------------------------------------------------------------- daily refresh
def test_refresh_updates_the_published_figures_and_keeps_a_history(db, site):
    out = R.refresh(now=NOW, trigger="test")
    assert out["status"] == "OK", out
    ib = ScPeer.objects.get(peer_id="thetarules_iron_butterfly")
    assert ib.worst_year == pytest.approx(-0.088) and ib.ytd_return == pytest.approx(-0.107) and ib.ytd_year == 2026
    assert ib.scrape_status == "ok" and ib.checked_on == date(2026, 12, 17) and ib.last_changed == date(2026, 12, 17)
    assert json.loads(json.dumps(ib.yearly_returns))["2026 YTD"] == pytest.approx(-0.107)
    qs = ScPeer.objects.get(peer_id="quantsapp_ic_2pct_otm")
    assert (qs.pnl_inr, qs.pnl_inr_after_costs, qs.trades, qs.holding) == (26215, 14223, 53, "Positional")
    assert ScPeer.objects.get(peer_id="crisil_aif_cat3").cagr == pytest.approx(0.127)
    # New Quantsapp backtests in the listing are added on their own; monthly ones disabled
    new = ScPeer.objects.get(source_url=QS + "regime-scored-intraday-iron-fly")
    assert new.structure == "iron_butterfly" and new.fetch == "scrape" and new.enabled
    assert not ScPeer.objects.get(source_url=QS + "monthly-iron-condor-vix-sqrt12-bounds").enabled
    h = ScPeerHistory.objects.filter(peer_id="thetarules_iron_condor", field="cagr")
    assert h.count() == 1 and h[0].value == pytest.approx(0.108) and h[0].checked == date(2026, 12, 17)
    run = ScBenchmarkRefresh.objects.get()
    assert run.status == "OK" and run.trigger == "test" and run.finished_at is not None
    # Honest user agent on every request, robots.txt read once per site
    ua = {c[1].get("User-Agent") for c in site if c[0] != "ALERT"}
    assert ua == {R.USER_AGENT} and "Mozilla" not in R.USER_AGENT
    assert sum(1 for c in site if c[0] == "https://thetarules.com/robots.txt") == 1
    assert not [c for c in site if c[0] == "ALERT"]


def test_a_failed_read_keeps_the_last_good_value_marks_the_row_and_alerts(db, monkeypatch, site):
    PE.ensure_seed()
    monkeypatch.setattr(R, "_http_get", _site({R.THETARULES_URL: _Resp(503, "busy")}, calls=site))
    monkeypatch.setattr(R, "alert_webhook", lambda: "https://hooks.example/x")
    out = R.refresh(now=NOW, trigger="test")
    assert out["status"] == "PARTIAL"
    ic = ScPeer.objects.get(peer_id="thetarules_iron_condor")
    assert ic.cagr == pytest.approx(0.108) and ic.scrape_status.startswith("failed")
    row = next(p for p in PE.peer_rows(date(2026, 12, 17)) if p["peer_id"] == "thetarules_iron_condor")
    assert row["stale"] is True                                           # a failed read is stale at once
    alerts = [c[1] for c in site if c[0] == "ALERT"]
    assert len(alerts) == 1 and "thetarules_iron_condor" in alerts[0]


def test_an_implausible_value_is_refused_and_the_old_one_kept(db, monkeypatch, site):
    PE.ensure_seed()
    page = _page("crisil.html").replace("12.7", "1270.0")                     # 1270% a year: a parse or layout error
    monkeypatch.setattr(R, "_http_get", _site({R.CRISIL_URL: page}, calls=site))
    R.refresh(now=NOW, trigger="test")
    p = ScPeer.objects.get(peer_id="crisil_aif_cat3")
    assert p.cagr == pytest.approx(0.127) and p.scrape_status == "partial"


def test_robots_txt_that_disallows_a_page_is_honoured(db, monkeypatch, site):
    PE.ensure_seed()
    base = _site(calls=site)

    def get(url, headers=None, timeout=None):
        if url == "https://thetarules.com/robots.txt":
            return _Resp(200, "User-agent: *\nDisallow: /in/\n")
        return base(url, headers, timeout)
    monkeypatch.setattr(R, "_http_get", get)
    R.refresh(now=NOW, trigger="test")
    assert R.THETARULES_URL not in [c[0] for c in site]
    assert "robots.txt" in ScPeer.objects.get(peer_id="thetarules_iron_condor").scrape_status


def test_scraped_rows_go_stale_after_three_days_without_a_read(db, site):
    R.refresh(now=NOW, trigger="test")
    p = PE.as_dict(ScPeer.objects.get(peer_id="thetarules_iron_condor"))
    assert PE.is_stale(p, date(2026, 12, 20)) is False and PE.is_stale(p, date(2026, 12, 21)) is True
    manual = PE.as_dict(ScPeer.objects.get(peer_id="nifty_aif_cat3_long_short"))
    assert manual["fetch"] == "manual"


def test_refresh_runs_once_a_day_after_1610_ist(db, site):
    assert R.due(datetime(2026, 12, 17, 16, 5, tzinfo=IST)) is False
    assert R.due(NOW) is True
    R.refresh(now=NOW, trigger="scheduled")
    assert R.due(NOW + timedelta(hours=2)) is False
    assert R.due(datetime(2026, 12, 19, 16, 30, tzinfo=IST)) is True      # Saturday too: pages change any day


def test_staff_edits_are_recorded_in_the_history(db):
    PE.ensure_seed()
    PE.update_peer({"peer_id": "crisil_aif_cat3", "cagr": 0.13}, actor="desk")
    h = ScPeerHistory.objects.get(peer_id="crisil_aif_cat3", field="cagr")
    assert h.value == pytest.approx(0.13) and h.source == "staff"


# ------------------------------------------------------------------------------------------- peer series
def _weekly_closes(n=60, start="2025-10-03"):
    idx = pd.date_range(start, periods=n, freq="W-FRI")
    return pd.Series([25000.0 * (1.002 ** i) * (1 + 0.01 * ((-1) ** i)) for i in range(n)], idx)


def test_a_peer_series_is_scored_with_the_scorecard_formulas(db):
    PE.ensure_seed()
    nifty = _weekly_closes()
    for d, v in nifty.items():
        ScBenchmarkClose.objects.create(symbol="NIFTY50", date=d.date(), close=v, source="test")
    rets = [0.004 + 0.5 * (nifty.iloc[i] / nifty.iloc[i - 1] - 1) for i in range(1, len(nifty))]
    csv = "date,ret\n" + "\n".join(f"{d.date()},{r}" for d, r in zip(nifty.index[1:], rets))
    out = R.import_series("parrva_template", csv, source="test")
    assert out["stored"] == len(rets) and ScPeerSeries.objects.count() == len(rets)
    row = next(p for p in PE.peer_rows(date(2026, 12, 17)) if p["peer_id"] == "parrva_template")
    assert row["metrics_source"] == "recomputed from series" and row["series_periods"] == 52
    nav = pd.Series([1.0] + list(pd.Series(rets).add(1).cumprod()),
                    index=[nifty.index[0]] + list(nifty.index[1:]))
    assert row["cagr"] == pytest.approx(M.m_cagr(nav))
    assert row["max_dd"] == pytest.approx(M.m_drawdown(nav)["max_drawdown"])
    assert row["beta"] == pytest.approx(0.5, abs=1e-6)                       # built as 0.5 x NIFTY + a constant
    rf_w = (1 + 0.053) ** (1 / 52) - 1
    assert row["alpha_annual"] == pytest.approx((0.004 - rf_w * 0.5) * 52, rel=1e-6)   # alpha x periods (Scorecard rule)
    with pytest.raises(ValueError):
        R.import_series("parrva_template", "date,price\n2026-01-02,1\n", source="test")


def test_a_peer_feed_url_is_read_on_the_daily_refresh(db, monkeypatch, site):
    PE.ensure_seed()
    PE.update_peer({"peer_id": "parrva_template", "enabled": True, "fetch": "csv_url",
                    "fetch_url": "https://docs.example/feed.csv"}, actor="desk")
    feed = "date,nav\n2026-11-06,100\n2026-11-13,101\n2026-11-20,100.5\n"
    monkeypatch.setattr(R, "_http_get", _site({"https://docs.example/feed.csv": feed}, calls=site))
    R.refresh(now=NOW, trigger="test")
    assert ScPeerSeries.objects.filter(peer_id="parrva_template").count() == 3
    assert ScPeer.objects.get(peer_id="parrva_template").scrape_status == "ok"


def test_peer_rows_carry_the_notebooks_derived_figures(db):
    rows = {p["peer_id"]: p for p in PE.peer_rows(date(2026, 12, 17))}
    tr = rows["thetarules_iron_condor"]
    assert tr["calmar_calc"] == pytest.approx(0.108 / 0.144) and tr["metrics_source"] == "as reported"
    q = rows["quantsapp_ic_2pct_otm"]
    assert q["pnl_basis"] == "after costs"
    assert q["pnl_inr_per_lot_year"] == pytest.approx(14223 * 365 / 365)      # 1 Oct 2025 - 30 Sep 2026 = 365 days
    assert rows["quantsapp_ic_maxpain"]["pnl_basis"] == "before costs"


# ------------------------------------------------------------------------------------------- NIFTY rows, TRI, NSE file
def test_market_rows_score_nifty_price_and_tri_over_their_stored_history(db):
    days = pd.bdate_range("2025-12-01", periods=300)
    for i, d in enumerate(days):
        ScBenchmarkClose.objects.create(symbol="NIFTY50", date=d.date(), close=25000 + 3 * i, source="t")
        ScBenchmarkClose.objects.create(symbol="NIFTY50_TRI", date=d.date(), close=38000 + 5 * i, source="t")
    rows = {r["key"]: r for r in P.market_rows(0.053)}
    assert set(rows) == {"NIFTY50", "NIFTY50_TRI"}
    eq = pd.Series([25000.0 + 3 * i for i in range(300)], days)
    assert rows["NIFTY50"]["cagr"] == pytest.approx(M.m_cagr(eq))
    assert rows["NIFTY50"]["label"] == "NIFTY 50 (price)" and rows["NIFTY50_TRI"]["label"] == "NIFTY 50 TRI"
    assert rows["NIFTY50"]["status"] == "OK"


def test_tri_is_fetched_from_niftyindices_and_validated_like_the_import(db, monkeypatch):
    ScBenchmarkClose.objects.create(symbol="NIFTY50", date=date(2026, 12, 15), close=25800.0, source="t")
    reply = {"d": json.dumps([{"Date": "15 Dec 2026", "TotalReturnsIndex": "38,950.10", "NetTotalReturnsIndex": "37000"},
                              {"Date": "16 Dec 2026", "TotalReturnsIndex": "39,001.40", "NetTotalReturnsIndex": "37050"},
                              {"Date": "12 Dec 2026", "TotalReturnsIndex": "900", "NetTotalReturnsIndex": "800"}])}
    sent = []

    def post(url, data=None, headers=None, timeout=None):
        sent.append((url, json.loads(data), headers))
        return _Resp(200, json.dumps(reply), headers={"content-type": "application/json"})
    monkeypatch.setattr(R, "_http_post", post)
    monkeypatch.setattr(R, "_sleep", lambda s: None)
    out = R.fetch_tri(date(2026, 12, 12), date(2026, 12, 16))
    assert out["stored"] == 2 and len(out["rejected"]) == 1
    assert ScBenchmarkClose.objects.get(symbol="NIFTY50_TRI", date=date(2026, 12, 15)).close == pytest.approx(38950.10)
    assert sent[0][0].endswith("getTotalReturnIndexString") and "Mozilla" not in sent[0][2]["User-Agent"]
    cinfo = json.loads(sent[0][1]["cinfo"])
    assert cinfo["name"] == "NIFTY 50" and cinfo["startDate"] == "12-Dec-2026" and cinfo["endDate"] == "16-Dec-2026"


def test_the_daily_refresh_leaves_niftyindices_alone_until_staff_turn_the_tri_fetch_on(db, monkeypatch, site):
    """Its live answer is not yet checked, so the TRI keeps coming from the file import until staff turn it on."""
    from apps.scorecard import instances as I
    posted = []
    monkeypatch.setattr(R, "_http_post", lambda url, *a, **kw: posted.append(url) or _Resp(200, '{"d":"[]"}'))
    assert I.refresh_settings()["tri_fetch"] is False
    assert "tri" not in R.refresh(now=NOW, trigger="test") and posted == []
    I.set_setting("peer_refresh", {**I.refresh_settings(), "tri_fetch": True}, actor="tester")
    R.refresh(now=NOW + timedelta(days=1), trigger="test")
    assert posted and posted[0].endswith("getTotalReturnIndexString")


def test_nse_daily_file_fills_a_close_no_broker_session_gave(db, settings, monkeypatch):
    settings.SCORECARD_NSE_CLOSE_FALLBACK = True
    from apps.scorecard import calendar_service as CS
    monkeypatch.setattr(CS.Calendar, "is_trading_day", lambda self, d: d.weekday() < 5)
    files = {"16122026": "Index Name,Index Date,Closing Index Value\nNifty 50,16-12-2026,25666.70\nNifty Bank,16-12-2026,59000\n"}
    asked = []

    def get(url, headers=None, timeout=None):
        asked.append((url, headers))
        key = url.rsplit("_", 1)[-1].split(".")[0]
        return _Resp(200, files[key]) if key in files else _Resp(404, "")
    monkeypatch.setattr(SB, "_nse_get", get)
    out = SB._sync(datetime(2026, 12, 17, 10, 0), sessions=[])
    assert ScBenchmarkClose.objects.get(symbol="NIFTY50", date=date(2026, 12, 16)).close == pytest.approx(25666.70)
    assert out["stored"] == 1 and "NSE" in out["source"]
    assert all("Mozilla" not in h["User-Agent"] for _u, h in asked)


# ------------------------------------------------------------------------------------------- report and API
def test_risk_block_carries_the_cagr_rating_and_absolute_return():
    idx = pd.bdate_range("2026-01-05", periods=8)
    nav = pd.Series([200000, 206000, 212000, 203000, 196100, 201000, 209000, 214000], idx, dtype=float)
    measures, _dd, _ts = M.measures(nav, nav.pct_change().dropna(), M.weekly_returns(nav), M.finish([]), 1, 0.053,
                                    {**TH, "min_trades": 20})
    risk = C.risk_block(measures, [], TH)
    for k in ("cagr", "absolute_return"):
        assert risk[k] == {f: measures[k].get(f) for f in ("value", "status", "rating")}


def test_api_summary_carries_market_rows_context_and_the_last_refresh(legacy, client, monkeypatch):
    _scored(legacy, monkeypatch)
    j = client.get(API + "summary/", {"mode": "PAPER"}).json()["data"]
    assert [m["key"] for m in j["benchmarks"]["market"]] == ["NIFTY50", "NIFTY50_TRI"]
    assert j["context"]["sebi_fy26_individual_fo_loss_share"] == pytest.approx(0.877)
    assert "peer_refresh" in j and all("metrics_source" in p for p in j["peers"])


def test_api_refresh_history_and_series_endpoints(db, client, monkeypatch):
    PE.ensure_seed()
    queued = []
    monkeypatch.setattr("apps.scorecard.tasks.benchmark_refresh.apply_async",
                        lambda **k: queued.append(k) or type("T", (), {"id": "r1"})())
    r = client.post(API + "peers/refresh/", data="{}", content_type="application/json", HTTP_IDEMPOTENCY_KEY="r1")
    assert r.status_code == 202 and len(queued) == 1
    PE.update_peer({"peer_id": "crisil_aif_cat3", "cagr": 0.13}, actor="desk")
    h = client.get(API + "peers/history/", {"peer_id": "crisil_aif_cat3"}).json()["data"]["history"]
    assert h[0]["field"] == "cagr" and h[0]["value"] == pytest.approx(0.13)
    body = json.dumps({"peer_id": "parrva_template", "csv": "date,nav\n2026-11-06,100\n2026-11-13,101\n"})
    r = client.post(API + "peers/series/", data=body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="s1")
    assert r.status_code == 200 and r.json()["data"]["stored"] == 2
    bad = json.dumps({"peer_id": "parrva_template", "csv": "date,x\n2026-11-06,1\n"})
    r = client.post(API + "peers/series/", data=bad, content_type="application/json", HTTP_IDEMPOTENCY_KEY="s2")
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_SERIES"
    s = client.get(API + "peers/series/", {"peer_id": "parrva_template"}).json()["data"]
    assert len(s["series"]) == 2


def test_beat_schedules_the_daily_benchmark_refresh(settings):
    beat = settings.CELERY_BEAT_SCHEDULE["scorecard-benchmark-refresh"]
    assert beat["task"] == "apps.scorecard.tasks.benchmark_refresh" and beat["kwargs"] == {"force": False}
