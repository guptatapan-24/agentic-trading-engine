"""Engine wiring for the analyst's ``finflock_options`` exit gate.

Entry is not decided here: the analyst sent only the exit gates (confirmed
17 Nov 2026), so every strategy enters through the engine's ranked-template
path in ``option_execution``.

``finflock_options`` holds the decision logic exactly as delivered. This module
only translates between it and the engine:

* strategy parameters  -> ``ExitPolicyConfig``;
* attributed positions, state legs and IBKR quotes -> ``Position`` / ``MarketSnapshot``;
* ``PositionState`` <-> ``state_data`` (idempotent when a bar is re-evaluated);
* decisions -> JSON for the run snapshot and the ledger.

Engine adaptations (each one is listed in hard_exits.md, section 4):

1. Quote age. Quotes reach the gate only after the engine's own freshness
   filter (30 s live, 930 s on a delayed PAPER session). The gate's 60 s age
   check is kept for live sessions; on a delayed session it uses the engine's
   delayed allowance, otherwise every PAPER bar would be "stale".
2. Abandoning worthless verticals at the time exit is OFF by default
   (``exit_abandon_worthless``): the engine has no expiry settlement, so a leg
   left to expire would stay "held" forever and block the strategy.
3. The gate's limit prices are recorded for audit; orders go through the
   portfolio's order policy, because the order path has no reprice loop for an
   unfilled limit order.
4. ATR(14) for the stale-quote emergency exit is the value frozen at entry, so
   the exit path never depends on the remote feature database.
"""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, time

from .finflock_options import (
    DEFAULT_HOLIDAYS_2026, IST, ExitGate, ExitPolicyConfig, Leg, LegQuote, MarketSnapshot, NseCalendar, Position,
    PositionState, Right, Side, Structure,
)


AUTO_KEY = "RPS_OPTIONS_AUTO_SELECTOR"
INTRADAY_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1h"}
EXIT_PROFILES = ("FAVOURABLE", "MAX_EV")
STRUCTURE_BY_KEY = {
    "IRON_CONDOR": Structure.IRON_CONDOR,
    "PUT_CREDIT_SPREAD": Structure.PUT_CREDIT_SPREAD,
    "CALL_CREDIT_SPREAD": Structure.CALL_CREDIT_SPREAD,
    "DELTA_PUT_CREDIT_SPREAD": Structure.PUT_CREDIT_SPREAD,
}


def boolean(value):
    return value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}


def clock(value, default):
    hour, _, minute = str(value or default).partition(":")
    return time(int(hour), int(minute or 0))


def is_intraday(timeframe) -> bool:
    """The gate is built for completed intraday bars. A daily bar is evaluated
    once, after the 15:30 close, which the gate ignores by design, so daily
    strategies keep the previous lifecycle."""
    return str(timeframe) in INTRADAY_TIMEFRAMES


def nse_calendar():
    """Holidays from settings (NSE_TRADING_HOLIDAYS, ISO dates), plus the two the
    analyst verified. Expiry dates themselves always come from the contract."""
    from django.conf import settings

    extra = set()
    for raw in getattr(settings, "NSE_TRADING_HOLIDAYS", []) or []:
        try:
            extra.add(date.fromisoformat(str(raw).strip()))
        except ValueError:
            continue
    return NseCalendar(holidays=set(DEFAULT_HOLIDAYS_2026) | extra)


# --------------------------------------------------------------------------- exit gate

def exit_gate_enabled(parameters, timeframe) -> bool:
    return boolean(parameters.get("exit_gate_enabled", True)) and is_intraday(timeframe)


def exit_profile(parameters, definition_key) -> str:
    """The analyst's recommendation is the default: max-EV for the auto selector
    (strategy A), favourable early exits for everything else (strategy B)."""
    raw = str(parameters.get("exit_profile") or "").upper()
    if raw in EXIT_PROFILES:
        return raw
    return "MAX_EV" if definition_key == AUTO_KEY else "FAVOURABLE"


