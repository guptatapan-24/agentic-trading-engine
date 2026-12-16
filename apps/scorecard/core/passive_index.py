"""Passive NIFTY weekly option indices from NSE's end-of-day F&O bhavcopy (docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8).

Ported from the benchmark notebook (`build_strategy_index`), pure functions, no I/O. A rules-based position of each
structure is opened at a session's close into the nearest weekly expiry after it, marked at every close, held to
expiry and settled at intrinsic value from the index close on the expiry day; the next position opens on the same
close. One lot on a fixed capital: the index answers "what would a mechanical position of the same structure have
earned on the same days", it is not a strategy.

Changes from the notebook, each tested: the lot size comes from the file (`NewBrdLotQty`), not a constant; an untraded
contract is marked at NSE's settlement price, not its stale close; costs are the backend's own Zerodha calculator
(passed in as `charges`); the opening day is marked at its close like every other day.
"""
from __future__ import annotations

import csv
import io
import math
from datetime import date
from typing import Callable, Optional

import pandas as pd

from .index_rules import DEFAULT_RULES  # noqa: F401  (re-exported)

STRUCTURES =["iron_condor", "iron_butterfly", "put_credit_spread", "call_credit_spread", "short_strangle", "short_straddle"]
DEFINED_RISK = ["iron_condor", "iron_butterfly", "put_credit_spread", "call_credit_spread"]
UNHEDGED = {"short_strangle", "short_straddle"}
LABELS = {
    "iron_condor": "NIFTY weekly iron condor (passive)",
    "iron_butterfly": "NIFTY weekly iron butterfly (passive)",
    "put_credit_spread": "NIFTY weekly put credit spread (passive)",
    "call_credit_spread": "NIFTY weekly call credit spread (passive)",
    "short_strangle": "NIFTY weekly short strangle (passive, unhedged)",
    "short_straddle": "NIFTY weekly short straddle (passive, unhedged)",
    "mix": "NIFTY weekly mix (passive, equal weight of the four defined-risk indices)",
}
_EPS = 1e-9


