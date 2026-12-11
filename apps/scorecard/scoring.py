"""End-of-day scoring (spec sections 5, 6 and 8): equity, trades, the 13 measures, data quality, reconciliation.

Data tier (notebook): 1 = recorded close snapshots (marked to market); 2 = closed-trade equity from fills only (no
recording yet for this instance); 3 = backfilled ledger + screen snapshots (import only).
"""
from __future__ import annotations

import json
import logging
import traceback
import uuid
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
from django.db import transaction
from django.utils import timezone

from .calendar_service import Calendar
from .core import metrics as M
from .instances import all_instances, capital_series, get_settings
from .recorder import IST, legacy_books, legacy_events, now_ist

LOG = logging.getLogger("scorecard")


# ------------------------------------------------------------------------------------------- trades
def legacy_trades(inst, until: datetime):
    """Round trips flat-to-flat from the strategy's own attributed fills (+ expiry settlements). A terminal strategy
    instance holds one structure at a time, so flat-to-flat is position-level here (spec 3.2)."""
    rows = []
    for e in legacy_events(inst):
        if e["time"] > until:
            break
        mult = float(e["multiplier"] or 1)
        q = float(e["quantity"])
        rows.append({"time": e["time"].astimezone(IST).replace(tzinfo=None), "symbol": str(e["instrument_id"]),
                     "side": "EXPIRE" if e.get("expire") else ("BUY" if q > 0 else "SELL"), "qty": abs(q) * mult,
                     "price": float(e["price"]), "commission": float(e["commission"])})
    if not rows:
        return M.finish([])
    t = M.trades_from_fills(pd.DataFrame(rows))
    t["structure"] = inst.kind
    t["source"] = "attributed fills"
    return t


def engine_trades(sid, mode, until: datetime):
    """Position-level trades from the Strategy Engine's own records (primary) and a flat-to-flat rebuild from its
    fills (cross-check only)."""
    from apps.strategy_engine.models import EngineFill, EnginePosition
    pos = list(EnginePosition.objects.filter(strategy=sid, mode=mode).exclude(status__in=["DISCARDED", "PENDING_ENTRY"])
               .order_by("opened_at"))
    rows = []
    for p in pos:
        opened = p.opened_at.astimezone(IST).replace(tzinfo=None)
        if opened > until:
            continue
        closed = p.status == "CLOSED" and p.closed_at and p.closed_at.astimezone(IST).replace(tzinfo=None) <= until
        entry_comm = float(sum(f.commission or 0 for f in EngineFill.objects.filter(order_ref=p.entry_order_ref)))
        exit_comm = float(sum(f.commission or 0 for f in EngineFill.objects.filter(order_ref=p.exit_order_ref))) if p.exit_order_ref else 0.0
        legs = p.legs or []
        units = float(p.quantity or 0) * float(p.multiplier or 0)
        rows.append({"entry_time": opened, "exit_time": p.closed_at.astimezone(IST).replace(tzinfo=None) if closed else np.nan,
                     "structure": sid.replace("_", " ").title(), "status": "closed" if closed else "open",
                     "pnl_gross": p.gross_pnl if closed else np.nan,
                     "fees": (entry_comm + exit_comm) if closed else entry_comm,
                     "credit": (p.entry_net or 0) * units if p.entry_net and p.entry_net > 0 else np.nan,
                     "exit_reason": p.exit_rule or "", "unrealized_at_last_snapshot": p.unrealised_pnl if not closed else np.nan,
                     "position_id": p.position_id, "legs": legs, "source": "engine positions", "note": ""})
    t = M.finish(rows)
    # Engine P&L is booked net of the commissions of both orders; keep its own number for closed trades.
    for i, p in enumerate([x for x in pos if x.opened_at.astimezone(IST).replace(tzinfo=None) <= until]):
        if i < len(t) and t.at[i, "status"] == "closed" and p.realised_pnl is not None and p.gross_pnl is not None:
            t.at[i, "fees"] = float(p.gross_pnl) - float(p.realised_pnl)
            t.at[i, "pnl_net"] = float(p.realised_pnl)
    fills = []
    refs = {r: True for p in pos for r in (p.entry_order_ref, p.exit_order_ref) if r}
    for f in EngineFill.objects.filter(order_ref__in=list(refs)).order_by("ts"):
        side = "BUY" if str(f.side).upper() in ("BOT", "BUY") else "SELL"
        fills.append({"time": f.ts.astimezone(IST).replace(tzinfo=None), "symbol": f.con_id or f.symbol, "side": side,
                      "qty": float(f.quantity or 0), "price": float(f.price or 0), "commission": float(f.commission or 0)})
    rebuild = M.trades_from_fills(pd.DataFrame(fills)) if fills else M.finish([])
    return t, rebuild


