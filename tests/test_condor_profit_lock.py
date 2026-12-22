"""The condor profit lock (analyst, "Nifty iron condor: what went wrong with the exits", 22 Dec 2026).

Rule, iron condors only: capture at tradable prices (shorts bought at the ask, wings sold at the bid) in percent of the
credit; the best capture so far; armed once the best reaches 50; exit when capture <= best - 20. Bars without fresh quotes
are skipped. The pure cases are the analyst's own self-test cases (`iron_condor_engine.py selftest`) and his Trade 1 /
Trade 3 shapes from the report.

The wiring fixture is the band tests' condor: shorts 25,850 / 26,050, wings 50, credit 40.00. Every quote is mid +/- 0.5,
so closing at tradable prices costs the mid cost + 2.00, and capture % = (40 - cost - 2) / 40 x 100.
"""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from apps.strategies.option_analytics import gate_runtime, iron_guard
from apps.strategies.option_analytics.finflock_options import IST, ExitAction, ExitReason
from tests.test_band_exit_wiring import LEGS, gate, ist, position, snapshot


def lock(captures, start=ist(22, 10, 0), cfg=None):
    """Feed captures (percent) one five-minute bar apart; return the last verdict and the state."""
    state, verdict = iron_guard.CondorLockState(), None
    for index, capture in enumerate(captures):
        verdict = iron_guard.condor_profit_lock(now=start + timedelta(minutes=5 * index), capture_pct=capture,
                                                state=state, cfg=cfg)
    return verdict, state


# ------------------------------------------------------------------------------------------- the rule (pure)
def test_his_selftest_holds_above_the_floor_and_exits_at_or_below_it():
    for upto in range(1, 5):
        assert not lock([40, 51, 65, 46][:upto])[0].fired              # 46 > floor 45
    verdict, state = lock([40, 51, 65, 46, 42])
    assert verdict.code == "CONDOR_PROFIT_LOCK" and (state.best, state.armed) == (65, True)
    assert verdict.metrics["condor_lock_floor_pct"] == 45.0
    assert "capture 42% <= floor 45%" in verdict.detail


def test_exactly_on_the_floor_exits():
    assert lock([70, 50])[0].fired


def test_a_gap_straight_through_the_floor_still_closes():
    assert lock([60, -30])[0].fired


def test_the_lock_stays_off_below_50_percent():
    verdict, state = lock([49, 5])
    assert not verdict.fired and not state.armed and verdict.metrics["condor_lock_armed"] == 0.0
    assert "not armed (arms at 50%)" in verdict.detail


def test_once_armed_it_stays_armed():
    verdict, state = lock([55, 40, 34])                                 # best 55, floor 35
    assert state.armed and verdict.fired


def test_trade_one_held_to_98_percent_is_not_touched():
    # Trade 1, 15 Dec: crossed 50% and climbed to 98%; its largest pullback after 50% was 13 points.
    path = [38, 40, 18, 33, 22, 38, 40, 50, 52, 49, 55, 53, 63, 75, 76, 80, 67, 80, 88, 92, 87, 93, 96, 98]
    assert not any(lock(path[:n])[0].fired for n in range(1, len(path) + 1))


def test_trade_three_exits_at_42_after_a_65_peak():
    # Trade 3, 22 Dec: 48-65% in the morning, then down; the floor is 45 once the peak is 65, broken at 42.
    path = [51, 47, 50, 49, 51, 48, 55, 50, 60, 65, 57, 46]
    assert not any(lock(path[:n])[0].fired for n in range(1, len(path) + 1))
    verdict, _ = lock(path + [42])
    assert verdict.fired and verdict.metrics["condor_lock_best_pct"] == 65.0


def test_a_bar_without_fresh_prices_moves_nothing():
    state = iron_guard.CondorLockState()
    iron_guard.condor_profit_lock(now=ist(22, 10, 0), capture_pct=60.0, state=state)
    skipped = iron_guard.condor_profit_lock(now=ist(22, 10, 5), capture_pct=None, state=state)
    assert not skipped.fired and skipped.metrics == {} and state.best == 60.0


def test_settings_follow_the_parameters_and_an_impossible_pair_keeps_the_defaults():
    cfg = iron_guard.CondorLockConfig.from_parameters({"condor_lock_arm_pct": "60", "condor_lock_giveback_pct": 15})
    assert (cfg.arm_pct, cfg.giveback_pct) == (60.0, 15.0)
    for bad in ({"condor_lock_arm_pct": 20, "condor_lock_giveback_pct": 30}, {"condor_lock_arm_pct": "x"},
                {"condor_lock_giveback_pct": 0}, {"condor_lock_arm_pct": 120}):
        assert iron_guard.CondorLockConfig.from_parameters(bad) == iron_guard.CondorLockConfig()


def test_a_damaged_state_record_reads_as_empty():
    assert iron_guard.CondorLockState.from_dict({"best": "x"}) == iron_guard.CondorLockState()
    assert iron_guard.CondorLockState.from_dict(None) == iron_guard.CondorLockState()


