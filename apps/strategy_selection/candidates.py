"""Candidate generation and candidate-level checks.

Strike methods
  stage < 3  engine_template : the exact legs the engine's own selector would build for this template
                               (`option_execution.select_template_legs`: ATM-offset ladder, OI/volume screen)
             target_delta    : the analyst's reading of the existing method, |delta| target (0.20) with the
                               instance's strike_width (100) wing. Chain delta first, Black-Scholes as fallback.
  stage >= 3 horizon_scaled  : plan s8 Figure 4. expected move = ATR x sqrt(trading DTE); short strike = farther of
                               (spot +/- k x move) and the target-delta strike; widths from the candidate set.
Every listed expiry is priced; DTE rules are checks, so a short-dated expiry appears REJECTED with its reason,
never silently dropped. Iron Butterfly is generated only by engine_template (the plan defines no other method).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time
from decimal import Decimal
from typing import Optional

from . import costs, engine_view, probability
from .checks import Status, compare, make, status_from_checks
from .freshness import leg_checks, trading_dte
from .inputs import FAMILY, SIDES, ChainQuote, InstanceView, MarketInputs
from .registry import Config, RuleMode

EXPIRY_CLOSE = time(15, 30)


@dataclass
class Leg:
    right: str
    strike: float
    side: str
    role: str
    expiry: object
    quote: Optional[ChainQuote]

    @property
    def bid(self):
        return None if self.quote is None else self.quote.bid

    @property
    def ask(self):
        return None if self.quote is None else self.quote.ask

    @property
    def raw(self):
        return None if self.quote is None else self.quote.raw

    def to_dict(self):
        q = self.quote
        return {"side": self.side, "role": self.role, "right": self.right, "strike": self.strike,
                "expiry": self.expiry.isoformat(), "bid": None if q is None else q.bid,
                "ask": None if q is None else q.ask, "iv": None if q is None else q.iv,
                "delta": None if q is None else q.delta, "oi": None if q is None else q.oi,
                "volume": None if q is None else q.volume,
                "quote_age_s": None if (q is None or q.quote_age_s is None) else round(q.quote_age_s),
                "conid": None if q is None else q.conid}


@dataclass
class Candidate:
    candidate_id: str
    instance_id: int
    instance_name: str
    structure: str
    template_key: str
    expiry: object
    trading_dte: Optional[int]
    width: float
    method: str
    legs: list
    notes: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    flags: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)
    structure_checks: list = field(default_factory=list)
    engine: dict = field(default_factory=dict)
    decision: str = ""
    display_state: str = ""
    rank: Optional[int] = None
    engine_rank: Optional[int] = None
    reason: str = ""


def _years(as_of: datetime, expiry) -> float:
    end = datetime.combine(expiry, EXPIRY_CLOSE, tzinfo=as_of.tzinfo)
    return max((end - as_of).total_seconds(), 0.0) / (365.0 * 86400.0)


def _index(chain):
    return {(q.expiry, q.right, float(q.strike)): q for q in chain}


def _strikes(chain, expiry, right):
    return sorted({float(q.strike) for q in chain if q.expiry == expiry and q.right == right})


def _delta_strike(m, chain, expiry, right, target, T, sigma, r, q):
    best, best_diff = None, None
    for quote in chain:
        if quote.expiry != expiry or quote.right != right:
            continue
        d = quote.delta if quote.delta is not None else probability.bs_delta(m.spot, quote.strike, T, sigma, r, q, right)
        if d is None:
            continue
        diff = abs(abs(d) - target)
        if best_diff is None or diff < best_diff:
            best, best_diff = float(quote.strike), diff
    return best


def _round_out(x, step, right):
    return math.ceil(x / step) * step if right == "C" else math.floor(x / step) * step


def _strike_step(m, chain, expiry):
    if m.strike_step:
        return m.strike_step
    strikes = _strikes(chain, expiry, "C") or _strikes(chain, expiry, "P")
    gaps = [b - a for a, b in zip(strikes, strikes[1:]) if b > a]
    return min(gaps) if gaps else 50.0


def _template_legs(template_key, m, inst, expiry, idx):
    """Ask the engine which legs it would trade for this template and expiry."""
    from apps.strategies.option_execution import select_template_legs

    rows = (m.engine_chain_rows or {}).get(expiry)
    if not rows or m.spot is None:
        return None, "Engine chain rows unavailable for this expiry"
    chain = {"rows": rows, "expiration": expiry}
    try:
        legs = select_template_legs(template_key, {"main": chain, "near": chain, "far": chain}, inst.parameters,
                                    spot=Decimal(str(m.spot)))
    except Exception as exc:  # the engine helper is pure; any failure is reported, never raised
        return None, f"Engine template selection failed: {exc}"
    if not legs:
        return None, "Engine template found no liquid legs (OI / volume / price screen)"
    out = []
    for leg in legs:
        strike = float(leg["strike"])
        out.append(Leg(leg["right"], strike, leg["side"], leg["role"], expiry, idx.get((expiry, leg["right"], strike))))
    return out, ""


def _vertical(right, short, width, expiry, idx):
    long_strike = short + width if right == "C" else short - width
    return [Leg(right, short, "SELL", f"short_{'call' if right == 'C' else 'put'}", expiry, idx.get((expiry, right, short))),
            Leg(right, long_strike, "BUY", f"long_{'call' if right == 'C' else 'put'}", expiry,
                idx.get((expiry, right, long_strike)))]


def generate(m: MarketInputs, instances: list, structure_records: list, regime: dict, cfg: Config) -> list:
    idx = _index(m.chain)
    r, q = cfg.value("risk_free_rate"), cfg.value("dividend_yield")
    proposed = cfg.rollout_stage >= 3
    by_key = {rec["key"]: rec for rec in structure_records}
    out = []
    for inst in instances:
        for structure in inst.structures:
            rec = by_key[f"{inst.instance_id}:{structure}"]
            template_key = inst.parameters.get("_template_keys", {}).get(structure, structure)
            for expiry in m.expiries:
                dte = trading_dte(m.trading_days, m.as_of.date(), expiry)
                if dte is None:
                    dte = sum(1 for d in m.trading_days if m.as_of.date() < d <= expiry)
                T = _years(m.as_of, expiry)
                iv = m.atm_iv_by_expiry.get(expiry)
                step = _strike_step(m, m.chain, expiry)
                builds = []
                if not proposed:
                    legs, why = _template_legs(template_key, m, inst, expiry, idx)
                    builds.append(("engine_template", legs, [f"Engine template {template_key}"] if legs else [why]))
                    if structure != "IRON_BUTTERFLY" and m.spot is not None and T > 0 and iv:
                        target = cfg.value("strikes.target_delta_abs")
                        width = float(inst.parameters.get("strike_width") or cfg.value("strikes.existing_width"))
                        legs, notes = [], []
                        for right in SIDES[structure]:
                            short = _delta_strike(m, m.chain, expiry, right, target, T, iv, r, q)
                            if short is None:
                                legs = None
                                break
                            notes.append(f"{right}: |delta| {target} -> {short:g}")
                            legs += _vertical(right, short, width, expiry, idx)
                        builds.append(("target_delta", legs, notes or ["No delta available on the chain"]))
                elif structure != "IRON_BUTTERFLY" and m.spot is not None and m.atr and T > 0 and iv:
                    target = cfg.value("strikes.ic_target_delta_abs") if structure == "IRON_CONDOR" \
                        else cfg.value("strikes.target_delta_abs")
                    k = cfg.value("strikes.k_multiplier")
                    move = m.atr * math.sqrt(max(dte, 1))
                    shorts, notes = {}, []
                    for right in SIDES[structure]:
                        kd = _delta_strike(m, m.chain, expiry, right, target, T, iv, r, q)
                        km = _round_out(m.spot + k * move if right == "C" else m.spot - k * move, step, right)
                        pick = km if kd is None else (max(km, kd) if right == "C" else min(km, kd))
                        notes.append(f"{right}: k x move -> {km:g}, delta {target} -> {kd}; farther = {pick:g}")
                        shorts[right] = pick
                    for width in cfg.value("strikes.width_candidates"):
                        legs = []
                        for right in SIDES[structure]:
                            legs += _vertical(right, shorts[right], float(width), expiry, idx)
                        builds.append(("horizon_scaled", legs, notes + [f"expected move {move:.1f} pts"]))
                if not builds or all(b[1] is None for b in builds):
                    out.append(_unpriceable(inst, structure, template_key, expiry, dte, rec, cfg,
                                            "; ".join(n for b in builds for n in b[2]) or
                                            "Spot, ATM IV, ATR or chain missing for this expiry"))
                    continue
                for method, legs, notes in builds:
                    if legs is None:
                        out.append(_unpriceable(inst, structure, template_key, expiry, dte, rec, cfg,
                                                f"{method}: " + "; ".join(notes)))
                        continue
                    width = _width(legs)
                    shorts_txt = "-".join(f"{l.strike:g}{l.right}" for l in legs if l.side == "SELL")
                    cid = f"{inst.instance_id}-{structure[:2]}-{expiry:%d%b}-{shorts_txt}-W{width:g}-{method[:2].upper()}"
                    c = Candidate(cid, inst.instance_id, inst.name, structure, template_key, expiry, dte, width,
                                  method, legs, list(notes))
                    c.structure_checks = rec["_checks"]
                    _evaluate(c, m, inst, cfg, T, iv, step)
                    out.append(c)
    # De-duplicate: the same instance, structure, expiry and legs from two methods is one candidate.
    seen, unique = set(), []
    for c in out:
        key = (c.instance_id, c.structure, c.expiry, tuple((l.right, l.strike, l.side) for l in c.legs))
        if c.legs and key in seen:
            continue
        seen.add(key)
        unique.append(c)
    return unique


def _width(legs):
    widths = []
    for right in ("C", "P"):
        shorts = [l.strike for l in legs if l.right == right and l.side == "SELL"]
        longs = [l.strike for l in legs if l.right == right and l.side == "BUY"]
        if shorts and longs:
            widths.append(abs(longs[0] - shorts[0]))
    return max(widths) if widths else 0.0


def _unpriceable(inst, structure, template_key, expiry, dte, rec, cfg, why):
    c = Candidate(f"{inst.instance_id}-{structure[:2]}-{expiry:%d%b}-NA", inst.instance_id, inst.name, structure,
                  template_key, expiry, dte, 0.0, "n/a", [], [why])
    c.structure_checks = rec["_checks"]
    c.checks = [make(cfg, None, "X0", "Candidate can be built and priced", "data", None, "inputs present", "==",
                     Status.UNAVAILABLE, why, mode=RuleMode.ENFORCED)]
    c.engine = {"available": False, "reason": why}
    return c


def _evaluate(c: Candidate, m: MarketInputs, inst: InstanceView, cfg: Config, T, atm_iv, step):
    checks = []
    for leg in c.legs:
        checks += leg_checks(leg.quote, f"{leg.side} {leg.strike:g}{leg.right}", cfg)
    # Strike universe: the strikes the chain snapshot covers for this expiry.
    strikes = sorted(set(_strikes(m.chain, c.expiry, "C")) | set(_strikes(m.chain, c.expiry, "P")))
    lo, hi = (strikes[0], strikes[-1]) if strikes else (None, None)
    inside = bool(strikes) and all(lo <= l.strike <= hi for l in c.legs)
    checks.append(make(cfg, "strikes.existing_strike_count", "K1", "All legs inside the strike universe", "strikes",
                       f"{min(l.strike for l in c.legs):g}-{max(l.strike for l in c.legs):g}",
                       None if lo is None else f"{lo:g}-{hi:g} ({len(strikes)} strikes)", "==",
                       Status.UNAVAILABLE if lo is None else (Status.PASS if inside else Status.FAIL),
                       "" if inside else "A leg lies beyond the fetched strike window", mode=RuleMode.ENFORCED))
    family = FAMILY[c.structure]
    two_sided = family in ("IRON_CONDOR", "IRON_BUTTERFLY")
    checks.append(make(cfg, "dte.existing_min_dte", "T0", "Trading DTE >= existing minimum", "dte", c.trading_dte,
                       cfg.value("dte.existing_min_dte"), ">=", compare(c.trading_dte, cfg.value("dte.existing_min_dte"), ">=")))
    path = "dte.ic_min_dte" if two_sided else "dte.spread_min_dte"
    checks.append(make(cfg, path, "T1", "Trading DTE >= structure minimum", "dte", c.trading_dte, cfg.value(path),
                       ">=", compare(c.trading_dte, cfg.value(path), ">=")))
    checks.append(make(cfg, "dte.existing_max_dte", "T2a", "Trading DTE <= existing maximum", "dte", c.trading_dte,
                       cfg.value("dte.existing_max_dte"), "<=", compare(c.trading_dte, cfg.value("dte.existing_max_dte"), "<=")))
    checks.append(make(cfg, "dte.max_dte_cap", "T2", "Trading DTE <= proposed cap", "dte", c.trading_dte,
                       cfg.value("dte.max_dte_cap"), "<=", compare(c.trading_dte, cfg.value("dte.max_dte_cap"), "<=")))

    mt, flags = c.metrics, c.flags
    lot_size = None
    for leg in c.legs:
        if leg.raw and leg.raw.get("lot_size"):
            lot_size = int(Decimal(str(leg.raw["lot_size"])))
            break
    lot_size = lot_size or m.lot_size
    units = None if lot_size is None else inst.lots * lot_size
    r, q = cfg.value("risk_free_rate"), cfg.value("dividend_yield")
    vol_ev = m.realised_vol if cfg.value("probability.volatility_source") == "realised_vol" else atm_iv
    vol_breach = atm_iv if cfg.value("probability.breach_volatility_source") == "atm_iv" else vol_ev
    mt.update({"lots": inst.lots, "lot_size": lot_size, "units": units, "atm_iv": atm_iv,
               "realised_vol": m.realised_vol, "T_years": round(T, 6), "ev_vol_source": cfg.value("probability.volatility_source"),
               "ev_vol": vol_ev, "breach_vol": vol_breach, "strike_step": step,
               "expected_move_pts": round(m.atr * math.sqrt(max(c.trading_dte or 1, 1)), 1) if m.atr else None})
    priced = costs.price(c.legs)
    sc = next((l.strike for l in c.legs if l.right == "C" and l.side == "SELL"), None)
    sp = next((l.strike for l in c.legs if l.right == "P" and l.side == "SELL"), None)
    if priced is None or units is None:
        for key in ("credit_exec", "max_loss_inr", "net_ev_inr", "pop", "breach_max_side"):
            flags[key] = "UNAVAILABLE"
    else:
        rt = costs.round_trip_costs(c.legs, units, inst.lots, inst.parameters.get("round_trip_cost_per_lot"), cfg)
        mt.update({"credit_exec": round(priced["credit_exec"], 2), "credit_mid": round(priced["credit_mid"], 2),
                   "slippage_vs_mid_inr": round((priced["credit_mid"] - priced["credit_exec"]) * units, 2), **rt})
        flags.update({"credit_exec": "CALCULATED (bid/ask)", "round_trip_cost": f"ESTIMATED ({rt['cost_model']}, exit at entry premium)"})
        legs_t = [(l.right, l.strike, l.side) for l in c.legs]
        stats = {}
        for label, sigma in (("realised_vol", m.realised_vol), ("atm_iv", atm_iv)):
            ps = probability.payoff_stats(m.spot, T, sigma, r, q, legs_t, priced["credit_exec"], units, rt["round_trip_cost"])
            econ = costs.economics(priced["credit_exec"], c.width, ps["expected_loss_per_unit"] if ps else None,
                                   units, rt["round_trip_cost"])
            stats[label] = {"pop": None if ps is None else ps["pop"], "pop_net_of_cost": None if ps is None else ps["pop_net_of_cost"],
                            "net_ev_inr": econ["net_ev_inr"], "gross_ev_inr": econ["gross_ev_inr"]}
        chosen = cfg.value("probability.volatility_source")
        ps = probability.payoff_stats(m.spot, T, vol_ev, r, q, legs_t, priced["credit_exec"], units, rt["round_trip_cost"])
        mt.update(costs.economics(priced["credit_exec"], c.width, ps["expected_loss_per_unit"] if ps else None,
                                  units, rt["round_trip_cost"]))
        mt["ev_by_basis"] = stats
        if ps:
            mt.update({"pop": ps["pop"], "pop_net_of_cost": ps["pop_net_of_cost"],
                       "expected_loss_per_unit": ps["expected_loss_per_unit"], "prob_max_loss": ps["prob_max_loss"]})
            flags.update({"pop": f"ESTIMATED (lognormal, {chosen})", "net_ev_inr": f"ESTIMATED (lognormal, {chosen})"})
        itm = probability.itm_breach(m.spot, T, vol_breach, r, q, sc, sp)
        touch = probability.touch_breach(m.spot, T, c.trading_dte, vol_breach, r, q, sc, sp,
                                         cfg.value("breach_simulation_paths"), cfg.value("breach_steps_per_trading_day"),
                                         cfg.value("random_seed"))
        mt["breach_itm"], mt["breach_touch"] = itm, touch
        gating = touch if cfg.value("breach_measure") == "touch" else itm
        if gating:
            sides = [v for v in (gating["call_side"], gating["put_side"]) if v is not None]
            mt["breach_max_side"] = max(sides) if sides else None
            mt["breach_either"] = gating["either_side"]
            mt["breach_call"], mt["breach_put"] = gating["call_side"], gating["put_side"]
            flags["breach_max_side"] = f"ESTIMATED ({gating['measure']}, {gating['method']})"
        mt["short_strike_distance_pts"] = {l.right: round(abs(l.strike - m.spot), 1) for l in c.legs if l.side == "SELL"} if m.spot else {}
        if mt.get("expected_move_pts"):
            mt["short_distance_in_moves"] = {k: round(v / mt["expected_move_pts"], 2)
                                             for k, v in mt["short_strike_distance_pts"].items()}
        if family in ("IRON_CONDOR", "IRON_BUTTERFLY"):
            cc = sum(l.bid if l.side == "SELL" else -l.ask for l in c.legs if l.right == "C")
            pc = sum(l.bid if l.side == "SELL" else -l.ask for l in c.legs if l.right == "P")
            mt["side_credit"] = {"call": round(cc, 2), "put": round(pc, 2)}
            mt["min_side_credit_share"] = (min(cc, pc) / (cc + pc)) if (cc + pc) > 0 else None

    # The engine's own verdict on these exact legs (TQS, gates, band, selection score).
    c.engine = engine_view.evaluate(
        structure=c.structure, legs=c.legs, parameters=inst.parameters, lots=inst.lots, spot=m.spot,
        observation=m.observation, chain_rows=m.engine_chain_rows, observed_at=m.as_of, expiry=c.expiry,
        capital=m.nlv or 0.0) if priced is not None else {"available": False, "reason": "Candidate cannot be priced"}
    if getattr(inst, "engine_path", "") == "TWO_SIDED_SELECTOR" and c.engine.get("available"):
        # The numbers (TQS, profile, gates) are still the engine's code on these legs, but this instance's
        # engine does not enter by ranking template legs: on intraday bars the two-sided selector picks its own
        # expiry and strikes. A would-enter / would-refuse verdict here would describe a path it does not take.
        c.engine = {**c.engine, "engine_would_accept": None, "verdict_applies": False,
                    "verdict_note": "Not the path this instance trades: its engine uses the two-sided selector "
                                    "(see the engine's own latest decision on the Overview)."}
    mt["tqs"] = c.engine.get("tqs") if c.engine.get("available") else None
    mt["tqs_coverage"] = c.engine.get("tqs_coverage") if c.engine.get("available") else None
    flags["tqs"] = "ENGINE (14-factor TQS)" if mt["tqs"] is not None else "UNAVAILABLE"

    # --- breach caps
    measure = cfg.value("breach_measure")
    if family in ("IRON_CONDOR", "IRON_BUTTERFLY"):
        old = cfg.value("probability.ic_existing_per_side_breach")
        checks.append(make(cfg, "probability.ic_existing_per_side_breach", "B1x", "Per-side breach <= existing IC override",
                           "probability", _r(mt.get("breach_max_side")), old, "<=", compare(mt.get("breach_max_side"), old, "<=")))
        checks.append(make(cfg, "probability.ic_existing_per_side_breach", "B2x",
                           "Two-sided breach <= tighter one-sided cap (null two-sided fallback)", "probability",
                           _r(mt.get("breach_either")), old, "<=", compare(mt.get("breach_either"), old, "<=")))
        side = cfg.value("probability.ic_per_side_breach")
        checks.append(make(cfg, "probability.ic_per_side_breach", "B1", "Per-side breach <= IC per-side cap",
                           "probability", _r(mt.get("breach_max_side")), side, "<=", compare(mt.get("breach_max_side"), side, "<=")))
        tpath = "probability.ic_two_sided_breach_touch" if measure == "touch" else "probability.ic_two_sided_breach_itm"
        checks.append(make(cfg, tpath, "B2", "Two-sided breach <= explicit IC cap", "probability",
                           _r(mt.get("breach_either")), cfg.value(tpath), "<=",
                           compare(mt.get("breach_either"), cfg.value(tpath), "<=")))
    else:
        lim = cfg.value("probability.spread_max_short_side_breach")
        checks.append(make(cfg, "probability.spread_max_short_side_breach", "B1", "Short-side breach <= one-sided cap",
                           "probability", _r(mt.get("breach_max_side")), lim, "<=", compare(mt.get("breach_max_side"), lim, "<=")))
    pop_path = {"IRON_CONDOR": "probability.ic_min_pop", "IRON_BUTTERFLY": "probability.ib_min_pop"}.get(
        family, "probability.spread_min_pop")
    checks.append(make(cfg, pop_path, "P3", "POP >= structure floor", "probability", _r(mt.get("pop")),
                       cfg.value(pop_path), ">=", compare(mt.get("pop"), cfg.value(pop_path), ">=")))
    # --- TQS (engine value)
    if family in ("IRON_CONDOR", "IRON_BUTTERFLY"):
        floor = (inst.profile_thresholds or {}).get("rps_tqs_threshold")
        checks.append(make(cfg, "quality.ic_tqs_floor_is_profile_floor", "Q1", "TQS >= profile floor", "quality",
                           _r(mt["tqs"], 2), floor, ">=", compare(mt["tqs"], floor, ">="),
                           f"Profile {inst.profile}; coverage {mt.get('tqs_coverage')}"))
    else:
        floor = cfg.value("quality.spread_tqs_floor")
        mode = None if cfg.value("quality.tqs_validated") else RuleMode.SHADOW
        checks.append(make(cfg, "quality.spread_tqs_floor", "Q1", "TQS >= spread floor (once validated)", "quality",
                           _r(mt["tqs"], 2), floor, ">=", compare(mt["tqs"], floor, ">="),
                           "SHADOW until TQS is shown predictive" if mode else "", mode=mode))
    # --- economics
    ev_min = cfg.value("economics.net_ev_min_inr")
    checks.append(make(cfg, "economics.net_ev_min_inr", "E1", "Net EV after real costs >= floor", "economics",
                       _r(mt.get("net_ev_inr"), 2), ev_min, ">=", compare(mt.get("net_ev_inr"), ev_min, ">=")))
    if family == "IRON_CONDOR":
        floor = cfg.value("economics.ic_existing_min_net_pnl")
        checks.append(make(cfg, "economics.ic_existing_min_net_pnl", "E1x", "Net P&L >= existing IC override (-1,000)",
                           "economics", _r(mt.get("net_ev_inr"), 2), floor, ">=", compare(mt.get("net_ev_inr"), floor, ">=")))
    budget = None
    if m.nlv:
        budget = min(cfg.value("economics.max_absolute_loss_inr"), cfg.value("economics.max_loss_pct_nlv") * m.nlv)
    checks.append(make(cfg, "economics.max_loss_pct_nlv", "E2", "Max loss <= per-position budget", "economics",
                       _r(mt.get("max_loss_inr"), 2), None if budget is None else round(budget, 2), "<=",
                       Status.UNAVAILABLE if budget is None else compare(mt.get("max_loss_inr"), budget, "<="),
                       "Budget = min(25,000, 2% x net liquidation)" if budget else "Net liquidation unavailable"))
    cw = "economics.ic_min_credit_to_width" if family in ("IRON_CONDOR", "IRON_BUTTERFLY") else "economics.spread_min_credit_to_width"
    f = cfg.value(cw)
    checks.append(make(cfg, cw, "E3", "Credit / wing width >= floor", "economics", _r(mt.get("credit_to_width")), f, ">=",
                       compare(mt.get("credit_to_width"), f, ">="), f"Equivalent credit / max loss floor = {f / (1 - f):.3f}"))
    checks.append(make(cfg, "economics.min_credit_to_cost", "E4", "Credit / round-trip cost >= floor", "economics",
                       _r(mt.get("credit_to_cost")), cfg.value("economics.min_credit_to_cost"), ">=",
                       compare(mt.get("credit_to_cost"), cfg.value("economics.min_credit_to_cost"), ">=")))
    if family in ("IRON_CONDOR", "IRON_BUTTERFLY"):
        checks.append(make(cfg, "economics.ic_min_side_credit_share", "E5", "Smaller side's share of credit", "economics",
                           _r(mt.get("min_side_credit_share")), cfg.value("economics.ic_min_side_credit_share"), ">=",
                           compare(mt.get("min_side_credit_share"), cfg.value("economics.ic_min_side_credit_share"), ">=")))
    checks.append(make(cfg, "economics.min_net_ev_to_max_loss", "E6", "Net EV / max loss floor", "economics",
                       _r(mt.get("net_ev_to_max_loss"), 4), cfg.value("economics.min_net_ev_to_max_loss"), ">=",
                       compare(mt.get("net_ev_to_max_loss"), cfg.value("economics.min_net_ev_to_max_loss"), ">=")))
    if priced is not None and priced["credit_exec"] <= 0:
        checks.append(make(cfg, None, "E0", "Executable credit is positive", "economics", round(priced["credit_exec"], 2),
                           0, ">", Status.FAIL, mode=RuleMode.ENFORCED))
    c.checks = checks


def candidate_status(c: Candidate) -> str:
    return status_from_checks(list(c.structure_checks) + list(c.checks))


def _r(x, n=4):
    return None if x is None else round(float(x), n)
