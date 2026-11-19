"""Preserved deployed-board PCS / CCS / Iron Condor pipeline: validation, legacy regime, eligibility, candidates,
ranking, audit and shadow records. Copied unchanged from the reference."""
# Ported from the analysts' reference implementation finflock_strategy_engine.py (Strategy Engine v2.0.0).
# Quant logic is copied unchanged; every deliberate change is listed in docs/strategy-engine/QUANT_CHANGES.md.
from __future__ import annotations

import abc
import copy
import functools
import hashlib
import json
import logging
import math
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Optional

import numpy as np
from .calendar import session_close_for
from .checks import compare, make
from .config import Config
from .costs import economics, fill_cost, price_and_costs
from .models import (Candidate, CheckResult, CheckStatus, DecisionStatus, InstanceState, Leg, MarketSnapshot,
                     Regime, RuleMode, Structure, jsonable)
from .pricing import breach_probabilities, bs_delta, loss_at_settlement, payoff_stats


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/validation.py
"""Module 2 - Data validation and freshness.

Purpose : decide whether the inputs a decision needs are present, current and executable.
Inputs  : MarketSnapshot, Config, Leg records (per candidate).
Logic   : spot age <= max_spot_age; band anchor date == previous trading session;
          ATR as-of == previous trading session; event calendar present and current;
          per leg: two-sided executable quote, quote age <= max_quote_age, bid-ask <= limit.
Outputs : [CheckResult] per market and per leg; calendar helpers (previous session, trading DTE).
Depends : config, checks, models.
Errors  : missing input -> UNAVAILABLE (blocks as AWAITING_CONFIRMATION when the rule is
          enforced); stale input -> FAIL. Nothing missing is treated as fresh.
"""


def previous_trading_session(trading_days: list, today: date) -> Optional[date]:
    prior = [d for d in trading_days if d < today]
    return max(prior) if prior else None


def trading_dte(trading_days: list, today: date, expiry: date) -> Optional[int]:
    """Trading sessions after today up to and including expiry (expiry must be a trading day)."""
    if expiry not in trading_days:
        return None
    return sum(1 for d in trading_days if today < d <= expiry)


def market_checks(snap: MarketSnapshot, cfg: Config) -> list:
    out = []
    today = snap.as_of.date()
    # Spot freshness
    age = (snap.as_of - snap.spot_ts).total_seconds() if (snap.spot_ts and snap.spot is not None) else None
    lim = cfg.value("data.max_spot_age_seconds")
    out.append(make(cfg, "data.max_spot_age_seconds", "D1", "Spot price is fresh", "data",
                    None if age is None else round(age), lim, "<=", compare(age, lim, "<="),
                    "Spot timestamp missing" if age is None else ""))
    # Daily anchor = previous trading session
    prev = previous_trading_session(snap.trading_days, today)
    if snap.anchor_date is None or prev is None:
        st = CheckStatus.UNAVAILABLE
    else:
        st = CheckStatus.PASS if snap.anchor_date == prev else CheckStatus.FAIL
    out.append(make(cfg, "data.require_anchor_previous_session", "D2", "Band anchor is the previous session close",
                    "data", snap.anchor_date, prev, "==", st,
                    f"Band centre {snap.anchor_close} (anchor {snap.anchor_date}); previous session {prev}"))
    # ATR as-of = previous trading session
    if snap.atr is None or snap.atr_asof is None or prev is None:
        st = CheckStatus.UNAVAILABLE
    else:
        st = CheckStatus.PASS if snap.atr_asof == prev else CheckStatus.FAIL
    out.append(make(cfg, "data.require_atr_previous_session", "D3", "ATR includes the previous session",
                    "data", snap.atr_asof, prev, "==", st, f"ATR {snap.atr}"))
    # Event calendar availability
    if snap.events is None or snap.events_asof is None:
        st, obs = CheckStatus.UNAVAILABLE, None
    else:
        st, obs = (CheckStatus.PASS if snap.events_asof >= today else CheckStatus.FAIL), snap.events_asof
    out.append(make(cfg, "data.require_event_calendar", "D4", "Event calendar loaded for today", "data",
                    obs, today, ">=", st))
    return out


def leg_checks(leg: Leg, cfg: Config, label_prefix: str) -> list:
    out = []
    executable = leg.bid is not None and leg.ask is not None and leg.bid > 0 and leg.ask >= leg.bid
    out.append(make(cfg, "data.max_quote_age_seconds", "D5a", f"{label_prefix}: two-sided executable quote",
                    "data", f"bid {leg.bid} / ask {leg.ask}", "bid > 0 and ask >= bid", "is",
                    CheckStatus.PASS if executable else CheckStatus.UNAVAILABLE,
                    "" if executable else "Missing or invalid quote: candidate cannot be priced"))
    lim = cfg.value("data.max_quote_age_seconds")
    out.append(make(cfg, "data.max_quote_age_seconds", "D5b", f"{label_prefix}: quote age", "data",
                    None if leg.quote_age_s is None else round(leg.quote_age_s), lim, "<=",
                    compare(leg.quote_age_s, lim, "<=")))
    pct = None
    if executable:
        mid = (leg.bid + leg.ask) / 2
        pct = (leg.ask - leg.bid) / mid if mid > 0 else None
    lim2 = cfg.value("data.max_bid_ask_pct_of_mid")
    out.append(make(cfg, "data.max_bid_ask_pct_of_mid", "D6", f"{label_prefix}: bid-ask as share of mid", "data",
                    None if pct is None else round(pct, 4), lim2, "<=", compare(pct, lim2, "<=")))
    return out


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/regime.py
"""Module 1 - Market-regime classification (Improvement Plan Section 7, Figure 3).

Purpose : classify the market before any structure is considered.
Inputs  : MarketSnapshot (spot, session open/high/low, completed daily closes, ATR,
          anchor close, IV score, realised vol, IV change, event calendar), Config.
Logic   : Q1 shock/event  : |open - previous close| > shock_range_atr x ATR, or
                            (high - low) > shock_range_atr x ATR, or a scheduled event today
                            -> EXPANSION (no new trade). IV jump: threshold undefined (G3).
          Q2 premium      : IV/RV threshold undefined (G4) -> displayed, cannot assign
                            LOW_PREMIUM; IV score is checked per instance profile and
                            credit-vs-cost per candidate (eligibility / economics modules).
          Q3 direction    : two-session move = spot - close two sessions back, in ATR units.
                            >= +T -> UP_TREND, <= -T -> DOWN_TREND, else RANGE (T = trend
                            threshold, proposal test range 1.0-1.5).
          Missing spot/ATR/closes/calendar -> UNCLASSIFIED (never treated as RANGE).
Outputs : dict with regime, node results, supporting inputs, permitted structures,
          decision-time check.
Depends : config, checks, models.
"""


