"""Fixed-Weight Rebalance on NSE cash equities (reference section 13)."""
# Ported from the analysts' reference implementation finflock_strategy_engine.py (Strategy Engine v2.0.0).
# Quant logic is copied unchanged; every deliberate change is listed in docs/strategy-engine/QUANT_CHANGES.md.
from __future__ import annotations

import abc
import copy
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Optional

import numpy as np
from ..data_hub import Input
from .base import Opportunity, Strategy, fact


# 13 FIXED-WEIGHT REBALANCE (cash-market portfolio from IBKR positions and quotes - never from options data)
class FixedWeightRebalance(Strategy):
    """Target weights per NSE cash symbol (configured). Value each holding at the live IBKR mid; drift =
    actual weight - target weight. Rebalance when any |drift| >= 5 points: trade each holding back to target,
    skipping trades under the minimum value (fixed costs) and refusing targets above the 40% concentration cap.
    Costs: brokerage + STT + exchange + stamp + GST per order. Requires IBKR positions, account value and stock
    quotes; with no target portfolio configured the strategy reports itself unavailable."""
    sid = "fixed_weight_rebalance"
    instrument = "EQUITIES"
    defined_risk = False

    def missing_inputs(self, ms):
        return [k for k in ("account", "positions") if not ms.inputs.get(k, Input(k, False)).available]

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        tw = p["target_weights"] or {}
        if not tw:
            return {"signal": False, "signal_checks": [fact("FW0", "Target portfolio defined", "signal", {}, None,
                    "fixed_weight_rebalance.target_weights is empty (UNDEFINED). Configure it to enable.")],
                    "opportunities": [], "explanation": "No target portfolio configured"}
        checks = [fact("FW1", "Target weights sum to 1", "signal", round(sum(tw.values()), 4), abs(sum(tw.values()) - 1) < 1e-6),
                  fact("FW2", f"No target above {p['max_single_weight']:.0%}", "risk", max(tw.values()), max(tw.values()) <= p["max_single_weight"])]
        nlv = (ms.account or {}).get("NetLiquidation")
        if nlv is None:
            return {"signal": False, "signal_checks": checks + [fact("FW3", "Account value from IBKR", "data", None, None)],
                    "opportunities": [], "explanation": "Account value unavailable"}
        capital = nlv * p["capital_fraction"]
        held = {pp["symbol"]: pp["position"] for pp in ms.broker_positions if pp["sec_type"] == "STK"}
        prices, missing = {}, []
        for sym in tw:
            qd = (ms.stocks.get(sym) or {}).get("quote") or {}
            mid = (qd["bid"] + qd["ask"]) / 2 if qd.get("bid") and qd.get("ask") else None
            if mid is None:
                missing.append(sym)
            prices[sym] = mid
        if missing:
            return {"signal": False, "signal_checks": checks + [fact("FW4", "Live quotes for every holding", "data", missing, None)],
                    "opportunities": [], "explanation": "Missing quotes: " + ", ".join(missing)}
        values = {s: held.get(s, 0) * prices[s] for s in tw}
        drift = {s: values[s] / capital - tw[s] for s in tw}
        worst = max(abs(x) for x in drift.values())
        checks.append(fact("FW5", f"Some weight drifted >= {p['drift_band']:.0%}", "signal", round(worst, 4), worst >= p["drift_band"],
                           threshold=p["drift_band"], comparator=">="))
        if worst < p["drift_band"]:
            return {"signal": False, "signal_checks": checks, "opportunities": [], "explanation": f"Largest drift {worst:.1%} inside the band"}
        opps = []
        for s in tw:
            target_qty = math.floor(tw[s] * capital / prices[s])
            dq = target_qty - held.get(s, 0)
            val = abs(dq) * prices[s]
            if dq == 0:
                continue
            side = "BUY" if dq > 0 else "SELL"
            turnover = val
            cost = cfg.value("economics.brokerage_per_order") + cfg.value("equity_costs.stt_rate") * turnover + \
                cfg.value("equity_costs.exchange_txn_rate") * turnover + (cfg.value("equity_costs.stamp_buy_rate") * turnover if side == "BUY" else 0) + \
                cfg.value("economics.gst_rate") * (cfg.value("economics.brokerage_per_order") + cfg.value("equity_costs.exchange_txn_rate") * turnover)
            qd = ms.stocks[s]["quote"]
            c2 = list(checks) + [fact("FW6", "Trade value >= minimum", "economics", round(val, 0), val >= p["min_trade_value_inr"],
                                      threshold=p["min_trade_value_inr"], comparator=">=")]
            opps.append(Opportunity(f"{self.sid}:{s}-{side}", self.sid, "EQUITIES", f"Rebalance {s}: {side} {abs(dq)} shares",
                                    [{"con_id": qd["con_id"], "sec_type": "STK", "symbol": s, "expiry": None, "strike": None, "right": None,
                                      "side": side, "ratio": 1, "bid": qd["bid"], "ask": qd["ask"], "quote_ts": qd["ts"]}],
                                    abs(dq), abs(dq), qd["ask"] if side == "BUY" else qd["bid"], None, None, val, None, None, None, False, c2,
                                    {"type": "rebalance"}, {"drift": drift[s], "target_weight": tw[s], "cost_inr": cost}, {}, side))
        return {"signal": True, "signal_checks": checks, "opportunities": opps, "explanation": f"Largest drift {worst:.1%}; {len(opps)} trades"}

    def manage(self, pos, ctx, marks):
        # Q10: a rebalance trade is complete once filled; the execution engine closes it on fill (no exit order).
        return None
