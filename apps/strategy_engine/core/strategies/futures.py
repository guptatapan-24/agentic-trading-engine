"""Futures-signal strategies on the NIFTY front-month future (reference section 12)."""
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
from ..calendar import now_ist
from ..indicators import adx_series, atr, closes, donchian, realised_vol, rsi_series, sma, sma_series
from ..models import CheckStatus, RuleMode
from .base import Opportunity, Strategy, chk, fact
from .exits import _expiry_exit_due


# 12 FUTURES-SIGNAL STRATEGIES (NIFTY front-month future; daily signals from continuous futures history)
def futures_costs(price, side, mult, lots, cfg):
    turnover = price * mult * lots
    brokerage = cfg.value("economics.brokerage_per_order")
    stt = cfg.value("futures_costs.stt_sell_rate") * turnover if side == "SELL" else 0.0
    exch = cfg.value("futures_costs.exchange_txn_rate") * turnover
    sebi = cfg.value("economics.sebi_fee_rate") * turnover
    stamp = cfg.value("futures_costs.stamp_buy_rate") * turnover if side == "BUY" else 0.0
    return brokerage + stt + exch + sebi + stamp + cfg.value("economics.gst_rate") * (brokerage + exch + sebi)


class FuturesStrategy(Strategy):
    instrument = "FUTURES"
    defined_risk = False

    def bars(self, ctx):
        return ctx.ms.future_daily

    @abc.abstractmethod
    def signal(self, ctx, bars) -> tuple:
        """-> (direction 'LONG'/'SHORT'/None, [CheckResult], stop_price or None, lots or None, notes dict)"""

    def evaluate(self, ctx):
        ms, cfg = ctx.ms, ctx.cfg
        bars = self.bars(ctx)
        fut = ms.future
        if not fut or not bars:
            return {"signal": False, "signal_checks": [], "opportunities": [],
                    "explanation": "Needs the NIFTY front-month future and continuous futures history from IBKR"}
        prev = ms.calendar.previous_session(ctx.today)
        base = [fact("FD1", "Futures daily history includes the previous session", "data", str(bars[-1].ts.date()),
                     prev is not None and bars[-1].ts.date() >= prev, threshold=str(prev), comparator=">=",
                     source="Improvement Plan: daily anchor must be current", value_status="PROPOSAL_FIXED")]
        direction, sig_checks, stop, lots, notes = self.signal(ctx, bars)
        sig_checks = base + sig_checks
        if direction is None:
            return {"signal": False, "signal_checks": sig_checks, "opportunities": [], "explanation": notes.get("why", "No signal")}
        side = "BUY" if direction == "LONG" else "SELL"
        px = fut["ask"] if side == "BUY" else fut["bid"]
        mult = fut["multiplier"] if fut["multiplier"] > 1 else fut.get("lot_size")
        if not mult:
            return {"signal": False, "signal_checks": sig_checks, "opportunities": [],
                    "explanation": "IBKR contract details gave no futures lot size"}
        lots = lots if lots is not None else cfg.value("capital.lots_per_position")
        age = (now_ist() - fut["ts"]).total_seconds() if fut.get("ts") else None
        checks = list(sig_checks)
        checks.append(chk(cfg, "data.max_quote_age_seconds", "D5b", "Future quote age", "data",
                          None if age is None else round(age), cfg.value("data.max_quote_age_seconds"), "<="))
        checks.append(fact("D5a", "Two-sided future quote", "data", f"bid {fut['bid']} / ask {fut['ask']}",
                           bool(fut["bid"] and fut["ask"] and fut["ask"] >= fut["bid"]) if fut["bid"] or fut["ask"] else None))
        if px is None or stop is None or lots < 1:
            checks.append(fact("FS0", "Position can be sized (>= 1 lot)", "risk", lots, False if lots is not None and lots < 1 else None,
                               notes.get("size_note", "")))
            loss = None
        else:
            cost = futures_costs(px, side, mult, lots, cfg) + futures_costs(px, "SELL" if side == "BUY" else "BUY", mult, lots, cfg)
            loss = abs(px - stop) * mult * lots + cost
        budget = None if ctx.budget_nlv is None else cfg.value("economics.max_loss_pct_nlv") * ctx.budget_nlv
        checks.append(chk(cfg, "economics.max_loss_pct_nlv", "E2", "Loss at the stop <= per-position budget", "economics",
                          None if loss is None else round(loss, 2), None if budget is None else round(budget, 2), "<=",
                          status=CheckStatus.UNAVAILABLE if budget is None or loss is None else None,
                          detail="Gap risk beyond the stop is NOT capped (open-ended exposure)"))
        opp = Opportunity(f"{self.sid}:{ctx.today:%d%b}-{direction}", self.sid, "FUTURES",
                          f"{self.name}: {direction} {fut['symbol']} at {px}", [{"con_id": fut["con_id"], "sec_type": "FUT",
                          "expiry": fut["expiry"], "strike": None, "right": None, "side": side, "ratio": 1, "bid": fut["bid"],
                          "ask": fut["ask"], "quote_ts": fut["ts"], "quote_age_s": None if age is None else round(age, 1)}],
                          int(lots if fut["multiplier"] > 1 else lots * mult), lots, px, loss, None, None, None, None, None, False, checks,
                          {"type": "futures", "stop": stop, "direction": direction, **notes.get("exit", {}), "strategy": self.sid},
                          {"notional": None if px is None else px * mult * lots, "stop": stop, **{k: v for k, v in notes.items() if k not in ("exit", "why")}},
                          {"net_ev": "NOT MODELLED (no probability model for futures signals)"}, direction)
        return {"signal": True, "signal_checks": sig_checks, "opportunities": [opp], "explanation": notes.get("why", f"{direction} signal")}

    def manage(self, pos, ctx, marks):
        ep = json.loads(pos["exit_plan"]) if isinstance(pos["exit_plan"], str) else pos["exit_plan"]
        px = marks.get("price")
        if px is None or not marks.get("fresh"):
            # Q15: a due time exit is reported on every tick even when the price cannot be refreshed.
            leg_exp = json.loads(pos["legs"])[0].get("expiry") if pos.get("legs") else None
            t = _expiry_exit_due(ctx, leg_exp)
            return {"rule": "TIME_EXIT", "reason": t + " - no fresh quote, exit cannot be priced", "stale": True} if t else None
        long = ep["direction"] == "LONG"
        if (long and px <= ep["stop"]) or (not long and px >= ep["stop"]):
            return {"rule": "STOP", "reason": f"Price {px} through stop {ep['stop']:.1f}"}
        ex = self.exit_signal(ctx, self.bars(ctx), ep, pos)
        if ex:
            return ex
        if ctx.ms.future and ctx.ms.future.get("expiry") and pos.get("legs"):
            leg_exp = json.loads(pos["legs"])[0].get("expiry")
            if leg_exp and str(leg_exp)[:10] != str(ctx.ms.future["expiry"]):
                return {"rule": "ROLL", "reason": "Front-month contract changed; close and re-evaluate on the new front month"}
            t = _expiry_exit_due(ctx, leg_exp)
            if t:
                return {"rule": "TIME_EXIT", "reason": t}
        return None

    def exit_signal(self, ctx, bars, ep, pos):
        return None


