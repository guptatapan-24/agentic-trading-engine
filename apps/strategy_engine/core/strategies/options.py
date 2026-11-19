"""Option strategies: preserved board PCS / CCS / IC plus Delta Put Credit Spread, Iron Butterfly, Calendar Call,
Long ATM Straddle and Cash-Secured Put (reference section 11)."""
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
from ..calendar import now_ist, session_close_for
from ..checks import compare, make
from ..indicators import atr, closes, realised_vol
from ..legacy_board import (candidate_status, decision_record, evaluate_structures, leg_checks, legacy_generate_candidates,
                            legacy_rank, market_checks, status_from_checks)
from ..costs import fill_cost
from ..models import (CheckStatus, DecisionStatus, InstanceState, InstanceStatus, Leg, MarketSnapshot, OpenPosition,
                      RuleMode)
from ..pricing import breach_probabilities, bs_price, general_payoff_stats, settlement_grid
from .base import STRATEGY_MATRIX, Opportunity, Strategy, chk, fact
from .exits import manage_credit_position, manage_debit_position
from ..data_hub import Input


# 11 OPTION STRATEGIES
def quote_index(ms):
    return {(q.expiry, q.right, q.strike): q for q in ms.quotes}


def expiries_in_window(ctx, lo, hi):
    out = []
    for e in (ctx.ms.chain or {}).get("expirations", []):
        if e <= ctx.today:
            continue
        dte = len(ctx.ms.calendar.trading_days(ctx.today + timedelta(days=1), e))
        if lo <= dte <= hi and ctx.ms.calendar.is_trading_day(e):
            out.append((e, dte))
    return out


def years_to(ctx, expiry):
    end = datetime.combine(expiry, session_close_for(expiry))
    return max((end - ctx.ms.as_of).total_seconds(), 0.0) / (365.0 * 86400.0)


def model_vol(ctx, expiry):
    vs = ctx.cfg.value("probability.volatility_source")
    if vs == "atm_iv_flat":
        return ctx.ms.atm_iv(expiry), "atm_iv_flat"
    return realised_vol(closes(ctx.ms.daily), 20), "realised_vol"


def opt_leg(q, side, lot_units_per_lot=1):
    age = (now_ist() - q.quote_ts).total_seconds() if q.quote_ts else None
    return {"con_id": q.con_id, "sec_type": "OPT", "expiry": q.expiry, "strike": q.strike, "right": q.right, "side": side,
            "ratio": 1, "bid": q.bid, "ask": q.ask, "iv": q.iv, "delta": q.delta, "quote_ts": q.quote_ts,
            "quote_age_s": None if age is None else round(age, 1)}


def board_leg(lg):
    return Leg(lg["right"], lg["strike"], lg["side"], lg["expiry"], lg["bid"], lg["ask"], lg.get("iv"), None, lg.get("quote_age_s"))


def natural_net(legs):
    """Executable net per unit: + credit / - debit. Sells at bid, buys at ask."""
    if any(lg["bid"] is None or lg["ask"] is None for lg in legs):
        return None
    return sum(lg["bid"] if lg["side"] == "SELL" else -lg["ask"] for lg in legs)


def round_trip_cost(legs, lot, cfg):
    total = 0.0
    for lg in legs:
        px = lg["bid"] if lg["side"] == "SELL" else lg["ask"]
        total += fill_cost(px, lg["side"], lot, cfg)["total"]
        total += fill_cost(px, "BUY" if lg["side"] == "SELL" else "SELL", lot, cfg)["total"]
    return total


def common_option_checks(ctx, legs, struct_min_dte_path, dte):
    cfg = ctx.cfg
    out = []
    for lg in legs:
        out += leg_checks(board_leg(lg), cfg, f"{lg['side']} {int(lg['strike'])}{lg['right']} {lg['expiry']:%d%b}")
    out.append(chk(cfg, "dte.existing_min_dte", "T0", "Trading DTE >= existing minimum", "dte", dte, cfg.value("dte.existing_min_dte"), ">="))
    if struct_min_dte_path:
        out.append(chk(cfg, struct_min_dte_path, "T1", "Trading DTE >= structure minimum", "dte", dte, cfg.value(struct_min_dte_path), ">="))
    out.append(chk(cfg, "dte.max_dte_cap", "T2", "Trading DTE <= proposed cap", "dte", dte, cfg.value("dte.max_dte_cap"), "<="))
    ts = [lg["quote_ts"] for lg in legs if lg["quote_ts"]]
    skew = (max(ts) - min(ts)).total_seconds() if len(ts) == len(legs) and ts else None
    out.append(fact("D7", "Leg quotes taken within 15 s of each other", "data", None if skew is None else round(skew, 1),
                    None if skew is None else skew <= 15, "Multi-leg timestamp consistency", threshold=15, comparator="<="))
    return out


