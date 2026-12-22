"""The iron guard: exit and risk rules for iron butterflies and condors on 1-minute bars (analyst, 22 Dec 2026).

The fixture is the analyst's: a short iron butterfly at 25,800 with wings 25,500 / 26,100, credit 120.00, expiring
Tue 22 Dec 2026. Guard = min(75% of 120, 1 x ATR) = 90 pts with an ATR above 90, so 25,710 / 25,890; a gap deeper than
1.5 x 90 = 135 pts past a short strike exits on the first bar. On 21 Dec 2026 the real 1-minute butterfly opened about 170
pts below its shorts (25,808 -> 25,630) and held all day; here it exits on the first bar.

Off (every timeframe but 1m under AUTO, or `iron_guard_mode` OFF) the wrapper must return the gate's decision and saved
state byte for byte, as before.
"""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from apps.strategies.option_analytics import gate_runtime, iron_guard
from apps.strategies.option_analytics.finflock_options import IST, ExitAction, ExitGate, ExitReason, PositionState

EXPIRY = date(2026, 12, 22)
D0, D1 = date(2026, 12, 18), date(2026, 12, 21)        # Fri, and Mon = the session before expiry
ATR_TODAY = 314.25                                       # the ledger's band half-width 235.69 / k 0.75
# conid, strike, right, side sign, entry price. Credit 150 + 140 - 90 - 80 = 120; width 300; max loss 180.
FLY = (("LP", 25500, "P", 1, 90.0), ("SP", 25800, "P", -1, 150.0), ("SC", 25800, "C", -1, 140.0),
       ("LC", 26100, "C", 1, 80.0))
ONE_MINUTE = {}


def at(day, hour, minute):
    return datetime.combine(day, time(hour, minute), tzinfo=IST)


def nxt(day):
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


# ------------------------------------------------------------------------------------------- the rules (pure)
def rule(state, when, spot, capture=None, *, credit=120.0, atr=200.0, source="TODAY", cfg=None):
    return iron_guard.evaluate(now=when, spot=spot, capture=capture, short_put=25800.0, short_call=25800.0, credit=credit,
                               atr=atr, atr_source=source, expiry=EXPIRY, next_trading_day=nxt, state=state, cfg=cfg)


def test_the_guard_is_anchored_on_the_shorts_and_is_the_tighter_of_credit_and_atr():
    cfg = iron_guard.GuardConfig()
    assert iron_guard.guard_points(120.0, 200.0, cfg) == 90.0          # 75% of the credit
    assert iron_guard.guard_points(120.0, 60.0, cfg) == 60.0           # 1 x ATR
    assert iron_guard.guard_points(120.0, None, cfg) == 90.0
    verdict = rule(iron_guard.GuardState(), at(D0, 10, 0), 25800.0, 0.0)
    assert (verdict.metrics["guard_lower"], verdict.metrics["guard_upper"]) == (25710.0, 25890.0)


def test_one_bar_beyond_the_guard_holds_and_the_second_exits():
    state = iron_guard.GuardState()
    assert not rule(state, at(D0, 10, 0), 25705.0, 0.0).fired
    second = rule(state, at(D0, 10, 1), 25704.0, 0.0)
    assert second.code == "SPOT_GUARD" and second.spot_based and second.protective
    assert "2 bars in a row" in second.detail


def test_the_streak_resets_when_spot_comes_back_inside():
    state = iron_guard.GuardState()
    rule(state, at(D0, 10, 0), 25705.0, 0.0)
    rule(state, at(D0, 10, 1), 25750.0, 0.0)
    assert not rule(state, at(D0, 10, 2), 25705.0, 0.0).fired


def test_a_gap_deeper_than_one_and_a_half_guards_exits_on_the_first_bar():
    verdict = rule(iron_guard.GuardState(), at(D1, 9, 16), 25630.0)       # 170 pts past the short put > 135
    assert verdict.code == "SPOT_GUARD" and "1.5x the guard" in verdict.detail and "170 pts past the short put" in verdict.detail
    above = rule(iron_guard.GuardState(), at(D1, 9, 16), 25940.0)         # 140 pts past the short call
    assert above.code == "SPOT_GUARD" and "short call" in above.detail


def test_profit_target_on_the_smoothed_capture():
    assert rule(iron_guard.GuardState(), at(D0, 10, 0), 25800.0, 0.55).code == "PROFIT_TARGET"