class DonchianBreakout(FuturesStrategy):
    """20-session Donchian channel on daily futures closes. LONG when the last close exceeds the prior 20-session
    high by >= 0.25 ATR (and, if enabled, ADX is rising); SHORT on the mirror. False-breakout control: exit if the
    close falls back inside the entry channel within two sessions. Exits: 10-session opposite channel, 2-ATR stop."""
    sid = "donchian_breakout"

    def signal(self, ctx, bars):
        p, cfg = self.params(ctx.cfg), ctx.cfg
        n = p["entry_period"]
        if len(bars) < n + 20:
            return None, [fact("DC0", "History >= channel + 20 sessions", "signal", len(bars), False)], None, None, {"why": "Not enough history"}
        hi, lo = donchian(bars, n, len(bars) - 1)
        a = atr(bars[:-1], 14)
        c = bars[-1].close
        adx, _, _ = adx_series(bars, 14)
        rising = adx[-1] is not None and adx[-2] is not None and adx[-1] > adx[-2]
        buf = p["confirm_close_buffer_atr"] * a
        up_ok, dn_ok = c >= hi + buf, c <= lo - buf
        checks = [fact("DC1", f"Close beyond {n}-session channel by >= {p['confirm_close_buffer_atr']} ATR", "signal",
                       f"close {c:.1f}; channel {lo:.1f}-{hi:.1f}; buffer {buf:.1f}", up_ok or dn_ok,
                       source=self.param_meta(cfg)["confirm_close_buffer_atr"]["source"]),
                  fact("DC2", "ADX rising", "signal", None if adx[-1] is None else round(adx[-1], 1),
                       rising if p["require_adx_rising"] else True, mode=RuleMode.ENFORCED if p["require_adx_rising"] else RuleMode.INFO)]
        if not (up_ok or dn_ok) or (p["require_adx_rising"] and not rising):
            return None, checks, None, None, {"why": "No confirmed breakout"}
        d = "LONG" if up_ok else "SHORT"
        stop = c - p["stop_atr"] * a if d == "LONG" else c + p["stop_atr"] * a
        return d, checks, stop, None, {"why": f"Confirmed {d.lower()} breakout", "channel_high": hi, "channel_low": lo, "atr": a,
                                       "exit": {"exit_period": p["exit_period"], "entry_channel": [lo, hi], "entry_date": str(ctx.today)}}

    def exit_signal(self, ctx, bars, ep, pos):
        lo_hi = ep.get("entry_channel")
        c = bars[-1].close
        held = len([b for b in bars if str(b.ts.date()) >= ep.get("entry_date", "9999")])
        if lo_hi and held <= 2 and lo_hi[0] <= c <= lo_hi[1]:
            return {"rule": "FALSE_BREAKOUT", "reason": f"Close {c:.1f} back inside the entry channel within two sessions"}
        h, l = donchian(bars, ep["exit_period"], len(bars) - 1)
        if ep["direction"] == "LONG" and l is not None and c < l:
            return {"rule": "CHANNEL_EXIT", "reason": f"Close {c:.1f} below the {ep['exit_period']}-session low {l:.1f}"}
        if ep["direction"] == "SHORT" and h is not None and c > h:
            return {"rule": "CHANNEL_EXIT", "reason": f"Close {c:.1f} above the {ep['exit_period']}-session high {h:.1f}"}
        return None