def economics_checks(ctx, net_ev, max_loss, credit_inr, rt_cost, pop, pop_path, credit_floor=None, credit_floor_obs=None,
                     credit_floor_label="Credit / width >= floor", credit_floor_status="IMPLEMENTATION_DEFAULT", credit_floor_src=""):
    cfg = ctx.cfg
    out = [chk(cfg, "economics.net_ev_min_inr", "E1", "Net EV after real costs >= floor", "economics",
               None if net_ev is None else round(net_ev, 2), cfg.value("economics.net_ev_min_inr"), ">=")]
    budget = None if ctx.budget_nlv is None else cfg.value("economics.max_loss_pct_nlv") * ctx.budget_nlv
    out.append(chk(cfg, "economics.max_loss_pct_nlv", "E2", "Max loss <= per-position budget", "economics",
                   None if max_loss is None else round(max_loss, 2), None if budget is None else round(budget, 2), "<=",
                   status=CheckStatus.UNAVAILABLE if budget is None else None,
                   detail="Budget = 6% x min(IBKR NLV, policy capital)" if budget else "Account value unavailable"))
    if credit_inr is not None and credit_inr > 0:
        out.append(chk(cfg, "economics.min_credit_to_cost", "E4", "Credit / round-trip cost >= floor", "economics",
                       round(credit_inr / rt_cost, 3) if rt_cost else None, cfg.value("economics.min_credit_to_cost"), ">="))
    if credit_floor is not None:
        out.append(fact("E3", credit_floor_label, "economics", None if credit_floor_obs is None else round(credit_floor_obs, 4),
                        None if credit_floor_obs is None else credit_floor_obs >= credit_floor, source=credit_floor_src,
                        value_status=credit_floor_status, threshold=credit_floor, comparator=">="))
    if pop_path:
        floor = cfg.value(pop_path) if "." in pop_path and not pop_path.startswith("strategies.") else None
        if floor is None:
            sid, name = pop_path.split(".")[1:]
            floor = cfg.registry["strategies"][sid][name]["value"]
            out.append(fact("P3", "POP >= structure floor", "probability", None if pop is None else round(pop, 4),
                            None if pop is None else pop >= floor, source=cfg.registry["strategies"][sid][name]["source"],
                            value_status=cfg.registry["strategies"][sid][name]["status"], threshold=floor, comparator=">="))
        else:
            out.append(chk(cfg, pop_path, "P3", "POP >= structure floor", "probability", None if pop is None else round(pop, 4), floor, ">="))
    return out


class LegacyBoardStrategy(Strategy):
    """Wraps the deployed board's PCS / CCS / Iron Condor pipeline without changing it: the board's eligibility,
    candidate generation (existing / horizon-scaled strikes by rollout stage), costs, probability and the
    full rule set (D*, S*, P*, RA, K1, T*, B*, Q1, E*) run exactly as before. Only the inputs now come from IBKR."""
    structure = ""

    def evaluate(self, ctx):
        res = ctx.legacy_result or run_legacy_board(ctx)
        ctx.legacy_result = res
        if res.get("unavailable"):
            return {"signal": False, "signal_checks": [], "opportunities": [], "explanation": res["unavailable"]}
        rows = [r for r in res["rows"] if r["candidate"].structure.value == self.structure]
        struct = res["structures"].get(self.structure, {})
        sig_checks = struct.get("_check_objs", [])
        opps = []
        lot = ctx.ms.lot_size()
        qi = quote_index(ctx.ms)
        for r in rows:
            c = r["candidate"]
            m = c.metrics
            legs = []
            for l in c.legs:
                q = qi.get((l.expiry, l.right, l.strike))
                legs.append({"con_id": getattr(q, "con_id", None), "sec_type": "OPT", "expiry": l.expiry, "strike": l.strike,
                             "right": l.right, "side": l.side, "ratio": 1, "bid": l.bid, "ask": l.ask, "iv": l.iv,
                             "delta": getattr(q, "delta", None), "quote_ts": getattr(q, "quote_ts", None), "quote_age_s": l.quote_age_s})
            ep = {k: v["value"] for k, v in ctx.cfg.registry["exit_plan"].items() if not k.startswith("_")}
            opps.append(Opportunity(
                candidate_id=f"{self.sid}:{c.candidate_id}", strategy=self.sid, instrument="OPTIONS",
                description=f"{self.name} {c.expiry:%d %b} " + " / ".join(f"{'S' if l.side == 'SELL' else 'B'} {int(l.strike)}{l.right}" for l in c.legs),
                legs=legs, quantity=order_units(ctx), lots=ctx.cfg.value("capital.lots_per_position"),
                entry_net=m.get("credit_exec"), max_loss=m.get("max_loss_inr"), max_profit=m.get("credit_inr"),
                capital_required=m.get("max_loss_inr"), net_ev=m.get("net_ev_inr"), pop=m.get("pop"),
                breach=m.get("breach_either") if self.structure == "IRON_CONDOR" else m.get("breach_max_side"),
                defined_risk=True, checks=r["checks"],
                exit_plan={"type": "credit", "loss_limit_credit_multiple": ep["loss_limit_credit_multiple"],
                           "profit_target_pct": ep["profit_target_pct_max_profit"], "close_before_expiry": True,
                           "expiry": c.expiry}, metrics={k: v for k, v in m.items() if k not in ("checks", "structure_checks")},
                flags=c.metric_flags, direction="NEUTRAL" if self.structure == "IRON_CONDOR" else ("LONG" if self.structure == "PUT_CREDIT_SPREAD" else "SHORT"),
                reason=r.get("reason", "")))
        any_eligible = any(status_from_checks(o.checks) == DecisionStatus.ELIGIBLE for o in opps)
        return {"signal": bool(opps) and struct.get("status") != "REJECTED", "signal_checks": sig_checks, "opportunities": opps,
                "explanation": ("Board pipeline produced " + str(len(opps)) + " candidates; " +
                                ("at least one passes every enforced rule" if any_eligible else "none passes every enforced rule"))}

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks)