def test_profit_lock_exits_after_giving_back_half_of_a_40_percent_peak():
    state, verdict = iron_guard.GuardState(), None
    for minute, capture in enumerate([0.30, 0.40, 0.40, 0.30, 0.19, 0.19]):
        verdict = rule(state, at(D0, 10, minute), 25800.0, capture)
    assert verdict.code == "PROFIT_LOCK" and not verdict.protective
    assert state.peak == 0.40


def test_a_7_percent_peak_does_not_arm_the_lock():
    state, verdict = iron_guard.GuardState(), None
    for minute, capture in enumerate([0.05, 0.07, 0.07, 0.01, 0.0, -0.02]):
        verdict = rule(state, at(D0, 10, minute), 25800.0, capture)
    assert not verdict.fired and verdict.metrics["guard_lock_armed"] == 0.0


def test_a_one_bar_bad_print_is_smoothed_away():
    state, verdict = iron_guard.GuardState(), None
    for minute, capture in enumerate([0.03, 0.03, -0.01, 0.02, 0.03]):
        verdict = rule(state, at(D0, 10, minute), 25800.0, capture)
    assert state.peak == 0.03 and not verdict.fired


def test_the_loss_limit_is_the_whole_credit_on_the_smoothed_capture():
    state, verdict = iron_guard.GuardState(), None
    for minute, capture in enumerate([-0.9, -1.05, -1.1]):
        verdict = rule(state, at(D0, 10, minute), 25800.0, capture)
    assert verdict.code == "LOSS_LIMIT" and verdict.protective and not verdict.spot_based


def test_no_carry_of_a_breached_position_into_expiry_day():
    cfg = iron_guard.GuardConfig()
    wide = dict(credit=400.0, atr=250.0)                                  # guard 250: 25,600 is inside it
    state = iron_guard.GuardState()
    assert not rule(state, at(D1, 15, 9), 25600.0, 0.02, **wide).fired
    carry = rule(state, at(D1, 15, 10), 25600.0, 0.02, **wide)            # 200 pts past > 125
    assert carry.code == "PRE_EXPIRY_CARRY" and carry.spot_based and cfg.carry_from == time(15, 10)
    assert not rule(iron_guard.GuardState(), at(D1, 15, 20), 25760.0, 0.02, **wide).fired      # near the body
    assert not rule(iron_guard.GuardState(), at(D0, 15, 20), 25600.0, 0.02, **wide).fired      # Friday: not the eve


def test_the_opening_minute_and_post_close_marks_never_set_the_peak():
    state = iron_guard.GuardState()
    rule(state, at(D1, 9, 16), 25800.0, 0.40)          # the bar ending 09:16 is the opening minute
    assert state.peak is None and state.window == []
    rule(state, at(D0, 15, 44), 25800.0, 0.40)          # after the close: nothing read, nothing remembered
    assert state.peak is None
    rule(state, at(D1, 9, 17), 25800.0, 0.05)
    assert state.peak == 0.05


def test_a_new_session_clears_the_window_and_the_streak_but_keeps_the_peak():
    state = iron_guard.GuardState()
    rule(state, at(D0, 15, 28), 25705.0, 0.30)
    assert (state.streak, state.window) == (1, [0.30])
    rule(state, at(D1, 9, 16), 25800.0, 0.0)
    assert (state.streak, state.window, state.peak) == (0, [], 0.30)


def test_the_entry_atr_is_used_but_flagged_as_stale():
    verdict = rule(iron_guard.GuardState(), at(D0, 10, 0), 25800.0, 0.0, source="ENTRY")
    assert verdict.metrics["guard_inputs_stale"] == 1.0 and "STALE_INPUTS" in verdict.detail
    fresh = rule(iron_guard.GuardState(), at(D0, 10, 0), 25800.0, 0.0)
    assert fresh.metrics["guard_inputs_stale"] == 0.0 and "STALE_INPUTS" not in fresh.detail


def test_parameters_override_thresholds_and_a_bad_value_keeps_the_default():
    cfg = iron_guard.GuardConfig.from_parameters({"iron_guard_profit_target": "0.4", "iron_guard_carry_from": "14:50",
                                                  "iron_guard_confirm_bars": 3, "iron_guard_gap_mult": "x"})
    assert (cfg.profit_target, cfg.carry_from, cfg.confirm_bars, cfg.gap_mult) == (0.4, time(14, 50), 3, 1.5)


def test_a_damaged_state_record_reads_as_empty():
    assert iron_guard.GuardState.from_dict({"window": ["x"]}) == iron_guard.GuardState()
    assert iron_guard.GuardState.from_dict(None) == iron_guard.GuardState()