class SMACrossover(FuturesStrategy):
    """20 / 50 session simple moving averages on daily futures closes. Entry on a cross that has held for two
    closes, with the averages at least 0.25 ATR apart, in the direction of the 200-session trend, and not within
    five sessions of the last exit (whipsaw controls). Exits: reverse cross, 2.5-ATR stop."""
    sid = "sma_crossover"

    def signal(self, ctx, bars):
        p, cfg = self.params(ctx.cfg), ctx.cfg
        c = closes(bars)
        if len(c) < p["trend_filter"] + p["confirm_bars"] + 1:
            return None, [fact("SM0", f"History >= {p['trend_filter']} sessions", "signal", len(c), False)], None, None, {"why": "Not enough history"}
        f, s, t = sma_series(c, p["fast"]), sma_series(c, p["slow"]), sma(c, p["trend_filter"])
        a = atr(bars, 14)
        k = p["confirm_bars"]
        above = [f[-i] > s[-i] for i in range(1, k + 2)]
        crossed_up = all(above[:k]) and not above[k]
        crossed_dn = not any(above[:k]) and above[k]
        sep = abs(f[-1] - s[-1]) / a
        last_exit = ctx.store.last_close(self.sid)
        sessions_since = None
        if last_exit:
            sessions_since = len(ctx.ms.calendar.trading_days(last_exit.date() + timedelta(days=1), ctx.today))
        checks = [fact("SM1", f"Cross held for {k} closes", "signal", "up" if crossed_up else "down" if crossed_dn else "none", crossed_up or crossed_dn),
                  fact("SM2", f"Averages >= {p['min_separation_atr']} ATR apart", "signal", round(sep, 3), sep >= p["min_separation_atr"],
                       threshold=p["min_separation_atr"], comparator=">="),
                  fact("SM3", f"In the direction of the {p['trend_filter']}-session trend", "signal", f"close {c[-1]:.1f} vs SMA {t:.1f}",
                       (crossed_up and c[-1] > t) or (crossed_dn and c[-1] < t)),
                  fact("SM4", f"No exit in the last {p['cooldown_sessions']} sessions", "signal", sessions_since,
                       sessions_since is None or sessions_since >= p["cooldown_sessions"])]
        if not all(x.status == CheckStatus.PASS for x in checks):
            return None, checks, None, None, {"why": "No confirmed crossover"}
        d = "LONG" if crossed_up else "SHORT"
        stop = c[-1] - p["stop_atr"] * a if d == "LONG" else c[-1] + p["stop_atr"] * a
        return d, checks, stop, None, {"why": f"Confirmed {d.lower()} crossover", "exit": {"fast": p["fast"], "slow": p["slow"]}}

    def exit_signal(self, ctx, bars, ep, pos):
        c = closes(bars)
        f, s = sma(c, ep["fast"]), sma(c, ep["slow"])
        if ep["direction"] == "LONG" and f < s:
            return {"rule": "REVERSE_CROSS", "reason": "Fast average back below the slow average"}
        if ep["direction"] == "SHORT" and f > s:
            return {"rule": "REVERSE_CROSS", "reason": "Fast average back above the slow average"}
        return None


