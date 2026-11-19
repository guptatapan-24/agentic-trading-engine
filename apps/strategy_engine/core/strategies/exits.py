"""Position-management rules shared by option strategies (reference section 11b), with the desk's decisions applied.

Credit structures (put / call credit spread, iron condor, iron butterfly, delta put spread, cash-secured put and the
RPS selector's credit picks) exit through the terminal's EXISTING exit gate (`finflock_options.ExitGate`, the same
numbers the live engine uses: hard stop at 50% of max loss, expiry-day exit at 14:45, profit locks / giveback for the
FAVOURABLE profile, stale-quote deferral with the 0.5 x ATR emergency exit). Desk decision 2026-11-19: the analysts'
2x-credit loss limit, 60% target and 15:00-before-expiry time exit are NOT used for credit structures, and the regime
thesis-break is recorded as information only for them.

Debit structures (calendar, straddle) and futures keep the analysts' rules (desk decision 2026-11-19).

Fixes (QUANT_CHANGES.md): B1 thesis break uses the underlying strategy of a selector pick; Q15 a due time exit with
stale quotes is reported every tick instead of being silently skipped; Q19 time-based exits use the current IST time.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Optional

from ..calendar import _hhmm, now_ist
from .base import STRATEGY_MATRIX, regime_fit


def _now(ctx):
    """Q19: wall-clock IST for time-based exits (the market snapshot may be up to one cycle old)."""
    return getattr(ctx, "now", None) or now_ist()


def _expiry_exit_due(ctx, expiry, sessions_before=0) -> Optional[str]:
    """Capital plan: expiring positions closed by 15:00 the session before expiry; never held into expiry day.
    Used for debit and futures positions (analyst rules)."""
    if expiry is None:
        return None
    exp = expiry if isinstance(expiry, date) else date.fromisoformat(str(expiry)[:10])
    cal, now = ctx.ms.calendar, _now(ctx)
    if now.date() >= exp:
        return "Expiry day reached"
    prev = cal.previous_session(exp)
    cutoff = _hhmm(ctx.cfg.value("capital.close_expiring_by"))
    if sessions_before:
        remaining = len(cal.trading_days(now.date() + timedelta(days=1), exp))
        if remaining <= sessions_before:
            return f"{remaining} sessions left (exit {sessions_before} sessions before expiry)"
    if prev and now.date() == prev and now.time() >= cutoff:
        return f"Session before expiry, after {ctx.cfg.value('capital.close_expiring_by')}"
    return None


def thesis_strategy(pos) -> str:
    """B1: a selector position is judged on the structure it actually holds, not on the selector's own matrix row."""
    detail = pos.get("detail")
    d = json.loads(detail) if isinstance(detail, str) and detail else (detail or {})
    return d.get("source_strategy") or pos["strategy"]


def _regime_invalidation(pos, ctx) -> Optional[str]:
    reg = ctx.regime
    if reg.get("observed") == "UNCERTAIN" and reg.get("data_uncertain"):
        return None                                     # never act on a regime we cannot observe
    sid = thesis_strategy(pos)
    fit = regime_fit(sid, reg["confirmed"])
    if fit["fit"] == "UNSUITABLE" and reg["confirmed"] != "UNCERTAIN":
        return f"Confirmed regime {reg['confirmed']} invalidates the {STRATEGY_MATRIX[sid]['name']} thesis"
    return None


def manage_credit_position(pos, ctx, marks):
    """Existing-engine exit gate (desk decision). The gate runs once per completed 5-minute bar, like the live engine;
    60-second monitor ticks only resend exits already decided. The adapter persists the gate state per position."""
    if ctx.exit_gate is None:
        return {"rule": "NO_EXIT_GATE", "reason": "Existing exit gate not available in this context", "alert": True,
                "hold": True}
    return ctx.exit_gate.evaluate(pos, ctx, marks, thesis_break=_regime_invalidation(pos, ctx))


def manage_debit_position(pos, ctx, marks):
    ep = json.loads(pos["exit_plan"]) if isinstance(pos["exit_plan"], str) else pos["exit_plan"]
    debit = -pos["entry_net"]
    if not marks.get("fresh"):
        # Q15: no price-based decision on stale quotes, but a due time exit is never silently skipped.
        t = _expiry_exit_due(ctx, ep.get("expiry"), ep.get("exit_sessions_before_expiry", 0))
        if t:
            return {"rule": "TIME_EXIT", "reason": t + " - no fresh quotes, exit cannot be priced", "stale": True}
        return None
    value = marks["close_value"]                        # per unit, sell at bid / buy back shorts at ask
    if ep.get("profit_target_pct_debit") and value >= debit * (1 + ep["profit_target_pct_debit"]):
        return {"rule": "PROFIT_TARGET", "reason": f"Value {value:.2f} >= debit {debit:.2f} x {1 + ep['profit_target_pct_debit']:.2f}"}
    if ep.get("loss_limit_pct_debit") and value <= debit * (1 - ep["loss_limit_pct_debit"]):
        return {"rule": "LOSS_LIMIT", "reason": f"Value {value:.2f} <= debit {debit:.2f} x {1 - ep['loss_limit_pct_debit']:.2f}"}
    t = _expiry_exit_due(ctx, ep.get("expiry"), ep.get("exit_sessions_before_expiry", 0))
    if t:
        return {"rule": "TIME_EXIT", "reason": t}
    inv = _regime_invalidation(pos, ctx)
    if inv:
        return {"rule": "THESIS_BREAK", "reason": inv}
    return None