# ------------------------------------------------------------------------------------------- bhavcopy
def _f(x) -> float:
    try:
        return float(str(x).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def parse_bhavcopy(text: str, underlying: str = "NIFTY") -> list:
    """NIFTY index options (`FinInstrmTp` IDO) of a UDiFF F&O bhavcopy (NSE's format since July 2024). The expiry is
    the actual one (`FininstrmActlXpryDt`, moved for holidays)."""
    out = []
    for x in csv.DictReader(io.StringIO(text)):
        x = {str(k).strip(): v for k, v in x.items()}
        if str(x.get("TckrSymb", "")).strip() != underlying or str(x.get("FinInstrmTp", "")).strip() != "IDO":
            continue
        right = str(x.get("OptnTp", "")).strip()
        if right not in ("CE", "PE"):
            continue
        out.append({"date": date.fromisoformat(str(x["TradDt"]).strip()[:10]),
                    "expiry": date.fromisoformat(str(x.get("FininstrmActlXpryDt") or x["XpryDt"]).strip()[:10]),
                    "strike": _f(x["StrkPric"]), "right": right, "close": _f(x["ClsPric"]), "settle": _f(x["SttlmPric"]),
                    "volume": _f(x.get("TtlTradgVol")), "underlying_close": _f(x["UndrlygPric"]),
                    "lot_size": int(_f(x.get("NewBrdLotQty")))})
    return out


def trim_chain(rows: list, keep_expiries: int = 2, band: float = 0.08) -> list:
    """Per day: the nearest `keep_expiries` expiries on or after the day, strikes within `band` of the index close."""
    by_day = {}
    for r in rows:
        by_day.setdefault(r["date"], []).append(r)
    out = []
    for d, rs in by_day.items():
        keep = sorted({r["expiry"] for r in rs if r["expiry"] >= d})[:keep_expiries]
        out += [r for r in rs if r["expiry"] in keep and r["underlying_close"] > 0
                and abs(r["strike"] / r["underlying_close"] - 1) <= band + _EPS]
    return out


def leg_price(row: dict) -> float:
    """The close when the contract traded that day; NSE's settlement price otherwise (an untraded contract's close is
    the previous day's)."""
    if row.get("volume", 0) > 0 and row.get("close", 0) > 0:
        return float(row["close"])
    return float(row["settle"]) if row.get("settle", 0) > 0 else float(row.get("close") or 0.0)


# ------------------------------------------------------------------------------------------- legs
def _near(strikes, k: float) -> float:
    return float(min(strikes, key=lambda s: (abs(s - k), s)))


def choose_legs(structure: str, spot: float, strikes, rule: dict, step: float) -> list:
    """[(right, strike, signed lots)], shorts first (the notebook's `_legs`)."""
    x, w = float(rule["short_otm_pct"]), float(rule["wing_pts"])
    atm = _near(strikes, round(spot / step) * step)
    sc = _near(strikes, math.ceil(spot * (1 + x) / step - _EPS) * step)
    sp = _near(strikes, math.floor(spot * (1 - x) / step + _EPS) * step)
    if structure in ("iron_butterfly", "short_straddle"):
        sc = sp = atm
    if structure in ("short_strangle", "short_straddle"):
        return [("CE", sc, -1), ("PE", sp, -1)]
    calls = [("CE", sc, -1), ("CE", _near(strikes, sc + w), 1)]
    puts = [("PE", sp, -1), ("PE", _near(strikes, sp - w), 1)]
    return {"iron_condor": calls + puts, "iron_butterfly": calls + puts,
            "call_credit_spread": calls, "put_credit_spread": puts}[structure]


# ------------------------------------------------------------------------------------------- the index
def build_index(chain: dict, settle_close: Callable[[date], tuple], structure: str, rule: dict, capital: float,
                step: float, slippage_bps: float, charges: Callable, start_day: date) -> dict:
    """`chain`: {day: [rows]}. `settle_close(expiry)` -> (index close, source). `charges(day, side, price, units,
    exercise=False)` -> rupees. Returns {"equity": Series (start point first), "trades": [...]}."""
    slip = float(slippage_bps) / 1e4
    days = sorted(chain)
    realised, pos, trades = 0.0, None, []
    equity = {start_day: float(capital)}

    def prices(d, e):
        return {(r["right"], r["strike"]): r for r in chain[d] if r["expiry"] == e}

    def mark(d):
        if pos is None:
            return 0.0
        px = prices(d, pos["expiry"])
        m = 0.0
        for j, (right, k, q) in enumerate(pos["legs"]):
            r = px.get((right, k))
            if r is not None:
                pos["last"][j] = leg_price(r)
            m += q * (pos["last"][j] - pos["entry"][j]) * pos["lot"]
        return m

    for d in days:
        if pos is not None and d >= pos["expiry"]:
            s_t, src = settle_close(pos["expiry"])
            if s_t is None:                               # no index close for the expiry: stop, never use a later price
                pos["trade"]["settle_source"] = f"no index close for {pos['expiry']}: index stops here"
                break
            pnl, cost = 0.0, 0.0
            for (right, k, q), p0 in zip(pos["legs"], pos["entry"]):
                iv = max(s_t - k, 0.0) if right == "CE" else max(k - s_t, 0.0)
                pnl += q * (iv - p0) * pos["lot"]
                if q > 0 and iv > 0:                      # a long in-the-money leg is exercised: STT on intrinsic
                    cost += float(charges(pos["expiry"], "SELL", iv, abs(q) * pos["lot"], exercise=True))
            realised += pnl - cost
            pos["trade"].update(spot_expiry=s_t, settle_source=src, charges=pos["trade"]["charges"] + cost,
                                net_pnl=pnl - pos["trade"]["charges"] - cost, status="settled")
            pos = None
        if pos is None:
            nxt = sorted({r["expiry"] for r in chain[d] if r["expiry"] > d})
            if nxt:
                e = nxt[0]
                px = prices(d, e)
                strikes = sorted({k for (_r, k) in px})
                spot = next((r["underlying_close"] for r in chain[d] if r["underlying_close"] > 0), None)
                legs = choose_legs(structure, spot, strikes, rule, step) if strikes and spot else []
                ok = legs and all((right, k) in px for right, k, _q in legs) and \
                    len({(right, k) for right, k, _q in legs}) == len(legs)
                if ok:
                    lot = int(px[(legs[0][0], legs[0][1])]["lot_size"]) or 1
                    raw = [leg_price(px[(right, k)]) for right, k, _q in legs]
                    entry = [p * (1 - slip) if q < 0 else p * (1 + slip) for p, (_r, _k, q) in zip(raw, legs)]
                    cost = sum(float(charges(d, "SELL" if q < 0 else "BUY", p, abs(q) * lot))
                               for p, (_r, _k, q) in zip(entry, legs))
                    realised -= cost
                    trade = {"opened": d, "expiry": e, "legs": [[r, k, q] for r, k, q in legs], "lot_size": lot,
                             "spot_open": spot, "spot_expiry": None, "settle_source": "",
                             "credit": -sum(q * p for (_r, _k, q), p in zip(legs, entry)) * lot,
                             "charges": cost, "net_pnl": None, "status": "open"}
                    trades.append(trade)
                    pos = {"expiry": e, "legs": legs, "entry": entry, "last": list(raw), "lot": lot, "trade": trade}
        equity[d] = float(capital) + realised + mark(d)
    return {"equity": pd.Series(equity, dtype=float), "trades": trades}


def mix_index(equities: dict, capital: float) -> pd.Series:
    """Equal weight of the four defined-risk indices' daily returns, compounded from `capital`."""
    rs = pd.concat({k: equities[k].pct_change() for k in DEFINED_RISK if k in equities and len(equities[k])}, axis=1)
    if rs.empty:
        return pd.Series(dtype=float)
    r = rs.iloc[1:].fillna(0.0).mean(axis=1)
    nav = float(capital) * (1 + r).cumprod()
    return pd.concat([pd.Series([float(capital)], index=[rs.index[0]]), nav])


def index_metrics(equity: pd.Series, rf_annual: Optional[float], th: dict) -> dict:
    """The Scorecard's own formulas (metrics.m_cagr / m_drawdown / m_sharpe) over the whole index, with the Scorecard's
    CAGR status: a few weeks annualised is noise, so it is marked and never a headline (`indicative_only`)."""
    from . import benchmark as B
    from . import metrics as M
    if equity is None or len(equity) < 2:
        return {"start": None, "end": None, "days": 0, "cagr": None, "max_drawdown": None, "calmar": None, "sharpe": None,
                "status": "Insufficient data", "indicative_only": True}
    eq = equity.copy()
    eq.index = pd.to_datetime(eq.index)
    r = eq.pct_change().dropna()
    days = (eq.index[-1] - eq.index[0]).days
    cagr = M.m_cagr(eq)
    dd = M.m_drawdown(eq)["max_drawdown"]
    sharpe = M.m_sharpe(r, M.rf_daily(rf_annual)) if rf_annual is not None and len(r) > 1 else None
    status = B.cagr_status(days, th)
    return {"start": equity.index[0], "end": equity.index[-1], "days": days,
            "cagr": M.clean(cagr), "max_drawdown": M.clean(dd),
            "calmar": M.clean(cagr / abs(dd)) if dd < 0 else None, "sharpe": M.clean(sharpe),
            "status": status, "indicative_only": status != "OK"}
