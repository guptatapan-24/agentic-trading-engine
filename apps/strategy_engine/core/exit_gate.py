"""Adapter from engine positions to the terminal's existing exit gate (`apps.strategies.option_analytics`).

Desk decision 2026-11-19: credit structures use the existing engine's exit numbers only. This adapter therefore calls
the live engine's own code, unchanged:
  * `gate_runtime.exit_config({}, key, ...)`  the live defaults (stop 50% of max loss, expiry day 14:45, FAVOURABLE
    profit lock 90% / expiry-eve 80% from 14:30 / giveback 70% -> -35 pts, min locked Rs 250 per lot, fees Rs 36 per
    fill), profile MAX_EV for the RPS Options Auto Selector and FAVOURABLE for every other strategy (exit_profile
    DEFAULT), the delayed-quote allowance on a delayed PAPER session;
  * `gate_runtime.evaluate_exit`  idempotent per bar, state persisted per position;
  * `gate_runtime.fallback_time_exit_due`  for a structure the gate cannot model (single short put).
The gate runs once per completed 5-minute bar (the engine's scheduled cycle), exactly as in the live engine. The regime
thesis-break is recorded on the decision log as information only for these positions.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Optional

from .calendar import IST
from .models import jsonable

AUTO_SELECTOR = "rps_auto_selector"
STRUCTURE_KEYS = {"put_credit_spread": "PUT_CREDIT_SPREAD", "call_credit_spread": "CALL_CREDIT_SPREAD",
                  "iron_condor": "IRON_CONDOR", "iron_butterfly": "IRON_CONDOR",
                  "delta_put_credit_spread": "DELTA_PUT_CREDIT_SPREAD", "cash_secured_put": "PUT_CREDIT_SPREAD"}


def _aware(ts: Optional[datetime]) -> Optional[datetime]:
    if ts is None:
        return None
    return ts.replace(tzinfo=IST) if ts.tzinfo is None else ts.astimezone(IST)


def _json(x):
    return json.loads(x) if isinstance(x, str) and x else (x or {})


class ExistingExitGate:
    def __init__(self, calendar_factory, delayed_max_age: Optional[float] = None):
        self.calendar_factory = calendar_factory
        self.delayed_max_age = delayed_max_age

    def profile_key(self, pos) -> str:
        return "RPS_OPTIONS_AUTO_SELECTOR" if pos["strategy"] == AUTO_SELECTOR else "OTHER"

    def evaluate(self, pos, ctx, marks, thesis_break: Optional[str] = None) -> Optional[dict]:
        from apps.strategies.option_analytics import finflock_options as fo
        from apps.strategies.option_analytics.gate_runtime import (decision_payload, evaluate_exit, exit_config,
                                                                   fallback_time_exit_due)
        if ctx.bar_end is None:
            return None                      # 60 s monitor tick: the gate decides once per completed 5-minute bar
        d = _json(pos.get("detail"))
        legs = _json(pos["legs"])
        ep = _json(pos["exit_plan"])
        expiry = date.fromisoformat(str(ep.get("expiry") or legs[0]["expiry"])[:10])
        bar_end = _aware(ctx.bar_end)
        if thesis_break:
            ctx.store.log_decision(ctx.run_id, pos["strategy"], pos["position_id"], "MANAGEMENT", "THESIS_BREAK_INFO",
                                   thesis_break + " (information only: credit structures exit on the existing gate)")
        mult = float(pos.get("multiplier") or d.get("multiplier") or 0)
        qty = float(pos.get("quantity") or 0)
        units = int(round(qty * mult)) if mult else 0
        lot_units = d.get("lot_units") or units
        delayed = ctx.ms.market_data_type == 3
        profile, cfg = exit_config({}, self.profile_key(pos), lot_units=lot_units or 1, delayed_quotes=delayed,
                                   delayed_max_age=self.delayed_max_age)
        position = None
        if units > 0 and all(l.get("entry_price") is not None for l in legs):
            try:
                gate_legs = tuple(fo.Leg(symbol=str(l.get("con_id")), strike=float(l["strike"]), right=fo.Right(l["right"]),
                                         side=fo.Side.SHORT if l["side"] == "SELL" else fo.Side.LONG, qty=units,
                                         entry_price=float(l["entry_price"])) for l in legs)
                sides = {r: sorted(g.side.value for g in gate_legs if g.right.value == r) for r in ("P", "C")}
                if all(v in ([], ["LONG", "SHORT"]) for v in sides.values()):
                    position = fo.Position(position_id=pos["position_id"],
                                           structure=fo.Structure[STRUCTURE_KEYS.get(d.get("source_strategy") or pos["strategy"],
                                                                                     "IRON_CONDOR").replace("DELTA_", "")],
                                           legs=gate_legs, expiry=expiry, entry_time=_aware(pos["opened_at"]))
                    if position.entry_credit <= 0 or position.max_loss <= 0:
                        position = None
            except (ValueError, KeyError):
                position = None
        if position is None:
            # Same fallback as the live engine: never ride into expiry.
            if fallback_time_exit_due(bar_end=bar_end, expiry=expiry, parameters={}):
                return {"rule": "EXPIRY_TIME_EXIT", "reason": "Expiry-day exit (existing engine fallback; structure not modelled by the gate)"}
            return None
        if ctx.ms.spot is None:
            return {"hold": True, "alert": True, "reason": "Exit gate cannot run: no live index price"}
        quotes = {}
        for l in marks.get("legs") or []:
            if l.get("bid") is not None and l.get("ask") is not None:
                quotes[str(l.get("con_id"))] = fo.LegQuote(float(l["bid"]), float(l["ask"]), _aware(l.get("quote_ts")) or bar_end)
        snap = fo.MarketSnapshot(ts=bar_end, spot=float(ctx.ms.spot), quotes=quotes,
                                 atr14=float(d["atr14_entry"]) if d.get("atr14_entry") not in (None, "") else None)
        gate = fo.ExitGate(cfg, self.calendar_factory())
        decision, saved = evaluate_exit(gate, position, snap, d.get("exit_gate_state"))
        d["exit_gate_state"] = saved
        d["last_exit_check"] = decision_payload(decision, profile=profile, stop_level=gate.stop_cost_to_close(position))
        d["last_exit_check"]["at"] = bar_end.isoformat()
        ctx.store.update_position(pos["position_id"], detail=json.dumps(jsonable(d)))
        if decision.is_exit:
            return {"rule": decision.reason.value, "reason": decision.ledger_text(), "alert": bool(decision.alert)}
        if decision.action == fo.ExitAction.DEFER and decision.alert:
            return {"hold": True, "alert": True, "reason": decision.ledger_text()}
        return None