class RSIMeanReversion(FuturesStrategy):
    """Wilder RSI(14) on daily futures closes. An extreme alone is not a trade: LONG needs RSI below 30 that has
    turned up AND a close above the prior close AND price above the 200-session average; SHORT is the mirror.
    The regime engine already excludes strong trends. Exits: RSI back to 50, 5-session time stop, 2-ATR stop."""
    sid = "rsi_mean_reversion"

    def signal(self, ctx, bars):
        p = self.params(ctx.cfg)
        c = closes(bars)
        if len(c) < p["trend_filter"] + 2:
            return None, [fact("RS0", f"History >= {p['trend_filter']} sessions", "signal", len(c), False)], None, None, {"why": "Not enough history"}
        r = rsi_series(c, p["period"])
        t = sma(c, p["trend_filter"])
        a = atr(bars, 14)
        oversold_turn = r[-2] is not None and r[-2] < p["oversold"] and r[-1] > r[-2] and c[-1] > c[-2]
        overbought_turn = r[-2] is not None and r[-2] > p["overbought"] and r[-1] < r[-2] and c[-1] < c[-2]
        long_ok, short_ok = oversold_turn and c[-1] > t, overbought_turn and c[-1] < t
        checks = [fact("RS1", "RSI extreme on the prior close", "signal", None if r[-2] is None else round(r[-2], 1),
                       r[-2] is not None and (r[-2] < p["oversold"] or r[-2] > p["overbought"])),
                  fact("RS2", "RSI turning and price confirming", "signal", None if r[-1] is None else round(r[-1], 1), oversold_turn or overbought_turn),
                  fact("RS3", f"Trade with the {p['trend_filter']}-session trend", "signal", f"close {c[-1]:.1f} vs SMA {t:.1f}", long_ok or short_ok)]
        if not (long_ok or short_ok):
            return None, checks, None, None, {"why": "No confirmed RSI reversal"}
        d = "LONG" if long_ok else "SHORT"
        stop = c[-1] - p["stop_atr"] * a if d == "LONG" else c[-1] + p["stop_atr"] * a
        return d, checks, stop, None, {"why": f"RSI {d.lower()} reversal", "exit": {"exit_rsi": p["exit_rsi"], "period": p["period"],
                                                                                     "time_stop_sessions": p["time_stop_sessions"], "entry_date": str(ctx.today)}}

    def exit_signal(self, ctx, bars, ep, pos):
        r = rsi_series(closes(bars), ep["period"])[-1]
        if ep["direction"] == "LONG" and r is not None and r >= ep["exit_rsi"]:
            return {"rule": "RSI_EXIT", "reason": f"RSI {r:.1f} back to {ep['exit_rsi']}"}
        if ep["direction"] == "SHORT" and r is not None and r <= ep["exit_rsi"]:
            return {"rule": "RSI_EXIT", "reason": f"RSI {r:.1f} back to {ep['exit_rsi']}"}
        held = len(ctx.ms.calendar.trading_days(date.fromisoformat(ep["entry_date"]) + timedelta(days=1), ctx.today))
        if held >= ep["time_stop_sessions"]:
            return {"rule": "TIME_STOP", "reason": f"{held} sessions without reverting"}
        return None