# --------------------------------------------------------------------------------------------------- wiring
def cost_for(capture_pct):
    """Mid cost to close that gives this capture at tradable prices (tradable cost = mid cost + 2)."""
    return 40.0 - capture_pct / 100 * 40.0 - 2.0


def bar(when, capture_pct, *, parameters=None, saved=None, timeframe="5m", age=5, cost=None):
    cost = cost_for(capture_pct) if cost is None else cost
    return gate_runtime.evaluate_exit_with_band(
        gate(parameters), position(), snapshot(when, cost, age=age), saved, entry_band=None, bar_close=25950.0,
        bar_end=when, parameters=parameters or {}, timeframe=timeframe,
    )


def walk(captures, start=ist(17, 10, 0), **kw):
    saved, decision = None, None
    for index, capture in enumerate(captures):
        decision, saved = bar(start + timedelta(minutes=5 * index), capture, saved=saved, **kw)
    return decision, saved


def test_it_applies_to_iron_condors_only_and_can_be_switched_off():
    condor = position()
    assert gate_runtime.condor_lock_applies({}, condor)
    assert not gate_runtime.condor_lock_applies({"condor_profit_lock_enabled": False}, condor)
    assert not gate_runtime.condor_lock_applies({"condor_profit_lock_enabled": "false"}, condor)
    fly_legs = (("LP", 25700, "P", 1, 60.0), ("SP", 25950, "P", -1, 150.0), ("SC", 25950, "C", -1, 140.0),
                ("LC", 26200, "C", 1, 50.0))
    assert not gate_runtime.condor_lock_applies({}, position(fly_legs, "IRON_BUTTERFLY"))
    assert not gate_runtime.condor_lock_applies({}, position((LEGS[0], LEGS[1]), "PUT_CREDIT_SPREAD"))
    assert not gate_runtime.condor_lock_applies({}, None)


def test_capture_is_measured_at_tradable_prices():
    decision, _ = bar(ist(17, 10, 0), 60.0)
    assert decision.metrics["condor_lock_capture_pct"] == pytest.approx(60.0)
    assert decision.metrics["capture"] == pytest.approx(0.65)          # the gate's mid capture is 5 points higher
    assert gate_runtime.exec_capture_pct({}) is None


def test_trade_three_on_the_engine_exits_with_a_normal_close_of_all_four_legs():
    decision, saved = walk([51, 55, 65, 57, 46, 42])
    assert (decision.action, decision.reason.value) == (ExitAction.EXIT, "CONDOR_PROFIT_LOCK")
    assert isinstance(decision.reason, gate_runtime.CondorLockReason)
    assert decision.alert is False
    assert [order.action for order in decision.orders] == ["BUY", "BUY", "SELL", "SELL"]    # shorts bought back first
    assert decision.orders[0].limit_price == pytest.approx(100.5, abs=0.06)                 # mid + 0.5, not protective
    assert decision.ledger_text().startswith("CONDOR_PROFIT_LOCK: capture 42% <= floor 45% (best 65%")
    assert saved["condor_lock"]["after"]["armed"] is True


def test_a_hold_shows_the_lock_line_and_changes_no_decision():
    for captures in ([30], [55], [55, 40]):
        on, _ = walk(captures)
        off, _ = walk(captures, parameters={"condor_profit_lock_enabled": False})
        assert (on.action, on.reason, on.orders) == (off.action, off.reason, off.orders) == (ExitAction.HOLD,
                                                                                               ExitReason.HOLD, ())
        assert on.detail.startswith(off.detail + "; condor lock: capture")


def test_switched_off_the_decision_and_the_state_are_the_plain_gates():
    parameters = {"condor_profit_lock_enabled": False}
    when = ist(17, 10, 0)
    plain = gate_runtime.evaluate_exit(gate(parameters), position(), snapshot(when, cost_for(60)), None)
    decision, saved = bar(when, 60.0, parameters=parameters)
    assert (replace(decision, metrics={k: v for k, v in decision.metrics.items() if k != "locked_profit_exec_rs"}),
            saved) == plain


def test_stale_quotes_defer_and_never_move_the_best():
    _, saved = walk([60])
    stale, saved = bar(ist(17, 10, 5), 10.0, saved=saved, age=600)
    assert (stale.action, stale.reason) == (ExitAction.DEFER, ExitReason.STALE_QUOTES_DEFERRED)
    assert saved["condor_lock"]["after"]["best"] == pytest.approx(60.0)


def test_the_gates_own_exits_are_kept():
    _, saved = walk([65])
    stop, _ = bar(ist(17, 10, 5), 0.0, saved=saved, cost=46.0)        # loss 6 >= 5: the hard stop, not the lock
    assert stop.reason == ExitReason.HARD_STOP_LOSS
    timed, _ = bar(ist(22, 14, 45), 30.0, saved=saved)
    assert timed.reason == ExitReason.EXPIRY_TIME_EXIT


def test_state_rides_through_post_close_bars_and_a_retried_bar():
    _, saved = walk([65])
    _, after_close = bar(ist(17, 15, 44), 10.0, saved=saved)
    assert after_close["condor_lock"] == saved["condor_lock"]
    first, again_saved = bar(ist(18, 9, 30), 50.0, saved=after_close)
    again, again_saved_2 = bar(ist(18, 9, 30), 50.0, saved=again_saved)
    assert again == first and again_saved_2["condor_lock"] == again_saved["condor_lock"]
    assert first.action == ExitAction.HOLD                             # 50 > floor 45