def order_units(ctx) -> int:
    """IBKR order quantity (contracts) for the policy lots: lots x exchange lot from IBKR contract details (Q2)."""
    lots = ctx.cfg.value("capital.lots_per_position")
    return int(lots * ctx.ms.order_lot())


def run_legacy_board(ctx) -> dict:
    ms, cfg = ctx.ms, ctx.cfg
    if not ms.connected or ms.spot is None or not ms.daily or not ms.chain or not ms.quotes:
        return {"unavailable": "Board pipeline needs IBKR spot, daily history, option chain and quotes: " +
                ", ".join(k for k in ("spot", "daily", "chain", "option_quotes") if not ms.inputs.get(k, Input(k, False)).available)}
    if ctx.budget_nlv is None:
        return {"unavailable": "Board pipeline needs the IBKR account value (NetLiquidation) for the loss budget"}
    lot = ms.lot_size()
    cfg.registry["lot_size"]["value"] = lot
    cfg.registry["lot_size"]["source"] = "IBKR contract multiplier / size increment (date-aware)"
    if ms.chain.get("strike_step"):
        cfg.registry["strike_step"]["value"] = ms.chain["strike_step"]
    cfg.registry["economics"]["nlv_inr"]["value"] = ctx.budget_nlv
    d = ms.daily
    hist_days = [b.ts.date() for b in d]
    snap = MarketSnapshot(
        scenario_id="live", provenance="IBKR", as_of=ms.as_of, spot=ms.spot, spot_ts=ms.spot_ts,
        session_open=ms.intraday[0].open if ms.intraday else None,
        session_high=max(b.high for b in ms.intraday) if ms.intraday else None,
        session_low=min(b.low for b in ms.intraday) if ms.intraday else None,
        daily_closes=[(b.ts.date(), b.close) for b in d[-10:]], anchor_close=d[-1].close, anchor_date=d[-1].ts.date(),
        atr=atr(d, cfg.value("regime_engine.adx_period")), atr_asof=d[-1].ts.date(), atr_multiplier=0.75,
        iv_score=(ms.scores or {}).get("iv_score"), rps=(ms.scores or {}).get("rps"), realised_vol=realised_vol(closes(d), 20),
        iv_change_pct=None, atm_iv_by_expiry={e: ms.atm_iv(e) for e in ms.chain["expirations"][:4]},
        trading_days=ms.calendar.trading_days(hist_days[0], ctx.today + timedelta(days=70)), holidays=[],
        events=None if ms.events is None else ms.events["events"], events_asof=None if ms.events is None else ms.events["as_of"],
        expiries=[e for e in ms.chain["expirations"] if e > ctx.today][:3])
    instances = []
    for sid, struct in (("put_credit_spread", "PUT_CREDIT_SPREAD"), ("call_credit_spread", "CALL_CREDIT_SPREAD"), ("iron_condor", "IRON_CONDOR")):
        mine = [p for p in ctx.open_positions if p["strategy"] == sid]
        pending = [p for p in mine if p["status"] in ("PENDING_ENTRY", "PENDING_EXIT")]
        last_loss = ctx.store.last_close(sid, losses_only=True)
        instances.append(InstanceStatus(
            instance_id=sid, name=STRATEGY_MATRIX[sid]["name"], profile=cfg.value("strategy_profiles." + sid), structures=[struct],
            state=InstanceState.PENDING_ENTRY if pending else InstanceState.OPEN if mine else InstanceState.FLAT,
            monitoring_active=ms.connected,
            open_positions=[OpenPosition(sid, struct, date.fromisoformat(json.loads(p["legs"])[0]["expiry"]), [], (p["opened_at"] if isinstance(p["opened_at"], datetime) else datetime.fromisoformat(str(p["opened_at"])))) for p in mine if p["status"] == "OPEN"],
            pending_order_ref=pending[0]["entry_order_ref"] if pending else None,
            last_loss_exit_ts=last_loss))
    mchecks = market_checks(snap, cfg)
    regime_dict = {**ctx.regime["legacy_dict"]}
    structs = evaluate_structures(snap, regime_dict, mchecks, instances, cfg)
    cands = legacy_generate_candidates(snap, ms.quotes, structs, cfg, ctx.scores)
    rows = []
    for c in cands:
        st, allc = candidate_status(c)
        rows.append({"candidate": c, "status": st, "checks": allc})
    legacy_rank(rows)
    for r in rows:
        r["reason"] = decision_record(r, cfg, "IBKR")["reason"]
    return {"rows": rows, "structures": structs, "market_checks": mchecks}


