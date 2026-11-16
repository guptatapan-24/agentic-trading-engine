"""Engine wiring for the analyst's ``finflock_options`` exit gate and structure selector.

``finflock_options`` holds the decision logic exactly as delivered. This module
only translates between it and the engine:

* strategy parameters  -> ``ExitPolicyConfig`` / ``SelectorConfig``;
* attributed positions, state legs and IBKR quotes -> ``Position`` / ``MarketSnapshot``;
* the RPS observation and the live IBKR chain -> ``SelectorInputs``;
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

import math
from dataclasses import asdict, replace
from datetime import date, datetime, time

from .finflock_options import (
    DEFAULT_HOLIDAYS_2026, IST, ExitGate, ExitPolicyConfig, Leg, LegQuote, MarketSnapshot, NseCalendar, Position,
    PositionState, Right, SelectorConfig, SelectorInputs, Side, Structure, StructureSelector,
)


AUTO_KEY = "RPS_OPTIONS_AUTO_SELECTOR"
INTRADAY_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1h"}
# Definitions whose structure decision the two-sided selector makes.
SELECTOR_DEFINITIONS = {AUTO_KEY, "IRON_CONDOR", "PUT_CREDIT_SPREAD", "CALL_CREDIT_SPREAD"}
EXIT_PROFILES = ("FAVOURABLE", "MAX_EV")
STRUCTURE_BY_KEY = {
    "IRON_CONDOR": Structure.IRON_CONDOR,
    "PUT_CREDIT_SPREAD": Structure.PUT_CREDIT_SPREAD,
    "CALL_CREDIT_SPREAD": Structure.CALL_CREDIT_SPREAD,
}
ROLES = {
    (Right.PUT, Side.LONG): ("long_put", "BUY"), (Right.PUT, Side.SHORT): ("short_put", "SELL"),
    (Right.CALL, Side.SHORT): ("short_call", "SELL"), (Right.CALL, Side.LONG): ("long_call", "BUY"),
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


# --------------------------------------------------------------------------- selector

def selector_enabled(parameters, definition_key, timeframe) -> bool:
    return (
        str(parameters.get("structure_selector") or "TWO_SIDED").upper() == "TWO_SIDED"
        and definition_key in SELECTOR_DEFINITIONS
        and is_intraday(timeframe)
    )


def selector_config(parameters, *, lot_units):
    return replace(
        SelectorConfig(),
        rps_min=float(parameters.get("rps_threshold", 35.0)),
        iv_rv_min=float(parameters.get("selector_iv_rv_min", 1.25)),
        min_trading_days_to_expiry=float(parameters.get("selector_min_trading_days", 2.0)),
        max_trading_days_to_expiry=float(parameters.get("selector_max_trading_days", 7.0)),
        wing_width=float(parameters.get("selector_wing_width", 200.0)),
        max_breach_prob=float(parameters.get("selector_max_breach_prob", 0.30)),
        min_net_credit_per_lot=float(parameters.get("selector_min_net_credit_per_lot", 1000.0)),
        adx_range_max=float(parameters.get("selector_adx_range_max", 20.0)),
        lot_units=max(1, int(lot_units)),
    )


def choose_expiry(listed, bar_end, config, calendar):
    """The selector's own expiry rule, applied before the chain is fetched so
    only one expiry's chain is requested."""
    for expiry in sorted(set(listed)):
        days = calendar.trading_days_to_expiry(bar_end, expiry)
        if config.min_trading_days_to_expiry <= days <= config.max_trading_days_to_expiry:
            return expiry, days
    return None, None


def history_extras(features, session_date, spot, atr14, *, bias_scale_atr=1.25):
    """Inputs the RPS observation does not carry: 10-day realised vol and a
    directional bias in [-1, 1].

    Bias is the two-session move (spot minus the close two sessions back) in
    ATR units, scaled by the regime board's trend threshold (1.25 ATR), so
    +/-1 means "the board would call this a trend".
    """
    try:
        history = features[features.index.date < session_date]
        closes = history["close"].astype(float)
    except (KeyError, AttributeError, TypeError):
        return {"hv10": None, "directional_bias": 0.0, "two_session_move_atr": None}
    hv10 = None
    if len(closes) >= 11:
        returns = [math.log(b / a) for a, b in zip(closes.iloc[-11:-1], closes.iloc[-10:]) if a > 0 and b > 0]
        if len(returns) >= 10:
            mean = sum(returns) / len(returns)
            variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
            hv10 = math.sqrt(variance) * math.sqrt(252)
    move = None
    bias = 0.0
    if len(closes) >= 2 and atr14:
        move = (float(spot) - float(closes.iloc[-2])) / float(atr14)
        bias = max(-1.0, min(1.0, move / float(bias_scale_atr)))
    return {"hv10": hv10, "directional_bias": bias, "two_session_move_atr": move}


def atm_iv(chain_rows, spot):
    """Average IV of the call and put at the strike nearest spot (decimal)."""
    rows = [row for row in chain_rows if row.get("iv") not in (None, "")]
    if not rows:
        return None
    nearest = min(rows, key=lambda row: abs(float(row["strike"]) - float(spot)))["strike"]
    values = [float(row["iv"]) for row in rows if row["strike"] == nearest and float(row["iv"]) > 0]
    if not values:
        return None
    value = sum(values) / len(values)
    return value / 100.0 if value > 3 else value


