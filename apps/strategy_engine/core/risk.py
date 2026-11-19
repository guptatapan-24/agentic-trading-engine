"""Portfolio risk checks R0-R8 and the stage machine (reference section 15)."""
# Ported from the analysts' reference implementation finflock_strategy_engine.py (Strategy Engine v2.0.0).
# Quant logic is copied unchanged; every deliberate change is listed in docs/strategy-engine/QUANT_CHANGES.md.
from __future__ import annotations

import json
import os
import threading
import uuid
from typing import Optional

from .legacy_board import status_from_checks
from .models import DecisionStatus
from .config import Config
from .strategies.base import EvalContext, Opportunity, fact


# 15 RISK MANAGER AND UNIFIED EVALUATION PIPELINE
STAGES = ["UNSUITABLE", "NO_SIGNAL", "REJECTED", "AWAITING_DATA", "VALIDATED", "APPROVED_FOR_REVIEW", "EXECUTION_ELIGIBLE"]


class RiskManager:
    """Portfolio-level controls (capital plan). Every check is ENFORCED; missing risk information fails safe."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def c(self, name):
        return self.cfg.value("capital." + name)

    def check(self, opp: Opportunity, ctx: EvalContext, open_pos: list, day_pnl: float) -> list:
        cfg, B = self.cfg, ctx.budget_nlv
        src = "Capital plan (EXISTING_CONFIG)"
        out = [fact("R0", "Maximum loss is known", "risk", None if opp.max_loss is None else round(opp.max_loss, 2),
                    None if opp.max_loss is None else True, "A candidate without a computable maximum loss is never approved", source=src)]
        out.append(fact("R1", "Defined-risk only policy", "risk", "defined" if opp.defined_risk else "open-ended",
                        opp.defined_risk or not self.c("defined_risk_only"), cfg.param("capital.defined_risk_only").source,
                        source=src, value_status="EXISTING_CONFIG"))
        live = [p for p in open_pos if p["status"] in ("OPEN", "PENDING_ENTRY", "PENDING_EXIT")]
        out.append(fact("R2", "Open + pending positions below the maximum", "risk", len(live), len(live) < self.c("max_positions"),
                        source=src, value_status="EXISTING_CONFIG", threshold=self.c("max_positions"), comparator="<"))
        mine = [p for p in live if p["strategy"] == opp.strategy]
        out.append(fact("R3", "Strategy instance is flat (no open or pending position)", "risk", len(mine), not mine,
                        "State machine: only FLAT instances may enter; prevents stacking and duplicates", value_status="PROPOSAL_FIXED"))
        if B is None:
            out.append(fact("R4", "Combined maximum loss within limit", "risk", None, None, "Account value unavailable"))
        else:
            used = sum((p["max_loss"] or 0) for p in live)
            lim = self.c("combined_max_loss_pct_nlv") * B
            new = used + (opp.max_loss or 0)
            out.append(fact("R4", f"Combined maximum loss <= {self.c('combined_max_loss_pct_nlv'):.0%} of NLV", "risk", round(new, 0),
                            None if opp.max_loss is None else new <= lim, source=src, value_status="EXISTING_CONFIG", threshold=round(lim, 0), comparator="<="))
            # Q12 (desk: use the more reliable reading): a NEUTRAL structure (condor, butterfly, calendar, straddle) can
            # lose on either side, so its maximum loss counts toward BOTH one-sided budgets; a NEUTRAL candidate is
            # checked against the larger of the two.
            def side_sum(side):
                return sum((p["max_loss"] or 0) for p in live
                           if json.loads(p["detail"] or "{}").get("direction") in (side, "NEUTRAL"))
            sides = [opp.direction] if opp.direction in ("LONG", "SHORT") else (["LONG", "SHORT"] if opp.direction == "NEUTRAL" else [])
            if sides:
                same = max(side_sum(s) for s in sides)
                lim1 = self.c("one_sided_max_loss_pct_nlv") * B
                out.append(fact("R5", f"One-sided maximum loss <= {self.c('one_sided_max_loss_pct_nlv'):.0%} of NLV", "risk",
                                round(same + (opp.max_loss or 0), 0), None if opp.max_loss is None else same + opp.max_loss <= lim1,
                                "Neutral structures count toward both sides" if opp.direction == "NEUTRAL" or any(
                                    json.loads(p["detail"] or "{}").get("direction") == "NEUTRAL" for p in live) else "",
                                source=src, value_status="EXISTING_CONFIG", threshold=round(lim1, 0), comparator="<="))
            dl = -self.c("daily_loss_limit_pct_nlv") * B
            out.append(fact("R6", "Today's P&L (realised + open marks) above the daily loss limit", "risk",
                            None if day_pnl is None else round(day_pnl, 0), None if day_pnl is None else day_pnl > dl,
                            "" if day_pnl is not None else "Open positions could not be marked (Q11: unrealised P&L is included)",
                            source=cfg.param("capital.daily_loss_limit_pct_nlv").source, threshold=round(dl, 0), comparator=">"))
        mine_ids = {lg.get("con_id") for lg in opp.legs if lg.get("con_id")}
        clash = [f"{q['strategy']} queued contract {cid} this cycle" for q in getattr(ctx, "queued", []) or []
                 for cid in q["con_ids"] if cid in mine_ids]
        for p in live:
            for lg in json.loads(p["legs"]):
                if lg.get("con_id") in mine_ids:
                    clash.append(f"{p['strategy']} holds contract {lg.get('con_id')}")
        out.append(fact("R7", "No conflicting or duplicate contract already held", "risk", clash or "none", not clash,
                        "Prevents two strategies stacking the same legs or offsetting each other"))
        avail = (ctx.ms.account or {}).get("AvailableFunds")
        need = opp.capital_required
        out.append(fact("R8", "Available funds cover the capital requirement", "risk",
                        None if avail is None else round(avail, 0), None if (avail is None or need is None) else avail >= need,
                        "Exact margin is re-checked with IBKR what-if immediately before submission",
                        source="IBKR AvailableFunds", threshold=None if need is None else round(need, 0), comparator=">="))
        return out


def stage_of(opp, fit, risk_checks, strat_mode, exec_allowed):
    own = status_from_checks(opp.checks)
    if own == DecisionStatus.REJECTED:
        return "REJECTED", [c.label for c in opp.checks if c.blocks]
    if own == DecisionStatus.AWAITING_CONFIRMATION:
        return "AWAITING_DATA", [c.label for c in opp.checks if c.awaits]
    r = status_from_checks(risk_checks)
    if r == DecisionStatus.REJECTED:
        return "VALIDATED", ["Risk: " + c.label for c in risk_checks if c.blocks]
    if r == DecisionStatus.AWAITING_CONFIRMATION:
        return "VALIDATED", ["Risk input missing: " + c.label for c in risk_checks if c.awaits]
    blockers = []
    if fit["fit"] != "SUITABLE":
        blockers.append(f"Regime fit {fit['fit']} (auto-execution needs SUITABLE)")
    if strat_mode != "AUTO":
        blockers.append(f"Strategy mode {strat_mode}")
    blockers += exec_allowed
    return ("EXECUTION_ELIGIBLE" if not blockers else "APPROVED_FOR_REVIEW"), blockers