class PutCreditSpread(LegacyBoardStrategy):
    """Preserved deployed-board Put Credit Spread: |delta| 0.20 short put (stage < 3) or the horizon-scaled strike
    (stage 3), 100-point wing, executable credit, per-leg costs, POP / breach from the board's model, and every
    board rule (freshness, anchor, state machine, profile gates, regime alignment, DTE, breach caps, POP floor,
    TQS, net EV, loss budget, credit floors)."""
    sid, structure = "put_credit_spread", "PUT_CREDIT_SPREAD"


class CallCreditSpread(LegacyBoardStrategy):
    """Preserved deployed-board Call Credit Spread: mirror of the put spread on the call side, with the same
    board rules. Regime alignment stops call spreads in up-trends (the 6 Nov failure)."""
    sid, structure = "call_credit_spread", "CALL_CREDIT_SPREAD"


class IronCondor(LegacyBoardStrategy):
    """Preserved deployed-board Iron Condor: both sides built together, combined (either-side) touch probability
    and per-side caps, existing 0.80 overrides retired at stage 2, profile TQS floor, credit / width floor, net EV
    on the whole four-leg structure and its four-leg cost."""
    sid, structure = "iron_condor", "IRON_CONDOR"


def _unpriced(strategy, ctx, cid, description, legs, checks, expiry, direction, defined_risk=True):
    """A candidate that could not be priced: shown with its checks (stage Awaiting data), never executable (B8)."""
    return Opportunity(cid, strategy.sid, "OPTIONS", description, legs, order_units(ctx),
                       ctx.cfg.value("capital.lots_per_position"), None, None, None, None, None, None, None,
                       defined_risk, checks, {"type": "unpriced", "expiry": expiry}, {}, {"pop": "UNAVAILABLE"}, direction)


def _econ(ctx, legs, expiry, lot):
    """Pricing, cost, payoff and probability for a set of option legs on one expiry (shared by new structures)."""
    net = natural_net(legs)
    if net is None:
        return None
    rt = round_trip_cost(legs, lot, ctx.cfg)
    sigma, vsrc = model_vol(ctx, expiry)
    T = years_to(ctx, expiry)
    r, q = ctx.cfg.value("risk_free_rate"), ctx.cfg.value("dividend_yield")
    st = general_payoff_stats(ctx.ms.spot, T, sigma, r, q, [(l["right"], l["strike"], l["side"]) for l in legs], net, lot, rt)
    return {"net": net, "rt_cost": rt, "sigma": sigma, "vol_source": vsrc, "T": T, "stats": st, "r": r, "q": q}