def selector_inputs(*, bar_end, spot, observation, extras, expiry, chain_rows, quote_time):
    support, resistance = float(observation["atr_support"]), float(observation["atr_resistance"])
    book = {}
    for row in chain_rows:
        if row.get("bid") is None or row.get("ask") is None:
            continue
        book[(float(row["strike"]), str(row["right"]))] = LegQuote(float(row["bid"]), float(row["ask"]), quote_time)
    adx = observation.get("adx14")
    iv = atm_iv(chain_rows, spot) or observation.get("atm_iv")
    return SelectorInputs(
        ts=bar_end, spot=float(spot),
        prior_close=(support + resistance) / 2.0,
        prior_close_date=date.fromisoformat(str(observation["feature_cutoff"])[:10]),
        atr14=float(observation["atr14_daily"]),
        # A missing ADX must not look like a ranging market.
        adx=float(adx) if adx is not None else 99.0,
        directional_bias=float(extras.get("directional_bias") or 0.0),
        rps_score=float(observation["rps_base"]),
        iv_atm=float(iv) if iv else 0.0,
        available_expiries=[expiry],
        chain={expiry: book},
        oi_put_wall=float(observation["oi_support"]) if observation.get("oi_support") is not None else None,
        oi_call_wall=float(observation["oi_resistance"]) if observation.get("oi_resistance") is not None else None,
        realised_vol_10d=extras.get("hv10"),
        iv_score=None,
        has_open_position=False,
    )


def select_for_definition(selector: StructureSelector, inputs: SelectorInputs, definition_key):
    """The analyst's selector, with a fixed structure for fixed definitions.

    The auto selector routes freely. An Iron Condor / Put / Call Credit Spread
    definition can only open its own structure, so routing is steered to it with
    the selector's own code (both sides must pass for a condor) and anything
    else becomes NO_TRADE with the reason.
    """
    if definition_key == AUTO_KEY:
        return selector.select(inputs)
    target = STRUCTURE_BY_KEY[definition_key]
    steered_inputs = {
        Structure.IRON_CONDOR: replace(inputs, adx=0.0),
        Structure.PUT_CREDIT_SPREAD: replace(inputs, directional_bias=1.0),
        Structure.CALL_CREDIT_SPREAD: replace(inputs, directional_bias=-1.0),
    }[target]
    steered = StructureSelector(
        replace(selector.cfg, allow_iron_condor=target == Structure.IRON_CONDOR), selector.cal,
    ).select(steered_inputs)
    route = (f"route: {target.value} (fixed by the strategy definition; "
             f"ADX {inputs.adx:.1f}, bias {inputs.directional_bias:+.2f})")
    reasons = tuple(route if line.startswith("route:") else line for line in steered.reasons)
    if steered.structure == Structure.NO_TRADE:
        return replace(steered, reasons=reasons)
    if steered.structure != target:
        return replace(
            steered, structure=Structure.NO_TRADE, legs=(), est_credit=0.0, max_loss=0.0,
            reasons=reasons[:-1] + (f"{target.value} needs its own side(s) to pass; only "
                                    f"{steered.structure.value} did",),
        )
    return replace(steered, reasons=reasons)


def legs_from_choice(choice, chain_rows, expiry):
    """Map the chosen strikes onto live chain rows, in the template's leg shape."""
    by_key = {(float(row["strike"]), str(row["right"])): row for row in chain_rows}
    legs = []
    for spec in choice.legs:
        row = by_key.get((float(spec.strike), spec.right.value))
        if row is None:
            return []
        role, side = ROLES[(spec.right, spec.side)]
        legs.append({**row, "role": role, "side": side, "ratio": 1, "expiration": expiry, "expiry_group": "main"})
    return legs


def choice_evidence(choice, *, inputs, extras, config):
    """Selection evidence in the shape the ledger already reads."""
    eligible = choice.structure != Structure.NO_TRADE
    return {
        "model": "finflock-structure-selector-1.0.0",
        "reason": choice.ledger_text(),
        "reasons": list(choice.reasons),
        "structure": choice.structure.value,
        "expiry": choice.expiry.isoformat() if choice.expiry else None,
        "est_credit": choice.est_credit, "max_loss": choice.max_loss,
        "breach_prob_put": choice.breach_prob_put, "breach_prob_call": choice.breach_prob_call,
        "inputs": {
            "spot": inputs.spot, "prior_close": round(inputs.prior_close, 2),
            "prior_close_date": inputs.prior_close_date.isoformat(), "atr14": inputs.atr14,
            "adx": inputs.adx, "directional_bias": round(inputs.directional_bias, 4),
            "two_session_move_atr": extras.get("two_session_move_atr"),
            "rps": inputs.rps_score, "iv_atm": inputs.iv_atm, "realised_vol_10d": inputs.realised_vol_10d,
            "oi_put_wall": inputs.oi_put_wall, "oi_call_wall": inputs.oi_call_wall,
        },
        "config": {key: (value.isoformat() if isinstance(value, time) else value)
                   for key, value in asdict(config).items()},
        "rankings": [{
            "strategy_key": choice.structure.value, "eligible": eligible,
            "rejection_reason": None if eligible else choice.reasons[-1],
        }],
    }