# ------------------------------------------------------------------------------------------- equity
def close_series(key, mode, as_of: date):
    from .models import ScPnlSnapshot
    rows = list(ScPnlSnapshot.objects.filter(instance_key=key, mode=mode, session_date__lte=as_of)
                .order_by("session_date", "is_close", "ts")
                .values("session_date", "running_pnl", "realised_net", "mark_source", "mark_quality", "is_close", "ts"))
    by_day = {}
    for r in rows:
        by_day[r["session_date"]] = r            # last snapshot of the session; the close snapshot sorts last
    return by_day, rows


def build_equity(points: dict, cal: Calendar, as_of: date, cap_hist, first_day: date):
    """points: {session_date: pnl}. Returns (DataFrame of daily rows, equity Series, capital Series, carried days)."""
    days = cal.trading_days(first_day, as_of)
    pnl, carried, last = [], [], None
    for d in days:
        if d in points:
            last = points[d]
            carried.append(False)
        else:
            carried.append(last is not None)
        pnl.append(np.nan if last is None else last)
    s = pd.Series(pnl, index=pd.to_datetime(days)).ffill().fillna(0.0)
    if not cap_hist:
        return s, None, None, sum(carried)
    first_cap = cap_hist[0][1]

    def cap(d):
        c = None
        for eff, v, _ in cap_hist:
            if eff <= d:
                c = v
        return first_cap if c is None else c
    start = pd.Timestamp(cal.previous_trading_day(days[0]))
    capital = pd.Series([cap(d) for d in days], index=s.index)
    eq = M.with_start(s, capital, start)
    cap_all = pd.concat([pd.Series([float(capital.iloc[0])], index=[start]), capital])
    return s, eq, cap_all, sum(carried)


# ------------------------------------------------------------------------------------------- data quality
def bar_quality(inst, mode, cal: Calendar, first: date, as_of: date) -> dict:
    days = cal.trading_days(first, as_of)
    if inst.source == "LEGACY":
        if inst.timeframe in ("1d", "1D"):
            expected = len(days)
        else:
            minutes = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}.get(inst.timeframe, 5)
            expected = sum(cal.expected_bars(d, minutes) for d in days)
        from apps.strategies.models import StrategyRun
        runs = StrategyRun.objects.filter(strategy_instance=inst.obj, started_at__date__gte=first, started_at__date__lte=as_of)
        evaluated = runs.filter(status="COMPLETED").values("triggering_event_id").distinct().count()
        dupes = runs.count() - runs.values("triggering_event_id").distinct().count()
    else:
        from apps.strategy_engine.models import EvaluationRun
        expected = sum(cal.expected_bars(d, 5) for d in days)
        evaluated = EvaluationRun.objects.filter(trigger="scheduled", ts__date__gte=first, ts__date__lte=as_of).count()
        dupes = 0
    return {"bars_expected": expected, "bars_evaluated": evaluated,
            "bar_coverage": round(evaluated / expected, 3) if expected else None,
            "not_evaluated_bars": max(expected - evaluated, 0), "duplicate_rows": max(dupes, 0)}


def unattributed_fills(inst) -> int:
    """Executions on the instance's portfolio whose order has no strategy attribution (manual / broker import)."""
    from apps.execution.models import Fill
    return Fill.objects.filter(order__intent__portfolio=inst.obj.portfolio, order__intent__attributions__isnull=True,
                               order__intent__strategy_instance__isnull=True).count()


