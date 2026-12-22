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

The band-break exit and the profit target of the ``BAND`` profile (ATR band plan, phase 4) and the mark check (phase 6) are
added by ``evaluate_exit_with_band``, around the analyst's gate. The vendored gate is not edited; its reason codes stay as
they are and the new ones live in ``BandExitReason``.

The condor profit lock (analyst, "Nifty iron condor: what went wrong with the exits", 22 Dec 2026) is the same kind of
step, for iron condors on every timeframe (``condor_lock_applies``): arms at 50% of the credit captured at tradable
prices, exits when capture falls 20 points below its best. Code ``CONDOR_PROFIT_LOCK``, state in ``saved["condor_lock"]``.

The iron guard (analyst, 22 Dec 2026: spot guard on the short strikes, credit loss limit, profit target, profit lock,
pre-expiry carry; ``iron_guard``) is added the same way, for iron butterflies and condors on 1-minute bars
(``iron_guard_applies``). Its codes live in ``GuardExitReason`` and its state in ``saved["guard"]``; with it off the
decision and the saved state are exactly what they were.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, replace
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum

from . import band_engine, iron_guard
from .finflock_options import (
    DEFAULT_HOLIDAYS_2026, IST, ExitAction, ExitDecision, ExitGate, ExitPolicyConfig, ExitReason, Leg, LegQuote,
    MarketSnapshot, NseCalendar, Position, PositionState, Right, Side, Structure,
)


log = logging.getLogger(__name__)

AUTO_KEY = "RPS_OPTIONS_AUTO_SELECTOR"
INTRADAY_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1h"}
EXIT_PROFILES = ("FAVOURABLE", "MAX_EV", "BAND")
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
    """Holidays from the one shared list (NSE_TRADING_HOLIDAYS). Expiry dates themselves always come from the contract."""
    from config import nse_holidays

    return NseCalendar(holidays=nse_holidays.configured())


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
    # BAND: the stop and the expiry-day time exit of the max-EV config, no favourable exits. Its profit target and its
    # band-break exit are added around the gate by `evaluate_exit_with_band`.
    base = (ExitPolicyConfig.max_expected_value() if profile in {"MAX_EV", "BAND"}
            else ExitPolicyConfig.favourable_early_exit())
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


# ------------------------------------------------------------------------------------- band-break exit and target
class BandExitReason(str, Enum):
    """Reason codes added by the band wrapper. The vendored `ExitReason` is not extended.

    `PROFIT_TARGET_<n>` carries the configured capture as a whole number, so any `n` is a valid code.
    """

    BAND_BREAK_DOWN = "BAND_BREAK_DOWN"
    BAND_BREAK_UP = "BAND_BREAK_UP"
    PROFIT_TARGET_70 = "PROFIT_TARGET_70"
    MARKS_INVALID = "MARKS_INVALID"    # a deferral, not an exit: the P&L-based exit waits for marks that can be trusted

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str) and re.fullmatch(r"PROFIT_TARGET_\d{1,3}", value):
            member = str.__new__(cls, value)
            member._name_, member._value_ = value, value
            return cls._value2member_map_.setdefault(value, member)
        return None


# What the band wrapper leaves exactly as the gate decided: no trading session, the expiry-day time exit and the
# stale-quote emergency exit (spot already far beyond a short strike).
_KEPT_AS_DECIDED = frozenset({
    ExitReason.OUTSIDE_SESSION, ExitReason.CLOSING_PRINT_IGNORED, ExitReason.EXPIRY_TIME_EXIT,
    ExitReason.STALE_QUOTES_EMERGENCY_EXIT,
})
BAND_CHECK_MINUTES = (0, 15, 30, 45)


def _number(parameters, key, default):
    value = (parameters or {}).get(key)
    return default if value in (None, "") else float(value)


def is_15_minute_close(bar_end) -> bool:
    """A bar whose IST end minute is 0, 15, 30 or 45 closes a 15-minute bar (so does every 15m, 30m and 1h bar)."""
    return bar_end.astimezone(IST).minute in BAND_CHECK_MINUTES


