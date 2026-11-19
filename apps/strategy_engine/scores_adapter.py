"""Existing-engine scores computed in-process (replaces the reference's FINFLOCK_SCORES_URL).

RPS, IV score and TQS are computed with the live engine's own functions (apps.strategies.option_analytics), on the
Strategy Engine's own IBKR inputs (index daily bars, option quotes with OI / IV / delta, IBKR implied-vol history).
No formula is re-implemented here; this module only adapts inputs:

  RPS       rps.daily_features + rps.build_observation (rps_base). Index bars carry no volume, so the volume factor
            is unmeasured exactly as in the live engine.
  IV score  entry_signal component helpers and EntrySignalConfig weights / normalisation, with the IBKR index
            OPTION_IMPLIED_VOLATILITY daily history as the IV history.
  TQS       selection.calculate_factors / calculate_tqs / factor_coverage on each candidate's own economics. Factors
            whose input is not measured (event block, term slope, liquidity when OI / volume are missing) are left
            out, the live engine's rule. Never a placeholder value.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from .core.sources import ScoreSource

LOG = logging.getLogger("strategy_engine.scores")
STRUCTURE_NAMES = {"put_credit_spread": "PUT_CREDIT_SPREAD", "call_credit_spread": "CALL_CREDIT_SPREAD",
                   "iron_condor": "IRON_CONDOR", "iron_butterfly": "IRON_BUTTERFLY", "calendar_call": "CALENDAR_CALL",
                   "delta_put_credit_spread": "PUT_CREDIT_SPREAD"}


class InProcessScores(ScoreSource):
    configured = True

    def __init__(self):
        self.last_error = None
        self._market = None

    # ------------------------------------------------------------------ market-level scores
    def market(self, ms) -> Optional[dict]:
        self._market = None
        if not ms.connected or ms.spot is None or not ms.daily:
            self.last_error = "Needs IBKR spot and daily history"
            return None
        try:
            from apps.strategies.option_analytics import entry_signal as es
            from apps.strategies.option_analytics import rps as R
        except Exception as e:  # pragma: no cover - import errors are configuration errors
            self.last_error = f"{type(e).__name__}: {e}"
            return None
        bars = [{"window_end": b.ts, "open": b.open, "high": b.high, "low": b.low, "close": b.close,
                 "volume": b.volume or None} for b in ms.daily]
        rows = [{"strike": q.strike, "right": q.right, "oi": q.oi, "iv": q.iv, "delta": q.delta,
                 "price": None if q.mid is None else q.mid} for q in ms.quotes
                if ms.chain and q.expiry == next((e for e in ms.chain["expirations"] if e >= ms.as_of.date()), None)]
        try:
            features = R.daily_features(bars)
            obs = R.build_observation(features=features, session_date=ms.as_of.date(), spot=float(ms.spot), chain_rows=rows)
        except Exception as e:
            self.last_error = f"RPS: {type(e).__name__}: {e}"
            return None
        if not obs or obs.get("rps_base") is None:
            self.last_error = "RPS could not be computed from the available history"
            return None
        # IV score -------------------------------------------------------------------------------------------
        chains = {}
        for q in ms.quotes:
            chains.setdefault(q.expiry, []).append({"strike": q.strike, "right": q.right, "iv": q.iv, "delta": q.delta})
        surface = es.atm_surface(chains, ms.spot)
        front = min(surface) if surface else None
        iv_score = iv_rank = iv_pct = current_iv = None
        components = {}
        history = [b.close for b in ms.iv_history if b.close and b.close > 0]
        if front is not None:
            cfg = es.EntrySignalConfig.from_parameters({})
            history = history[-cfg.history_window:]
            current_iv = surface[front]["iv"]
            iv_rank = es._iv_rank(current_iv, history)
            iv_pct = es._iv_percentile(current_iv, history)
            realized = obs.get("hv20")
            ratio = current_iv / realized if current_iv and realized else None
            later = sorted(e for e in surface if e > front)
            term = current_iv / surface[later[0]]["iv"] if later and surface[later[0]]["iv"] else None
            components = {"iv_rank": 50.0 if iv_rank is None else iv_rank,
                          "iv_percentile": 50.0 if iv_pct is None else iv_pct,
                          "iv_rv": es._score_iv_rv(ratio), "term_structure": es._score_term(term),
                          "skew": es._score_skew(es.delta_skew(chains.get(front) or []))}
            raw = sum(cfg.component_weights[k] * components[k] for k in cfg.component_weights)
            iv_score = cfg.normalise_score(raw)
        self._market = {"obs": obs, "iv_rank": iv_rank, "current_iv": current_iv, "realized": obs.get("hv20"),
                        "expected_move": obs.get("expected_move")}
        self.last_error = None if iv_score is not None else "IV score needs front-expiry ATM IV from IBKR"
        return {"rps": round(float(obs["rps_base"]), 4), "iv_score": None if iv_score is None else round(float(iv_score), 4),
                "iv_rank": iv_rank, "iv_percentile": iv_pct, "iv_history_sessions": len(history),
                "iv_rank_source": "IBKR OPTION_IMPLIED_VOLATILITY history" if history else "UNAVAILABLE",
                "components": components, "rps_flags": obs.get("flags"), "as_of": ms.as_of.isoformat(timespec="seconds"),
                "source": "Options Lab functions, in-process, on Strategy Engine IBKR inputs"}

    # ------------------------------------------------------------------ candidate TQS
    def get_tqs(self, candidate, ms=None, metrics: Optional[dict] = None) -> Optional[dict]:
        """`candidate` is a board Candidate (legacy pipeline) or an engine Opportunity (selector peers)."""
        m = self._market
        if not m:
            return None
        try:
            from apps.strategies.option_analytics import selection as S
            from apps.strategies.option_analytics.runtime import _liquidity_penalty
        except Exception as e:  # pragma: no cover
            self.last_error = f"{type(e).__name__}: {e}"
            return None
        econ = self._economics(candidate)
        if econ is None:
            return None
        market = S.MarketState(
            rps=float(m["obs"]["rps_base"]), upper_breach_probability=0.0, lower_breach_probability=0.0,
            expected_move=float(m["expected_move"] or 0), event_risk=0.0, pir=0.0, event_expiry_gap_sessions=0.0,
            iv_rank=float(m["iv_rank"] or 0),
            iv_minus_realized=100 * (float(m["current_iv"] or 0) - float(m["realized"] or 0)),
            term_structure_slope=0.0, capital=0.0, event_risk_available=False, term_structure_available=False)
        c = S.StrategyCandidate(strategy=econ["name"], expected_pnl=econ["net_ev"] + econ["rt_cost"], pop=econ["pop"],
                                max_loss=econ["max_loss"], margin=econ["max_loss"], net_credit=max(0.0, econ["credit_inr"]),
                                wing_width=econ["wing_width"], liquidity_score=0.0, round_trip_cost=econ["rt_cost"],
                                max_profit=max(0.0, econ["credit_inr"]), upper_breach_probability=econ["upper"],
                                lower_breach_probability=econ["lower"])
        c.net_expected_pnl = econ["net_ev"]
        factors = S.calculate_factors(c, market)
        legs = econ["legs"]
        if legs and all(l.get("bid") is not None and l.get("ask") is not None and l.get("oi") is not None
                        and l.get("volume") is not None for l in legs):
            c.liquidity_score = max(0.0, min(1.0, 1.0 - _liquidity_penalty(legs, {})[0]))
            factors = S.calculate_factors(c, market)
        else:
            factors["E1_LIQ"] = None
        if m["iv_rank"] is None:
            factors["C1_IVRANK"] = None
        tqs = S.calculate_tqs(factors)
        return {"value": float(tqs), "coverage": float(S.factor_coverage(factors)), "factors": factors,
                "unmeasured": S.unmeasured_factors(factors), "provenance": "Existing engine TQS (in-process)"}

    def _economics(self, cand) -> Optional[dict]:
        if hasattr(cand, "metrics") and hasattr(cand, "structure"):        # board Candidate
            mt = cand.metrics
            if mt.get("net_ev_inr") is None or mt.get("pop") is None or mt.get("max_loss_inr") is None:
                return None
            br = mt.get("breach") or {}
            strikes = sorted({l.strike for l in cand.legs})
            legs = [{"side": l.side, "bid": l.bid, "ask": l.ask, "oi": l.oi, "volume": None} for l in cand.legs]
            return {"name": cand.structure.value, "net_ev": mt["net_ev_inr"], "rt_cost": mt.get("round_trip_cost") or 0.0,
                    "pop": mt["pop"], "max_loss": mt["max_loss_inr"], "credit_inr": mt.get("credit_inr") or 0.0,
                    "wing_width": cand.width or (max(strikes) - min(strikes) if len(strikes) > 1 else 0.0),
                    "upper": br.get("call_side"), "lower": br.get("put_side"), "legs": legs}
        o = cand                                                              # engine Opportunity
        if o.net_ev is None or o.pop is None or not o.max_loss:
            return None
        sid = getattr(o, "source_strategy", None) or o.strategy
        strikes = sorted({float(l["strike"]) for l in o.legs if l.get("strike") is not None})
        mt = o.metrics or {}
        lot = None
        if o.max_profit and o.entry_net:
            lot = o.max_profit / o.entry_net
        credit_inr = (o.entry_net or 0) * lot if lot else 0.0
        return {"name": STRUCTURE_NAMES.get(sid, sid.upper()), "net_ev": o.net_ev, "rt_cost": mt.get("round_trip_cost") or 0.0,
                "pop": o.pop, "max_loss": o.max_loss, "credit_inr": credit_inr,
                "wing_width": mt.get("wing") or mt.get("width") or (max(strikes) - min(strikes) if len(strikes) > 1 else 0.0),
                "upper": None, "lower": o.breach if sid in ("put_credit_spread", "delta_put_credit_spread") else None,
                "legs": [{"side": l["side"], "bid": l.get("bid"), "ask": l.get("ask"), "oi": l.get("oi"), "volume": l.get("volume")}
                         for l in o.legs]}
