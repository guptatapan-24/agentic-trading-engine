"""RPS Options Auto Selector: chooses one validated peer structure (reference section 14)."""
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
from ..indicators import percentile_rank
from ..legacy_board import status_from_checks
from ..models import Candidate, CheckResult, CheckStatus, DecisionStatus, RuleMode, Structure
from .base import Strategy, fact, regime_fit
from .exits import manage_credit_position, manage_debit_position
from .options import board_leg


# 14 RPS OPTIONS AUTO SELECTOR (existing RPS / IV score / TQS from the Options Lab engine)
class RPSAutoSelector(Strategy):
    """Chooses ONE structure among the validated put spread, call spread, iron condor, iron butterfly and calendar
    candidates. Order of decision: (1) the existing engine's RPS and IV score must be available and pass the
    profile thresholds (RPS gate retired to ranking from stage 2, as in the board); (2) only structures the regime
    engine rates SUITABLE are considered; (3) the existing TQS routing applies to each - below 50 = no trade,
    50-70 = watch (shadow only), >= 70 = full; (4) the existing routing rule 'IV rank >= 60 favours condors and
    butterflies' uses the IBKR IV percentile when available; (5) the remaining candidate with the highest net EV
    per rupee of maximum loss is chosen. The explanation names every alternative and why it lost."""
    sid = "rps_auto_selector"

    def evaluate(self, ctx):
        cfg, ms = ctx.cfg, ctx.ms
        prof = cfg.profile(cfg.value("strategy_profiles.rps_auto_selector"))
        sc = ms.scores or {}
        rps, ivs = sc.get("rps"), sc.get("iv_score")
        sig = [CheckResult("P1", "RPS >= profile entry floor", "profile", rps, prof["rps_entry_floor"], ">=",
                           CheckStatus.UNAVAILABLE if rps is None else (CheckStatus.PASS if rps >= prof["rps_entry_floor"] else CheckStatus.FAIL),
                           RuleMode.ENFORCED if cfg.rollout_stage < 2 else RuleMode.RETIRED, "risk_profile_presets.json", "EXISTING_CONFIG"),
               CheckResult("P2", "IV score >= profile threshold", "profile", ivs, prof["rps_iv_score_threshold"], ">=",
                           CheckStatus.UNAVAILABLE if ivs is None else (CheckStatus.PASS if ivs >= prof["rps_iv_score_threshold"] else CheckStatus.FAIL),
                           RuleMode.ENFORCED, "risk_profile_presets.json", "EXISTING_CONFIG")]
        peers = getattr(ctx, "peer_results", {})
        pool, rejected = [], []
        for sid in ("put_credit_spread", "call_credit_spread", "iron_condor", "iron_butterfly", "calendar_call"):
            fit = regime_fit(sid, ctx.regime["confirmed"])
            for o in (peers.get(sid) or {}).get("opportunities", []):
                st = status_from_checks(o.checks)
                if fit["fit"] != "SUITABLE":
                    rejected.append(f"{o.candidate_id}: regime fit {fit['fit']}")
                elif st != DecisionStatus.ELIGIBLE:
                    rejected.append(f"{o.candidate_id}: own rules {st.value}")
                else:
                    pool.append(o)
        iv_hist = [b.close for b in ms.iv_history]
        iv_pct = percentile_rank(iv_hist, iv_hist[-1]) if iv_hist else None
        prefer_wings = iv_pct is not None and iv_pct >= 0.60
        scored = []
        for o in pool:
            t = ctx.scores.get_tqs(o, ctx.ms)
            tq = None if t is None else t["value"]
            band = None if tq is None else ("FULL" if tq >= 70 else "WATCH" if tq >= 50 else "NO_TRADE")
            scored.append((o, tq, band))
        chosen, why = None, []
        eligible = [(o, tq, b) for o, tq, b in scored if b == "FULL" and (tq or 0) >= prof["rps_tqs_threshold"]]
        if prefer_wings and any(o.strategy in ("iron_condor", "iron_butterfly") for o, _, _ in eligible):
            eligible = [x for x in eligible if x[0].strategy in ("iron_condor", "iron_butterfly")]
            why.append(f"IV percentile {iv_pct:.0%} >= 60%: condors and butterflies preferred (existing routing)")
        if eligible:
            chosen = max(eligible, key=lambda x: x[0].rank_key or -1e9)[0]
            why.append(f"Chosen {chosen.candidate_id}: highest net EV / max loss ({chosen.rank_key:.4f}) among FULL-band candidates")
        for o, tq, b in scored:
            if chosen is None or o.candidate_id != chosen.candidate_id:
                why.append(f"{o.candidate_id}: TQS {tq if tq is not None else 'unavailable'} band {b or 'UNAVAILABLE'}")
        why += rejected[:12]
        checks_sel = sig + [fact("AS1", "Existing engine TQS available for candidates", "quality",
                                 sum(1 for _, t, _ in scored if t is not None), None if not scored else any(t is not None for _, t, _ in scored),
                                 "FINFLOCK_SCORES_URL" if not ctx.scores.configured else ""),
                            fact("AS2", "A candidate in the FULL TQS band (>= 70)", "quality", None if chosen is None else "yes", chosen is not None
                                 if any(t is not None for _, t, _ in scored) else None, source="Existing TQS routing: full-size at 70, watch at 50",
                                 value_status="EXISTING_CONFIG")]
        if chosen is None:
            return {"signal": False, "signal_checks": checks_sel, "opportunities": [], "explanation": "; ".join(why) or "No validated structure"}
        o = copy.deepcopy(chosen)
        o.candidate_id = f"{self.sid}:{chosen.candidate_id}"
        o.source_strategy = chosen.strategy
        o.strategy = self.sid
        o.description = f"Auto Selector -> {chosen.description}"
        o.checks = list(chosen.checks) + checks_sel
        o.metrics["selection_explanation"] = why
        return {"signal": True, "signal_checks": checks_sel, "opportunities": [o], "explanation": why[0] if why else ""}

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks) if pos["entry_net"] and pos["entry_net"] > 0 else manage_debit_position(pos, ctx, marks)