def _atr_units(move, atr):
    return None if move is None or not atr else move / atr


def decision_time_check(now: datetime, cfg: Config):
    times = cfg.value("regime.decision_times")
    hhmm = now.strftime("%H:%M")
    nxt = next((t for t in times if t > hhmm), None)
    st = CheckStatus.PASS if hhmm in times else CheckStatus.FAIL
    return make(cfg, "regime.decision_times", "R0", "Evaluation at a fixed decision time", "regime",
                hhmm, times, "in", st,
                "" if st == CheckStatus.PASS else f"Next decision time {nxt or 'tomorrow 09:45'}")


def legacy_classify(snap: MarketSnapshot, cfg: Config) -> dict:
    atr, spot = snap.atr, snap.spot
    closes = [c for c in snap.daily_closes if c[1] is not None]
    prev_close = closes[-1][1] if len(closes) >= 1 else None
    close_2 = closes[-2][1] if len(closes) >= 2 else None
    close_3 = closes[-3][1] if len(closes) >= 3 else None
    shock_k = cfg.value("regime.shock_range_atr")
    trend_t = cfg.value("regime.trend_threshold_atr_2s")

    gap = abs(snap.session_open - prev_close) if (snap.session_open is not None and prev_close is not None) else None
    day_range = (snap.session_high - snap.session_low) if (snap.session_high is not None and snap.session_low is not None) else None
    shock_lim = shock_k * atr if atr else None
    events_today = None if snap.events is None else [e for e in snap.events if e.event_date == snap.as_of.date()]

    q1 = [
        make(cfg, "regime.shock_range_atr", "R1a", "Opening gap vs previous close", "regime",
             None if gap is None else round(gap, 2), None if shock_lim is None else round(shock_lim, 2), "<=",
             compare(gap, shock_lim, "<="), f"{shock_k} x ATR"),
        make(cfg, "regime.shock_range_atr", "R1b", "Session range so far", "regime",
             None if day_range is None else round(day_range, 2), None if shock_lim is None else round(shock_lim, 2),
             "<=", compare(day_range, shock_lim, "<="), f"{shock_k} x ATR"),
        make(cfg, "data.require_event_calendar", "R1c", "No scheduled event today", "regime",
             None if events_today is None else [e.name for e in events_today], "none", "==",
             CheckStatus.UNAVAILABLE if events_today is None else
             (CheckStatus.PASS if not events_today else CheckStatus.FAIL)),
        make(cfg, "regime.iv_jump_threshold", "R1d", "IV jump", "regime", snap.iv_change_pct,
             cfg.value("regime.iv_jump_threshold"), "<=", compare(snap.iv_change_pct, cfg.value("regime.iv_jump_threshold"), "<=")),
    ]
    iv_rv = (snap.atm_iv_by_expiry and snap.realised_vol and
             (sorted(snap.atm_iv_by_expiry.items())[0][1] / snap.realised_vol)) or None
    q2 = [
        make(cfg, "regime.iv_rv_min_ratio", "R2a", "Front-expiry ATM IV / realised vol", "regime",
             None if iv_rv is None else round(iv_rv, 3), cfg.value("regime.iv_rv_min_ratio"), ">=",
             compare(iv_rv, cfg.value("regime.iv_rv_min_ratio"), ">=")),
    ]
    move2 = (spot - close_2) if (spot is not None and close_2 is not None) else None
    m2 = _atr_units(move2, atr)
    q3 = [
        make(cfg, "regime.trend_threshold_atr_2s", "R3a", "Two-session move (ATR units)", "regime",
             None if m2 is None else round(m2, 3), trend_t, "|x| <",
             CheckStatus.UNAVAILABLE if m2 is None else (CheckStatus.PASS if abs(m2) < trend_t else CheckStatus.FAIL),
             "PASS = balanced; FAIL = trending (direction sets the regime)"),
    ]

    band = None
    if snap.anchor_close is not None and atr:
        h = snap.atr_multiplier * atr
        band = {"low": round(snap.anchor_close - h, 2), "high": round(snap.anchor_close + h, 2),
                "anchor_close": snap.anchor_close, "anchor_date": snap.anchor_date}
    band_pos = None
    if band and spot is not None:
        band_pos = "ABOVE" if spot > band["high"] else "BELOW" if spot < band["low"] else "INSIDE"

    supporting = {
        "spot": spot, "previous_close": prev_close, "atr": atr, "atr_asof": snap.atr_asof,
        "move_today_atr": None if (spot is None or prev_close is None or not atr) else round((spot - prev_close) / atr, 3),
        "move_prev_session_atr": None if (prev_close is None or close_2 is None or not atr) else round((prev_close - close_2) / atr, 3),
        "move_two_session_atr": None if m2 is None else round(m2, 3),
        "move_three_session_atr": None if (spot is None or close_3 is None or not atr) else round((spot - close_3) / atr, 3),
        "band": band, "spot_vs_band": band_pos, "rps": snap.rps, "iv_score": snap.iv_score,
        "iv_rv_ratio": None if iv_rv is None else round(iv_rv, 3), "iv_change_pct": snap.iv_change_pct,
        "events_today": None if events_today is None else [e.name for e in events_today],
        "upcoming_events": None if snap.events is None else
        [{"date": e.event_date, "name": e.name, "impact": e.impact} for e in snap.events if e.event_date >= snap.as_of.date()],
    }

    # --- classification (explicit order of Figure 3) ---
    required_missing = [n for n, v in (("spot", spot), ("ATR", atr), ("close two sessions back", close_2),
                                       ("event calendar", snap.events)) if v is None]
    reason = []
    if required_missing:
        regime = Regime.UNCLASSIFIED
        reason.append("Required input missing: " + ", ".join(required_missing))
    elif any(c.status == CheckStatus.FAIL for c in q1[:3]):
        regime = Regime.EXPANSION
        reason.append("Q1 shock/event condition met: " + "; ".join(c.label for c in q1[:3] if c.status == CheckStatus.FAIL))
    elif m2 >= trend_t:
        regime = Regime.UP_TREND
        reason.append(f"Two-session move {m2:+.2f} ATR >= +{trend_t}")
    elif m2 <= -trend_t:
        regime = Regime.DOWN_TREND
        reason.append(f"Two-session move {m2:+.2f} ATR <= -{trend_t}")
    else:
        regime = Regime.RANGE
        reason.append(f"Two-session move {m2:+.2f} ATR within +/-{trend_t}")
    if regime not in (Regime.UNCLASSIFIED, Regime.EXPANSION):
        reason.append("Q2 premium test not evaluable at market level (IV/RV threshold undefined, gap G4); "
                      "IV score checked per instance, credit vs cost per candidate")

    wl = cfg.value("regime.regime_whitelist")
    permitted = wl.get(regime.value, []) if regime != Regime.UNCLASSIFIED else []
    return {
        "regime": regime.value,
        "reason": reason,
        "nodes": {"Q1_shock_event": [c.to_dict() for c in q1], "Q2_premium": [c.to_dict() for c in q2],
                  "Q3_direction": [c.to_dict() for c in q3]},
        "supporting": supporting,
        "permitted_structures": permitted,
        "whitelist_mode": cfg.mode("regime.regime_whitelist").value,
        "decision_time": decision_time_check(snap.as_of, cfg).to_dict(),
        "provenance": snap.provenance,
    }


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/eligibility.py
"""Module 3 - Strategy (structure) eligibility.

Purpose : decide, per structure, whether candidates may be generated and why.
Inputs  : regime result (module 1), market checks (module 2), InstanceStatus for the
          instance the structure is routed to, MarketSnapshot, Config.
Logic   : (a) market data checks D1-D4; (b) instance state: no pending order, monitoring
          active, family not already open, concurrent-position limit, loss-exit cooldown;
          (c) existing profile gates (RPS floor - retired at stage 2; IV score threshold);
          (d) regime alignment with the Figure 3 whitelist; RANGE fallback for spreads is
          undefined (G5) -> AWAITING; (e) fixed decision time.
          Status: any ENFORCED FAIL -> REJECTED; else any ENFORCED UNAVAILABLE ->
          AWAITING_CONFIRMATION; else ELIGIBLE. Run mode SHADOW shows ELIGIBLE as SHADOW.
Outputs : {structure: {status, display_state, instance, checks[], shadow_flags[]}}.
Depends : config, checks, models, validation, regime.
"""


