"""Structure eligibility per (instance, structure): may candidates be selected, and why not.

Checks: market data D1-D4; instance state S1 FLAT only (pending-order lock / open position), S2 positions in the
same family, S3 concurrent positions, S4 cooldown after a loss exit, S5 monitoring active; existing profile gates
P1 RPS floor (retired from stage 2, where RPS becomes a ranking input, plan s7) and P2 IV score; regime alignment
RA (Figure 3 whitelist) and RA2 (RANGE spread fallback, undefined: gap G5); R0 fixed decision time.
Any ENFORCED FAIL -> REJECTED, else any ENFORCED UNAVAILABLE -> AWAITING, else ELIGIBLE (SHADOW in shadow mode).
"""
from __future__ import annotations

from .checks import CheckResult, Status, make, status_from_checks
from .inputs import FAMILY, InstanceView, MarketInputs
from .registry import Config, RuleMode

PROFILE_SOURCE = "risk_profile_presets.json"


def display_state(status: str, run_mode: str) -> str:
    if status in ("ELIGIBLE", "SELECTED") and run_mode == "SHADOW":
        return "SHADOW"
    return status


def profile_checks(m: MarketInputs, inst: InstanceView, cfg: Config) -> list:
    th = inst.profile_thresholds or {}
    rps_mode = RuleMode.ENFORCED if cfg.rollout_stage < 2 else RuleMode.RETIRED
    out = []
    floor = th.get("rps_entry_floor")
    st = Status.NOT_CONFIGURED if floor is None else (Status.UNAVAILABLE if m.rps is None else (
        Status.PASS if m.rps >= floor else Status.FAIL))
    out.append(CheckResult("P1", "RPS >= instance entry floor", "profile", _r(m.rps), floor, ">=", st, rps_mode,
                           f"{PROFILE_SOURCE} ({inst.profile}); the engine's own rps_threshold",
                           "EXISTING_CONFIG", "Plan s7: RPS becomes a ranking input from stage 2"
                           if rps_mode == RuleMode.RETIRED else ""))
    iv_floor = th.get("rps_iv_score_threshold")
    st = Status.NOT_CONFIGURED if iv_floor is None else (Status.UNAVAILABLE if m.iv_score is None else (
        Status.PASS if m.iv_score >= iv_floor else Status.FAIL))
    out.append(CheckResult("P2", "IV score >= profile threshold (Q2 premium input)", "profile", _r(m.iv_score),
                           iv_floor, ">=", st, RuleMode.ENFORCED, f"{PROFILE_SOURCE} ({inst.profile})",
                           "EXISTING_CONFIG", "Plan s5: never binding in observed data"))
    return out