# --------------------------------------------------------------------------------------------------- wiring
def position(legs=FLY, structure="IRON_BUTTERFLY"):
    state_legs = [{"instrument_id": index, "conid": conid, "strike": strike, "right": right, "multiplier": "1",
                   "expiration": EXPIRY.isoformat()} for index, (conid, strike, right, _s, _p) in enumerate(legs, 1)]
    held = {index: (sign * 65, price) for index, (_c, _k, _r, sign, price) in enumerate(legs, 1)}
    return gate_runtime.build_position(state_legs=state_legs, held=held, expiry=EXPIRY, opened_at=datetime(2026, 12, 17),
                                       structure_key=structure, position_id=7)


def snapshot(when, cost, *, spot=25800.0, age=5, legs=FLY):
    """Quotes whose mids close the butterfly for `cost` points (capture = (120 - cost) / 120)."""
    mids = {"LP": 90.0, "SP": 150.0, "LC": 80.0, "SC": cost + 20.0}
    quotes = {conid: {"bid": mids[conid] - 0.5, "ask": mids[conid] + 0.5, "observed_at": when - timedelta(seconds=age)}
              for conid, *_rest in legs}
    return gate_runtime.build_snapshot(bar_end=when, spot=spot, quotes=quotes, atr14=320.0)


def gate(parameters=None):
    _, config = gate_runtime.exit_config(parameters or {}, "IRON_BUTTERFLY", lot_units=65)
    return ExitGate(config, gate_runtime.nse_calendar())


def run(when, cost, *, spot=25800.0, timeframe="1m", parameters=None, saved=None, age=5, atr_today=ATR_TODAY,
        legs=FLY, structure="IRON_BUTTERFLY"):
    return gate_runtime.evaluate_exit_with_band(
        gate(parameters), position(legs, structure), snapshot(when, cost, spot=spot, age=age, legs=legs), saved,
        entry_band=None, bar_close=spot, bar_end=when, parameters=parameters or {}, timeframe=timeframe,
        atr_today=atr_today,
    )


def without_exec_profit(decision):
    return replace(decision, metrics={k: v for k, v in decision.metrics.items() if k != "locked_profit_exec_rs"})


def test_auto_guards_only_one_minute_iron_flies_and_condors():
    fly = position()
    assert gate_runtime.iron_guard_applies({}, "1m", fly)
    assert not gate_runtime.iron_guard_applies({}, "5m", fly)
    assert not gate_runtime.iron_guard_applies({}, None, fly)
    assert gate_runtime.iron_guard_applies({"iron_guard_mode": "on"}, "5m", fly)
    assert not gate_runtime.iron_guard_applies({"iron_guard_mode": "OFF"}, "1m", fly)
    assert gate_runtime.iron_guard_mode({"iron_guard_mode": "nonsense"}) == "AUTO"
    puts = position((("LP", 25500, "P", 1, 90.0), ("SP", 25800, "P", -1, 150.0)), "PUT_CREDIT_SPREAD")
    assert not gate_runtime.iron_guard_applies({"iron_guard_mode": "ON"}, "1m", puts)


@pytest.mark.parametrize("timeframe,parameters", [("5m", {}), (None, {}), ("1m", {"iron_guard_mode": "OFF"})])
@pytest.mark.parametrize("when,cost,spot", [
    (at(D1, 9, 16), 120.0, 25630.0), (at(D0, 10, 0), 50.0, 25800.0), (at(D1, 15, 10), 120.0, 25600.0),
    (at(D0, 15, 44), 60.0, 25800.0), (at(EXPIRY, 14, 45), 120.0, 25800.0), (at(D0, 10, 0), 215.0, 25800.0),
])
def test_off_the_decision_and_the_saved_state_are_the_plain_gates(timeframe, parameters, when, cost, spot):
    plain = gate_runtime.evaluate_exit(gate(parameters), position(), snapshot(when, cost, spot=spot), None)
    decision, saved = run(when, cost, spot=spot, timeframe=timeframe, parameters=parameters)
    assert (without_exec_profit(decision), saved) == plain
    assert "guard" not in saved