FAMILY = {Structure.IRON_CONDOR.value: "IRON_CONDOR", Structure.CALL_CREDIT_SPREAD.value: "CREDIT_SPREAD",
          Structure.PUT_CREDIT_SPREAD.value: "CREDIT_SPREAD"}


def status_from_checks(checks: list) -> DecisionStatus:
    if any(c.blocks for c in checks):
        return DecisionStatus.REJECTED
    if any(c.awaits for c in checks):
        return DecisionStatus.AWAITING_CONFIRMATION
    return DecisionStatus.ELIGIBLE


def display_state(status: DecisionStatus, run_mode: str) -> str:
    if status in (DecisionStatus.ELIGIBLE, DecisionStatus.SELECTED) and run_mode == "SHADOW":
        return "SHADOW"
    return status.value


def profile_checks(snap: MarketSnapshot, inst, cfg: Config) -> list:
    prof = cfg.profile(inst.profile)
    src = f"risk_profile_presets.json ({inst.profile})"
    rps_mode = RuleMode.ENFORCED if cfg.rollout_stage < 2 else RuleMode.RETIRED
    out = []
    rps_floor = prof["rps_entry_floor"]
    st = CheckStatus.UNAVAILABLE if snap.rps is None else (CheckStatus.PASS if snap.rps >= rps_floor else CheckStatus.FAIL)
    out.append(CheckResult("P1", "RPS >= profile entry floor", "profile", snap.rps, rps_floor, ">=", st, rps_mode,
                           src + "; s7 moves RPS to a ranking input from stage 2", "EXISTING_CONFIG",
                           "Existing gate retired at stage 2" if rps_mode == RuleMode.RETIRED else ""))
    iv_thr = prof["rps_iv_score_threshold"]
    st = CheckStatus.UNAVAILABLE if snap.iv_score is None else (CheckStatus.PASS if snap.iv_score >= iv_thr else CheckStatus.FAIL)
    out.append(CheckResult("P2", "IV score >= profile threshold (Q2 premium input)", "profile", snap.iv_score, iv_thr,
                           ">=", st, RuleMode.ENFORCED, src, "EXISTING_CONFIG",
                           "Never binding in observed data; proposal: drop or raise to 35/45/55 (calibratable)"))
    return out


def state_checks(snap: MarketSnapshot, inst, structure: str, cfg: Config) -> list:
    out = []
    # Improvement Plan Figure 6: only FLAT may evaluate; a pending order locks selection.
    pending = inst.state in (InstanceState.PENDING_ENTRY, InstanceState.PENDING_EXIT, InstanceState.SIGNAL)
    if pending:
        why = "Pending-order lock: selection is frozen until the order resolves"
    elif inst.state == InstanceState.OPEN:
        why = "Position open: state machine allows evaluation only when FLAT"
    else:
        why = ""
    out.append(make(cfg, "state.block_when_pending", "S1", "Instance is FLAT (no pending order, no open position)",
                    "state", f"{inst.state.value}" + (f" ({inst.pending_order_ref})" if inst.pending_order_ref else ""),
                    "FLAT", "==", CheckStatus.PASS if inst.state == InstanceState.FLAT else CheckStatus.FAIL, why))
    out.append(make(cfg, "state.require_monitoring_active", "S5", "Position monitoring active", "state",
                    inst.monitoring_active, True, "==",
                    CheckStatus.PASS if inst.monitoring_active else CheckStatus.FAIL))
    fam = FAMILY[structure]
    same = [p for p in inst.open_positions if FAMILY.get(p.structure) == fam]
    lim = cfg.value("state.max_positions_per_family")
    out.append(make(cfg, "state.max_positions_per_family", "S2", f"Open positions in family {fam}", "state",
                    len(same), lim, "<", CheckStatus.PASS if len(same) < lim else CheckStatus.FAIL,
                    "; ".join(f"{p.structure} {p.expiry} shorts {p.short_strikes}" for p in same)))
    limc = cfg.value("state.max_concurrent_positions")
    out.append(make(cfg, "state.max_concurrent_positions", "S3", "Concurrent open positions", "state",
                    len(inst.open_positions), limc, "<",
                    CheckStatus.PASS if len(inst.open_positions) < limc else CheckStatus.FAIL))
    cd = cfg.value("state.loss_exit_cooldown_minutes")
    if inst.last_loss_exit_ts is None:
        st, obs = CheckStatus.PASS, "no loss exit recorded"
    else:
        mins = (snap.as_of - inst.last_loss_exit_ts).total_seconds() / 60
        st, obs = (CheckStatus.PASS if mins >= cd else CheckStatus.FAIL), round(mins, 1)
    out.append(make(cfg, "state.loss_exit_cooldown_minutes", "S4", "Minutes since last loss exit", "state",
                    obs, cd, ">=", st))
    return out