def _measured_from(key, st, by_day, snaps, trades, notes):
    """Start the measures at the instance's `measured_from` day (errorfixx.md F8).

    Positions the broker had lost were voided at their own cost; the days and trades before the clean restart are
    kept but not scored. The running P&L is rebased to zero at the restart, so the equity curve and every return
    measure begin there.
    """
    cut = (st.get("measured_from") or {}).get(key)
    if not cut:
        return by_day, snaps, trades
    cut = date.fromisoformat(str(cut)[:10])
    earlier = [d for d in by_day if d < cut]
    base = by_day[max(earlier)]["running_pnl"] if earlier else 0.0
    by_day = {d: {**r, "running_pnl": r["running_pnl"] - base} for d, r in by_day.items() if d >= cut}
    snaps = [r for r in snaps if r["session_date"] >= cut]
    if len(trades) and "entry_time" in trades:
        times = pd.to_datetime(trades["entry_time"])
        # legacy trade times are naive IST (see legacy_trades); engine ones may carry a zone
        entered = times.dt.date if times.dt.tz is None else times.dt.tz_convert(IST).dt.date
        trades = trades[entered >= cut]
    notes.append(f"Measured from {cut}: earlier positions were voided after the paper broker account was reset; "
                 "those days and trades are kept but not scored.")
    return by_day, snaps, trades


