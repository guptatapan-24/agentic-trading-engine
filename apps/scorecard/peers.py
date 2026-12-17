"""Published peer figures for the Weekly CAGR page (docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8.4).

Rows with fetch = "scrape" are re-read from their source page once a day (peer_refresh.py, section 8.6); feeds
(csv_url / json_url) bring a peer's own series; staff can enter or correct any row (POST benchmark/peers/). The seed is
the benchmark notebook's registry as of 16 Dec 2026. Every row carries its source, as-of date and the day it was last
read; a manual row is STALE once `review_days` have passed, a fetched one when its last read failed or is older than
`peer_refresh.stale_days` (3). Every value read or entered is kept in sc_peer_history. Rows are never deleted by code;
staff disable a row instead, so a re-seed cannot bring back what they removed.
"""
from __future__ import annotations

from datetime import date

SEED_CHECKED = date(2026, 12, 16)
SEED_NOTE = "Entered from the benchmark notebook (16 Dec 2026), as reported; not re-checked by the server."

_TR = dict(provider="ThetaRules", kind="published NIFTY strategy backtest", underlying="NIFTY", data_kind="backtest",
           verification="third_party_backtest", review_days=30,
           source="thetarules.com/in, NIFTY backtest table ('a year' return since 2020, after charges, daily closes, default settings)",
           source_url="https://thetarules.com/in/", fetch="scrape", as_of=SEED_CHECKED, period_start=date(2020, 1, 1),
           capital_basis="not stated on the India page", net_of_costs="charges yes")
_QS = dict(provider="Quantsapp", kind="published NIFTY weekly backtest (strategy library)", underlying="NIFTY",
           data_kind="backtest", verification="third_party_backtest", review_days=365, source="Quantsapp backtesting library",
           fetch="scrape",
           as_of=SEED_CHECKED, period_start=date(2025, 10, 1), period_end=date(2026, 9, 30), lots=1, holding="Positional",
           expiry_cycle="weekly", capital_basis="1 lot per leg; margin not given",
           net_of_costs="after-cost figure = Rs 20 an order + bid-ask slippage; statutory charges excluded")

