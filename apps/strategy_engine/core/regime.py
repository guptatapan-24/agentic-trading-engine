"""Market Regime Engine: 24 dimensions, classification, confidence, conflicts, hysteresis (reference section 9).

Ported unchanged except the hysteresis bookkeeping (Q5) and storage through the engine store.
"""
from __future__ import annotations

from dataclasses import asdict

from .config import Config
from .data_hub import MarketState
from .indicators import (adx_series, atr_series, bollinger_width_series, closes, donchian, efficiency_ratio,
                         percentile_rank, realised_vol, rsi_series, sma)
from .legacy_board import decision_time_check
from .models import jsonable

# 9 MARKET REGIME ENGINE - central; data-aware; confidence, evidence, conflicts, hysteresis
REGIMES = ["STRONG_UPTREND", "WEAK_UPTREND", "STRONG_DOWNTREND", "WEAK_DOWNTREND", "RANGE_BOUND",
           "HIGH_VOLATILITY", "LOW_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"]

# Bridge to the deployed board's whitelist (Figure 3), so the preserved PCS / CCS / IC logic is unchanged.
LEGACY_REGIME_BRIDGE = {"STRONG_UPTREND": "UP_TREND", "WEAK_UPTREND": "UP_TREND", "STRONG_DOWNTREND": "DOWN_TREND",
                        "WEAK_DOWNTREND": "DOWN_TREND", "RANGE_BOUND": "RANGE", "LOW_VOLATILITY": "RANGE",
                        "HIGH_VOLATILITY": "EXPANSION", "BREAKOUT_TRANSITION": "EXPANSION", "UNCERTAIN": "UNCLASSIFIED"}