def regime_alignment(regime: dict, structure: str, cfg: Config) -> list:
    r = regime["regime"]
    path = "regime.regime_whitelist"
    if r == Regime.UNCLASSIFIED.value:
        return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r, "classified regime", "is",
                     CheckStatus.UNAVAILABLE, "; ".join(regime["reason"]))]
    if structure in regime["permitted_structures"]:
        return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r,
                     regime["permitted_structures"], "contains", CheckStatus.PASS)]
    if r == Regime.RANGE.value and structure != Structure.IRON_CONDOR.value:
        return [make(cfg, "regime.range_spread_fallback", "RA2", "RANGE: spread only if one condor side's premium is inadequate",
                     "regime", r, "adequacy threshold undefined (G5)", "is", CheckStatus.UNAVAILABLE,
                     "Proposal allows either spread in RANGE as a fallback but does not define 'inadequate'",
                     mode=cfg.mode("regime.regime_whitelist"))]
    return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r, regime["permitted_structures"],
                 "contains", CheckStatus.FAIL, f"{structure} is not permitted in {r}")]


def evaluate_structures(snap: MarketSnapshot, regime: dict, market_checks: list, instances: list,
                        cfg: Config) -> dict:
    route = {s: inst for inst in instances for s in inst.structures}
    out = {}
    dt_check = decision_time_check(snap.as_of, cfg)
    for s in (Structure.IRON_CONDOR.value, Structure.PUT_CREDIT_SPREAD.value, Structure.CALL_CREDIT_SPREAD.value):
        inst = route.get(s)
        if inst is None:
            out[s] = {"structure": s, "status": DecisionStatus.REJECTED.value, "display_state": "REJECTED",
                      "instance_id": None, "checks": [], "reason": "No instance routes this structure"}
            continue
        checks = list(market_checks) + state_checks(snap, inst, s, cfg) + profile_checks(snap, inst, cfg) \
            + regime_alignment(regime, s, cfg) + [dt_check]
        st = status_from_checks(checks)
        out[s] = {
            "structure": s, "instance_id": inst.instance_id, "instance_name": inst.name, "profile": inst.profile,
            "instance_state": inst.state.value, "status": st.value, "display_state": display_state(st, cfg.run_mode),
            "checks": [c.to_dict() for c in checks],
            "blocking": [c.label for c in checks if c.blocks],
            "awaiting": [c.label for c in checks if c.awaits],
            "shadow_flags": [c.label for c in checks if c.shadow_fail],
            "_check_objs": checks,
        }
    return out


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/candidates.py
"""Module 4 - Trade candidate generation and candidate-level checks.

Purpose : build concrete strike/expiry candidates for every structure that is not
          rejected at structure level, then attach risk, cost and rule checks.
Inputs  : MarketSnapshot, option chain [OptionQuote], structure decisions (module 3),
          Config, EngineScoreProvider (TQS).
Logic   : Strike method by rollout stage (roadmap phase 3):
            stage < 3 -> EXISTING: short strike = |delta| closest to target_delta (0.20),
                         width = 100, universe = 21 strikes around ATM.
            stage = 3 -> PROPOSED (s8 Figure 4): expected move = ATR x sqrt(trading DTE);
                         short strike = farther of (spot +/- k x move) and target-delta strike,
                         rounded outward to the strike grid; widths from candidate set;
                         universe must contain short strike + widest wing (derived, G6).
          Expiries: every listed expiry that is a trading day; DTE rules are checks, so
          short-DTE expiries appear as REJECTED with the reason (not silently dropped).
          Candidate checks: leg quotes (D5/D6), strike in universe (K1), DTE (T1/T2),
          breach caps (B1/B2), POP floor (P3), TQS (Q1), net EV (E1), max loss (E2),
          credit/width (E3), credit/cost (E4), IC side-credit share (E5, undefined),
          net EV/max loss floor (E6, undefined).
Outputs : [Candidate] with metrics, metric_flags and checks.
Depends : config, checks, models, validation, risk, costs, eligibility.
"""


def _years(as_of: datetime, expiry) -> float:
    end = datetime.combine(expiry, session_close_for(expiry))
    return max((end - as_of).total_seconds(), 0.0) / (365.0 * 86400.0)


def _chain_index(chain):
    return {(q.expiry, q.right, q.strike): q for q in chain}


def _leg(idx, expiry, right, strike, side, as_of) -> Leg:
    q = idx.get((expiry, right, float(strike)))
    if q is None:
        return Leg(right, float(strike), side, expiry, None, None, None, None, None)
    age = (as_of - q.quote_ts).total_seconds() if q.quote_ts else None
    return Leg(right, float(strike), side, expiry, q.bid, q.ask, q.iv, q.oi, age)


def _round_out(x, step, right):
    return math.ceil(x / step) * step if right == "C" else math.floor(x / step) * step


def _delta_strike(snap, idx, expiry, right, T, sigma, r, q, target):
    strikes = sorted({k for (e, rt, k) in idx if e == expiry and rt == right})
    best, bestd = None, None
    for K in strikes:
        d = bs_delta(snap.spot, K, T, sigma, r, q, right)
        if d is None:
            continue
        diff = abs(abs(d) - target)
        if bestd is None or diff < bestd:
            best, bestd = K, diff
    return best


def _universe(snap, cfg, stage_proposed, short_dist_max, widest):
    step = cfg.value("strike_step")
    atm = round(snap.spot / step) * step
    if stage_proposed:
        half = math.ceil((short_dist_max + widest) / step)   # derived: never forced by window edge
        count = 2 * half + 1
        mode = "scale_with_dte"
    else:
        count = cfg.value("strikes.existing_strike_count")
        half = (count - 1) // 2
        mode = "fixed"
    return {"atm": atm, "low": atm - half * step, "high": atm + half * step, "count": count, "mode": mode}


