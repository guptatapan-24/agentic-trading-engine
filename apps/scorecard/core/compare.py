"""Benchmarks beyond NIFTY for the Weekly CAGR page (docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8). Pure functions.

Ported from the benchmark notebook, on the Scorecard's own rules: the risk measures are the stored Scorecard measures
(not recomputed), CAGR is `annualise` (365-day year), alpha is `benchmark.alpha_beta` (daily alpha x 252). A missing
input gives None, never a filled-in value.
"""
from __future__ import annotations

import statistics
from datetime import date
from typing import Optional

import pandas as pd

from . import benchmark as B
from . import metrics as M

#: the notebook's ratings: CAGR (vs risk-free), Calmar, Sharpe; plus its absolute return
RISK_KEYS = ["cagr", "absolute_return", "calmar", "max_drawdown", "longest_underwater", "sharpe", "sortino", "volatility", "cvar_95_weekly"]
#: Structures compared with another structure's peers (the notebook's PEER_TYPE_FALLBACK)
PEER_STRUCTURE_FALLBACK = {"multi": "iron_condor"}


# ------------------------------------------------------------------------------------------- risk
def capture(weeks: list) -> dict:
    """Up / down capture against NIFTY and the share of winning weeks, from complete weeks with both returns."""
    rows = [w for w in weeks or [] if w.get("window") == "Week" and w.get("return") is not None
            and w.get("nifty_return") is not None]
    up = [w for w in rows if w["nifty_return"] > 0]
    down = [w for w in rows if w["nifty_return"] < 0]

    def ratio(ws):
        if not ws:
            return None
        m = statistics.fmean(w["nifty_return"] for w in ws)
        return None if m == 0 else float(statistics.fmean(w["return"] for w in ws) / m)
    return {"weeks": len(rows), "up_weeks": len(up), "down_weeks": len(down), "up_capture": ratio(up),
            "down_capture": ratio(down),
            "win_weeks": float(sum(1 for w in rows if w["return"] > 0) / len(rows)) if rows else None}


def risk_block(measures: dict, weeks: list, th: dict) -> dict:
    """The Scorecard's stored risk measures with their status and rating, plus capture from the weekly rows."""
    out = {k: {f: (measures.get(k) or {}).get(f) for f in ("value", "status", "rating")} for k in RISK_KEYS}
    cap = capture(weeks)
    cap["status"] = M.status(cap["weeks"], th.get("min_weeks_tail", 40), 20)
    out["capture"] = cap
    return out


# ------------------------------------------------------------------------------------------- NIFTY TRI
def tri_since_inception(nav: pd.Series, tri: Optional[pd.Series]) -> dict:
    """NIFTY 50 total-return index over exactly the since-inception dates (same start rule as the price index)."""
    out = {"nifty_tri_start": None, "nifty_tri_end": None, "nifty_tri_return": None, "nifty_tri_cagr": None,
           "cagr_difference_tri": None}
    start, end = nav.index[0], nav.index[-1]
    days = (end - start).days
    if tri is None or not len(tri):
        return out
    b0 = B._on_or_before(tri, start, B.BENCH_GAP_DAYS)[1]
    b1 = B._num(tri.get(end))
    if b0 in (None, 0) or b1 is None:
        return out
    r_n = float(b1 / b0 - 1.0)
    cagr_n = B.annualise(r_n, days)
    cagr_s = B.annualise(B._ret(nav, start, end), days)
    out.update(nifty_tri_start=b0, nifty_tri_end=b1, nifty_tri_return=r_n, nifty_tri_cagr=cagr_n,
               cagr_difference_tri=B._diff(cagr_s, cagr_n))
    return out