def state_checks(m: MarketInputs, inst: InstanceView, structure: str, cfg: Config) -> list:
    why = {"PENDING_ENTRY": "Pending-order lock: selection is frozen until the order resolves",
           "PENDING_EXIT": "Exit in progress", "OPEN": "Position open: only FLAT may evaluate (plan Figure 6)",
           "NOT_EVALUABLE": f"Engine state {inst.engine_state} cannot enter"}.get(inst.state, "")
    observed = inst.state if inst.state == inst.engine_state else f"{inst.state} (engine {inst.engine_state})"
    if inst.pending_order_ref:
        observed += f" ref {inst.pending_order_ref}"
    out = [make(cfg, "state.block_when_pending", "S1", "Instance is FLAT (no pending order, no open position)",
                "state", observed, "FLAT", "==", Status.PASS if inst.state == "FLAT" else Status.FAIL, why)]
    age_lim = cfg.value("state.max_monitoring_age_seconds")
    if not inst.enabled:
        st, obs, detail = Status.FAIL, "instance disabled", "A disabled instance is not monitored"
    elif inst.monitoring_age_s is None:
        st, obs, detail = Status.UNAVAILABLE, None, "No engine evaluation recorded for this instance"
    else:
        st = Status.PASS if inst.monitoring_age_s <= age_lim else Status.FAIL
        obs, detail = f"last evaluation {round(inst.monitoring_age_s)} s ago", "Proxy: latest StrategyRun (I8)"
    out.append(make(cfg, "state.require_monitoring_active", "S5", "Position monitoring active", "state",
                    obs, f"<= {age_lim} s", "==", st, detail))
    fam = FAMILY[structure]
    same = [p for p in inst.open_positions if FAMILY.get(p.structure) == fam]
    lim = cfg.value("state.max_positions_per_family")
    out.append(make(cfg, "state.max_positions_per_family", "S2", f"Open positions in family {fam}", "state",
                    len(same), lim, "<", Status.PASS if len(same) < lim else Status.FAIL,
                    "; ".join(f"{p.structure} {p.expiry} shorts {p.short_strikes}" for p in same)))
    limc = cfg.value("state.max_concurrent_positions")
    out.append(make(cfg, "state.max_concurrent_positions", "S3", "Concurrent open positions (instance)", "state",
                    len(inst.open_positions), limc, "<",
                    Status.PASS if len(inst.open_positions) < limc else Status.FAIL))
    cd = cfg.value("state.loss_exit_cooldown_minutes")
    if inst.last_loss_exit_at is None:
        st, obs = Status.PASS, "no loss exit recorded"
    else:
        minutes = (m.as_of - inst.last_loss_exit_at).total_seconds() / 60
        st, obs = (Status.PASS if minutes >= cd else Status.FAIL), round(minutes, 1)
    out.append(make(cfg, "state.loss_exit_cooldown_minutes", "S4", "Minutes since last loss exit", "state",
                    obs, cd, ">=", st))
    return out


def regime_alignment(regime: dict, structure: str, cfg: Config) -> list:
    r = regime["regime"]
    path = "regime.regime_whitelist"
    if r == "UNCLASSIFIED":
        return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r, "classified regime", "==",
                     Status.UNAVAILABLE, "; ".join(regime["reason"]))]
    if structure in regime["permitted_structures"]:
        return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r,
                     regime["permitted_structures"], "==", Status.PASS)]
    if structure == "IRON_BUTTERFLY":
        return [make(cfg, "regime.butterfly_home", "RA3", "Iron Butterfly regime home", "regime", r,
                     "regime home undefined", "==", Status.UNAVAILABLE,
                     "The plan places Iron Butterfly in no regime: awaiting a definition", mode=cfg.mode(path))]
    if r == "RANGE" and structure in ("PUT_CREDIT_SPREAD", "CALL_CREDIT_SPREAD"):
        return [make(cfg, "regime.range_spread_fallback", "RA2",
                     "RANGE: spread only if one condor side's premium is inadequate", "regime", r,
                     "adequacy threshold undefined (G5)", "==", Status.UNAVAILABLE,
                     "Gap G5: 'inadequate' is undefined, so a spread in RANGE awaits confirmation", mode=cfg.mode(path))]
    return [make(cfg, path, "RA", "Structure permitted by regime", "regime", r, regime["permitted_structures"],
                 "==", Status.FAIL, f"{structure} is not permitted in {r}")]


def evaluate_structures(m: MarketInputs, regime: dict, market_checks: list, instances: list, cfg: Config) -> list:
    """One record per (instance, structure the instance can trade)."""
    out = []
    decision_check = regime["_decision_check"]
    for inst in instances:
        for structure in inst.structures:
            checks = list(market_checks) + state_checks(m, inst, structure, cfg) + profile_checks(m, inst, cfg) \
                + regime_alignment(regime, structure, cfg) + [decision_check]
            status = status_from_checks(checks)
            out.append({
                "key": f"{inst.instance_id}:{structure}", "structure": structure,
                "instance_id": inst.instance_id, "instance_name": inst.name, "profile": inst.profile,
                "instance_state": inst.state, "status": status, "display_state": display_state(status, cfg.run_mode),
                "checks": [c.to_dict() for c in checks],
                "blocking": [c.label for c in checks if c.blocks],
                "awaiting": [c.label for c in checks if c.awaits],
                "shadow_flags": [c.label for c in checks if c.shadow_fail],
                "_checks": checks,
            })
    return out


def _r(x, n=2):
    return None if x is None else round(float(x), n)