def test_the_21_december_gap_open_exits_the_one_minute_butterfly_on_the_first_bar():
    # 18 Dec close: holding, inside the guard.
    hold, saved = run(at(D0, 15, 29), 118.0, spot=25808.0)
    assert (hold.action, hold.reason) == (ExitAction.HOLD, ExitReason.HOLD)
    assert "guard 25,710.00-25,890.00 (90 pts)" in hold.detail and hold.metrics["guard_atr_source"] == "TODAY"
    # 21 Dec 09:16: spot 25,630, 170 pts below the shorts.
    exit_, saved = run(at(D1, 9, 16), 119.0, spot=25630.0, saved=saved)
    assert (exit_.action, exit_.reason.value) == (ExitAction.EXIT, "SPOT_GUARD")
    assert isinstance(exit_.reason, gate_runtime.GuardExitReason)
    assert exit_.alert is True and exit_.ledger_text().startswith("SPOT_GUARD: spot 25,630.00 outside the guard")
    assert [order.action for order in exit_.orders] == ["BUY", "BUY", "SELL", "SELL"]       # shorts bought back first
    assert exit_.orders[0].limit_price == pytest.approx(153.0, abs=0.06)                    # protective: mid + 3
    assert saved["guard"]["after"]["streak"] == 1


def test_the_spot_guard_exits_on_stale_quotes_but_the_pnl_rules_do_not():
    # 170 pts past would be the gate's own stale-quote emergency exit (>= 0.5 x ATR 320), which is kept as it is.
    assert run(at(D1, 9, 30), 119.0, spot=25630.0, age=600)[0].reason == ExitReason.STALE_QUOTES_EMERGENCY_EXIT
    # 110 pts past: below the emergency line, beyond the 90-pt guard. Deferred on the first bar, exits on the second.
    first, saved = run(at(D1, 9, 30), 119.0, spot=25690.0, age=600)
    assert first.action == ExitAction.DEFER
    stale = run(at(D1, 9, 31), 119.0, spot=25690.0, age=600, saved=saved)[0]
    assert (stale.action, stale.reason.value) == (ExitAction.EXIT, "SPOT_GUARD")
    calm = run(at(D1, 9, 30), 40.0, spot=25800.0, age=600)[0]                  # 67% would be a target, but stale
    assert (calm.action, calm.reason) == (ExitAction.DEFER, ExitReason.STALE_QUOTES_DEFERRED)


def test_the_gates_own_exits_are_kept():
    stop = run(at(D0, 10, 0), 215.0, spot=25800.0)[0]                          # loss 95 >= 90 (50% of max loss)
    assert stop.reason == ExitReason.HARD_STOP_LOSS
    timed = run(at(EXPIRY, 14, 45), 120.0, spot=25630.0)[0]
    assert timed.reason == ExitReason.EXPIRY_TIME_EXIT


def test_the_profit_target_turns_a_hold_into_a_normal_exit():
    saved, decision = None, None
    for minute in (0, 1):
        decision, saved = run(at(D0, 10, minute), 55.0, saved=saved)            # 54% captured
    assert (decision.action, decision.reason.value, decision.alert) == (ExitAction.EXIT, "PROFIT_TARGET", False)
    assert decision.orders[0].limit_price == pytest.approx(150.5, abs=0.06)                 # mid + 0.5


def test_the_guard_state_rides_through_post_close_bars_and_a_retried_bar():
    _, saved = run(at(D0, 15, 20), 80.0)                                       # 33% captured: peak 0.3333
    _, after_close = run(at(D0, 15, 44), 80.0, saved=saved)
    assert after_close["guard"] == saved["guard"]
    first, again_saved = run(at(D1, 10, 0), 100.0, saved=after_close)
    again, again_saved_2 = run(at(D1, 10, 0), 100.0, saved=again_saved)
    assert again == first and again_saved_2["guard"] == again_saved["guard"]
    assert again_saved["guard"]["after"]["peak"] == pytest.approx(0.3333, abs=1e-4)


def test_without_todays_atr_the_entry_atr_is_used_and_flagged():
    decision, _ = run(at(D0, 10, 0), 118.0, atr_today=None)
    assert decision.metrics["guard_atr_source"] == "ENTRY" and decision.metrics["guard_inputs_stale"] == 1.0
    assert "STALE_INPUTS" in decision.detail


def test_atr_from_band_id_reads_only_todays_band():
    assert gate_runtime.atr_from_band_id("20261221:25808.00:314.25", D1) == 314.25
    assert gate_runtime.atr_from_band_id("20261218:25808.00:314.25", D1) is None
    assert gate_runtime.atr_from_band_id(None, D1) is None
    assert gate_runtime.atr_from_band_id("garbage", D1) is None


