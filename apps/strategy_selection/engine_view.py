"""The engine's own verdict on a board candidate, computed with the engine's code (read only, no side effects).

For every candidate the board builds, this runs exactly what `option_analytics.runtime.rank_candidates` runs
for the same legs: the approved range/IV/breach entry signal (settlement breach at the breakevens, contract IV),
the causal P&L profile (POP and EV against hv20), the pre-filters (max entry loss, minimum POP, positive EV),
the market-state routing, the hard gates, the 14-factor TQS with its coverage, the decision band and the
selection score. Nothing here is re-implemented: the board shows the engine's numbers next to its own.
Any failure returns {"available": False, "reason": ...}; the board never breaks because of this view (fail open).
"""
from __future__ import annotations

import logging
from dataclasses import replace

logger = logging.getLogger(__name__)


def _engine_leg(leg):
    raw = dict(leg.raw or {})
    raw.update({"role": leg.role, "side": leg.side, "right": leg.right, "expiration": leg.expiry})
    return raw


def market_gate(observation: dict, parameters: dict) -> dict:
    """The engine's first gate: RPS against the instance's rps_threshold."""
    rps = observation.get("rps_base")
    threshold = parameters.get("rps_threshold")
    if rps is None or threshold is None:
        return {"rps": rps, "rps_threshold": threshold, "passed": None}
    return {"rps": rps, "rps_threshold": float(threshold), "passed": float(rps) >= float(threshold)}


def evaluate(*, structure, legs, parameters, lots, spot, observation, chain_rows, observed_at, expiry,
             capital) -> dict:
    try:
        return _evaluate(structure=structure, legs=legs, parameters=parameters, lots=lots, spot=spot,
                         observation=observation, chain_rows=chain_rows, observed_at=observed_at,
                         expiry=expiry, capital=capital)
    except Exception as exc:  # fail open: the board shows the engine view as unavailable
        logger.warning("strategy_selection: engine view failed for %s %s: %s", structure, expiry, exc)
        return {"available": False, "reason": f"Engine view unavailable: {exc}"}