def band_triggers(position, entry_band, buffer_atr):
    """(lower, upper) trigger prices, as `band_engine.ExitGate` has them: the band edge beyond the buffer, but never
    farther out than the short strike. A side the structure did not sell (a credit spread has one) has no trigger."""
    shorts = position.short_strikes()
    buffer = buffer_atr * entry_band.atr14
    lower = max(entry_band.sup - buffer, shorts[Right.PUT]) if Right.PUT in shorts else None
    upper = min(entry_band.res + buffer, shorts[Right.CALL]) if Right.CALL in shorts else None
    return lower, upper, buffer


def check_marks(gate: ExitGate, position, snapshot):
    """(valid, issues) for the marks the gate has just used, by `band_engine.validate_marks`.

    The cost to close is the mid of every leg. The structure is invalid when that cost is outside [0, width], when the
    unrealised P&L it implies is outside [-max loss, +credit] (in rupees, one rupee of slack), or when a leg's book is
    stale or wide. The age limit is the gate's own, not the module's 60 s: on a delayed PAPER session the engine's
    allowance (930 s) applies, or every bar would be invalid.
    """
    legs, missing = [], []
    for leg in position.legs:
        quote = snapshot.quotes.get(leg.symbol)
        if quote is None:
            missing.append(leg.symbol)
            continue
        legs.append(band_engine.LegQuote(leg.symbol, leg.sign, quote.bid, quote.ask, quote.ts))
    if missing:
        return False, [f"MISSING {symbol}" for symbol in missing]
    config = replace(band_engine.DEFAULT_CONFIG, max_quote_age_s=gate.cfg.max_quote_age_seconds)
    return band_engine.validate_marks(
        position.entry_credit, position.width, position.units, band_engine.cost_to_close_mid(legs), legs,
        snapshot.ts, config,
    )


_exec_fee_model = None


def _fee_model():
    """The broker's own charges, dated (STT changed on 1 Apr 2026). Built once; it is the Options Lab's calculator."""
    global _exec_fee_model
    if _exec_fee_model is None:
        from apps.backtest.replay.charges import DatedCharges

        _exec_fee_model = DatedCharges()
    return _exec_fee_model


def exec_locked_profit_rs(position, snapshot, metrics):
    """What closing now would book in rupees, on the price basis the exit really trades at (phase 7).

    The vendored `locked_profit_after_close_rs` values the close at mid and takes off a flat Rs 36 and half a point per
    leg. This one buys the shorts at the ask and sells the longs at the bid, and takes off the charges the broker would
    levy on each of those four orders (brokerage, STT on the sold legs, exchange fee, GST, stamp; the day's rates).
    Entry charges are already paid and are not counted, as in the vendored figure. Reporting only: nothing decides on
    it. `None` when the gate had no fresh quotes (no `cost_to_close_exec`) or the charges cannot be computed.
    """
    if (metrics or {}).get("cost_to_close_exec") is None:
        return None
    try:
        model, day, fees, cost = _fee_model(), snapshot.ts.astimezone(IST).date(), Decimal(0), 0.0
        for leg in position.legs:
            quote = snapshot.quotes[leg.symbol]
            buy_back = leg.sign < 0
            price = quote.ask if buy_back else quote.bid
            cost += price if buy_back else -price
            fees += model.option_fill(day, "BUY" if buy_back else "SELL", Decimal(str(price)),
                                      Decimal(position.units))["total"]
        return round((position.entry_credit - cost) * position.units - float(fees), 2)
    except Exception:   # a reporting figure must never touch an exit
        log.warning("locked_profit_exec_rs unavailable", exc_info=True)
        return None


# ------------------------------------------------------------------------------------------------- iron guard
class GuardExitReason(str, Enum):
    """Reason codes of the iron guard (`iron_guard`). The vendored `ExitReason` is not extended."""

    LOSS_LIMIT = iron_guard.LOSS_LIMIT
    SPOT_GUARD = iron_guard.SPOT_GUARD
    PROFIT_TARGET = iron_guard.PROFIT_TARGET
    PROFIT_LOCK = iron_guard.PROFIT_LOCK
    PRE_EXPIRY_CARRY = iron_guard.PRE_EXPIRY_CARRY


