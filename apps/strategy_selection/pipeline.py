"""Strategy Selection pipeline (pure: no database, no gateway).

Fixed order: validate data -> classify regime -> structure eligibility -> candidates and strike sizing ->
probabilities and costs -> engine view -> hard checks -> rank survivors -> explain (decision records).
Returns the board payload served to the dashboard and stored on the run.
"""
from __future__ import annotations

import math
from datetime import date, datetime

from . import candidates as candidates_mod
from .checks import Status
from .eligibility import evaluate_structures
from .freshness import market_checks
from .inputs import MarketInputs
from .ranking import rank
from .regime import classify
from .registry import Config, RuleMode

DATA_LEGEND = {
    "CALCULATED": "from executable bid/ask",
    "ESTIMATED": "model output (lognormal settlement; breach analytic or Monte Carlo)",
    "ENGINE": "computed by the trading engine's own selector code",
    "UNAVAILABLE": "input missing; never treated as a pass",
}


def evaluate(m: MarketInputs, instances: list, cfg: Config) -> dict:
    freshness = market_checks(m, cfg)
    regime = classify(m, cfg)
    structures = evaluate_structures(m, regime, freshness, instances, cfg)
    cands = candidates_mod.generate(m, instances, structures, regime, cfg)
    ranking = rank(cands, cfg.run_mode)
    for rec in structures:
        mine = [c for c in cands if c.instance_id == rec["instance_id"] and c.structure == rec["structure"]]
        rec["counts"] = {s: sum(1 for c in mine if c.decision == s) for s in ("SELECTED", "ELIGIBLE", "AWAITING", "REJECTED")}
    decisions = {c.candidate_id: decision_record(c, m, cfg) for c in cands}
    top = []
    for inst in instances:
        winner = next((c for c in cands if c.instance_id == inst.instance_id and c.decision == "SELECTED"), None)
        top.append({"instance_id": inst.instance_id, "instance_name": inst.name,
                    "candidate_id": None if winner is None else winner.candidate_id,
                    "reason": winner.reason if winner else _no_trade_reason(inst, structures)})
    payload = {
        "market": _market(m),
        "freshness": [c.to_dict() for c in freshness],
        "regime": {k: v for k, v in regime.items() if not k.startswith("_")},
        "instances": [_instance(i, m) for i in instances],
        "structures": [{k: v for k, v in s.items() if not k.startswith("_")} for s in structures],
        "candidates": [_candidate(c) for c in cands],
        "decisions": decisions,
        "ranking": ranking,
        "top_candidates": top,
        "config": {"version": cfg.version, "rollout_stage": cfg.rollout_stage, "run_mode": cfg.run_mode,
                   "overrides": cfg.overrides, "parameters": cfg.parameters()},
        "exit_plan": _exit_plan(cfg),
        "legend": DATA_LEGEND,
    }
    return clean(payload)


def _no_trade_reason(inst, structures):
    mine = [s for s in structures if s["instance_id"] == inst.instance_id]
    blocked = sorted({b for s in mine for b in s["blocking"]})
    waiting = sorted({a for s in mine for a in s["awaiting"]})
    if blocked:
        return "No trade: " + "; ".join(blocked[:3])
    if waiting:
        return "No trade yet, awaiting: " + "; ".join(waiting[:3])
    return "No trade: no candidate passed every enforced check"


def _market(m: MarketInputs) -> dict:
    return {"underlying": m.underlying, "instrument_id": m.instrument_id, "as_of": m.as_of, "market_zone": m.market_zone,
            "provenance": m.provenance, "spot": m.spot, "spot_ts": m.spot_ts, "nlv": m.nlv, "currency": m.currency,
            "lot_size": m.lot_size, "expiries": m.expiries, "atm_iv_by_expiry": {k.isoformat(): v for k, v in m.atm_iv_by_expiry.items()},
            "realised_vol": m.realised_vol, "rps": m.rps, "iv_score": m.iv_score,
            "chain_strikes": len({(q.expiry, q.strike) for q in m.chain}), "errors": m.errors,
            "chain_source": m.extra.get("chain_source") or {"source": "IBKR", "captures": []},
            "engine_observation": {k: m.observation.get(k) for k in (
                "rps_base", "component_scores", "atr14_daily", "atr_support", "atr_resistance", "oi_support",
                "oi_resistance", "hv20", "expected_move", "iv_rank_252", "iv_rv_ratio", "feature_cutoff",
                "chain_features_available", "available_weight")} if m.observation else {}}