class VolTargetMomentum(FuturesStrategy):
    """Momentum = return over 126 sessions skipping the latest 21. Position size targets 15% annualised volatility:
    lots = floor(target_vol / realised_vol(20) x capital x max_leverage / (price x multiplier)), then capped by the
    one-lot policy. If the target allows less than one lot the trade is not taken (volatility too high for the
    account). Exits: momentum sign flips, 3-ATR catastrophe stop; size is re-checked each evaluation."""
    sid = "vol_target_momentum"

    def signal(self, ctx, bars):
        p, cfg, fut = self.params(ctx.cfg), ctx.cfg, ctx.ms.future
        c = closes(bars)
        if len(c) < p["lookback"] + p["skip"] + 1:
            return None, [fact("VT0", "History >= lookback + skip", "signal", len(c), False)], None, None, {"why": "Not enough history"}
        mom = c[-1 - p["skip"]] / c[-1 - p["skip"] - p["lookback"]] - 1
        rv = realised_vol(c, p["vol_window"])
        a = atr(bars, 14)
        px = fut["last"] or fut["ask"]
        if not px:
            return None, [fact("VT2", "Live future price available", "data", None, None, "IBKR returned no last / ask")], \
                None, None, {"why": "No live future price"}
        mult = fut["multiplier"] if fut["multiplier"] > 1 else fut.get("lot_size")
        if not mult:
            return None, [fact("VT2", "Futures lot size from IBKR", "data", None, None)], None, None, {"why": "No lot size"}
        cap = ctx.budget_nlv
        target = None if (cap is None or not rv) else math.floor(p["target_vol"] / rv * cap * p["max_leverage"] / (px * mult))
        lots = None if target is None else min(target, cfg.value("capital.lots_per_position"))
        checks = [fact("VT1", "Momentum sign", "signal", round(mom, 4), mom != 0),
                  fact("VT2", "Realised volatility available", "signal", None if rv is None else round(rv, 4), rv is not None),
                  fact("VT3", "Volatility-target size >= 1 lot", "risk", target, None if target is None else target >= 1,
                       f"target lots = {p['target_vol']} / {rv if rv is None else round(rv, 3)} x capital / notional; capped at the one-lot policy",
                       threshold=1, comparator=">=")]
        if mom == 0 or target is None or target < 1:
            return None, checks, None, lots, {"why": "No momentum or size below one lot", "size_note": "Target exposure below one lot"}
        d = "LONG" if mom > 0 else "SHORT"
        stop = c[-1] - p["stop_atr"] * a if d == "LONG" else c[-1] + p["stop_atr"] * a
        return d, checks, stop, lots, {"why": f"{d.lower()} momentum {mom:+.1%}, size {lots} lot(s)", "target_lots": target,
                                       "realised_vol": rv, "exit": {"lookback": p["lookback"], "skip": p["skip"]}}

    def exit_signal(self, ctx, bars, ep, pos):
        c = closes(bars)
        mom = c[-1 - ep["skip"]] / c[-1 - ep["skip"] - ep["lookback"]] - 1
        if (ep["direction"] == "LONG" and mom < 0) or (ep["direction"] == "SHORT" and mom > 0):
            return {"rule": "MOMENTUM_FLIP", "reason": f"Momentum now {mom:+.1%}"}
        return None