# ------------------------------------------------------------------------------------------- passive index
def vs_index(nav: pd.Series, daily_r: pd.Series, index_eq: Optional[pd.Series], rf_annual: Optional[float],
             th: dict) -> dict:
    """The passive index of the same structure over the strategy's own window: its return and CAGR, the strategy's
    excess CAGR, and Jensen's alpha / beta of the strategy's daily returns against the index's."""
    out = {"index_start": None, "index_end": None, "index_return": None, "index_cagr": None, "index_max_drawdown": None,
           "excess_cagr": None, "alpha_annual": None, "beta": None, "r_squared": None, "n": 0,
           "alpha_status": M.status(0, th["min_returns"], 20), "cagr_status": "Insufficient data", "indicative_only": True}
    if index_eq is None or not len(index_eq):
        return out
    start, end = nav.index[0], nav.index[-1]
    d0, v0 = B._on_or_before(index_eq, start, B.BENCH_GAP_DAYS)
    d1, v1 = B._on_or_before(index_eq, end, B.BENCH_GAP_DAYS)
    if v0 in (None, 0) or v1 is None or d1 <= d0:
        return out
    r_i = float(v1 / v0 - 1.0)
    window = index_eq[(index_eq.index >= d0) & (index_eq.index <= d1)].astype(float)
    window.index = pd.to_datetime(window.index)
    cagr_i = B.annualise(r_i, (d1 - d0).days)
    cagr_s = B.annualise(B._ret(nav, start, end), (end - start).days)
    ab = B.alpha_beta(daily_r, B.bench_daily_returns(list(nav.index), index_eq), rf_annual)
    out.update(index_start=d0, index_end=d1, index_return=r_i, index_cagr=cagr_i,
               index_max_drawdown=M.clean(M.m_drawdown(window)["max_drawdown"]) if len(window) > 1 else None,
               excess_cagr=B._diff(cagr_s, cagr_i), alpha_annual=ab["alpha_annual"], beta=ab["beta"],
               r_squared=ab["r_squared"], n=ab["n"], alpha_status=M.status(ab["n"], th["min_returns"], 20),
               cagr_status=B.cagr_status((d1 - d0).days, th))
    out["indicative_only"] = out["cagr_status"] != "OK"
    return out


# ------------------------------------------------------------------------------------------- the strategy's own figures
def ytd(nav: pd.Series, as_of: date) -> tuple:
    """(calendar year-to-date return, partial): from the last NAV on or before 31 Dec of last year, or from the start
    point when the strategy began this year."""
    base = [d for d in nav.index if d <= date(as_of.year - 1, 12, 31)]
    if base:
        return float(nav.iloc[-1] / nav[max(base)] - 1.0), False
    return float(nav.iloc[-1] / nav.iloc[0] - 1.0), True


def lots_per_position(events: list, lot_size: Optional[int]) -> Optional[float]:
    """Median over flat-to-flat round trips of the largest leg held, in lots. `events` are the strategy's own fills
    (quantity in units, signed); an expiry settlement flattens its leg."""
    if not lot_size or not events:
        return None
    pos, peak, trips = {}, 0.0, []
    for e in sorted(events, key=lambda e: e["time"]):
        iid = e["instrument_id"]
        pos[iid] = 0.0 if e.get("expire") else pos.get(iid, 0.0) + float(e["quantity"])
        peak = max(peak, max(abs(v) for v in pos.values()))
        if all(abs(v) < 1e-9 for v in pos.values()):
            if peak > 0:
                trips.append(peak / float(lot_size))
            pos, peak = {}, 0.0
    if peak > 0:                                           # the position still open counts too
        trips.append(peak / float(lot_size))
    return float(statistics.median(trips)) if trips else None


# ------------------------------------------------------------------------------------------- peers
def _days(p) -> Optional[int]:
    try:
        return (date.fromisoformat(str(p["period_end"])[:10]) - date.fromisoformat(str(p["period_start"])[:10])).days + 1
    except (TypeError, ValueError, KeyError):
        return None


def _calmar(p) -> Optional[float]:
    if p.get("calmar") is not None:
        return float(p["calmar"])
    if p.get("cagr") is not None and p.get("max_dd") not in (None, 0):
        return float(p["cagr"]) / abs(float(p["max_dd"]))
    return None