def test_the_parameter_is_in_the_presets_and_the_schema_at_auto():
    import json
    from pathlib import Path

    from apps.strategies import option_templates

    base = json.loads((Path(option_templates.__file__).parent / "risk_profile_presets.json").read_text())["base"]
    properties = option_templates.option_parameter_schema()["properties"]
    assert base["iron_guard_mode"] == option_templates.COMMON_DEFAULTS["iron_guard_mode"] == "AUTO"
    assert properties["iron_guard_mode"]["enum"] == ["AUTO", "ON", "OFF"]


# ---------------------------------------------------------------------------------------------------- replay
class _Chain:
    max_quote_age = timedelta(minutes=5)

    def __init__(self, spot, cost):
        self._spot, self._cost = spot, cost

    def spot(self, when):
        return Decimal(str(self._spot))

    def leg_quote(self, expiration, strike, right, when):
        mids = {("P", 25500): 90.0, ("P", 25800): 150.0, ("C", 26100): 80.0, ("C", 25800): self._cost + 20.0}
        mid = mids[(right, int(strike))]
        return {"bid": Decimal(str(mid - 0.5)), "ask": Decimal(str(mid + 0.5)), "observed_at": when}


def _replay(timeframe, spot, cost=119.0):
    from apps.backtest.replay.strategy import ReplayStrategy

    strategy = ReplayStrategy(definition_key="IRON_BUTTERFLY", parameters={"lots": 1}, timeframe=timeframe,
                              capital=Decimal("1000000"), broker=None, daily_fill_after=time(9, 15))
    legs = [{"key": conid, "role": ("long_" if sign > 0 else "short_") + ("put" if right == "P" else "call"),
             "side": "BUY" if sign > 0 else "SELL", "right": right, "strike": str(strike), "expiration": EXPIRY.isoformat(),
             "lot_size": 65, "multiplier": "1", "quantity": Decimal(sign * 65), "entry_price": Decimal(str(price)),
             "open": True} for conid, strike, right, sign, price in FLY]
    strategy.position = {
        "structure": "IRON_BUTTERFLY", "expiry": EXPIRY.isoformat(), "opened_date": date(2026, 12, 17), "legs": legs,
        "gate": None, "gate_state": None, "exit": None, "atr14": 320.0, "band_id": None, "entry_band": None,
        "evidence": {}, "entry_score": "70", "decided_at": at(date(2026, 12, 17), 10, 0),
    }
    strategy.chain = _Chain(spot, cost)
    strategy._work_exit = lambda after: None
    return strategy


def test_replay_a_one_minute_butterfly_exits_on_the_gap_and_a_five_minute_one_holds():
    one = _replay("1m", 25630.0)
    outcome = one._on_hold(at(D1, 9, 16))
    assert (outcome["status"], outcome["exit_code"]) == ("EXIT", "SPOT_GUARD")
    five = _replay("5m", 25630.0)
    assert five._on_hold(at(D1, 9, 20))["status"] == "HOLD"


# ------------------------------------------------------------------------------------------------------ live
@pytest.mark.django_db
@pytest.mark.parametrize("timeframe,status,reason", [("1m", "EXIT_GATE_EXIT", "SPOT_GUARD"), ("5m", "HOLDING", "HOLD")])
def test_live_the_one_minute_condor_exits_when_spot_gaps_past_its_short_put(monkeypatch, settings, timeframe, status,
                                                                             reason):
    from tests import test_exit_gate_wiring as base

    # The live fixture condor: shorts 25,150 / 25,350, credit 38.10, entry ATR 325.05. Guard min(28.58, ATR) = 28.58;
    # spot 25,100 is 50 pts past the short put, beyond 1.5 x 28.58 = 42.86: the first bar exits.
    instance, _ = base._holding_condor(timeframe=timeframe)
    settings.OPTION_CHAIN_PROVIDER = "IBKR"
    when = base._ist(2026, 11, 16, 11, 1)
    monkeypatch.setattr("apps.strategies.option_execution.IBKROptionChainClient",
                        base._quotes_client(27.70, spot=25100, observed=when - timedelta(seconds=5)))
    from apps.strategies.option_execution import prepare_exit_context

    context = prepare_exit_context(instance, {"window_end": when.astimezone(IST).isoformat(), "close": "25100"})
    assert (context["status"], context["exit_gate"]["reason"]) == (status, reason)
    guard = context["state_data"]["exit_gate_state"].get("guard")
    assert (guard is not None) == (timeframe == "1m")