# ------------------------------------------------------------------------------------------- score one
def score(inst, mode, as_of: date, cal: Calendar, st: dict) -> dict:
    until = datetime.combine(as_of, cal.session_close(as_of)) + timedelta(minutes=59)
    notes, dq = [], {}
    if inst.source == "LEGACY":
        trades = legacy_trades(inst, until.replace(tzinfo=IST))
        rebuild = None
    else:
        trades, rebuild = engine_trades(inst.extra["sid"], mode, until)
    by_day, snaps = close_series(inst.key, mode, as_of)
    by_day, snaps, trades = _measured_from(inst.key, st, by_day, snaps, trades, notes)
    cap_hist = capital_series(inst.key)
    tier = None
    if by_day:
        tier = 1
        points = {d: r["running_pnl"] for d, r in by_day.items()}
        first = min(by_day)
        rec_start = min(r["ts"] for r in snaps).astimezone(IST).date()
        earlier = trades[(trades["status"] == "closed") & (pd.to_datetime(trades["exit_time"]) < pd.Timestamp(rec_start))]
        if len(earlier):
            notes.append(f"Recording started {rec_start}; {len(earlier)} earlier closed trades count in the trade measures "
                         "but not in the equity curve.")
    else:
        closed = trades[trades["status"] == "closed"].sort_values("exit_time")
        if closed.empty:
            raise ValueError("No usable P&L data: no recorded P&L snapshots and no closed trades yet")
        tier = 2
        cum = closed.set_index(pd.to_datetime(closed["exit_time"]))["pnl_net"].astype(float).cumsum()
        daily = M.daily_last(cum, cal.is_trading_day)
        points = {d.date(): v for d, v in daily.items()}
        first = pd.Timestamp(trades["entry_time"].min()).date()
        notes.append("Closed-trade equity only: drawdown and volatility are understated.")
    s, eq, cap_all, carried = build_equity(points, cal, as_of, cap_hist, first)
    capital_known = eq is not None
    r = wk = nav = None
    if capital_known:
        if cap_hist and cap_hist[0][0] > first:
            notes.append(f"Capital before {cap_hist[0][0]} taken as the first recorded value ({cap_hist[0][1]:,.0f}).")
        r, nav = M.time_weighted(eq, cap_all)
        wk = M.weekly_returns(nav)
    else:
        notes.append("Capital not configured: return-based measures are not computed.")
    rf = (st.get("risk_free") or {}).get(inst.currency)
    th = {k: st[k] for k in ("min_days_cagr", "min_days_any", "min_returns", "min_weeks_tail", "min_trades")}
    meas, dd, ts = M.measures(nav, r if r is not None else pd.Series(dtype=float), wk if wk is not None else pd.Series(dtype=float),
                              trades, tier, rf, th, capital_known)
    if rf is None:
        notes.append(f"No risk-free rate configured for {inst.currency}: Sharpe, Sortino and the CAGR rating are not computed.")
    # time in market (information, not rated): share of trading days with an open position at the close
    in_market = None
    if by_day:
        in_market = sum(1 for d, x in by_day.items() if x["mark_source"] not in ("NONE",)) / max(len(by_day), 1)
    dq.update(bar_quality(inst, mode, cal, first, as_of))
    dq["carried_forward_days"] = int(carried)
    dq["stale_marks"] = sum(1 for x in snaps if x["mark_quality"] == "STALE")
    dq["close_snapshots"] = sum(1 for x in snaps if x["is_close"])
    dq["close_snapshot_missing"] = bool(snaps) and cal.is_trading_day(as_of) and \
        not any(x["is_close"] and x["session_date"] == as_of for x in snaps)
    dq["unattributed_fills"] = unattributed_fills(inst) if inst.source == "LEGACY" else 0
    dq["time_in_market"] = None if in_market is None else round(in_market, 3)
    # cross-check and reconciliation (spec 3.2, 6.4)
    tol = float(st["reconcile_tolerance"])
    if inst.source == "LEGACY":
        books, realised, commission, _n = legacy_books(legacy_events(inst), until.replace(tzinfo=IST))
        engine_net = realised - commission
        rec_net = (by_day[max(by_day)]["realised_net"] if by_day else None)
        dq["reconciliation"] = {"engine_realised_net": round(engine_net, 2),
                                "recorded_realised_net": None if rec_net is None else round(rec_net, 2),
                                "ok": rec_net is None or abs(engine_net - rec_net) <= tol,
                                "basis": "strategy's attributed-fill books (P&L panel) vs the recorded close snapshot"}
        dq["trade_source_mismatch"] = None
    else:
        closed = trades[trades["status"] == "closed"]
        rb = rebuild[rebuild["status"] == "closed"] if rebuild is not None and len(rebuild) else rebuild
        pos_net = float(closed["pnl_net"].sum()) if len(closed) else 0.0
        rb_net = float(rb["pnl_net"].sum()) if rb is not None and len(rb) else 0.0
        dq["trade_source_mismatch"] = None if rb is None or not len(rb) else (
            None if (len(rb) == len(closed) and abs(pos_net - rb_net) <= tol) else
            f"positions: {len(closed)} trades, net {pos_net:,.2f}; fills rebuild: {len(rb)} trades, net {rb_net:,.2f}")
        rec_net = by_day[max(by_day)]["realised_net"] if by_day else None
        dq["reconciliation"] = {"engine_realised_net": round(pos_net, 2),
                                "recorded_realised_net": None if rec_net is None else round(rec_net, 2),
                                "ok": rec_net is None or abs(pos_net - rec_net) <= tol,
                                "basis": "engine positions vs the recorded close snapshot"}
    if not dq["reconciliation"]["ok"]:
        notes.append("Unreconciled: recorded realised P&L differs from the engine's by more than "
                     f"{tol:g} ({dq['reconciliation']['recorded_realised_net']} vs {dq['reconciliation']['engine_realised_net']}).")
    period = {"first_day": str(first), "last_day": str(as_of),
              "calendar_days": (eq.index[-1] - eq.index[0]).days if capital_known else (as_of - first).days,
              "daily_returns": 0 if r is None else len(r), "weekly_returns": 0 if wk is None else len(wk)}
    return {
        "measures": meas, "period": period, "tier": tier, "notes": notes, "data_quality": dq,
        "trades": trades, "trade_counts": {"closed": ts["closed_trades"], "open": int((trades["status"] == "open").sum())},
        "drawdown_dates": {} if dd is None else {"peak": str(dd["peak"].date()), "trough": str(dd["trough"].date()),
                                                 "recovered": str(dd["recovered"].date()) if dd["recovered"] is not None else None},
        "daily": s, "equity": eq, "nav": nav, "returns": r, "capital": cap_all,
        "capital_now": (cap_hist[-1][1] if cap_hist else None),
        "trade_source": "engine positions (fills rebuild cross-check)" if inst.source == "ENGINE" else "attributed fills",
        "carried": carried, "by_day": by_day,
    }