class CondorLockReason(str, Enum):
    """Reason code of the condor profit lock (`iron_guard.condor_profit_lock`)."""

    CONDOR_PROFIT_LOCK = iron_guard.CONDOR_PROFIT_LOCK


def condor_lock_applies(parameters, position) -> bool:
    """On (`condor_profit_lock_enabled`, default true) for an iron condor only: a short put strike below the short call
    strike, both wings held. An iron butterfly (one short strike), a credit spread or anything else is never locked."""
    if position is None or not boolean((parameters or {}).get("condor_profit_lock_enabled", True)):
        return False
    shorts = position.short_strikes()
    if Right.PUT not in shorts or Right.CALL not in shorts or not shorts[Right.PUT] < shorts[Right.CALL]:
        return False
    return len(position.legs) == 4


def exec_capture_pct(metrics):
    """Capture in percent of the credit at tradable prices (shorts at the ask, wings at the bid), from the gate's own
    `cost_to_close_exec`. None when the gate had no fresh quotes this bar."""
    cost, credit = (metrics or {}).get("cost_to_close_exec"), (metrics or {}).get("entry_credit")
    if cost is None or not credit:
        return None
    return (float(credit) - float(cost)) / float(credit) * 100.0


def _run_condor_lock(snapshot, decision, prior, *, parameters):
    """One bar of the condor profit lock, idempotent like `evaluate_exit`."""
    prior = prior if isinstance(prior, dict) else {}
    bar_key = snapshot.ts.isoformat()
    state = iron_guard.CondorLockState.from_dict(prior.get("before") if prior.get("bar") == bar_key else prior.get("after"))
    before = state.to_dict()
    verdict = iron_guard.condor_profit_lock(
        now=snapshot.ts.astimezone(IST), capture_pct=exec_capture_pct(decision.metrics), state=state,
        cfg=iron_guard.CondorLockConfig.from_parameters(parameters),
    )
    return verdict, {"bar": bar_key, "before": before, "after": state.to_dict()}


IRON_GUARD_MODES = ("AUTO", "ON", "OFF")
IRON_GUARD_AUTO_TIMEFRAMES = frozenset({"1m"})


def iron_guard_mode(parameters) -> str:
    raw = str((parameters or {}).get("iron_guard_mode") or "AUTO").strip().upper()
    return raw if raw in IRON_GUARD_MODES else "AUTO"


def iron_guard_applies(parameters, timeframe, position) -> bool:
    """AUTO (the default): on for 1-minute strategies only, so 5-minute and slower strategies keep exactly today's exits.
    ON / OFF force it. Only a two-sided structure (a short put and a short call: iron butterfly, iron condor) is guarded;
    a one-sided credit spread never is."""
    mode = iron_guard_mode(parameters)
    if mode == "OFF" or position is None:
        return False
    shorts = position.short_strikes()
    if Right.PUT not in shorts or Right.CALL not in shorts:
        return False
    return mode == "ON" or str(timeframe) in IRON_GUARD_AUTO_TIMEFRAMES


def atr_from_band_id(band_id, session_date):
    """Today's ATR14 from a session band id (`YYYYMMDD:prior_close:atr14`), or None when the id is not today's."""
    try:
        day, _, atr = str(band_id).split(":")
        if datetime.strptime(day, "%Y%m%d").date() != session_date:
            return None
        value = float(atr)
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _run_iron_guard(gate: ExitGate, position, snapshot, decision, prior, *, atr_today, parameters):
    """One bar of the iron guard, idempotent like `evaluate_exit`: a retried bar starts from the state before it."""
    prior = prior if isinstance(prior, dict) else {}
    bar_key = snapshot.ts.isoformat()
    state = iron_guard.GuardState.from_dict(prior.get("before") if prior.get("bar") == bar_key else prior.get("after"))
    before = state.to_dict()
    if atr_today:
        atr, source = float(atr_today), "TODAY"
    elif snapshot.atr14:
        atr, source = float(snapshot.atr14), "ENTRY"
    else:
        atr, source = None, "NONE"
    shorts = position.short_strikes()
    verdict = iron_guard.evaluate(
        now=snapshot.ts.astimezone(IST), spot=float(snapshot.spot), capture=decision.metrics.get("capture"),
        short_put=shorts[Right.PUT], short_call=shorts[Right.CALL], credit=position.entry_credit, atr=atr,
        atr_source=source, expiry=position.expiry, next_trading_day=gate.cal.next_trading_day, state=state,
        cfg=iron_guard.GuardConfig.from_parameters(parameters),
    )
    return verdict, {"bar": bar_key, "before": before, "after": state.to_dict()}