class DeltaPutCreditSpread(Strategy):
    """Short put chosen by LIVE IBKR delta (target 0.30 +/- 0.05), long put chosen by delta (0.10), so the width
    follows volatility rather than a fixed 100 points. Distinct from the board's put spread, which uses a 0.20
    delta (or horizon-scaled distance) and a fixed width. Credit / width >= 20%, POP >= 55%, net EV >= 0, loss
    budget, one-sided breach cap 50%. Exits: 2x-credit loss limit, 60% profit target, close before expiry."""
    sid = "delta_put_credit_spread"

    def evaluate(self, ctx):
        p, cfg = self.params(ctx.cfg), ctx.cfg
        sig = []
        if not ctx.ms.quotes:
            return {"signal": False, "signal_checks": [], "opportunities": [], "explanation": "No option quotes"}
        exps = expiries_in_window(ctx, cfg.value("dte.spread_min_dte"), cfg.value("dte.max_dte_cap"))
        sig.append(fact("SIG1", "Expiry inside the 2-12 trading-day window", "signal", [str(e) for e, _ in exps], bool(exps)))
        opps, lot = [], ctx.ms.lot_size()
        for e, dte in exps:
            puts = [q for q in ctx.ms.quotes if q.expiry == e and q.right == "P" and q.delta is not None]
            if not puts:
                sig.append(fact("SIG2", f"Live put deltas for {e:%d %b}", "signal", 0, None, "IBKR returned no model greeks"))
                continue
            short = min(puts, key=lambda q: abs(abs(q.delta) - p["short_delta"]))
            in_band = abs(abs(short.delta) - p["short_delta"]) <= p["short_delta_tolerance"]
            longs = [q for q in puts if q.strike < short.strike]
            if not longs:
                continue
            lng = min(longs, key=lambda q: abs(abs(q.delta) - p["long_delta"]))
            legs = [opt_leg(short, "SELL"), opt_leg(lng, "BUY")]
            ec = _econ(ctx, legs, e, lot)
            width = short.strike - lng.strike
            checks = [fact("DLT1", f"Short put delta within +/-{p['short_delta_tolerance']} of {p['short_delta']}", "strikes",
                           round(abs(short.delta), 3), in_band, source=self.param_meta(cfg)["short_delta"]["source"],
                           threshold=p["short_delta"], comparator="~")]
            checks += common_option_checks(ctx, legs, "dte.spread_min_dte", dte)
            if ec is None or ec["stats"] is None:
                checks.append(fact("X1", "Candidate can be priced", "data", None, None, "Missing bid/ask or volatility"))
                opps.append(self._opp(ctx, e, legs, None, None, None, None, checks, width, ec))
                continue
            st, net = ec["stats"], ec["net"]
            max_loss = (width - net) * lot + ec["rt_cost"] if net > 0 else None
            br = breach_probabilities(ctx.ms.spot, ec["T"], dte, ec["sigma"], ec["r"], ec["q"], None, short.strike,
                                      cfg.value("breach_measure"), cfg.value("breach_simulation_paths"),
                                      cfg.value("breach_steps_per_trading_day"), cfg.value("random_seed"))
            checks.append(fact("E0", "Executable credit is positive", "economics", round(net, 2), net > 0, threshold=0, comparator=">"))
            checks.append(chk(cfg, "probability.spread_max_short_side_breach", "B1", "Short-side breach <= one-sided cap", "probability",
                              None if br is None else round(br["put_side"], 4), cfg.value("probability.spread_max_short_side_breach"), "<="))
            checks += economics_checks(ctx, st["net_ev_inr"], max_loss, net * lot, ec["rt_cost"], st["pop"],
                                       "strategies.delta_put_credit_spread.min_pop", p["min_credit_to_width"], net / width if width else None,
                                       credit_floor_src=self.param_meta(cfg)["min_credit_to_width"]["source"])
            opps.append(self._opp(ctx, e, legs, net, max_loss, st, br, checks, width, ec))
        return {"signal": bool(opps), "signal_checks": sig, "opportunities": opps,
                "explanation": f"{len(opps)} delta-selected spreads built" if opps else "No expiry produced a delta-selected spread"}

    def _opp(self, ctx, e, legs, net, max_loss, st, br, checks, width, ec):
        lot = ctx.ms.lot_size()
        return Opportunity(f"{self.sid}:{e:%d%b}-{int(legs[0]['strike'])}P-{int(legs[1]['strike'])}P", self.sid, "OPTIONS",
                           f"Delta put spread {e:%d %b} S {int(legs[0]['strike'])}P (delta {legs[0]['delta']}) / B {int(legs[1]['strike'])}P",
                           legs, order_units(ctx), ctx.cfg.value("capital.lots_per_position"), net, max_loss,
                           None if net is None else net * lot, max_loss, None if st is None else st["net_ev_inr"],
                           None if st is None else st["pop"], None if br is None else br["put_side"], True, checks,
                           {"type": "credit", "loss_limit_credit_multiple": self.params(ctx.cfg).get("loss_limit_credit_multiple", ctx.cfg.value("exit_plan.loss_limit_credit_multiple")),
                            "profit_target_pct": ctx.cfg.value("exit_plan.profit_target_pct_max_profit"), "close_before_expiry": True, "expiry": e},
                           {"width": width, "round_trip_cost": None if ec is None else ec["rt_cost"],
                            "model_vol": None if ec is None else ec["sigma"], "vol_source": None if ec is None else ec["vol_source"]},
                           {"pop": "ESTIMATED", "net_ev": "ESTIMATED", "credit": "CALCULATED (bid/ask)"}, "LONG")

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks)