# ------------------------------------------------------------------------------------------- run
def run(as_of: date = None, instance: str = None, trigger: str = "scheduled", actor: str = "") -> dict:
    """Idempotent and re-runnable for any as-of date (spec 8). One instance failing never stops the others."""
    from .models import ScDailyEquity, ScResult, ScRun, ScTrade
    M.self_test()                                    # refuse to publish when the maths is wrong
    cal = Calendar()
    st = get_settings()
    as_of = as_of or cal.last_completed_session(now_ist())
    run_obj = ScRun.objects.create(run_id="SC-" + uuid.uuid4().hex[:10].upper(), as_of=as_of, trigger=trigger,
                                   settings={**st, "calendar_rows": len(cal.rows)}, status="RUNNING",
                                   started_at=timezone.now(), actor=actor)
    results = []
    for inst in all_instances():
        if instance and inst.key != instance:
            continue
        for mode in inst.modes or []:
            base = {"instance_key": inst.key, "name": inst.name, "kind": inst.kind, "mode": mode, "currency": inst.currency}
            try:
                res = score(inst, mode, as_of, cal, st)
                with transaction.atomic():
                    ScResult.objects.create(run=run_obj, data_tier=res["tier"], trade_source=res["trade_source"],
                                            capital=res["capital_now"], period=res["period"], trades=res["trade_counts"],
                                            drawdown_dates=res["drawdown_dates"], measures=res["measures"],
                                            data_quality=_jsonable(res["data_quality"]), notes=res["notes"], **base)
                    _store_series(run_obj, inst.key, mode, res)
                results.append({**base, "ok": True})
            except Exception as e:
                LOG.warning("scorecard: %s %s not scored: %s", inst.key, mode, e)
                ScResult.objects.create(run=run_obj, error=f"{e}", notes=[traceback.format_exc(limit=2)[-500:]], **base)
                results.append({**base, "ok": False, "error": str(e)})
    with transaction.atomic():
        prev = ScRun.objects.filter(as_of=as_of, status="COMPLETED").exclude(pk=run_obj.pk)
        if instance:
            prev = prev.none()
        prev.update(status="SUPERSEDED")
        run_obj.status, run_obj.finished_at = "COMPLETED", timezone.now()
        run_obj.save(update_fields=["status", "finished_at"])
    return {"run_id": run_obj.run_id, "as_of": str(as_of), "results": results}


def _store_series(run_obj, key, mode, res):
    from .models import ScDailyEquity, ScTrade
    rows = []
    s, eq, nav, r, cap = res["daily"], res["equity"], res["nav"], res["returns"], res["capital"]
    for ts_, pnl in s.items():
        d = ts_.date()
        rows.append(ScDailyEquity(run=run_obj, instance_key=key, mode=mode, date=d, pnl=float(pnl),
                                  capital=None if cap is None else float(cap.get(ts_, np.nan)),
                                  equity=None if eq is None else float(eq.get(ts_, np.nan)),
                                  nav=None if nav is None else float(nav.get(ts_, np.nan)),
                                  daily_return=None if r is None or ts_ not in r.index else float(r[ts_]),
                                  carried_forward=d not in res["by_day"] and bool(res["by_day"]),
                                  mark_source=(res["by_day"].get(d) or {}).get("mark_source", "")))
    ScDailyEquity.objects.bulk_create(rows)
    trades = []
    for t in res["trades"].to_dict("records"):
        f = lambda k: None if t.get(k) is None or (isinstance(t.get(k), float) and np.isnan(t.get(k))) else t.get(k)
        trades.append(ScTrade(run=run_obj, instance_key=key, mode=mode, position_id=str(f("position_id") or ""),
                              entry_time=_aware(f("entry_time")), exit_time=_aware(f("exit_time")),
                              structure=str(f("structure") or ""), legs=_jsonable(f("legs") or []), status=t["status"],
                              pnl_gross=f("pnl_gross"), fees=f("fees"), pnl_net=f("pnl_net"), days_held=f("days_held"),
                              credit=f("credit"), exit_reason=str(f("exit_reason") or "")[:300],
                              unrealised_at_last_mark=f("unrealized_at_last_snapshot"), source=str(f("source") or "")[:40],
                              note=str(f("note") or "")[:300]))
    ScTrade.objects.bulk_create(trades)


def _aware(v):
    if v is None:
        return None
    ts = pd.Timestamp(v)
    if pd.isna(ts):
        return None
    dt = ts.to_pydatetime()
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt


def _jsonable(x):
    return json.loads(json.dumps(x, default=lambda o: None if o is None else (float(o) if isinstance(o, (np.floating, np.integer)) else str(o))))