def legacy_generate_candidates(snap: MarketSnapshot, chain: list, structures: dict, cfg: Config, tqs_provider) -> list:
    idx = _chain_index(chain)
    r, q = cfg.value("risk_free_rate"), cfg.value("dividend_yield")
    lot = cfg.value("lot_size")
    proposed = cfg.rollout_stage >= 3
    step = cfg.value("strike_step")
    out = []
    for s, sd in structures.items():
        if sd.get("instance_id") is None:
            continue
        for expiry in sorted(snap.expiries):
            dte = trading_dte(snap.trading_days, snap.as_of.date(), expiry)
            sigma = snap.atm_iv_by_expiry.get(expiry)
            T = _years(snap.as_of, expiry)
            if dte is None or sigma is None or T <= 0 or snap.spot is None:
                out.append(_unpriceable(s, sd, expiry, dte, cfg, "Expiry not a trading day, or ATM IV / spot missing"))
                continue
            target = cfg.value("strikes.ic_target_delta_abs") if (proposed and s == Structure.IRON_CONDOR.value) \
                else cfg.value("strikes.target_delta_abs")
            widths = cfg.value("strikes.width_candidates") if proposed else [cfg.value("strikes.existing_width")]
            sides = {"IRON_CONDOR": ["C", "P"], "CALL_CREDIT_SPREAD": ["C"], "PUT_CREDIT_SPREAD": ["P"]}[s]
            shorts, notes = {}, []
            move = (snap.atr * math.sqrt(dte)) if (proposed and snap.atr) else None
            for rt in sides:
                kd = _delta_strike(snap, idx, expiry, rt, T, sigma, r, q, target)
                if proposed:
                    k = cfg.value("strikes.k_multiplier")
                    raw = snap.spot + k * move if rt == "C" else snap.spot - k * move
                    km = _round_out(raw, step, rt)
                    pick = max(km, kd) if rt == "C" else min(km, kd)
                    notes.append(f"{rt}: k x move -> {km:.0f}, delta {target} -> {kd:.0f}; farther = {pick:.0f}")
                    shorts[rt] = pick
                else:
                    shorts[rt] = kd
                    notes.append(f"{rt}: |delta| {target} -> {kd:.0f} (existing method)")
            short_dist = max(abs(v - snap.spot) for v in shorts.values())
            uni = _universe(snap, cfg, proposed, short_dist, max(widths))
            for w in widths:
                legs = []
                for rt in sides:
                    ks = shorts[rt]
                    kl = ks + w if rt == "C" else ks - w
                    legs.append(_leg(idx, expiry, rt, ks, "SELL", snap.as_of))
                    legs.append(_leg(idx, expiry, rt, kl, "BUY", snap.as_of))
                cid = f"{s[:2]}-{expiry:%d%b}-" + "-".join(f"{int(l.strike)}{l.right}" for l in legs if l.side == "SELL") + f"-W{int(w)}"
                c = Candidate(cid, sd["instance_id"], Structure(s), expiry, dte, w, legs,
                              "horizon_scaled" if proposed else "target_delta_existing", notes[:])
                c.metrics.update({"expected_move_pts": None if move is None else round(move, 1),
                                  "universe": uni, "atm_iv": sigma, "T_years": T})
                _evaluate(c, snap, cfg, sd, tqs_provider, lot, r, q)
                out.append(c)
    return out


def _unpriceable(s, sd, expiry, dte, cfg, why):
    c = Candidate(f"{s[:2]}-{expiry:%d%b}-NA", sd["instance_id"], Structure(s), expiry, dte or 0, 0, [], "n/a", [why])
    c.metrics["checks"] = [make(cfg, None, "X0", "Candidate can be priced", "data", None, "inputs present", "is",
                                CheckStatus.UNAVAILABLE, why, mode=RuleMode.ENFORCED)]
    c.metrics["structure_checks"] = sd["_check_objs"]
    return c