def _evaluate(*, structure, legs, parameters, lots, spot, observation, chain_rows, observed_at, expiry, capital):
    from apps.strategies.option_analytics.entry_signal import DecisionEntrySignal, atm_surface
    from apps.strategies.option_analytics.payoff import profit_boundaries
    from apps.strategies.option_analytics import runtime
    from apps.strategies.option_analytics.selection import (
        SelectionConfig, apply_gates, assign_decision_band, calculate_factors, calculate_selection_score,
        calculate_tqs, factor_coverage, route_strategies, unmeasured_factors,
    )

    if structure not in runtime.APPROVED_STRATEGIES:
        return {"available": False, "reason": f"{structure} is not graded by the engine selector"}
    if any(l.raw is None for l in legs):
        return {"available": False, "reason": "A leg has no engine chain row (missing quote)"}
    if not observation or observation.get("rps_base") is None:
        return {"available": False, "reason": "Engine RPS observation unavailable"}
    engine_legs = [_engine_leg(l) for l in legs]
    if any(not leg.get("iv") or not leg.get("bid") or not leg.get("ask") for leg in engine_legs):
        return {"available": False, "reason": "required exact contracts unavailable (engine rule)"}
    units = runtime._units(engine_legs, lots)
    if units is None:
        return {"available": False, "reason": "legs disagree on contract multiplier or lot size"}
    surface = atm_surface(chain_rows, spot)
    entry_iv = surface.get(expiry, {}).get("iv")
    if entry_iv is None:
        return {"available": False, "reason": "Measured option IV is required for the engine evaluation"}
    later = sorted(e for e in surface if e > expiry)
    observation = {**observation, "term_structure_slope": (surface[later[0]]["iv"] - entry_iv) if later else None}
    forecast = observation.get("hv20") or observation.get("realized_volatility_20")
    forecast_iv = float(forecast) if forecast and float(forecast) > 0 else None
    round_trip_cost = float(parameters.get("round_trip_cost_per_lot", 0) or 0) * len(engine_legs) * lots
    roles = runtime._strike_roles(engine_legs)
    lower, upper = profit_boundaries(runtime._payoff_legs(engine_legs, units), 0.0, float(spot))
    signal_evaluator = DecisionEntrySignal(parameters)
    signal = signal_evaluator.evaluate(
        spot=spot, observed_at=observed_at, surface=surface, chains=chain_rows,
        observation={**observation, "short_put_strike": roles["short_put"], "short_call_strike": roles["short_call"],
                     "long_put_strike": roles["long_put"], "long_call_strike": roles["long_call"],
                     "breakeven_lower": lower, "breakeven_upper": upper},
        expiry=expiry,
    )
    profile = runtime.candidate_profile(
        structure, engine_legs, spot=spot, observation=observation, units=units, round_trip_cost=round_trip_cost,
        entry_iv=entry_iv, forecast_iv=forecast_iv, expiration=expiry, observed_at=observed_at,
        parameters=parameters, config=signal_evaluator.config,
    )
    result = {
        "available": True, "units": units, "round_trip_cost": round_trip_cost,
        "cost_basis": "round_trip_cost_per_lot x legs x lots",
        "entry_signal": {k: signal.get(k) for k in (
            "entry_allowed", "iv_score", "iv_condition", "current_iv", "realized_volatility", "iv_rv_ratio",
            "iv_rank", "range_confidence", "upper_breach_probability", "lower_breach_probability",
            "either_breach_probability", "breach_boundary_basis", "reasons")},
        "breach_method": "settlement beyond breakevens at expiry, contract IV (engine)",
    }
    rejection = None
    if not signal.get("entry_allowed"):
        rejection = "Approved range/IV/breach entry blocked: " + "; ".join(signal.get("reasons") or [])
    if profile is None:
        rejection = rejection or "causal P&L profile unavailable"
    else:
        result["profile"] = {k: profile.get(k) for k in (
            "max_loss", "max_profit", "pop", "probability_loss", "expected_pnl", "breakevens", "entry_cashflow",
            "liquidity_penalty", "expected_downside")}
        max_entry_loss = float(parameters.get("rps_max_entry_loss", 0) or 0)
        minimum_pop = runtime._minimum_pop(parameters)
        config = SelectionConfig.from_parameters(parameters)
        if rejection is None and max_entry_loss > 0 and profile["max_loss"] > max_entry_loss:
            rejection = "maximum entry loss exceeded"
        if rejection is None and profile["pop"] < runtime._minimum_pop_for(structure, minimum_pop, config):
            rejection = "minimum POP not met"
        if rejection is None and runtime._boolean(parameters.get("rps_require_positive_ev", False)) \
                and profile["expected_pnl"] <= 0:
            rejection = "expected P&L is not positive"
        market = runtime.selection_market(observation, signal, capital)
        if signal.get("iv_rank") is None:
            config = replace(config, weights={**config.weights, "C1_IVRANK": 0})
        routed = route_strategies(market, config)
        candidate = runtime.selection_candidate({**profile, "entry_signal": signal})
        apply_gates(candidate, market, config)
        factors = calculate_factors(candidate, market)
        tqs = calculate_tqs(factors, config.weights)
        tqs_threshold = float(parameters.get("rps_tqs_threshold", 60) or 60)
        band, size = assign_decision_band(tqs, tqs_threshold, config)
        rar = candidate.net_expected_pnl / candidate.max_loss if candidate.max_loss > 0 else None
        candidate.tqs, candidate.risk_adjusted_return = tqs, rar
        min_net_pnl = float(parameters.get("rps_tqs_min_net_pnl", 0) or 0)
        result.update({
            "routed_order": routed, "routed": structure in routed,
            "gates": candidate.gates, "gate_failures": candidate.gate_failures, "graded_shortfalls": candidate.advisories,
            "tqs": tqs, "tqs_threshold": tqs_threshold, "tqs_coverage": factor_coverage(factors, config.weights),
            "tqs_unmeasured_factors": unmeasured_factors(factors, config.weights),
            "tqs_factors": {k: (None if v is None else round(float(v), 4)) for k, v in factors.items()},
            "decision_band": band, "size_multiplier": size, "net_expected_pnl": candidate.net_expected_pnl,
            "risk_adjusted_return": rar,
            "selection_score": calculate_selection_score(candidate, tqs_threshold) if rar is not None else None,
            "min_net_pnl": min_net_pnl,
        })
        if rejection is None and structure not in routed:
            rejection = "strategy was not routed by the approved market-state rules"
        if rejection is None and candidate.gate_failures:
            rejection = ", ".join(candidate.gate_failures)
        if rejection is None and not candidate.net_expected_pnl > min_net_pnl:
            rejection = f"net expected P&L {candidate.net_expected_pnl:.2f} not above the floor {min_net_pnl}"
    result["engine_would_accept"] = rejection is None
    result["engine_rejection"] = rejection
    return result