SEED = [
    dict(_TR, peer_id="thetarules_iron_condor", name="ThetaRules NIFTY Iron Condor", structure="iron_condor",
         cagr=0.108, max_dd=-0.144, worst_year=-0.044, notes="Worst year -4.4%."),
    dict(_TR, peer_id="thetarules_iron_butterfly", name="ThetaRules NIFTY Iron Butterfly", structure="iron_butterfly",
         cagr=-0.044, max_dd=-0.345, worst_year=-0.107, notes="Worst year -10.7%."),
    dict(_TR, peer_id="thetarules_bull_put", name="ThetaRules NIFTY Bull Put Spread", structure="put_credit_spread",
         cagr=0.026, max_dd=-0.514, worst_year=-0.233, notes="Worst year -23.3%."),
    dict(_TR, peer_id="thetarules_bear_call", name="ThetaRules NIFTY Bear Call Spread", structure="call_credit_spread",
         cagr=-0.038, max_dd=-0.585, worst_year=-0.265, notes="Worst year -26.5%."),
    dict(_TR, peer_id="thetarules_short_strangle", name="ThetaRules NIFTY Short Strangle", structure="short_strangle",
         cagr=0.059, max_dd=-0.058, worst_year=0.034, notes="Worst year +3.4%."),
    dict(_TR, peer_id="thetarules_straddle_fly", name="ThetaRules NIFTY Short Straddle to Iron Fly", structure="short_straddle",
         cagr=0.056, max_dd=-0.071, worst_year=0.020, notes="Worst year +2.0%."),
    dict(_TR, peer_id="thetarules_nifty_bh", name="ThetaRules NIFTY buy and hold (their reference)", structure="index",
         data_kind="index", cagr=0.114, max_dd=-0.384, notes="Their index row; the page's own NIFTY figures come from the stored closes."),
    dict(_QS, peer_id="quantsapp_ic_2pct_otm", name="Quantsapp weekly iron condor, 2% OTM, 150-pt wings, TP 50% / SL 1.5x",
         structure="iron_condor",
         source_url="https://www.quantsapp.com/backtesting/strategies/weekly-iron-condor-pct-otm-tp-sl-credit-multiple",
         pnl_inr=26215, pnl_inr_after_costs=14223, max_dd_inr=-6669, trades=53, win_rate=0.85, profit_factor=2.28,
         notes="Profit factor 1.62 after costs. Entry 09:20 on expiry day into next week."),
    dict(_QS, peer_id="quantsapp_ic_1p5sd", name="Quantsapp weekly iron condor, 1.5 SD, 3 DTE, 3x stop", structure="iron_condor",
         source_url="https://www.quantsapp.com/backtesting/strategies/nifty-weekly-iron-condor-1p5sd-3dte-3x-stop",
         pnl_inr=21695, pnl_inr_after_costs=12836, max_dd_inr=-25093, trades=50, win_rate=0.86, profit_factor=1.46,
         notes="Wings 2% of forward. Entry 15:25 three sessions before expiry."),
    dict(_QS, peer_id="quantsapp_ic_maxpain", name="Quantsapp max-pain-centred weekly iron condor", structure="iron_condor",
         source_url="https://www.quantsapp.com/backtesting/strategies/max-pain-centred-weekly-iron-condor",
         source="Quantsapp backtesting library (listing value)", pnl_inr=24900,
         notes="Listing headline, before costs; open the page for the after-cost P&L."),
    dict(_QS, peer_id="quantsapp_ic_2dte_time", name="Quantsapp time-based weekly iron condor, 2 DTE", structure="iron_condor",
         source_url="https://www.quantsapp.com/backtesting/strategies/time-based-weekly-iron-condor-2dte-1500-to-expiry-1515",
         source="Quantsapp backtesting library (listing value)", pnl_inr=-19200, notes="Listing headline, before costs."),
    dict(peer_id="crisil_aif_cat3", provider="CRISIL", name="CRISIL AIF Index - Cat III (INR), 10-year",
         kind="AIF industry index (asset-weighted)", structure="aggregate", underlying="Category III AIFs (all strategies)",
         data_kind="aggregate", verification="index_provider", review_days=200, fetch="scrape",
         source="CRISIL AIF benchmarks (values as on 30 Sep 2025)",
         source_url="https://intelligence.crisil.com/en/homepage/what-we-do/research/investment-research-product/investment-products-pms-aif-and-insurance/alternate-investment-funds-benchmarks.html",
         as_of=date(2025, 9, 30), period_start=date(2015, 9, 30), period_end=date(2025, 9, 30), cagr=0.127,
         net_of_costs="post-expense, pre-carry, pre-tax",
         notes="1y -3.7%, 2y 14.4%, 3y 15.7%, 5y 18.6%, 7y 14.4%, 10y 12.7%, since Jun 2013 14.6%. All Cat III funds, not options-only."),
    dict(peer_id="nifty_aif_cat3_long_short", enabled=False, provider="NSE Indices",
         name="Nifty AIF Benchmark: Cat III Long-Short Equity", kind="AIF industry benchmark", structure="aggregate",
         underlying="Indian equities and derivatives", data_kind="aggregate", verification="index_provider", review_days=200,
         source="NSE Indices Nifty AIF Benchmark Report (on request)",
         source_url="https://www.niftyindices.com/aif-benchmark-report", notes="Enter figures when the report arrives."),
    dict(peer_id="parrva_template", enabled=False, provider="(any)", name="PaRRVA-verified provider (template)",
         kind="IA / RA / algo provider", structure="iron_condor", underlying="NIFTY", data_kind="live",
         verification="parrva_verified", review_days=31, source="CARE Ratings PaRRVA (NSE data centre)",
         source_url="https://careparrva.com", notes="Live, verified numbers: the only kind that should outrank everything else."),
]

DATE_FIELDS = {"as_of", "checked_on", "period_start", "period_end", "last_changed"}
FLOAT_FIELDS = {"cagr", "max_dd", "sharpe", "calmar", "alpha_annual", "beta", "pnl_inr", "pnl_inr_after_costs", "max_dd_inr",
                "win_rate", "profit_factor", "lots", "ytd_return", "worst_year"}