def _evaluate(c: Candidate, snap, cfg: Config, sd, tqs_provider, lot, r, q):
    checks: list = []
    flags = c.metric_flags
    # --- data quality per leg
    for l in c.legs:
        checks += leg_checks(l, cfg, f"{l.side} {int(l.strike)}{l.right}")
    # --- strike universe
    uni = c.metrics["universe"]
    inside = all(uni["low"] <= l.strike <= uni["high"] for l in c.legs)
    checks.append(make(cfg, "strikes.universe_mode_proposed" if cfg.rollout_stage >= 3 else "strikes.method_existing",
                       "K1", "All legs inside the strike universe", "strikes",
                       f"{int(min(l.strike for l in c.legs))}-{int(max(l.strike for l in c.legs))}",
                       f"{int(uni['low'])}-{int(uni['high'])} ({uni['count']} strikes, {uni['mode']})", "within",
                       CheckStatus.PASS if inside else CheckStatus.FAIL,
                       "" if inside else "Strike forced beyond the universe edge", mode=RuleMode.ENFORCED))
    # --- DTE
    is_ic = c.structure == Structure.IRON_CONDOR
    checks.append(make(cfg, "dte.existing_min_dte", "T0", "Trading DTE >= existing minimum", "dte", c.trading_dte,
                       cfg.value("dte.existing_min_dte"), ">=", compare(c.trading_dte, cfg.value("dte.existing_min_dte"), ">=")))
    path = "dte.ic_min_dte" if is_ic else "dte.spread_min_dte"
    checks.append(make(cfg, path, "T1", "Trading DTE >= structure minimum", "dte", c.trading_dte, cfg.value(path), ">=",
                       compare(c.trading_dte, cfg.value(path), ">=")))
    checks.append(make(cfg, "dte.existing_max_dte", "T2a", "Trading DTE <= existing maximum", "dte", c.trading_dte,
                       cfg.value("dte.existing_max_dte"), "<=", compare(c.trading_dte, cfg.value("dte.existing_max_dte"), "<=")))
    checks.append(make(cfg, "dte.max_dte_cap", "T2", "Trading DTE <= proposed cap", "dte", c.trading_dte,
                       cfg.value("dte.max_dte_cap"), "<=", compare(c.trading_dte, cfg.value("dte.max_dte_cap"), "<=")))

    # --- pricing, costs, probabilities
    pc = price_and_costs(c.legs, lot, cfg)
    T = c.metrics["T_years"]
    vs = cfg.value("probability.volatility_source")
    sigma = c.metrics["atm_iv"] if vs == "atm_iv_flat" else snap.realised_vol
    c.metrics["model_vol"] = sigma
    c.metrics["model_vol_source"] = vs
    if pc is None:
        for k in ("credit_exec", "credit_inr", "max_loss_inr", "net_ev_inr", "pop", "breach_max_side"):
            flags[k] = "UNAVAILABLE"
    else:
        c.metrics.update({k: pc[k] for k in ("credit_exec", "credit_mid", "slippage_vs_mid_inr", "round_trip_cost", "n_fills")})
        c.metrics["cost_breakdown"] = pc["fills"]
        flags.update({"credit_exec": "CALCULATED (bid/ask)", "round_trip_cost": "ESTIMATED (exit at entry premium)"})
        legs_t = [(l.right, l.strike, l.side) for l in c.legs]
        ps = payoff_stats(snap.spot, T, sigma, r, q, legs_t, pc["credit_exec"], lot, pc["round_trip_cost"])
        econ = economics(pc["credit_exec"], c.width, ps["expected_loss_per_unit"] if ps else None, lot, pc["round_trip_cost"])
        c.metrics.update(econ)
        if ps:
            c.metrics.update({"pop": ps["pop"], "pop_net_of_cost": ps["pop_net_of_cost"],
                              "expected_loss_per_unit": ps["expected_loss_per_unit"]})
            flags.update({"pop": f"ESTIMATED ({vs} lognormal, G8)", "net_ev_inr": f"ESTIMATED ({vs} lognormal, G8)"})
        sc = next((l.strike for l in c.legs if l.right == "C" and l.side == "SELL"), None)
        sp = next((l.strike for l in c.legs if l.right == "P" and l.side == "SELL"), None)
        br = breach_probabilities(snap.spot, T, c.trading_dte, sigma, r, q, sc, sp, cfg.value("breach_measure"),
                                  cfg.value("breach_simulation_paths"), cfg.value("breach_steps_per_trading_day"),
                                  cfg.value("random_seed"))
        if br:
            c.metrics["breach"] = br
            sides = [v for v in (br["call_side"], br["put_side"]) if v is not None]
            c.metrics["breach_max_side"] = max(sides)
            c.metrics["breach_either"] = br["either_side"]
            flags["breach_max_side"] = f"ESTIMATED ({br['measure']}, {'MC' if br['paths'] else 'analytic'})"
        c.metrics["short_strike_distance_pts"] = {l.right: round(abs(l.strike - snap.spot), 1)
                                                  for l in c.legs if l.side == "SELL"}
        if c.metrics.get("expected_move_pts"):
            c.metrics["short_distance_in_moves"] = {k: round(v / c.metrics["expected_move_pts"], 2)
                                                    for k, v in c.metrics["short_strike_distance_pts"].items()}
    m = c.metrics
    # --- breach caps
    if is_ic:
        old_side = cfg.value("probability.ic_existing_per_side_breach")
        checks.append(make(cfg, "probability.ic_existing_per_side_breach", "B1x", "Per-side breach <= existing IC override",
                           "probability", _r(m.get("breach_max_side")), old_side, "<=", compare(m.get("breach_max_side"), old_side, "<=")))
        checks.append(make(cfg, "probability.ic_existing_two_sided_fallback", "B2x",
                           "Two-sided breach <= tighter one-sided cap (null fallback)", "probability",
                           _r(m.get("breach_either")), old_side, "<=", compare(m.get("breach_either"), old_side, "<=")))
        new_side = cfg.value("probability.ic_per_side_breach")
        checks.append(make(cfg, "probability.ic_per_side_breach", "B1", "Per-side breach <= IC per-side cap", "probability",
                           _r(m.get("breach_max_side")), new_side, "<=", compare(m.get("breach_max_side"), new_side, "<=")))
        tpath = "probability.ic_two_sided_breach_touch" if cfg.value("breach_measure") == "touch" else "probability.ic_two_sided_breach_itm"
        checks.append(make(cfg, tpath, "B2", "Two-sided breach <= explicit IC cap", "probability",
                           _r(m.get("breach_either")), cfg.value(tpath), "<=", compare(m.get("breach_either"), cfg.value(tpath), "<=")))
    else:
        lim = cfg.value("probability.spread_max_short_side_breach")
        checks.append(make(cfg, "probability.spread_max_short_side_breach", "B1", "Short-side breach <= one-sided cap",
                           "probability", _r(m.get("breach_max_side")), lim, "<=", compare(m.get("breach_max_side"), lim, "<=")))
    # --- POP floor (read with EV)
    pp = "probability.ic_min_pop" if is_ic else "probability.spread_min_pop"
    checks.append(make(cfg, pp, "P3", "POP >= structure floor", "probability", _r(m.get("pop")), cfg.value(pp), ">=",
                       compare(m.get("pop"), cfg.value(pp), ">=")))
    # --- TQS (engine input)
    tq = tqs_provider.get_tqs(c)
    m["tqs"] = None if tq is None else tq["value"]
    m["tqs_coverage"] = None if tq is None else tq["coverage"]
    flags["tqs"] = "UNAVAILABLE" if tq is None else tq["provenance"]
    if is_ic:
        floor = cfg.profile(sd["profile"])["rps_tqs_threshold"]
        checks.append(make(cfg, "quality.ic_tqs_floor_is_profile_floor", "Q1", "TQS >= profile floor (IC)", "quality",
                           m["tqs"], floor, ">=", compare(m["tqs"], floor, ">="),
                           f"Profile {sd['profile']}; coverage {m['tqs_coverage']}"))
    else:
        floor = cfg.value("quality.spread_tqs_floor")
        mode = None if cfg.value("quality.tqs_validated") else RuleMode.SHADOW
        checks.append(make(cfg, "quality.spread_tqs_floor", "Q1", "TQS >= spread floor (once validated)", "quality",
                           m["tqs"], floor, ">=", compare(m["tqs"], floor, ">="),
                           "Shadow until TQS is shown predictive" if mode else "", mode=mode))
    # --- economics
    ev_min = cfg.value("economics.net_ev_min_inr")
    checks.append(make(cfg, "economics.net_ev_min_inr", "E1", "Net EV after real costs >= floor", "economics",
                       _r(m.get("net_ev_inr"), 2), ev_min, ">=", compare(m.get("net_ev_inr"), ev_min, ">=")))
    if is_ic:
        checks.append(make(cfg, "economics.ic_existing_min_net_pnl", "E1x", "Net P&L >= existing IC override (-1,000)",
                           "economics", _r(m.get("net_ev_inr"), 2), cfg.value("economics.ic_existing_min_net_pnl"), ">=",
                           compare(m.get("net_ev_inr"), cfg.value("economics.ic_existing_min_net_pnl"), ">=")))
    budget = cfg.value("economics.max_loss_pct_nlv") * cfg.value("economics.nlv_inr")
    checks.append(make(cfg, "economics.max_loss_pct_nlv", "E2", "Max loss <= per-position budget", "economics",
                       _r(m.get("max_loss_inr"), 2), round(budget, 2), "<=", compare(m.get("max_loss_inr"), budget, "<="),
                       "Budget = max_loss_pct_nlv x NLV (NLV simulated)"))
    cw = "economics.ic_min_credit_to_width" if is_ic else "economics.spread_min_credit_to_width"
    f = cfg.value(cw)
    checks.append(make(cfg, cw, "E3", "Credit / wing width >= floor", "economics", _r(m.get("credit_to_width")), f, ">=",
                       compare(m.get("credit_to_width"), f, ">="),
                       f"Equivalent credit / max loss floor = {f / (1 - f):.3f}"))
    checks.append(make(cfg, "economics.min_credit_to_cost", "E4", "Credit / round-trip cost >= floor", "economics",
                       _r(m.get("credit_to_cost")), cfg.value("economics.min_credit_to_cost"), ">=",
                       compare(m.get("credit_to_cost"), cfg.value("economics.min_credit_to_cost"), ">=")))
    if is_ic:
        share = None
        if pc is not None:
            cc = sum(l.bid if l.side == "SELL" else -l.ask for l in c.legs if l.right == "C")
            pcr = sum(l.bid if l.side == "SELL" else -l.ask for l in c.legs if l.right == "P")
            tot = cc + pcr
            share = min(cc, pcr) / tot if tot > 0 else None
            m["side_credit"] = {"call": round(cc, 2), "put": round(pcr, 2)}
        checks.append(make(cfg, "economics.ic_min_side_credit_share", "E5", "Smaller side's share of credit", "economics",
                           _r(share), None, ">=", compare(share, None, ">=")))
    checks.append(make(cfg, "economics.min_net_ev_to_max_loss", "E6", "Net EV / max loss floor", "economics",
                       _r(m.get("net_ev_to_max_loss"), 4), None, ">=", compare(m.get("net_ev_to_max_loss"), None, ">=")))
    if pc is not None and pc["credit_exec"] <= 0:
        checks.append(make(cfg, None, "E0", "Executable credit is positive", "economics", round(pc["credit_exec"], 2), 0,
                           ">", CheckStatus.FAIL, mode=RuleMode.ENFORCED))
    m["checks"] = checks
    m["structure_checks"] = sd["_check_objs"]