def evaluate_exit_with_band(gate: ExitGate, position, snapshot, saved, *, entry_band, bar_close, bar_end, parameters,
                            timeframe=None, atr_today=None):
    """The analyst's gate, plus the band-break exit and the `BAND` profile's profit target.

    The gate always runs first (`evaluate_exit`), so its state moves exactly as it does today. Then, in the reference
    order (data guard unless broken, time exit, band break, stop, target):

    * a session hold, the expiry-day time exit and the stale-quote emergency exit are returned as the gate decided;
    * with `band_exit_enabled` and a known entry band, a 15-minute close beyond a trigger exits protectively, whatever the
      gate decided (a deferral on stale quotes, the hard stop, a favourable exit);
    * with the `BAND` profile, a plain hold at or past `band_profit_target_capture` exits at the target.

    With `band_marks_validation` (phase 6) a P&L-based exit (the hard stop, a favourable exit, the profit target) on marks
    that fail `check_marks` becomes a DEFER with reason `MARKS_INVALID` and an alert, unless the band is broken (above) or
    it is a time exit or the emergency exit (returned first). A hold stays a hold; it carries `marks_valid` in its metrics.

    The iron guard (`iron_guard_applies`: iron butterflies and condors on 1-minute bars) runs after the band break. Its
    spot rules (SPOT_GUARD, PRE_EXPIRY_CARRY) exit on a hold or a stale-quote deferral and skip the marks check, like the
    band break; its P&L rules (LOSS_LIMIT, PROFIT_TARGET, PROFIT_LOCK) turn only a plain hold into an exit and go through
    the marks check. An exit the gate already decided is kept. A hold's text gets the guard line appended.
    The condor profit lock (`condor_lock_applies`: iron condors, any timeframe) runs next: it turns only a plain hold into
    a normal exit (`CONDOR_PROFIT_LOCK`) and goes through the marks check; a bar without fresh quotes is skipped.
    `timeframe` is the strategy's bar timeframe; `atr_today` is today's ATR14 (the session band's), None if unknown.

    With the switches off and a profile other than `BAND` the decision returned is the gate's own, untouched.
    Returns (decision, saved) like `evaluate_exit`. `entry_band` is the band the trade was opened in (frozen at entry).
    """
    decision, state = evaluate_exit(gate, position, snapshot, saved)
    locked_exec = exec_locked_profit_rs(position, snapshot, decision.metrics)
    if locked_exec is not None:
        decision = replace(decision, metrics={**decision.metrics, "locked_profit_exec_rs": locked_exec})
    parameters = parameters or {}
    guard_on = iron_guard_applies(parameters, timeframe, position)
    if guard_on:   # carried unchanged through bars the guard does not run on (outside the session)
        state = {**state, "guard": (saved or {}).get("guard")}
    lock_on = condor_lock_applies(parameters, position)
    if lock_on:    # likewise for the condor profit lock
        state = {**state, "condor_lock": (saved or {}).get("condor_lock")}
    if decision.reason in _KEPT_AS_DECIDED:
        return decision, state
    if boolean(parameters.get("band_exit_enabled", False)) and entry_band is not None:
        lower, upper, buffer = band_triggers(position, entry_band, _number(parameters, "band_exit_buffer_atr", 0.10))
        close = None if bar_close in (None, "") else float(bar_close)
        ran = close is not None and is_15_minute_close(bar_end)
        metrics = {**decision.metrics, "entry_band_id": entry_band.band_id, "band_check_ran": 1.0 if ran else 0.0}
        if close is not None:
            metrics["bar_close"] = close
        if lower is not None:
            metrics["lower_trigger"] = round(lower, 2)
        if upper is not None:
            metrics["upper_trigger"] = round(upper, 2)
        broke = None
        if ran and lower is not None and close < lower:
            broke = (BandExitReason.BAND_BREAK_DOWN,
                     f"15-minute close {close:.2f} is below {lower:.2f} (entry band support {entry_band.sup:.2f} less a "
                     f"{buffer:.2f} buffer, or the short put)")
        elif ran and upper is not None and close > upper:
            broke = (BandExitReason.BAND_BREAK_UP,
                     f"15-minute close {close:.2f} is above {upper:.2f} (entry band resistance {entry_band.res:.2f} plus a "
                     f"{buffer:.2f} buffer, or the short call)")
        if broke:
            return gate._exit(position, snapshot, broke[0], broke[1], protective=True, alert=True,
                              allow_abandon=False, metrics=metrics), state
        decision = replace(decision, metrics=metrics)
    if guard_on:
        verdict, state["guard"] = _run_iron_guard(gate, position, snapshot, decision, (saved or {}).get("guard"),
                                                  atr_today=atr_today, parameters=parameters)
        decision = replace(decision, metrics={**decision.metrics, **verdict.metrics})
        plain_hold = decision.action == ExitAction.HOLD and decision.reason == ExitReason.HOLD
        if verdict.fired and (plain_hold or (verdict.spot_based and decision.action == ExitAction.DEFER)):
            guarded = gate._exit(position, snapshot, GuardExitReason(verdict.code), verdict.detail,
                                 protective=verdict.protective, alert=verdict.protective, allow_abandon=False,
                                 metrics=decision.metrics)
            if verdict.spot_based:
                return guarded, state
            decision = guarded
        elif plain_hold:
            decision = replace(decision, detail=f"{decision.detail}; {verdict.detail}")
    if lock_on:
        verdict, state["condor_lock"] = _run_condor_lock(snapshot, decision, (saved or {}).get("condor_lock"),
                                                         parameters=parameters)
        decision = replace(decision, metrics={**decision.metrics, **verdict.metrics})
        if decision.action == ExitAction.HOLD and decision.reason == ExitReason.HOLD:
            if verdict.fired:   # a normal (not protective) close of all four legs, shorts first; marks check below
                decision = gate._exit(position, snapshot, CondorLockReason(verdict.code), verdict.detail,
                                      protective=False, alert=False, allow_abandon=False, metrics=decision.metrics)
            elif verdict.metrics:
                decision = replace(decision, detail=f"{decision.detail}; {verdict.detail}")
    if str(parameters.get("exit_profile") or "").upper() == "BAND" and decision.reason == ExitReason.HOLD:
        target = _number(parameters, "band_profit_target_capture", 0.70)
        capture = decision.metrics.get("capture")
        if capture is not None and capture >= target:
            reason = BandExitReason(f"PROFIT_TARGET_{int(round(target * 100))}")
            decision = gate._exit(position, snapshot, reason, f"captured {capture:.0%} of credit (>= {target:.0%})",
                                  protective=False, alert=False, allow_abandon=False, metrics=decision.metrics)
    if boolean(parameters.get("band_marks_validation", False)) and decision.action != ExitAction.DEFER:
        valid, issues = check_marks(gate, position, snapshot)
        decision = replace(decision, metrics={**decision.metrics, "marks_valid": 1.0 if valid else 0.0})
        if not valid and decision.is_exit:
            return ExitDecision(
                ExitAction.DEFER, BandExitReason.MARKS_INVALID,
                f"marks invalid ({'; '.join(issues)}); {decision.reason.value} waits for usable marks",
                alert=True, metrics=decision.metrics,
            ), state
    return decision, state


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