INT_FIELDS = {"trades", "ytd_year", "review_days"}
TEXT_FIELDS = {"provider", "name", "kind", "structure", "underlying", "data_kind", "verification", "source", "source_url",
               "holding", "expiry_cycle", "capital_basis", "net_of_costs", "notes", "fetch", "fetch_url"}
EDITABLE = (DATE_FIELDS - {"last_changed"}) | FLOAT_FIELDS | INT_FIELDS | TEXT_FIELDS | {"enabled"}
DATA_KINDS = {"live", "paper", "backtest", "aggregate", "index"}
FETCH_KINDS = {"manual", "scrape", "csv_url", "json_url"}
#: figures the notebook keeps a daily history of (peer_history.csv)
HISTORY_FIELDS = ["cagr", "max_dd", "sharpe", "calmar", "alpha_annual", "beta", "pnl_inr", "pnl_inr_after_costs",
                  "max_dd_inr", "trades", "win_rate", "profit_factor", "ytd_return", "worst_year"]
#: the notebook's sanity ranges (`_plausible`): a value outside is refused, never stored
RANGES = {"cagr": (-0.9, 3.0), "max_dd": (-1.0, 0.0), "ytd_return": (-0.95, 5.0), "worst_year": (-1.0, 5.0),
          "win_rate": (0.0, 1.0), "profit_factor": (0.0, 50.0), "pnl_inr": (-5e6, 5e6), "pnl_inr_after_costs": (-5e6, 5e6),
          "max_dd_inr": (-5e6, 0.0), "lots": (0.0, 1e4), "review_days": (1, 10000)}


def ensure_seed() -> int:
    """Create the seed rows that do not exist yet. Existing rows (and staff edits) are never touched."""
    from .models import ScPeer
    have = set(ScPeer.objects.values_list("peer_id", flat=True))
    new = [ScPeer(**{"checked_on": SEED_CHECKED, "updated_by": "seed", **row,
                     "notes": (row.get("notes", "") + " " + SEED_NOTE).strip()})
           for row in SEED if row["peer_id"] not in have]
    ScPeer.objects.bulk_create(new)
    return len(new)


def as_dict(p) -> dict:
    from .models import ScPeer
    out = {f.name: getattr(p, f.name) for f in ScPeer._meta.fields if f.name != "id"}
    for k in DATE_FIELDS:
        out[k] = None if out[k] is None else out[k].isoformat()
    for k in ("holding", "expiry_cycle"):
        out[k] = out[k] or None                              # blank means unknown
    return out


def stale_days() -> int:
    from .instances import refresh_settings
    return int(refresh_settings()["stale_days"])


def is_stale(p: dict, today: date, fetched_stale_days: int = None) -> bool:
    """A fetched row: its last read failed, or it was not read for `stale_days`. A manual row: not re-checked within its
    review interval. Never checked: stale."""
    if str(p.get("scrape_status") or "").startswith("failed"):
        return True
    if not p.get("checked_on"):
        return True
    age = (today - date.fromisoformat(str(p["checked_on"])[:10])).days
    if (p.get("fetch") or "manual") != "manual":
        return age > (fetched_stale_days if fetched_stale_days is not None else stale_days())
    return age > int(p.get("review_days") or 30)


def _days(p) -> int:
    try:
        return (date.fromisoformat(str(p["period_end"])[:10]) - date.fromisoformat(str(p["period_start"])[:10])).days + 1
    except (TypeError, ValueError, KeyError):
        return 365


def derived(p: dict) -> dict:
    """The notebook's per-peer figures: Calmar from CAGR and drawdown when not reported, and rupee P&L (Quantsapp) on a
    per-lot, per-year basis (after costs when given)."""
    out = {"calmar_calc": p.get("calmar"), "pnl_inr_per_lot_year": None, "pnl_basis": None}
    if out["calmar_calc"] is None and p.get("cagr") is not None and p.get("max_dd"):
        out["calmar_calc"] = float(p["cagr"]) / abs(float(p["max_dd"]))
    if p.get("pnl_inr") is not None or p.get("pnl_inr_after_costs") is not None:
        after = p.get("pnl_inr_after_costs") is not None
        v = float(p["pnl_inr_after_costs"] if after else p["pnl_inr"])
        out["pnl_inr_per_lot_year"] = v * 365 / _days(p) / float(p.get("lots") or 1)
        out["pnl_basis"] = "after costs" if after else "before costs"
    return out