def _r(x, n=4):
    return None if x is None else round(x, n)


def candidate_status(c: Candidate):
    allc = c.metrics["structure_checks"] + c.metrics["checks"]
    return status_from_checks(allc), allc


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/ranking.py
"""Module 7 - Candidate ranking.

Purpose : order candidates that pass every ENFORCED check; never rank a rejected one.
Inputs  : [(Candidate, DecisionStatus, checks)].
Logic   : Ranking key (Improvement Plan s7 of the audit / s5 of the plan: 'the decisive
          quantity is net expected P&L per unit of maximum loss, after real costs'):
            1. net_ev_to_max_loss  (descending)
            2. pop                  (descending)    - tie-break, documented
            3. breach_max_side      (ascending)     - tie-break, documented
          Ranked separately per instance (the two tests are never merged). Rank 1 -> SELECTED.
          The full optimiser weighting is not specified in the proposal (gap G18), so it is
          not re-implemented here.
Outputs : rank, rank_reason per candidate; ordered list per instance.
Depends : models.
"""


def rank_key(m: dict):
    return (-(m.get("net_ev_to_max_loss") or -1e9), -(m.get("pop") or 0), (m.get("breach_max_side") or 1))


def legacy_rank(evaluated: list) -> dict:
    """evaluated: list of dicts {candidate, status, checks}. Mutates status to SELECTED for rank 1."""
    by_instance = {}
    for e in evaluated:
        if e["status"] == DecisionStatus.ELIGIBLE:
            by_instance.setdefault(e["candidate"].instance_id, []).append(e)
    for inst, rows in by_instance.items():
        rows.sort(key=lambda e: rank_key(e["candidate"].metrics))
        for i, e in enumerate(rows, start=1):
            e["rank"] = i
            m = e["candidate"].metrics
            if i == 1:
                e["status"] = DecisionStatus.SELECTED
                e["rank_reason"] = (f"Highest net EV / max loss among eligible candidates for this instance "
                                    f"({m.get('net_ev_to_max_loss', 0):.4f})")
            else:
                top = rows[0]["candidate"].metrics
                e["rank_reason"] = (f"Eligible but ranks #{i}: net EV / max loss {m.get('net_ev_to_max_loss', 0):.4f} "
                                    f"vs {top.get('net_ev_to_max_loss', 0):.4f} for #1")
    for e in evaluated:
        e.setdefault("rank", None)
        if e["status"] == DecisionStatus.REJECTED:
            e.setdefault("rank_reason", "Not ranked: failed an enforced check (ranking never overrides a hard constraint)")
        elif e["status"] == DecisionStatus.AWAITING_CONFIRMATION:
            e.setdefault("rank_reason", "Not ranked: an enforced check could not be evaluated")
    return {k: [e["candidate"].candidate_id for e in v] for k, v in by_instance.items()}


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/audit.py
"""Module 8 - Decision explanation and audit logging.

Purpose : turn every evaluation into a self-contained, explainable record and persist it.
Inputs  : candidate evaluation rows (ranking output), structure decisions, regime, Config.
Logic   : per candidate - passed / failed / awaiting / not-configured / shadow-flag lists,
          each with observed value, threshold, comparator, rule mode, source and value status;
          a one-line reason; decision mode SHADOW_ONLY (run mode SHADOW) or HANDOFF_ELIGIBLE;
          data provenance (SIMULATED in this prototype).
          per run - run id, timestamp, config version, rollout stage, overrides, regime,
          structure statuses and candidate summaries -> AuditRepository.
Outputs : decision record dicts (API) and a persisted run record.
Depends : models, AuditRepository.
"""


def _cd(c):
    return c.to_dict()