class IronButterfly(Strategy):
    """Short ATM call and put at the strike nearest spot, long wings one expected move away (ATR x sqrt(DTE),
    at least 100 points, rounded out to the strike grid). Credit / width >= 35%, POP >= 10% (engine floor),
    net EV >= 0 on all four legs and their costs, loss budget. Breakevens = centre +/- credit. Exits: 25% profit,
    half of maximum loss, close before expiry. Combined position risk; legs are never treated separately."""
    sid = "iron_butterfly"

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        qi, lot, step = quote_index(ms), ms.lot_size(), (ms.chain or {}).get("strike_step")
        exps = expiries_in_window(ctx, cfg.value("dte.ic_min_dte"), cfg.value("dte.max_dte_cap"))
        a = atr(ms.daily, 14) if ms.daily else None
        sig = [fact("SIG1", "Expiry inside the window", "signal", [str(e) for e, _ in exps], bool(exps)),
               fact("SIG2", "ATR available for the wing distance", "signal", None if a is None else round(a, 1), a is not None)]
        opps = []
        for e, dte in exps:
            if a is None or ms.spot is None:
                break
            ks_e = {q.strike for q in ms.quotes if q.expiry == e}
            if not ks_e or not step:
                sig.append(fact("SIG3", f"Quotes for {e:%d %b}", "signal", 0, None, "No quoted strikes for this expiry"))
                continue
            k0 = min(ks_e, key=lambda k: abs(k - ms.spot))
            w = max(p["min_wing"], math.ceil(p["wing_multiple_of_expected_move"] * a * math.sqrt(dte) / step) * step)
            keys = [(e, "C", k0), (e, "P", k0), (e, "C", k0 + w), (e, "P", k0 - w)]
            qs = [qi.get(k) for k in keys]
            if any(q is None for q in qs):
                sig.append(fact("SIG3", f"All four strikes quoted for {e:%d %b}", "signal", f"centre {k0}, wing {w}", None,
                                "A wing strike is outside the quoted range"))
                continue
            legs = [opt_leg(qs[0], "SELL"), opt_leg(qs[1], "SELL"), opt_leg(qs[2], "BUY"), opt_leg(qs[3], "BUY")]
            ec = _econ(ctx, legs, e, lot)
            checks = common_option_checks(ctx, legs, "dte.ic_min_dte", dte)
            if ec is None or ec["stats"] is None:
                checks.append(fact("X1", "Candidate can be priced", "data", None, None, "Missing bid/ask or volatility"))
                opps.append(_unpriced(self, ctx, f"{self.sid}:{e:%d%b}-{int(k0)}-W{int(w)}",
                                      f"Iron butterfly {e:%d %b} centre {int(k0)}, wings +/-{int(w)}", legs, checks, e, "NEUTRAL"))
                continue
            net, st = ec["net"], ec["stats"]
            max_loss = (w - net) * lot + ec["rt_cost"]
            checks.append(fact("E0", "Executable credit is positive", "economics", round(net, 2), net > 0, threshold=0, comparator=">"))
            checks.append(fact("B0", "Breach cap not applied", "probability", "ATM short strikes", True,
                               "An ATM centre is touched almost surely; risk is controlled by credit/width, EV and the loss budget",
                               mode=RuleMode.INFO))
            checks += economics_checks(ctx, st["net_ev_inr"], max_loss, net * lot, ec["rt_cost"], st["pop"],
                                       "strategies.iron_butterfly.min_pop", p["min_credit_to_width"], net / w,
                                       credit_floor_src=self.param_meta(cfg)["min_credit_to_width"]["source"])
            opps.append(Opportunity(f"{self.sid}:{e:%d%b}-{int(k0)}-W{int(w)}", self.sid, "OPTIONS",
                                    f"Iron butterfly {e:%d %b} centre {int(k0)}, wings +/-{int(w)}", legs, order_units(ctx),
                                    cfg.value("capital.lots_per_position"), net, max_loss, net * lot, max_loss, st["net_ev_inr"],
                                    st["pop"], None, True, checks,
                                    {"type": "credit", "profit_target_pct": p["profit_target_pct"],
                                     "loss_limit_pct_max_loss": p["loss_limit_pct_max_loss"], "close_before_expiry": True, "expiry": e},
                                    {"centre": k0, "wing": w, "breakevens": [round(k0 - net, 1), round(k0 + net, 1)],
                                     "round_trip_cost": ec["rt_cost"], "model_vol": ec["sigma"], "vol_source": ec["vol_source"]},
                                    {"pop": "ESTIMATED", "net_ev": "ESTIMATED"}, "NEUTRAL"))
        return {"signal": bool(opps), "signal_checks": sig, "opportunities": opps,
                "explanation": f"{len(opps)} butterflies built" if opps else "No butterfly could be built"}

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks)