def _instance(i, m) -> dict:
    return {"instance_id": i.instance_id, "name": i.name, "definition_key": i.definition_key,
            "structures": i.structures, "profile": i.profile, "profile_thresholds": i.profile_thresholds,
            "engine_state": i.engine_state, "state": i.state, "execution_mode": i.execution_mode, "enabled": i.enabled,
            "lots": i.lots, "pending_order_ref": i.pending_order_ref, "monitoring_age_s": i.monitoring_age_s,
            "last_loss_exit_at": i.last_loss_exit_at,
            "engine_path": getattr(i, "engine_path", "RANKED_TEMPLATES"),
            "engine_decision": getattr(i, "engine_decision", {}) or {},
            "open_positions": [{"structure": p.structure, "expiry": p.expiry, "short_strikes": p.short_strikes}
                               for p in i.open_positions],
            "engine_gate": {"rps": m.observation.get("rps_base") if m.observation else None,
                            "rps_threshold": i.parameters.get("rps_threshold"),
                            "iv_score_threshold": i.parameters.get("rps_iv_score_threshold"),
                            "tqs_threshold": i.parameters.get("rps_tqs_threshold"),
                            "min_net_pnl": i.parameters.get("rps_tqs_min_net_pnl"),
                            "round_trip_cost_per_lot": i.parameters.get("round_trip_cost_per_lot")}}


def _candidate(c) -> dict:
    return {"candidate_id": c.candidate_id, "instance_id": c.instance_id, "instance_name": c.instance_name,
            "structure": c.structure, "template_key": c.template_key, "expiry": c.expiry, "trading_dte": c.trading_dte,
            "width": c.width, "method": c.method, "legs": [l.to_dict() for l in c.legs], "notes": c.notes,
            "metrics": c.metrics, "metric_flags": c.flags, "decision": c.decision, "display_state": c.display_state,
            "rank": c.rank, "engine_rank": c.engine_rank, "reason": c.reason,
            "engine": {k: v for k, v in c.engine.items() if k not in ("tqs_factors",)},
            "engine_tqs_factors": c.engine.get("tqs_factors")}


def decision_record(c, m, cfg: Config) -> dict:
    allc = list(c.structure_checks) + list(c.checks)
    groups = {"failed": [], "awaiting": [], "shadow_flags": [], "passed": [], "not_configured": [], "retired": [], "info": []}
    for x in allc:
        d = x.to_dict()
        if x.mode == RuleMode.RETIRED:
            groups["retired"].append(d)
        elif x.blocks:
            groups["failed"].append(d)
        elif x.awaits:
            groups["awaiting"].append(d)
        elif x.shadow_fail:
            groups["shadow_flags"].append(d)
        elif x.status == Status.NOT_CONFIGURED:
            groups["not_configured"].append(d)
        elif x.status == Status.PASS:
            groups["passed"].append(d)
        else:
            groups["info"].append(d)
    actionable = c.decision in ("SELECTED", "ELIGIBLE")
    mode = "SHADOW_ONLY" if (actionable and cfg.run_mode == "SHADOW") else ("HANDOFF_ELIGIBLE" if actionable else "NOT_ACTIONABLE")
    return {"candidate_id": c.candidate_id, "decision": c.decision, "display_state": c.display_state, "rank": c.rank,
            "reason": c.reason, "decision_mode": mode, "data_provenance": m.provenance, **groups,
            "counts": {k: len(v) for k, v in groups.items()}}


def _exit_plan(cfg: Config) -> dict:
    def item(path, label):
        spec = cfg.spec(path)
        return {"param": path, "label": label, "value": spec["value"], "status": spec["status"], "source": spec.get("source")}
    return {"note": "Displayed with every candidate. Exits are an engine change that is on hold; the engine's current "
                    "exits (expiry rule, hold period, 3 profit soft exits) are unchanged.",
            "items": [item("exit_plan.loss_limit_credit_multiple", "Loss limit: spread value >= m x credit"),
                      item("exit_plan.profit_target_pct_max_profit", "Profit target: share of max profit"),
                      item("exit_plan.time_exit_buffer_points", "Time exit: close before the final session when a short strike is within a buffer of spot"),
                      item("exit_plan.emergency_bars", "Emergency: no fresh quotes for N bars while a short strike is within X")]}


def clean(value):
    """JSON-safe: dates to ISO strings, NaN/inf to None, tuples to lists, dict keys to str."""
    if isinstance(value, dict):
        return {str(k.isoformat() if hasattr(k, "isoformat") else k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [clean(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if hasattr(value, "is_finite"):  # Decimal
        return float(value) if value.is_finite() else None
    return value