def peer_block(structure: Optional[str], underlying: Optional[str], ours: dict, peers: list, as_of: date) -> dict:
    """Structure against structure (NIFTY peers for NIFTY strategies only); backtests are never ranked with live P&L.
    `ours`: cagr, max_drawdown, calmar, ytd, ytd_partial, pnl_per_year (rupees), lots (per position, or None)."""
    out = {"thetarules": None, "quantsapp": None, "crisil_cat3": None, "live_peers": None, "published_backtests": None}
    peers = [p for p in peers if p.get("enabled", True)]
    cagr = ours.get("cagr")
    s = PEER_STRUCTURE_FALLBACK.get(structure, structure)
    same = [p for p in peers if s and p.get("structure") == s and str(p.get("underlying") or "").upper() == str(underlying or "").upper()
            and underlying]

    tr = [p for p in same if p.get("provider") == "ThetaRules" and p.get("cagr") is not None]
    if tr:
        p = tr[0]
        pc = _calmar(p)
        block = {"peer_id": p["peer_id"], "name": p.get("name"), "cagr": p["cagr"], "max_dd": p.get("max_dd"),
                 "calmar": pc, "stale": p.get("stale", False), "cagr_gap": B._diff(cagr, p["cagr"]),
                 "calmar_gap": B._diff(ours.get("calmar"), pc), "ytd": None, "ytd_gap": None,
                 "ours_ytd": ours.get("ytd"), "ours_ytd_partial": ours.get("ytd_partial")}
        if p.get("ytd_return") is not None and p.get("ytd_year") == as_of.year:
            block.update(ytd=p["ytd_return"], ytd_gap=B._diff(ours.get("ytd"), p["ytd_return"]))
        out["thetarules"] = block

    qs = []
    for p in same:
        if p.get("provider") != "Quantsapp" or (p.get("holding") or "Positional") != "Positional" \
                or (p.get("expiry_cycle") or "weekly") == "monthly":
            continue
        after = p.get("pnl_inr_after_costs") is not None
        v = p["pnl_inr_after_costs"] if after else p.get("pnl_inr")
        if v is None:
            continue
        qs.append((float(v) * 365 / (_days(p) or 365) / float(p.get("lots") or 1), "after costs" if after else "before costs", p))
    if qs:
        pool = [q for q in qs if q[1] == "after costs"] or qs
        best = max(pool, key=lambda q: q[0])
        lots = ours.get("lots")
        ours_lot = None if not lots or ours.get("pnl_per_year") is None else float(ours["pnl_per_year"]) / float(lots)
        med = float(statistics.median(q[0] for q in pool))
        out["quantsapp"] = {"count": len(pool), "basis": pool[0][1], "median_per_lot_year": med,
                            "best_per_lot_year": best[0], "best_name": best[2].get("name"), "ours_per_lot_year": ours_lot,
                            "ours_lots_per_position": lots, "gap": B._diff(ours_lot, med),
                            "stale": any(q[2].get("stale") for q in pool)}

    cr = [p for p in peers if p.get("provider") == "CRISIL" and p.get("cagr") is not None]
    if cr:
        p = cr[0]
        out["crisil_cat3"] = {"peer_id": p["peer_id"], "cagr": p["cagr"], "gap": B._diff(cagr, p["cagr"]),
                              "stale": p.get("stale", False)}

    live = [p for p in peers if str(p.get("data_kind")).lower() in ("live", "paper") and p.get("cagr") is not None]
    if live and cagr is not None:
        out["live_peers"] = {"count": len(live), "median_cagr": float(statistics.median(p["cagr"] for p in live)),
                             "percentile": float(sum(1 for p in live if p["cagr"] < cagr) / len(live))}
    bt = [p for p in same if p.get("data_kind") == "backtest" and p.get("cagr") is not None]
    if bt and cagr is not None:
        out["published_backtests"] = {"count": len(bt), "percentile": float(sum(1 for p in bt if p["cagr"] < cagr) / len(bt))}
    return out