class CalendarCall(Strategy):
    """Sell the nearest call expiry (>= 2 trading days) and buy the next expiry at the same strike (ATM; one strike
    above in a weak up-trend). Term filter: front ATM IV / back ATM IV >= 1.0. Debit = back ask - front bid.
    Value at the front expiry = back call (Black-Scholes, back-month IV, remaining time) - front intrinsic; EV and
    POP integrate this over the settlement distribution. Maximum loss = debit + costs. Both legs must be quoted
    within 15 s of each other and are sent as ONE combo order (no legging), to avoid mismatched fills.
    Exits: 30% of debit profit, 50% of debit loss, close by 15:00 the session before the front expiry."""
    sid = "calendar_call"

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        exps = expiries_in_window(ctx, p["min_front_dte"], 60)
        sig = [fact("SIG1", "Front and back expiries available", "signal", [str(e) for e, _ in exps[:2]], len(exps) >= 2)]
        if len(exps) < 2 or ms.spot is None:
            return {"signal": False, "signal_checks": sig, "opportunities": [], "explanation": "Needs two expiries"}
        (front, fdte), (back, bdte) = exps[0], exps[1]
        qi, lot = quote_index(ms), ms.lot_size()
        ks = sorted({q.strike for q in ms.quotes if q.expiry == front})
        if not ks:
            return {"signal": False, "signal_checks": sig, "opportunities": [], "explanation": "No front-expiry quotes"}
        k = min(ks, key=lambda s: abs(s - ms.spot))
        if ctx.regime["confirmed"] == "WEAK_UPTREND":
            higher = [s for s in ks if s > k]
            k = higher[0] if higher else k
        iv_f, iv_b = ms.atm_iv(front), ms.atm_iv(back)
        ratio = None if not (iv_f and iv_b) else iv_f / iv_b
        sig.append(fact("CAL1", "Front IV / back IV >= minimum", "signal", None if ratio is None else round(ratio, 3),
                        None if ratio is None else ratio >= p["min_front_back_iv_ratio"],
                        source=self.param_meta(cfg)["min_front_back_iv_ratio"]["source"], threshold=p["min_front_back_iv_ratio"], comparator=">="))
        qf, qb = qi.get((front, "C", k)), qi.get((back, "C", k))
        if qf is None or qb is None:
            return {"signal": False, "signal_checks": sig, "opportunities": [], "explanation": f"Strike {k} not quoted in both expiries"}
        legs = [opt_leg(qf, "SELL"), opt_leg(qb, "BUY")]
        net = natural_net(legs)
        checks = common_option_checks(ctx, legs, "dte.spread_min_dte", fdte) + sig
        rt = round_trip_cost(legs, lot, cfg)
        stats = None
        if net is not None and iv_b and iv_f:
            sigma, vsrc = model_vol(ctx, front)
            T1, T2 = years_to(ctx, front), years_to(ctx, back)
            r, q = cfg.value("risk_free_rate"), cfg.value("dividend_yield")
            ST, W = settlement_grid(ms.spot, T1, sigma, r, q)
            back_val = np.array([bs_price(float(s), k, T2 - T1, iv_b, r, q, "C") for s in ST])
            pnl_unit = net + back_val - np.maximum(ST - k, 0.0)
            exp_unit = float(np.sum(W * pnl_unit))
            stats = {"pop": float(np.sum(W[pnl_unit > 0])), "net_ev_inr": exp_unit * lot - rt, "gross_ev_inr": exp_unit * lot,
                     "vol_source": vsrc}
        debit = None if net is None else -net
        max_loss = None if debit is None else debit * lot + rt
        checks.append(fact("E0", "Net debit is positive", "economics", None if debit is None else round(debit, 2),
                           None if debit is None else debit > 0, threshold=0, comparator=">"))
        checks += economics_checks(ctx, None if stats is None else stats["net_ev_inr"], max_loss, None, rt,
                                   None if stats is None else stats["pop"], "strategies.calendar_call.min_pop")
        opp = Opportunity(f"{self.sid}:{front:%d%b}-{back:%d%b}-{int(k)}C", self.sid, "OPTIONS",
                          f"Calendar call {int(k)}C: sell {front:%d %b}, buy {back:%d %b}", legs, order_units(ctx),
                          cfg.value("capital.lots_per_position"), net, max_loss, None, max_loss,
                          None if stats is None else stats["net_ev_inr"], None if stats is None else stats["pop"], None, True, checks,
                          {"type": "debit", "profit_target_pct_debit": p["profit_target_pct_debit"],
                           "loss_limit_pct_debit": p["loss_limit_pct_debit"], "close_before_expiry": True, "expiry": front},
                          {"front": front, "back": back, "strike": k, "iv_front": iv_f, "iv_back": iv_b, "round_trip_cost": rt},
                          {"pop": "ESTIMATED", "net_ev": "ESTIMATED (Black-Scholes back-leg value)"}, "NEUTRAL")
        return {"signal": True, "signal_checks": sig, "opportunities": [opp], "explanation": "Calendar built at the ATM strike"}

    def manage(self, pos, ctx, marks):
        return manage_debit_position(pos, ctx, marks)


class LongATMStraddle(Strategy):
    """Buy the ATM call and put on one expiry (3-12 trading days). Enters only when options are NOT rich:
    ATM IV / 20-session realised vol <= 1.10 - a high-volatility regime with rich IV is therefore rejected rather
    than assumed favourable. Breakevens = strike +/- debit; maximum loss = debit + costs; EV over the settlement
    distribution must be >= 0. Exits: +50% of debit, -40% of debit, two sessions before expiry."""
    sid = "long_atm_straddle"
    defined_risk = True

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        qi, lot = quote_index(ms), ms.lot_size()
        exps = expiries_in_window(ctx, p["min_dte"], p["max_dte"])
        rv = realised_vol(closes(ms.daily), 20) if ms.daily else None
        sig = [fact("SIG1", "Expiry inside the window", "signal", [str(e) for e, _ in exps], bool(exps))]
        opps = []
        for e, dte in exps:
            ks = sorted({q.strike for q in ms.quotes if q.expiry == e})
            if not ks or ms.spot is None:
                continue
            k = min(ks, key=lambda s: abs(s - ms.spot))
            qc, qp = qi.get((e, "C", k)), qi.get((e, "P", k))
            if qc is None or qp is None:
                continue
            iv = ms.atm_iv(e)
            rich = None if not (iv and rv) else iv / rv
            legs = [opt_leg(qc, "BUY"), opt_leg(qp, "BUY")]
            ec = _econ(ctx, legs, e, lot)
            checks = common_option_checks(ctx, legs, None, dte)
            checks.append(fact("STR1", "ATM IV / realised vol <= limit (options not rich)", "signal", None if rich is None else round(rich, 3),
                               None if rich is None else rich <= p["max_iv_to_rv"], source=self.param_meta(cfg)["max_iv_to_rv"]["source"],
                               threshold=p["max_iv_to_rv"], comparator="<="))
            if ec is None or ec["stats"] is None:
                checks.append(fact("X1", "Candidate can be priced", "data", None, None, "Missing bid/ask or volatility"))
                opps.append(_unpriced(self, ctx, f"{self.sid}:{e:%d%b}-{int(k)}", f"Long straddle {e:%d %b} {int(k)}",
                                      legs, checks, e, "NEUTRAL"))
                continue
            debit = -ec["net"]
            max_loss = debit * lot + ec["rt_cost"]
            checks += economics_checks(ctx, ec["stats"]["net_ev_inr"], max_loss, None, ec["rt_cost"], None, None)
            opps.append(Opportunity(f"{self.sid}:{e:%d%b}-{int(k)}", self.sid, "OPTIONS", f"Long straddle {e:%d %b} {int(k)}",
                                    legs, order_units(ctx), cfg.value("capital.lots_per_position"), ec["net"], max_loss, None, max_loss,
                                    ec["stats"]["net_ev_inr"], ec["stats"]["pop"], None, True, checks,
                                    {"type": "debit", "profit_target_pct_debit": p["profit_target_pct_debit"],
                                     "loss_limit_pct_debit": p["loss_limit_pct_debit"],
                                     "exit_sessions_before_expiry": p["exit_sessions_before_expiry"], "expiry": e},
                                    {"breakevens": [round(k - debit, 1), round(k + debit, 1)], "iv_to_rv": rich,
                                     "round_trip_cost": ec["rt_cost"], "vega": (qc.vega or 0) + (qp.vega or 0)},
                                    {"pop": "ESTIMATED", "net_ev": "ESTIMATED"}, "NEUTRAL"))
        return {"signal": bool(opps), "signal_checks": sig, "opportunities": opps,
                "explanation": f"{len(opps)} straddles priced" if opps else "No straddle could be priced"}

    def manage(self, pos, ctx, marks):
        return manage_debit_position(pos, ctx, marks)