def decision_record(row: dict, cfg, provenance: str) -> dict:
    cand = row["candidate"]
    checks = row["checks"]
    status: DecisionStatus = row["status"]
    failed = [_cd(c) for c in checks if c.blocks]
    awaiting = [_cd(c) for c in checks if c.awaits]
    shadow = [_cd(c) for c in checks if c.shadow_fail]
    passed = [_cd(c) for c in checks if c.mode == RuleMode.ENFORCED and c.status == CheckStatus.PASS]
    notconf = [_cd(c) for c in checks if c.status == CheckStatus.NOT_CONFIGURED]
    retired = [_cd(c) for c in checks if c.mode == RuleMode.RETIRED]
    if status == DecisionStatus.REJECTED:
        reason = "Rejected: " + "; ".join(f"{f['label']} ({f['observed']} vs {f['comparator']} {f['threshold']})" for f in failed[:4])
    elif status == DecisionStatus.AWAITING_CONFIRMATION:
        reason = "Awaiting confirmation: " + "; ".join(f"{a['label']} - {a['detail'] or 'input unavailable'}" for a in awaiting[:4])
    else:
        reason = row.get("rank_reason", "Eligible")
    shadow_only = cfg.run_mode == "SHADOW"
    display = status.value
    if status in (DecisionStatus.SELECTED, DecisionStatus.ELIGIBLE) and shadow_only:
        display = "SHADOW"
    return {
        "candidate_id": cand.candidate_id,
        "instance_id": cand.instance_id,
        "structure": cand.structure.value,
        "expiry": cand.expiry,
        "decision": status.value,
        "display_state": display,
        "rank": row.get("rank"),
        "rank_reason": row.get("rank_reason"),
        "reason": reason,
        "decision_mode": "SHADOW_ONLY" if shadow_only else "HANDOFF_ELIGIBLE" if status in (DecisionStatus.SELECTED, DecisionStatus.ELIGIBLE) else "NOT_ACTIONABLE",
        "data_provenance": provenance,
        "counts": {"passed": len(passed), "failed": len(failed), "awaiting": len(awaiting),
                   "shadow_flags": len(shadow), "not_configured": len(notconf)},
        "passed": passed, "failed": failed, "awaiting": awaiting, "shadow_flags": shadow,
        "not_configured": notconf, "retired": retired,
        "all_checks": [_cd(c) for c in checks],
    }


def run_record(payload: dict, cfg) -> dict:
    digest = hashlib.sha256(json.dumps(jsonable(payload["inputs_fingerprint"]), sort_keys=True).encode()).hexdigest()[:16]
    return {
        "run_id": "RUN-" + uuid.uuid4().hex[:12].upper(),
        "evaluated_at": datetime.now().isoformat(timespec="seconds"),
        "market_as_of": payload["market"]["as_of"],
        "scenario_id": payload["market"]["scenario_id"],
        "data_provenance": payload["market"]["provenance"],
        "config_version": cfg.version, "rollout_stage": cfg.rollout_stage, "run_mode": cfg.run_mode,
        "overrides": cfg.overrides, "inputs_digest": digest,
        "regime": payload["regime"]["regime"],
        "structures": {k: v["status"] for k, v in payload["structures"].items()},
        "candidates": [{"candidate_id": d["candidate_id"], "decision": d["decision"], "rank": d["rank"],
                        "reason": d["reason"]} for d in payload["decisions"]],
    }


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/shadow.py
"""Module 9 - Shadow-mode evaluation.

Purpose : track every candidate (selected, eligible, rejected) without execution, so the
          proposal's validation questions can be answered later: do rejected candidates
          outperform accepted ones? do predicted POP / breach match outcomes?
Inputs  : decision rows from a run; later, a settlement price per expiry supplied by the
          caller (market data at expiry - NOT available in this prototype, so the board only
          accepts a user-entered hypothetical price, labelled HYPOTHETICAL).
Logic   : record = legs, executable credit, round-trip cost, lot, predicted POP / breach /
          net EV, decision and the shadow flags that would have rejected it.
          outcome  = (credit - settlement loss) x lot - round-trip cost   (at expiry)
          summary  = per decision group: count, mean outcome, share profitable, mean predicted POP.
Outputs : shadow records; outcome dicts; summary dict.
Depends : risk (loss_at_settlement), ShadowRepository.
"""


def records_from_run(run_id: str, rows: list, decisions: list, cfg) -> list:
    dmap = {d["candidate_id"]: d for d in decisions}
    out = []
    for r in rows:
        c = r["candidate"]
        d = dmap[c.candidate_id]
        m = c.metrics
        out.append({
            "shadow_id": f"{run_id}:{c.candidate_id}",
            "run_id": run_id, "recorded_at": datetime.now().isoformat(timespec="seconds"),
            "candidate_id": c.candidate_id, "instance_id": c.instance_id, "structure": c.structure.value,
            "expiry": c.expiry.isoformat(), "legs": [{"right": l.right, "strike": l.strike, "side": l.side} for l in c.legs],
            "lot": cfg.value("lot_size"), "credit_exec": m.get("credit_exec"), "round_trip_cost": m.get("round_trip_cost"),
            "predicted_pop": m.get("pop"), "predicted_breach_max_side": m.get("breach_max_side"),
            "predicted_net_ev": m.get("net_ev_inr"), "decision": d["decision"], "display_state": d["display_state"],
            "shadow_flags": [f["rule_id"] for f in d["shadow_flags"]],
            "executed": False, "outcome": None,
        })
    return out


def evaluate_outcome(record: dict, settlement_price: float, label: str = "HYPOTHETICAL") -> dict:
    if record.get("credit_exec") is None or record.get("round_trip_cost") is None or not record["legs"]:
        return {"status": "UNAVAILABLE", "reason": "candidate was never priced"}
    legs = [(l["right"], l["strike"], l["side"]) for l in record["legs"]]
    loss = float(loss_at_settlement(np.array([settlement_price]), legs)[0])
    pnl = (record["credit_exec"] - loss) * record["lot"] - record["round_trip_cost"]
    return {"status": "EVALUATED", "label": label, "settlement_price": settlement_price,
            "settlement_loss_per_unit": loss, "net_pnl_inr": pnl, "profitable": pnl > 0}


def summarise(records: list) -> dict:
    groups = {}
    for r in records:
        o = r.get("outcome")
        if not o or o.get("status") != "EVALUATED":
            continue
        g = "accepted" if r["decision"] in ("SELECTED", "ELIGIBLE") else "rejected"
        groups.setdefault(g, []).append((o["net_pnl_inr"], r.get("predicted_pop")))
    out = {}
    for g, v in groups.items():
        pnl = [x[0] for x in v]
        pops = [x[1] for x in v if x[1] is not None]
        out[g] = {"n": len(v), "mean_net_pnl_inr": sum(pnl) / len(v),
                  "share_profitable": sum(1 for x in pnl if x > 0) / len(v),
                  "mean_predicted_pop": (sum(pops) / len(pops)) if pops else None}
    out["note"] = "Hypothetical outcomes from user-entered settlement prices; not evidence of profitability."
    return out