class MarketRegimeEngine:
    """Classifies the market from the dimensions that are actually observed.

    Dimensions (each reports value, reading, availability):
      direction & trend strength : SMA20 vs SMA50, SMA20 slope, ADX(14) with +DI/-DI, two-session move in ATR
                                   (the deployed board's Q3 rule)
      volatility level/behaviour : ATR% percentile over 1 year, ATR expanding/contracting, realised vol
      momentum                   : 20-session rate of change sign and RSI(14)
      mean reversion             : RSI extremes and Kaufman efficiency ratio
      range vs directional       : efficiency ratio, ADX
      breakout                   : close beyond the 20-session Donchian channel; Bollinger squeeze release
      intraday structure         : spot vs today's VWAP-proxy (mean of 5-minute closes) and opening-range position
      options-implied volatility : front ATM IV vs realised; front/next IV term structure; IV percentile
      liquidity / execution      : share of near-the-money quotes with two-sided prices; median spread %
      events                     : Event Risk Engine calendar (today = shock, per the deployed board's Q1)
      breadth / participation    : no IBKR source configured -> reported UNAVAILABLE, never estimated
    Classification order (first rule that fires wins), then confidence and hysteresis are applied.
    """

    def __init__(self, cfg: Config, store, trigger: str = "scheduled"):
        self.cfg, self.store, self.trigger = cfg, store, trigger

    def p(self, name):
        return self.cfg.value("regime_engine." + name)

    def assess(self, ms: MarketState) -> dict:
        d = ms.daily
        dims, evidence, conflicts = {}, [], []
        need = self.p("min_history_sessions")
        prev = ms.calendar.previous_session(ms.as_of.date()) if ms.calendar else None
        stale = bool(d) and prev is not None and d[-1].ts.date() < prev
        if not ms.connected or ms.spot is None or len(d) < need or stale:
            why = ("IBKR not connected" if not ms.connected else "No live index price" if ms.spot is None
                   else f"Only {len(d)} completed sessions (need {need})" if len(d) < need
                   else f"Daily history ends {d[-1].ts.date()}, previous session is {prev}")
            return self._finish(ms, "UNCERTAIN", None, 0.0, dims, [why], [], why_uncertain=why)

        c = closes(d)
        atr_s = atr_series(d, 14)
        a = atr_s[-1]
        s20, s50 = sma(c, self.p("sma_fast")), sma(c, self.p("sma_slow"))
        s20_prev = sma(c[:-5], self.p("sma_fast"))
        adx, pdi, mdi = adx_series(d, self.p("adx_period"))
        adx_now, adx_5 = adx[-1], (adx[-6] if len(adx) > 6 else None)
        move2 = (ms.spot - c[-2]) / a if a else None                  # deployed board's two-session move
        gap = abs((ms.intraday[0].open if ms.intraday else ms.spot) - c[-1]) / a if a else None
        day_range = ((max(b.high for b in ms.intraday) - min(b.low for b in ms.intraday)) / a) if (a and ms.intraday) else None
        atr_pct = [x / cc if x else None for x, cc in zip(atr_s, c)]
        win = self.p("volatility_percentile_window")
        vol_pct = percentile_rank(atr_pct[-win:], atr_pct[-1])
        atr_expanding = a is not None and atr_s[-6] is not None and a > atr_s[-6] * 1.05
        rv20 = realised_vol(c, 20)
        rsi = rsi_series(c, self.p("rsi_period"))[-1]
        er = efficiency_ratio(c, self.p("efficiency_ratio_period"))
        up, lo = donchian(d, self.p("donchian_period"))
        bbw = bollinger_width_series(c, self.p("bollinger_period"))
        bb_pct = percentile_rank(bbw[-win:], bbw[-2] if len(bbw) > 1 else None)
        roc20 = (c[-1] / c[-21] - 1) if len(c) > 21 else None
        front = next((e for e in (ms.chain or {}).get("expirations", []) if e >= ms.as_of.date()), None)
        nxt = next((e for e in (ms.chain or {}).get("expirations", []) if front and e > front), None)
        iv_f, iv_n = (ms.atm_iv(front) if front else None), (ms.atm_iv(nxt) if nxt else None)
        iv_hist = [b.close for b in ms.iv_history]
        iv_pct = percentile_rank(iv_hist, iv_hist[-1]) if iv_hist else None
        events_today = None if ms.events is None else [e.name for e in ms.events["events"] if e.event_date == ms.as_of.date()]
        nq = [x for x in ms.quotes if ms.spot and abs(x.strike - ms.spot) <= 0.02 * ms.spot]
        two_sided = [x for x in nq if x.bid and x.ask and x.ask >= x.bid]
        spreads = sorted((x.ask - x.bid) / ((x.ask + x.bid) / 2) for x in two_sided if x.ask + x.bid > 0)
        vwap = (sum(b.close for b in ms.intraday) / len(ms.intraday)) if ms.intraday else None

        def dim(name, value, reading, available=True, note=""):
            dims[name] = {"value": None if value is None else (round(value, 4) if isinstance(value, float) else value),
                          "reading": reading, "available": available, "note": note}

        dim("trend_sma", None if s50 is None else (s20 - s50) / a, "UP" if s20 > s50 else "DOWN", s50 is not None)
        dim("sma20_slope_atr", None if s20_prev is None else (s20 - s20_prev) / a, "UP" if (s20_prev and s20 > s20_prev) else "DOWN")
        dim("adx", adx_now, "STRONG" if adx_now and adx_now >= self.p("adx_strong_trend") else
            "NONE" if adx_now is not None and adx_now < self.p("adx_no_trend") else "WEAK", adx_now is not None)
        dim("di_direction", None if pdi[-1] is None else pdi[-1] - mdi[-1], "UP" if (pdi[-1] or 0) > (mdi[-1] or 0) else "DOWN")
        dim("two_session_move_atr", move2, "UP" if move2 and move2 >= self.cfg.value("regime.trend_threshold_atr_2s") else
            "DOWN" if move2 and move2 <= -self.cfg.value("regime.trend_threshold_atr_2s") else "FLAT")
        dim("atr_pct_percentile", vol_pct, "HIGH" if vol_pct and vol_pct >= self.p("high_vol_percentile") else
            "LOW" if vol_pct is not None and vol_pct <= self.p("low_vol_percentile") else "NORMAL", vol_pct is not None)
        dim("atr_expanding", atr_expanding, "EXPANDING" if atr_expanding else "STABLE/CONTRACTING")
        dim("realised_vol_20d", rv20, "annualised")
        dim("momentum_roc20", roc20, "UP" if (roc20 or 0) > 0 else "DOWN", roc20 is not None)
        dim("rsi14", rsi, "OVERBOUGHT" if rsi and rsi >= 70 else "OVERSOLD" if rsi is not None and rsi <= 30 else "NEUTRAL")
        dim("efficiency_ratio", er, "RANGE" if er is not None and er <= self.p("range_efficiency_max") else "DIRECTIONAL", er is not None)
        dim("donchian_position", None, "ABOVE" if up and ms.spot > up else "BELOW" if lo and ms.spot < lo else "INSIDE", up is not None)
        dim("bollinger_width_pct", bb_pct, "SQUEEZE" if bb_pct is not None and bb_pct <= self.p("squeeze_percentile") else "NORMAL", bb_pct is not None)
        dim("shock_gap_atr", gap, "SHOCK" if gap is not None and gap > self.cfg.value("regime.shock_range_atr") else "NORMAL", gap is not None)
        dim("shock_range_atr", day_range, "SHOCK" if day_range is not None and day_range > self.cfg.value("regime.shock_range_atr") else "NORMAL",
            day_range is not None, "" if day_range is not None else "No intraday bars yet")
        dim("intraday_vs_vwap_proxy", None if vwap is None else (ms.spot - vwap) / a, "ABOVE" if vwap and ms.spot > vwap else "BELOW",
            vwap is not None, "Mean of today's 5-minute closes (IBKR index bars carry no volume)")
        dim("atm_iv_front", iv_f, "front expiry", iv_f is not None)
        dim("iv_to_rv", None if not (iv_f and rv20) else iv_f / rv20, "RICH" if (iv_f and rv20 and iv_f / rv20 > 1.1) else "CHEAP/FAIR",
            bool(iv_f and rv20))
        dim("iv_term_front_next", None if not (iv_f and iv_n) else iv_f / iv_n, "INVERTED" if (iv_f and iv_n and iv_f > iv_n) else "NORMAL",
            bool(iv_f and iv_n))
        dim("iv_percentile_1y", iv_pct, "HIGH" if iv_pct and iv_pct >= 0.8 else "LOW" if iv_pct is not None and iv_pct <= 0.2 else "NORMAL",
            iv_pct is not None, "" if iv_pct is not None else "No IBKR IV history")
        dim("liquidity_two_sided_share", (len(two_sided) / len(nq)) if nq else None, "OK" if nq and len(two_sided) / len(nq) >= 0.8 else "THIN",
            bool(nq))
        dim("liquidity_median_spread_pct", spreads[len(spreads) // 2] if spreads else None, "near-the-money", bool(spreads))
        dim("events_today", events_today, "EVENT" if events_today else "NONE", events_today is not None,
            "" if events_today is not None else "Event calendar unavailable")
        dim("breadth", None, "UNAVAILABLE", False, "No breadth / participation feed is configured; not estimated")

        # ---------------- classification (first rule that fires) ----------------
        T = self.cfg.value("regime.trend_threshold_atr_2s")
        strong, weak_lo = self.p("adx_strong_trend"), self.p("adx_no_trend")
        up_votes = [dims["trend_sma"]["reading"] == "UP", dims["sma20_slope_atr"]["reading"] == "UP",
                    dims["di_direction"]["reading"] == "UP", dims["momentum_roc20"]["reading"] == "UP",
                    dims["two_session_move_atr"]["reading"] == "UP"]
        dn_votes = [dims["trend_sma"]["reading"] == "DOWN", dims["sma20_slope_atr"]["reading"] == "DOWN",
                    dims["di_direction"]["reading"] == "DOWN", dims["momentum_roc20"]["reading"] == "DOWN",
                    dims["two_session_move_atr"]["reading"] == "DOWN"]
        nu, nd = sum(up_votes), sum(dn_votes)
        shock = dims["shock_gap_atr"]["reading"] == "SHOCK" or dims["shock_range_atr"]["reading"] == "SHOCK" or bool(events_today)
        extreme_vol = vol_pct is not None and vol_pct >= self.p("extreme_vol_percentile") and atr_expanding
        breakout = dims["donchian_position"]["reading"] in ("ABOVE", "BELOW") and (
            (adx_now is not None and adx_5 is not None and adx_now > adx_5 and adx_5 < strong) or (bb_pct is not None and bb_pct <= self.p("squeeze_percentile")))
        rangey = (adx_now is not None and adx_now < weak_lo) and (er is not None and er <= self.p("range_efficiency_max")) and abs(move2 or 0) < T

        if shock:
            label = "HIGH_VOLATILITY"
            evidence.append("Shock or scheduled event today (deployed board Q1: gap or range > %.1f ATR, or event)" % self.cfg.value("regime.shock_range_atr"))
        elif extreme_vol:
            label = "HIGH_VOLATILITY"
            evidence.append(f"ATR% in the top decile of the last year ({vol_pct:.0%}) and expanding")
        elif breakout:
            label = "BREAKOUT_TRANSITION"
            evidence.append(f"Spot {dims['donchian_position']['reading'].lower()} the {self.p('donchian_period')}-session channel "
                            f"with {'rising ADX from a low level' if adx_5 and adx_now and adx_now > adx_5 else 'a Bollinger squeeze'}")
        elif adx_now is not None and adx_now >= strong and (nu >= 4 or nd >= 4):
            label = "STRONG_UPTREND" if nu >= 4 else "STRONG_DOWNTREND"
            evidence.append(f"ADX {adx_now:.1f} >= {strong} with {max(nu, nd)}/5 direction signals agreeing")
        elif rangey:
            label = "LOW_VOLATILITY" if (vol_pct is not None and vol_pct <= self.p("low_vol_percentile")) else "RANGE_BOUND"
            evidence.append(f"ADX {adx_now:.1f} < {weak_lo}, efficiency ratio {er:.2f} <= {self.p('range_efficiency_max')}, two-session move {move2:+.2f} ATR within +/-{T}")
            if label == "LOW_VOLATILITY":
                evidence.append(f"ATR% in the bottom quintile ({vol_pct:.0%})")
        elif nu >= 3 and nu > nd:
            label = "WEAK_UPTREND"
            evidence.append(f"{nu}/5 direction signals up, ADX {adx_now if adx_now is None else round(adx_now, 1)} below the strong-trend level")
        elif nd >= 3 and nd > nu:
            label = "WEAK_DOWNTREND"
            evidence.append(f"{nd}/5 direction signals down, ADX {adx_now if adx_now is None else round(adx_now, 1)} below the strong-trend level")
        else:
            label = "UNCERTAIN"
            evidence.append(f"Direction signals split {nu} up / {nd} down without a range signature")

        # ---------------- conflicts and confidence ----------------
        if label in ("STRONG_UPTREND", "WEAK_UPTREND") and dims["rsi14"]["reading"] == "OVERBOUGHT":
            conflicts.append("RSI overbought: trend may be stretched")
        if label in ("STRONG_DOWNTREND", "WEAK_DOWNTREND") and dims["rsi14"]["reading"] == "OVERSOLD":
            conflicts.append("RSI oversold: downtrend may be stretched")
        if label.endswith("UPTREND") and dims["intraday_vs_vwap_proxy"]["reading"] == "BELOW" and dims["intraday_vs_vwap_proxy"]["available"]:
            conflicts.append("Trading below today's average price")
        if label.endswith("DOWNTREND") and dims["intraday_vs_vwap_proxy"]["reading"] == "ABOVE" and dims["intraday_vs_vwap_proxy"]["available"]:
            conflicts.append("Trading above today's average price")
        if label in ("RANGE_BOUND", "LOW_VOLATILITY") and dims["iv_term_front_next"]["reading"] == "INVERTED":
            conflicts.append("Front IV above next expiry: market pricing near-term movement")
        if label in ("RANGE_BOUND", "LOW_VOLATILITY") and dims["donchian_position"]["reading"] != "INSIDE":
            conflicts.append("Spot outside the 20-session channel")
        # B9: only an OBSERVED thin market is a conflict; an unavailable liquidity reading is never estimated.
        if dims["liquidity_two_sided_share"]["reading"] == "THIN" and dims["liquidity_two_sided_share"]["available"]:
            conflicts.append("Thin near-the-money option liquidity")
        # Confidence = share of the label's own supporting signals that agree, minus 0.1 per conflict.
        if label.endswith("TREND"):
            agree = max(nu, nd) / 5
        elif label in ("RANGE_BOUND", "LOW_VOLATILITY"):
            agree = sum([adx_now is not None and adx_now < weak_lo, er is not None and er <= self.p("range_efficiency_max"),
                         abs(move2 or 0) < T, dims["donchian_position"]["reading"] == "INSIDE", not atr_expanding]) / 5
        elif label == "BREAKOUT_TRANSITION":
            side_up = dims["donchian_position"]["reading"] == "ABOVE"
            agree = sum([True, adx_now is not None and adx_5 is not None and adx_now > adx_5, atr_expanding,
                         bb_pct is not None and bb_pct <= self.p("squeeze_percentile"), (nu if side_up else nd) >= 3]) / 5
        elif label == "HIGH_VOLATILITY":
            agree = 1.0 if shock else 0.8      # shock/event is an observed fact; extreme-percentile reading is a judgement
        else:
            agree = 0.0
        confidence = max(0.0, min(1.0, agree - 0.1 * len(conflicts)))
        if label != "UNCERTAIN" and label != "HIGH_VOLATILITY" and confidence < self.p("min_confidence"):
            conflicts.append(f"Confidence {confidence:.0%} below {self.p('min_confidence'):.0%}: reported as UNCERTAIN")
            evidence.append(f"Raw reading was {label}")
            label = "UNCERTAIN"
        vol_state = dims["atr_pct_percentile"]["reading"]
        return self._finish(ms, label, vol_state, confidence, dims, evidence, conflicts)

    def _finish(self, ms, observed, vol_state, confidence, dims, evidence, conflicts, why_uncertain=None):
        """Hysteresis: a new observed regime replaces the confirmed one only after N consecutive COUNTED observations.
        UNCERTAIN caused by missing/stale data is applied immediately (never keep trading on old certainty).

        Q5 fix: an observation counts toward confirmation only when it comes from a scheduled cycle, inside the trading
        session, at least `execution.entry_cycle_minutes` after the previous counted one. Manual "Evaluate now",
        CLI runs and after-hours cycles are logged (counted = False) but cannot confirm a change."""
        n = self.p("confirmation_evaluations")
        last_any = self.store.regime_latest()
        prev_confirmed = last_any["confirmed"] if last_any else None
        counted_hist = self.store.regime_counted(n)
        gap = self.cfg.value("execution.entry_cycle_minutes") * 60
        in_session = bool(ms.calendar and ms.calendar.is_open(ms.as_of, self.cfg.value("market.session_open")))
        last_counted_ts = counted_hist[0]["ts"] if counted_hist else None
        counts = (self.trigger == "scheduled" and in_session and
                  (last_counted_ts is None or (ms.as_of - last_counted_ts).total_seconds() >= gap - 5))
        if why_uncertain or prev_confirmed is None:
            confirmed, transition = observed, (prev_confirmed is not None and prev_confirmed != observed)
            pending = None
        else:
            recent = [observed] + [h["observed"] for h in counted_hist[:n - 1]]
            if counts and observed != prev_confirmed and len(recent) >= n and all(r == observed for r in recent):
                confirmed, transition, pending = observed, True, None
            else:
                confirmed, transition = prev_confirmed, False
                pending = observed if observed != prev_confirmed else None
        streak = 0
        for r in ([observed] if counts else []) + [h["observed"] for h in counted_hist]:
            if r != observed:
                break
            streak += 1
        payload = {"as_of": ms.as_of, "observed": observed, "confirmed": confirmed, "confidence": round(confidence, 3),
                   "vol_state": vol_state, "transition": transition, "pending_regime": pending,
                   "pending_count": min(streak, n) if pending else 0,
                   "confirmation_needed": n, "counted": counts, "trigger": self.trigger, "dimensions": dims,
                   "evidence": evidence, "conflicts": conflicts,
                   "data_freshness": {k: asdict(v) for k, v in ms.inputs.items()},
                   "legacy_regime": LEGACY_REGIME_BRIDGE[confirmed], "data_uncertain": bool(why_uncertain)}
        self.store.regime_insert(ms.as_of, observed, confirmed, confidence, vol_state, counts, self.trigger, jsonable(payload))
        return payload

    def legacy_regime_dict(self, assessment: dict, ms: MarketState) -> dict:
        """Builds the deployed board's regime dict so the preserved PCS/CCS/IC eligibility runs unchanged."""
        legacy = assessment["legacy_regime"]
        wl = self.cfg.value("regime.regime_whitelist")
        return {"regime": legacy, "reason": assessment["evidence"], "nodes": {}, "supporting": {},
                "permitted_structures": wl.get(legacy, []), "whitelist_mode": self.cfg.mode("regime.regime_whitelist").value,
                "decision_time": decision_time_check(ms.as_of, self.cfg).to_dict(), "provenance": "IBKR"}