def test_with_the_marks_check_on_an_exit_on_bad_marks_waits():
    _, saved = walk([65])
    # A crossed book on the short call (bid above the cost) makes the marks invalid.
    decision, _ = gate_runtime.evaluate_exit_with_band(
        gate(), position(), _wide_snapshot(ist(17, 10, 5), cost_for(40)), saved, entry_band=None, bar_close=25950.0,
        bar_end=ist(17, 10, 5), parameters={"band_marks_validation": True}, timeframe="5m",
    )
    assert (decision.action, decision.reason.value) == (ExitAction.DEFER, "MARKS_INVALID")
    assert "CONDOR_PROFIT_LOCK waits" in decision.detail


def _wide_snapshot(when, cost):
    base = snapshot(when, cost)
    quotes = dict(base.quotes)
    short_call = quotes["SC"]
    quotes["SC"] = replace(short_call, bid=short_call.bid - 25.0, ask=short_call.ask)     # a 26-point book
    return replace(base, quotes=quotes)


def test_a_one_minute_condor_runs_both_and_the_iron_guards_50_percent_target_comes_first():
    # The iron guard's target reads mid capture (5 points above tradable here), so on 1-minute condors it closes the
    # trade at 50% before the lock can arm; the lock is the backstop there.
    decision, saved = walk([30, 51, 51], timeframe="1m")     # the guard smooths over 3 bars
    assert "guard" in saved and "condor_lock" in saved
    assert decision.reason.value == "PROFIT_TARGET"
    assert decision.metrics["condor_lock_armed"] == 1.0


def test_the_parameters_are_in_the_presets_and_the_schema():
    import json
    from pathlib import Path

    from apps.strategies import option_templates

    base = json.loads((Path(option_templates.__file__).parent / "risk_profile_presets.json").read_text())["base"]
    properties = option_templates.option_parameter_schema()["properties"]
    expected = {"condor_profit_lock_enabled": True, "condor_lock_arm_pct": 50, "condor_lock_giveback_pct": 20}
    for key, value in expected.items():
        assert base[key] == option_templates.COMMON_DEFAULTS[key] == properties[key]["default"] == value


# ---------------------------------------------------------------------------------------------------- replay
class _Chain:
    max_quote_age = timedelta(minutes=5)

    def __init__(self, cost):
        self.cost = cost

    def spot(self, when):
        return Decimal("25950")

    def leg_quote(self, expiration, strike, right, when):
        mids = {25800: 70.0, 25850: 100.0, 26100: 49.65, 26050: self.cost - 30.0 + 49.65}
        mid = mids[int(strike)]
        return {"bid": Decimal(str(mid - 0.5)), "ask": Decimal(str(mid + 0.5)), "observed_at": when}


def test_replay_a_five_minute_condor_exits_on_the_lock():
    from tests.test_band_exit_wiring import _replay_strategy

    strategy = _replay_strategy({})
    outcomes = []
    for index, capture in enumerate([65, 50, 42]):
        strategy.chain = _Chain(cost_for(capture))
        outcomes.append(strategy._on_hold(ist(17, 10, 5) + timedelta(minutes=5 * index)))
    assert [item["status"] for item in outcomes] == ["HOLD", "HOLD", "EXIT"]
    assert outcomes[-1]["exit_code"] == "CONDOR_PROFIT_LOCK"


# ------------------------------------------------------------------------------------------------------ live
@pytest.mark.django_db
def test_live_the_five_minute_condor_locks_its_profit(monkeypatch, settings):
    from tests import test_exit_gate_wiring as base

    # The live fixture condor: credit 38.10, quotes mid +/- 0.5, so tradable cost = mid cost + 2.
    # 11:00 mid 15.00 -> 17.00 tradable -> 55.4% (armed, floor 35.4); 11:05 mid 25.00 -> 27.00 -> 29.1%: exit.
    instance, _ = base._holding_condor()
    first = base._context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 0), 15.0)
    assert (first["status"], first["exit_gate"]["reason"]) == ("HOLDING", "HOLD")
    assert first["exit_gate"]["metrics"]["condor_lock_armed"] == 1.0
    base._bar(instance, base._ist(2026, 11, 16, 11, 0), first)
    instance.refresh_from_db()
    assert instance.state_data["exit_gate_state"]["condor_lock"]["after"]["armed"] is True

    second = base._context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 5), 25.0)
    assert (second["status"], second["exit_gate"]["reason"]) == ("EXIT_GATE_EXIT", "CONDOR_PROFIT_LOCK")
    run = base._bar(instance, base._ist(2026, 11, 16, 11, 5), second)
    assert run.signal.signal_type == "EXIT_OPTIONS"
    instance.refresh_from_db()
    assert instance.state_data["exit_reason_codes"] == ["CONDOR_PROFIT_LOCK"]
    assert "band_cooldown" not in instance.state_data           # a profit exit is not a stop