def peer_rows(today: date, enabled_only: bool = False, series: dict = None) -> list:
    """Every peer with `stale`, the derived figures and, for a peer with its own series, the figures recomputed from it
    (they then replace the reported CAGR, drawdown, Calmar, Sharpe, alpha and beta, as in the notebook)."""
    from .models import ScPeer
    ensure_seed()
    qs = ScPeer.objects.order_by("provider", "peer_id")
    if enabled_only:
        qs = qs.filter(enabled=True)
    sd = stale_days()
    if series is None:
        from .peer_refresh import series_metrics_all
        series = series_metrics_all()
    rows = []
    for d in (as_dict(p) for p in qs):
        d = {**d, "stale": is_stale(d, today, sd), "metrics_source": "as reported"}
        m = series.get(d["peer_id"])
        if m:
            d.update({k: m[k] for k in ("cagr", "max_dd", "calmar", "sharpe", "alpha_annual", "beta")},
                     series_start=m["start"], series_end=m["end"], series_points=m["points"],
                     series_periods=m["periods"], series_status=m["status"], metrics_source="recomputed from series")
        d.update(derived(d))
        rows.append(d)
    return rows


def record_history(peer_id: str, values: dict, source: str, on: date) -> int:
    from .models import ScPeerHistory
    rows = [ScPeerHistory(peer_id=peer_id, checked=on, field=k, value=float(v), source=source)
            for k, v in values.items() if k in HISTORY_FIELDS and v is not None]
    ScPeerHistory.objects.bulk_create(rows)
    return len(rows)


def _clean(field, v):
    if v is None or v == "":
        if field in TEXT_FIELDS:
            return ""
        return None
    if field in DATE_FIELDS:
        return date.fromisoformat(str(v)[:10])
    if field in FLOAT_FIELDS:
        v = float(v)
    elif field in INT_FIELDS:
        v = int(v)
    elif field == "enabled":
        if not isinstance(v, bool):
            raise ValueError("enabled must be true or false")
        return v
    else:
        v = str(v).strip()
        if field == "data_kind" and v not in DATA_KINDS:
            raise ValueError(f"data_kind must be one of {', '.join(sorted(DATA_KINDS))}")
        if field == "fetch" and v not in FETCH_KINDS:
            raise ValueError(f"fetch must be one of {', '.join(sorted(FETCH_KINDS))}")
        if field == "fetch_url" and v and not v.startswith("https://"):
            raise ValueError("fetch_url must be an https:// address")
        return v
    lo, hi = RANGES.get(field, (None, None))
    if lo is not None and not lo <= v <= hi:
        raise ValueError(f"{field}={v} is outside {lo} to {hi} (fractions: 0.85, not 85)")
    return v


def update_peer(data: dict, actor: str) -> dict:
    """Create or update one peer from staff input. Raises ValueError (unknown field, bad value) and stores nothing."""
    from .models import ScPeer
    ensure_seed()
    pid = str(data.get("peer_id") or "").strip()
    if not pid or len(pid) > 80:
        raise ValueError("peer_id is required (at most 80 characters)")
    unknown = [k for k in data if k != "peer_id" and k not in EDITABLE]
    if unknown:
        raise ValueError(f"Unknown fields: {', '.join(sorted(unknown))}")
    values = {k: _clean(k, v) for k, v in data.items() if k != "peer_id"}
    p = ScPeer.objects.filter(peer_id=pid).first()
    if p is None:
        missing = [k for k in ("provider", "name", "data_kind") if not values.get(k)]
        if missing:
            raise ValueError(f"A new peer needs {', '.join(missing)}")
        p = ScPeer(peer_id=pid)
    for k, v in values.items():
        setattr(p, k, v)
    p.updated_by = actor
    p.save()
    from .recorder import now_ist
    record_history(pid, {k: v for k, v in values.items() if k in HISTORY_FIELDS}, "staff", now_ist().date())
    return as_dict(p)