class CashSecuredPut(Strategy):
    """Sell one put at the 0.20 live delta (2-12 trading days) and hold cash = strike x lot. Requires IBKR
    AvailableFunds >= that cash before it can validate. Maximum loss = (strike - credit) x lot (settlement to
    zero; NIFTY index options are cash-settled, stock puts would be assigned). Under the defined-risk-only policy
    and the 6% loss budget this candidate is evaluated in full and then rejected at the risk stage."""
    sid = "cash_secured_put"
    defined_risk = False

    def evaluate(self, ctx):
        p, cfg, ms = self.params(ctx.cfg), ctx.cfg, ctx.ms
        lot = ms.lot_size()
        exps = expiries_in_window(ctx, cfg.value("dte.spread_min_dte"), cfg.value("dte.max_dte_cap"))
        sig = [fact("SIG1", "Expiry inside the window", "signal", [str(e) for e, _ in exps], bool(exps))]
        opps = []
        avail = (ms.account or {}).get("AvailableFunds")
        for e, dte in exps:
            puts = [q for q in ms.quotes if q.expiry == e and q.right == "P" and q.delta is not None]
            if not puts:
                continue
            q = min(puts, key=lambda x: abs(abs(x.delta) - p["short_delta"]))
            legs = [opt_leg(q, "SELL")]
            ec = _econ(ctx, legs, e, lot)
            checks = common_option_checks(ctx, legs, "dte.spread_min_dte", dte)
            cash = q.strike * lot
            checks.append(fact("CSP1", "Available funds >= strike x lot", "capital", None if avail is None else round(avail, 0),
                               None if avail is None else avail >= cash, f"Cash required {cash:,.0f}",
                               source="Cash-secured definition", value_status="PROPOSAL_FIXED", threshold=round(cash, 0), comparator=">="))
            if ec is None or ec["stats"] is None:
                checks.append(fact("X1", "Candidate can be priced", "data", None, None, "Missing bid/ask or volatility"))
                opps.append(_unpriced(self, ctx, f"{self.sid}:{e:%d%b}-{int(q.strike)}P",
                                      f"Cash-secured put {e:%d %b} S {int(q.strike)}P (delta {q.delta})", legs, checks, e, "LONG",
                                      defined_risk=False))
                continue
            net = ec["net"]
            max_loss = (q.strike - net) * lot + ec["rt_cost"]
            checks += economics_checks(ctx, ec["stats"]["net_ev_inr"], max_loss, net * lot, ec["rt_cost"], ec["stats"]["pop"],
                                       "strategies.cash_secured_put.min_pop")
            opps.append(Opportunity(f"{self.sid}:{e:%d%b}-{int(q.strike)}P", self.sid, "OPTIONS",
                                    f"Cash-secured put {e:%d %b} S {int(q.strike)}P (delta {q.delta})", legs, order_units(ctx),
                                    cfg.value("capital.lots_per_position"), net, max_loss, net * lot, cash, ec["stats"]["net_ev_inr"],
                                    ec["stats"]["pop"], None, False, checks,
                                    {"type": "credit", "loss_limit_credit_multiple": p["loss_limit_credit_multiple"],
                                     "profit_target_pct": p["profit_target_pct"], "close_before_expiry": True, "expiry": e},
                                    {"cash_required": cash, "settlement": "Cash-settled index option" if ms.chain else None,
                                     "round_trip_cost": ec["rt_cost"]}, {"pop": "ESTIMATED"}, "LONG"))
        return {"signal": bool(opps), "signal_checks": sig, "opportunities": opps,
                "explanation": f"{len(opps)} puts priced" if opps else "No put could be priced"}

    def manage(self, pos, ctx, marks):
        return manage_credit_position(pos, ctx, marks)