def exit_config(parameters, definition_key, *, lot_units, delayed_quotes=False, delayed_max_age=None):
    profile = exit_profile(parameters, definition_key)
    base = ExitPolicyConfig.max_expected_value() if profile == "MAX_EV" else ExitPolicyConfig.favourable_early_exit()
    values = {
        "stop_loss_fraction_of_max_loss": float(parameters.get("exit_stop_loss_fraction", 0.50)),
        "giveback_drop": float(parameters.get("exit_giveback_drop", 0.35)),
        "min_locked_profit_per_lot": float(parameters.get("exit_min_locked_profit_per_lot", 250.0)),
        "expiry_eve_window_start": clock(parameters.get("exit_expiry_eve_window_start"), "14:30"),
        "expiry_day_exit_time": clock(parameters.get("exit_expiry_day_time"), "14:45"),
        "fee_per_fill": float(parameters.get("exit_fee_per_fill", 36.0)),
        "lot_units": max(1, int(lot_units)),
    }
    if profile == "FAVOURABLE":
        values.update({
            "profit_lock_capture": float(parameters.get("exit_profit_lock_capture", 0.90)),
            "expiry_eve_lock_capture": float(parameters.get("exit_expiry_eve_lock_capture", 0.80)),
            "giveback_arm_capture": float(parameters.get("exit_giveback_arm_capture", 0.70)),
        })
    if not boolean(parameters.get("exit_abandon_worthless", False)):
        values["abandon_max_premium"] = 0.0   # a mid can never be below 0: nothing is abandoned
    if delayed_quotes and delayed_max_age:
        values["max_quote_age_seconds"] = float(delayed_max_age)
    return profile, replace(base, **values)


def build_position(*, state_legs, held, expiry, opened_at, structure_key, position_id):
    """The gate's Position from the recorded legs and the attributed positions.

    `held` maps instrument id -> (quantity, average_cost). Returns None when the
    structure is not one the gate understands (a defined-risk credit structure
    of complete verticals in one expiry), so the caller falls back.
    """
    legs = []
    for leg in state_legs:
        instrument_id = int(leg["instrument_id"])
        if instrument_id not in held:
            return None
        quantity, average_cost = held[instrument_id]
        multiplier = float(leg.get("multiplier") or 1)
        units = int(round(abs(float(quantity)) * multiplier))
        if units <= 0:
            return None
        legs.append(Leg(
            symbol=str(leg.get("conid") or instrument_id), strike=float(leg["strike"]),
            right=Right(leg["right"]), side=Side.LONG if float(quantity) > 0 else Side.SHORT,
            qty=units, entry_price=float(average_cost),
        ))
    if not legs or len({leg.qty for leg in legs}) != 1:
        return None
    if len({str(leg.get("expiration")) for leg in state_legs}) != 1:
        return None
    for right in (Right.PUT, Right.CALL):
        sides = sorted(leg.side.value for leg in legs if leg.right == right)
        if sides not in ([], ["LONG", "SHORT"]):
            return None
    position = Position(
        position_id=str(position_id), structure=STRUCTURE_BY_KEY.get(structure_key, Structure.IRON_CONDOR),
        legs=tuple(legs), expiry=expiry, entry_time=opened_at,
    )
    try:
        if position.entry_credit <= 0 or position.max_loss <= 0:
            return None
    except ValueError:
        return None
    return position


def build_snapshot(*, bar_end, spot, quotes, atr14):
    """`quotes` maps leg symbol -> engine quote dict with bid, ask and observed_at."""
    leg_quotes = {}
    for symbol, quote in quotes.items():
        if quote.get("bid") is None or quote.get("ask") is None:
            continue
        stamp = quote.get("observed_at") or bar_end
        leg_quotes[symbol] = LegQuote(float(quote["bid"]), float(quote["ask"]), stamp)
    return MarketSnapshot(ts=bar_end, spot=float(spot), quotes=leg_quotes,
                          atr14=float(atr14) if atr14 not in (None, "") else None)


def evaluate_exit(gate: ExitGate, position, snapshot, saved):
    """Run the gate once for this bar, idempotently.

    The gate mutates its state (peak capture, recent spots). A retried
    evaluation of the same bar starts from the state as it was before that bar,
    so a retry can never double-count a bar or fake a frozen feed.
    """
    saved = saved or {}
    bar_key = snapshot.ts.isoformat()
    start = saved.get("before") if saved.get("bar") == bar_key else saved.get("after")
    state = PositionState.from_dict(start)
    before = state.to_dict()
    decision = gate.evaluate(position, snapshot, state)
    return decision, {"bar": bar_key, "before": before, "after": state.to_dict()}


def decision_payload(decision, *, profile, stop_level):
    return {
        "action": decision.action.value,
        "reason": decision.reason.value,
        "detail": decision.detail,
        "ledger_text": decision.ledger_text(),
        "alert": decision.alert,
        "metrics": dict(decision.metrics),
        "orders": [asdict(order) for order in decision.orders],
        "abandoned_legs": list(decision.abandoned_legs),
        "profile": profile,
        "stop_cost_to_close": stop_level,
    }


def fallback_time_exit_due(*, bar_end, expiry, parameters) -> bool:
    """Used only when the gate cannot be built at all (legs do not match the
    recorded structure): the position must still not ride into expiry."""
    local = bar_end.astimezone(IST)
    exit_time = clock(parameters.get("exit_expiry_day_time"), "14:45")
    return local.date() > expiry or (local.date() == expiry and local.time() >= exit_time)
