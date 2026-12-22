"""The band-break exit, the BAND exit profile, stop recording and the touch breach measure (ATR band plan, phase 4).

Trade 2 of the report is the fixture: opened on 15 Dec 2026 inside the band 25,645.53 to 26,126.17 (centre 25,885.85,
ATR14 320.43), shorts 25,850 / 26,050 and wings 50, expiry 22 Dec. (The plan's draft said shorts 25,800 / 26,000; the real
legs are the ones above, from the ledger.) The entry credit is set to 40.00 so the capture figures are round: 12.50 to
close is 68.75% captured and 12.00 is 70%.

Every switch ships off. The wrapper must not change one decision, or one byte of gate state, until `band_exit_enabled`
or the `BAND` profile is chosen.
"""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal

import pytest

from apps.strategies.option_analytics import band_engine, gate_runtime
from apps.strategies.option_analytics.finflock_options import IST, ExitAction, ExitGate, ExitReason

UTC = datetime_timezone.utc
EXPIRY = date(2026, 12, 22)
BAND = band_engine.BandContext(date(2026, 12, 15), 25885.85, 320.43, 0.75)   # 25,645.53 to 26,126.17
BUFFER = 0.10 * 320.43
ON = {"band_exit_enabled": True}
# The condor profit lock (22 Dec 2026) adds its own metrics and state to every condor bar. Tests that compare the band
# wrapper with the plain gate byte for byte turn it off; tests/test_condor_profit_lock.py covers the lock itself.
NO_LOCK = {"condor_profit_lock_enabled": False}

# conid, strike, right, side sign, entry price. Credit 100 - 70 + 59.65 - 49.65 = 40.00; width 50; max loss 10.
LEGS = (("LP", 25800, "P", 1, 70.00), ("SP", 25850, "P", -1, 100.00), ("SC", 26050, "C", -1, 59.65), ("LC", 26100, "C", 1, 49.65))


def ist(day, hour, minute, month=12):
    return datetime(2026, month, day, hour, minute, tzinfo=IST)


def position(legs=LEGS, structure="IRON_CONDOR"):
    state_legs = [{"instrument_id": index, "conid": conid, "strike": strike, "right": right, "multiplier": "1",
                   "expiration": EXPIRY.isoformat()} for index, (conid, strike, right, _s, _p) in enumerate(legs, 1)]
    held = {index: (sign * 65, price) for index, (_c, _k, _r, sign, price) in enumerate(legs, 1)}
    return gate_runtime.build_position(
        state_legs=state_legs, held=held, expiry=EXPIRY, opened_at=datetime(2026, 12, 15), structure_key=structure,
        position_id=2,
    )


def snapshot(when, cost, *, age=5, legs=LEGS, spot=25900.0):
    """Quotes whose mids close the structure for `cost` points: the put spread stays at 30, the call side moves."""
    mids = {"LP": 70.0, "SP": 100.0, "LC": 49.65}
    mids["SC"] = cost - 30.0 + 49.65
    quotes = {conid: {"bid": mids[conid] - 0.5, "ask": mids[conid] + 0.5, "observed_at": when - timedelta(seconds=age)}
              for conid, *_rest in legs}
    return gate_runtime.build_snapshot(bar_end=when, spot=spot, quotes=quotes, atr14=320.43)


def gate(parameters=None):
    profile, config = gate_runtime.exit_config(parameters or {}, "IRON_CONDOR", lot_units=65)
    return ExitGate(config, gate_runtime.nse_calendar())


def run(when, cost, close, parameters=None, *, age=5, band=BAND, legs=LEGS, saved=None, structure="IRON_CONDOR"):
    parameters = {**ON, **(parameters or {})}
    return gate_runtime.evaluate_exit_with_band(
        gate(parameters), position(legs, structure), snapshot(when, cost, age=age, legs=legs), saved,
        entry_band=band, bar_close=close, bar_end=when, parameters=parameters,
    )


# --------------------------------------------------------------------------------------------- band break
def test_trade_two_closing_below_its_short_put_on_a_15_minute_bar_is_a_band_break_down():
    decision, _ = run(ist(17, 10, 0), cost=38.0, close=25791.15)
    assert (decision.action, decision.reason.value) == (ExitAction.EXIT, "BAND_BREAK_DOWN")
    assert decision.alert is True
    # Protective: the shorts are bought back at the mid plus the wider protective offset.
    assert [order.action for order in decision.orders] == ["BUY", "BUY", "SELL", "SELL"]
    assert decision.orders[0].limit_price == pytest.approx(103.0, abs=0.06)
    # Triggers: the band edge less the buffer is 25,613.49, so the short put 25,850 is the nearer line.
    assert decision.metrics["lower_trigger"] == pytest.approx(25850.0)
    assert decision.metrics["upper_trigger"] == pytest.approx(26050.0)    # min(26,126.17 + 32.04, short call)
    assert decision.metrics["bar_close"] == 25791.15
    assert decision.metrics["entry_band_id"] == BAND.band_id
    assert "25791.15" in decision.detail and "25850" in decision.detail


def test_the_same_close_on_a_bar_ending_0920_runs_no_band_check():
    decision, _ = run(ist(17, 9, 20), cost=38.0, close=25791.15)
    assert (decision.action, decision.reason) == (ExitAction.HOLD, ExitReason.HOLD)
    assert decision.metrics["band_check_ran"] == 0.0
    assert decision.metrics["lower_trigger"] == pytest.approx(25850.0)   # the levels are still reported


@pytest.mark.parametrize("hour,minute,ran", [(9, 30, 1.0), (10, 0, 1.0), (10, 15, 1.0), (10, 45, 1.0), (10, 5, 0.0), (10, 10, 0.0), (10, 20, 0.0), (10, 1, 0.0)])
def test_the_check_runs_only_on_a_15_minute_boundary(hour, minute, ran):
    decision, _ = run(ist(17, hour, minute), cost=38.0, close=25791.15)
    assert decision.metrics["band_check_ran"] == ran
    assert (decision.reason.value == "BAND_BREAK_DOWN") == bool(ran)


def test_a_close_above_the_short_call_is_a_band_break_up():
    decision, _ = run(ist(17, 11, 30), cost=38.0, close=26060.0)
    assert decision.reason.value == "BAND_BREAK_UP" and decision.action == ExitAction.EXIT


def test_a_close_between_the_triggers_holds():
    decision, _ = run(ist(17, 11, 30), cost=38.0, close=25950.0)
    assert (decision.action, decision.reason) == (ExitAction.HOLD, ExitReason.HOLD)
    assert decision.metrics["band_check_ran"] == 1.0


def test_a_wide_band_makes_the_band_edge_the_trigger_not_the_short_strike():
    # Shorts far outside a narrow band: the nearer line is the band edge plus the buffer.
    narrow = band_engine.BandContext(date(2026, 12, 15), 25950.0, 100.0, 0.75)     # 25,875 to 26,025; buffer 10
    decision, _ = run(ist(17, 11, 0), cost=38.0, close=25860.0, band=narrow)
    assert decision.metrics["lower_trigger"] == pytest.approx(max(25875.0 - 10.0, 25850.0))
    assert decision.metrics["upper_trigger"] == pytest.approx(min(26025.0 + 10.0, 26050.0))
    assert decision.reason.value == "BAND_BREAK_DOWN"      # 25,860 is below 25,865


def test_a_band_break_with_stale_quotes_exits_protectively_but_without_a_break_it_still_defers():
    stale = run(ist(17, 10, 0), cost=38.0, close=25791.15, age=600)[0]
    assert (stale.action, stale.reason.value, stale.alert) == (ExitAction.EXIT, "BAND_BREAK_DOWN", True)
    assert len(stale.orders) == 4
    calm = run(ist(17, 10, 0), cost=38.0, close=25950.0, age=600)[0]
    assert (calm.action, calm.reason) == (ExitAction.DEFER, ExitReason.STALE_QUOTES_DEFERRED)
    assert calm.metrics["lower_trigger"] == pytest.approx(25850.0)     # reported on a deferred bar too


def test_a_band_break_and_the_hard_stop_on_the_same_bar_give_the_band_break():
    both = run(ist(17, 10, 0), cost=46.0, close=25791.15)[0]            # loss 6 >= 5 (50% of max loss 10)
    assert both.reason.value == "BAND_BREAK_DOWN"
    stop_only = run(ist(17, 10, 0), cost=46.0, close=25950.0)[0]
    assert stop_only.reason == ExitReason.HARD_STOP_LOSS


def test_expiry_day_1445_still_wins_over_a_band_break():
    decision, _ = run(ist(22, 14, 45), cost=38.0, close=25791.15)
    assert decision.reason == ExitReason.EXPIRY_TIME_EXIT
    earlier, _ = run(ist(22, 14, 30), cost=38.0, close=25791.15)
    assert earlier.reason.value == "BAND_BREAK_DOWN"


def test_the_stale_quote_emergency_exit_and_session_holds_are_returned_as_they_are():
    # Spot 300 points beyond the short with stale quotes is the gate's own emergency exit; the wrapper leaves it.
    parameters = {**ON}
    when = ist(17, 10, 0)
    decision, _ = gate_runtime.evaluate_exit_with_band(
        gate(parameters), position(), snapshot(when, 38.0, age=600, spot=25500.0), None, entry_band=BAND,
        bar_close=25500.0, bar_end=when, parameters=parameters,
    )
    assert decision.reason == ExitReason.STALE_QUOTES_EMERGENCY_EXIT
    outside, _ = run(ist(17, 8, 0), cost=38.0, close=25791.15)
    assert outside.reason == ExitReason.OUTSIDE_SESSION and "lower_trigger" not in outside.metrics


def test_a_single_sided_spread_watches_only_the_side_it_sold():
    puts = (LEGS[0], LEGS[1])
    decision, _ = gate_runtime.evaluate_exit_with_band(
        gate(), position(puts, "PUT_CREDIT_SPREAD"),
        gate_runtime.build_snapshot(bar_end=ist(17, 11, 0), spot=26200.0, atr14=320.43, quotes={
            "LP": {"bid": 69.5, "ask": 70.5, "observed_at": ist(17, 10, 59)},
            "SP": {"bid": 99.5, "ask": 100.5, "observed_at": ist(17, 10, 59)}}),
        None, entry_band=BAND, bar_close=26300.0, bar_end=ist(17, 11, 0), parameters=ON,
    )
    assert decision.reason == ExitReason.HOLD                       # a rally is no reason to leave a put spread
    assert "upper_trigger" not in decision.metrics and decision.metrics["lower_trigger"] == pytest.approx(25850.0)


def test_no_entry_band_means_no_band_exit_and_the_gate_decision_is_unchanged():
    plain = gate().evaluate(position(), snapshot(ist(17, 10, 0), 38.0), gate_runtime.PositionState.from_dict(None))
    decision, _ = run(ist(17, 10, 0), cost=38.0, close=25791.15, band=None, parameters=NO_LOCK)
    assert without_exec_profit(decision) == plain


# ------------------------------------------------------------------------------------------ BAND profile
def test_the_band_profile_has_the_stop_and_the_time_exit_but_no_favourable_exits():
    profile, config = gate_runtime.exit_config({"exit_profile": "BAND", "exit_stop_loss_fraction": 0.4}, "IRON_CONDOR",
                                               lot_units=65)
    assert profile == "BAND" and "BAND" in gate_runtime.EXIT_PROFILES
    assert config.stop_loss_fraction_of_max_loss == 0.4
    assert (config.profit_lock_capture, config.expiry_eve_lock_capture, config.giveback_arm_capture) == (None, None, None)
    # The auto selector's default profile is still MAX_EV and strategy B's FAVOURABLE.
    assert gate_runtime.exit_config({}, gate_runtime.AUTO_KEY, lot_units=65)[0] == "MAX_EV"
    assert gate_runtime.exit_config({}, "IRON_CONDOR", lot_units=65)[0] == "FAVOURABLE"


def test_the_band_profile_holds_at_6875_and_exits_at_70_percent_captured():
    parameters = {"exit_profile": "BAND"}
    hold, _ = run(ist(17, 11, 5), cost=12.5, close=25950.0, parameters=parameters)
    assert (hold.action, hold.reason) == (ExitAction.HOLD, ExitReason.HOLD)
    done, _ = run(ist(17, 11, 5), cost=12.0, close=25950.0, parameters=parameters)
    assert (done.action, done.reason.value) == (ExitAction.EXIT, "PROFIT_TARGET_70")
    assert done.alert is False
    assert done.orders[0].limit_price == pytest.approx(100.5, abs=0.06)     # mid + 0.5, not the protective 3.0
    assert done.metrics["capture"] >= 0.70


def test_the_profit_target_is_not_protective_and_follows_the_parameter():
    done, _ = run(ist(17, 11, 5), cost=14.0, close=25950.0, parameters={"exit_profile": "BAND", "band_profit_target_capture": 0.65})
    assert done.reason.value == "PROFIT_TARGET_65"
    assert isinstance(done.reason, gate_runtime.BandExitReason)
    # A normal (not protective) limit sits one offset from the mid, not three.
    assert done.orders[0].limit_price == pytest.approx(100.5, abs=0.06) and done.alert is False


def test_the_target_needs_the_band_profile_and_a_plain_hold():
    other = run(ist(17, 11, 5), cost=12.0, close=25950.0, parameters={"exit_profile": "MAX_EV"})[0]
    assert other.reason == ExitReason.HOLD                           # max-EV has no profit target
    # A stop beats the target: the wrapper only turns a plain HOLD into the target.
    stale = run(ist(17, 11, 5), cost=12.0, close=25950.0, parameters={"exit_profile": "BAND"}, age=600)[0]
    assert stale.reason == ExitReason.STALE_QUOTES_DEFERRED


def test_the_band_profile_without_the_band_switch_keeps_the_target_but_adds_no_band_metrics():
    parameters = {"exit_profile": "BAND", "band_exit_enabled": False}
    decision, _ = gate_runtime.evaluate_exit_with_band(
        gate(parameters), position(), snapshot(ist(17, 11, 5), 12.0), None, entry_band=BAND, bar_close=25791.15,
        bar_end=ist(17, 11, 5), parameters=parameters,
    )
    assert decision.reason.value == "PROFIT_TARGET_70" and "lower_trigger" not in decision.metrics


def test_profit_target_reasons_for_any_number_are_valid_codes():
    reason = gate_runtime.BandExitReason("PROFIT_TARGET_85")
    assert reason.value == "PROFIT_TARGET_85" and gate_runtime.BandExitReason("PROFIT_TARGET_85") is reason
    assert gate_runtime.BandExitReason.BAND_BREAK_UP.value == "BAND_BREAK_UP"
    with pytest.raises(ValueError):
        gate_runtime.BandExitReason("PROFIT_TARGET_")


# ----------------------------------------------------------------------------------- switches off = today
SCENARIOS = [
    (ist(17, 10, 0), 38.0, 25791.15), (ist(17, 10, 5), 38.0, 25791.15), (ist(17, 11, 30), 46.0, 25791.15),
    (ist(17, 10, 15), 12.0, 25950.0), (ist(22, 14, 45), 38.0, 25791.15), (ist(17, 10, 0), 38.0, 26200.0),
]


def without_exec_profit(decision):
    """The wrapper adds one reporting figure, `locked_profit_exec_rs` (phase 7); every other byte is the gate's own."""
    metrics = {key: value for key, value in decision.metrics.items() if key != "locked_profit_exec_rs"}
    return replace(decision, metrics=metrics)


@pytest.mark.parametrize("profile", ["FAVOURABLE", "MAX_EV"])
@pytest.mark.parametrize("when,cost,close", SCENARIOS)
def test_with_the_switch_off_decisions_and_gate_state_equal_the_plain_gate(profile, when, cost, close):
    parameters = {"exit_profile": profile, **NO_LOCK}
    plain_gate, plain_position = gate(parameters), position()
    plain = [gate_runtime.evaluate_exit(plain_gate, plain_position, snapshot(when, cost), None)]
    wrapped = [gate_runtime.evaluate_exit_with_band(
        gate(parameters), position(), snapshot(when, cost), None, entry_band=BAND, bar_close=close, bar_end=when,
        parameters=parameters,
    )]
    assert [(without_exec_profit(decision), state) for decision, state in wrapped] == plain


def test_the_gate_state_moves_the_same_with_the_switch_on():
    """The wrapper always runs the gate first, so the state after a band exit is the state the plain gate leaves."""
    when = ist(17, 10, 0)
    plain_decision, plain_saved = gate_runtime.evaluate_exit(gate(), position(), snapshot(when, 38.0), None)
    decision, saved = run(when, cost=38.0, close=25791.15, parameters=NO_LOCK)
    assert decision.reason.value == "BAND_BREAK_DOWN" and saved == plain_saved


def test_a_retried_bar_does_not_double_count_with_the_band_wrapper():
    when = ist(17, 10, 0)
    first, saved = run(when, cost=38.0, close=25950.0)
    again, saved_again = run(when, cost=38.0, close=25950.0, saved=saved)
    assert saved_again["after"] == saved["after"] and saved_again["after"]["bars_evaluated"] == 1
    assert again == first


# --------------------------------------------------------------------------------- stop recording state
def test_only_stops_and_band_breaks_are_recorded_for_the_cooldown():
    from apps.strategies.option_analytics import band_gate

    assert band_gate.STOP_REASONS == frozenset({"HARD_STOP_LOSS", "BAND_BREAK_DOWN", "BAND_BREAK_UP"})


def test_record_stop_writes_ist_iso_into_the_state_fragment():
    from apps.strategies.option_analytics import band_gate

    at = datetime(2026, 12, 17, 4, 30, tzinfo=UTC)
    state = band_gate.record_stop({}, "IRON_CONDOR", at)
    assert state == {"stops": {"IRON_CONDOR": "2026-12-17T10:00:00+05:30"}, "last_eval": {}}
    again = band_gate.record_stop({"band_cooldown": state}, "IRON_CONDOR", at + timedelta(hours=1))
    assert again["stops"]["IRON_CONDOR"] == "2026-12-17T11:00:00+05:30"
    book = band_gate.cooldown_from_state({"band_cooldown": again})
    assert book.blocked("IRON_CONDOR", datetime(2026, 12, 17, 12, 0, tzinfo=IST), band_engine.BandEngineConfig())


# ---------------------------------------------------------------------------- touch breach measure (6)
def _breach(measure=None, **extra):
    from apps.strategies.option_analytics.entry_signal import breach_probabilities

    now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
    kwargs = dict(spot=25900.0, observed_at=now, observation={}, expiry=now.date() + timedelta(days=5), volatility=0.14,
                  paths=10000, steps=50, short_put_strike=25700.0, short_call_strike=26100.0, drift=0.056)
    kwargs.update(extra)
    if measure is not None:
        kwargs["measure"] = measure
    return breach_probabilities(**kwargs)


def test_the_default_breach_measure_changes_no_number_and_adds_no_key():
    assert _breach() == _breach("SETTLEMENT")
    assert "breach_measure" not in _breach()
    assert _breach()["breach_probability_method"] == "DETERMINISTIC_GBM_TERMINAL_CONTRACT_IV"


def test_touch_is_twice_the_settlement_probability_on_each_side_capped_at_one():
    settle, touch = _breach(), _breach("TOUCH")
    assert settle["available"] and touch["available"]
    for key in ("upper_breach_probability", "lower_breach_probability"):
        assert touch[key] == pytest.approx(min(1.0, 2 * settle[key]), abs=1e-6)
    assert touch["either_breach_probability"] == pytest.approx(
        min(1.0, touch["upper_breach_probability"] + touch["lower_breach_probability"]), abs=1e-6)
    assert touch["strike_breach"]["upper_breach_probability"] == pytest.approx(
        min(1.0, 2 * settle["strike_breach"]["upper_breach_probability"]), abs=1e-6)
    assert touch["breach_measure"] == "TOUCH" and "TOUCH" in touch["breach_probability_method"]
    # "Settles in the money" is a settlement fact whatever the measure; it is not doubled.
    assert touch["moneyness"] == settle["moneyness"]


def test_touch_is_capped_at_one():
    near = _breach("TOUCH", short_put_strike=25890.0, short_call_strike=25910.0)
    assert near["upper_breach_probability"] <= 1.0 and near["lower_breach_probability"] <= 1.0
    assert near["either_breach_probability"] <= 1.0


def test_a_single_sided_spread_doubles_its_one_side():
    settle = _breach(short_call_strike=None)
    touch = _breach("TOUCH", short_call_strike=None)
    assert touch["upper_breach_probability"] is None
    assert touch["lower_breach_probability"] == pytest.approx(min(1.0, 2 * settle["lower_breach_probability"]), abs=1e-6)
    assert touch["either_breach_probability"] == touch["lower_breach_probability"]


def test_the_measure_comes_from_the_rps_breach_measure_parameter():
    from apps.strategies.option_analytics.entry_signal import EntrySignalConfig

    assert EntrySignalConfig.from_parameters({}).breach_measure == "SETTLEMENT"
    assert EntrySignalConfig.from_parameters({"rps_breach_measure": "touch"}).breach_measure == "TOUCH"
    with pytest.raises(ValueError):
        EntrySignalConfig.from_parameters({"rps_breach_measure": "BARRIER"})


# ------------------------------------------------------------------------------------------- parameters
def test_the_new_parameters_are_in_the_presets_and_the_schema_at_their_off_defaults():
    import json
    from pathlib import Path

    from apps.strategies import option_templates

    base = json.loads((Path(option_templates.__file__).parent / "risk_profile_presets.json").read_text())["base"]
    defaults = {"band_exit_enabled": False, "band_exit_buffer_atr": 0.10, "band_profit_target_capture": 0.70,
                "rps_breach_measure": "SETTLEMENT"}
    properties = option_templates.option_parameter_schema()["properties"]
    for key, value in defaults.items():
        assert base[key] == value and option_templates.COMMON_DEFAULTS[key] == value and key in properties
    assert "BAND" in properties["exit_profile"]["enum"]
    assert properties["rps_breach_measure"]["enum"] == ["SETTLEMENT", "TOUCH"]
    assert base["exit_profile"] == "DEFAULT"          # the default profile is not changed


def test_the_buffer_parameter_sets_the_trigger_distance():
    wide, _ = run(ist(17, 11, 0), cost=38.0, close=25950.0, parameters={"band_exit_buffer_atr": 0.5},
                  band=band_engine.BandContext(date(2026, 12, 15), 25950.0, 100.0, 0.75))
    assert wide.metrics["lower_trigger"] == pytest.approx(max(25875.0 - 50.0, 25850.0))


# ------------------------------------------------------------------------------------------- live wiring
def _live_helpers():
    from tests import test_exit_gate_wiring as base

    return base


def _entry_band(instance, *, row=True):
    """Give the live fixture condor (shorts 25,150 / 25,350) an entry band: 25,025 to 25,475, ATR14 300."""
    from apps.strategies.models import SessionBand

    context = band_engine.BandContext(date(2026, 11, 12), 25250.0, 300.0, 0.75)
    if row:
        SessionBand.objects.create(
            instrument=instance.instrument, session_date=context.session, band_id=context.band_id, k=0.75,
            prior_session_date=date(2026, 11, 11), prior_close=25250.0, atr14=300.0, support=context.sup,
            resistance=context.res, computed_at=datetime(2026, 11, 12, 3, 30, tzinfo=UTC), stale=False,
        )
    instance.state_data = {**instance.state_data, "entry_band_id": context.band_id}
    instance.save(update_fields=["state_data"])
    return context


def _exit_context(monkeypatch, settings, instance, when, cost, close, **client):
    from datetime import timedelta as delta
    from apps.strategies.option_execution import prepare_exit_context

    base = _live_helpers()
    settings.OPTION_CHAIN_PROVIDER = "IBKR"
    monkeypatch.setattr("apps.strategies.option_execution.IBKROptionChainClient",
                        base._quotes_client(cost, observed=when - delta(seconds=5), **client))
    return prepare_exit_context(instance, {"window_end": when.astimezone(UTC).isoformat(), "close": str(close)})


@pytest.mark.django_db
def test_live_a_15_minute_close_beyond_the_entry_band_triggers_exits_the_condor(monkeypatch, settings):
    base = _live_helpers()
    instance, _ = base._holding_condor(parameters=ON)
    _entry_band(instance)
    # The quote spot (25,209) is inside the triggers; only the bar's close (25,140) is below the short put 25,150.
    context = _exit_context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 0), 27.70, "25140")
    gate = context["exit_gate"]
    assert (context["status"], gate["action"], gate["reason"]) == ("EXIT_GATE_EXIT", "EXIT", "BAND_BREAK_DOWN")
    assert gate["metrics"]["bar_close"] == 25140.0 and gate["metrics"]["lower_trigger"] == pytest.approx(25150.0)
    assert gate["metrics"]["entry_band_id"] == instance.state_data["entry_band_id"]
    assert [order["action"] for order in gate["orders"]] == ["BUY", "BUY", "SELL", "SELL"]


@pytest.mark.django_db
def test_live_the_same_close_on_a_bar_that_is_not_a_15_minute_close_holds(monkeypatch, settings):
    base = _live_helpers()
    instance, _ = base._holding_condor(parameters=ON)
    _entry_band(instance)
    context = _exit_context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 5), 27.70, "25140")
    assert (context["status"], context["exit_gate"]["reason"]) == ("HOLDING", "HOLD")
    assert context["exit_gate"]["metrics"]["band_check_ran"] == 0.0


@pytest.mark.django_db
def test_live_with_the_switch_off_the_same_bar_holds_and_the_payload_is_unchanged(monkeypatch, settings):
    base = _live_helpers()
    instance, _ = base._holding_condor()
    _entry_band(instance)
    context = _exit_context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 0), 27.70, "25140")
    assert (context["status"], context["exit_gate"]["reason"]) == ("HOLDING", "HOLD")
    assert "lower_trigger" not in context["exit_gate"]["metrics"]


@pytest.mark.django_db
def test_live_the_entry_band_is_read_by_id_even_when_its_row_is_gone(monkeypatch, settings):
    base = _live_helpers()
    instance, _ = base._holding_condor(parameters=ON)
    _entry_band(instance, row=False)             # the id carries the session, close and ATR14
    context = _exit_context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 0), 27.70, "25140")
    assert context["exit_gate"]["reason"] == "BAND_BREAK_DOWN"


@pytest.mark.django_db
def test_live_a_trade_with_no_entry_band_has_no_band_exit(monkeypatch, settings):
    base = _live_helpers()
    instance, _ = base._holding_condor(parameters=ON)
    context = _exit_context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 0), 27.70, "25140")
    assert (context["status"], context["exit_gate"]["reason"]) == ("HOLDING", "HOLD")


@pytest.mark.django_db
def test_live_the_band_profile_takes_the_profit_target(monkeypatch, settings):
    base = _live_helpers()
    instance, _ = base._holding_condor(parameters={"exit_profile": "BAND"})
    context = _exit_context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 0), 11.0, "25209")
    gate = context["exit_gate"]
    assert (context["status"], gate["reason"], gate["profile"]) == ("EXIT_GATE_EXIT", "PROFIT_TARGET_70", "BAND")


@pytest.mark.django_db
def test_the_plugin_records_a_band_break_a_hard_stop_and_nothing_else_for_the_cooldown(monkeypatch, settings):
    base = _live_helpers()
    stopped, _ = base._holding_condor(parameters=ON)
    _entry_band(stopped)
    context = _exit_context(monkeypatch, settings, stopped, base._ist(2026, 11, 16, 11, 0), 27.70, "25140")
    run_ = base._bar(stopped, base._ist(2026, 11, 16, 11, 0), context)
    assert run_.signal.signal_type == "EXIT_OPTIONS"
    stopped.refresh_from_db()
    assert stopped.state_data["exit_reason_codes"] == ["BAND_BREAK_DOWN"]
    assert stopped.state_data["band_cooldown"]["stops"] == {"IRON_CONDOR": "2026-11-16T11:00:00+05:30"}

    hard, _ = base._holding_condor()
    context = _exit_context(monkeypatch, settings, hard, base._ist(2026, 11, 16, 11, 5), 44.10, "25209")
    base._bar(hard, base._ist(2026, 11, 16, 11, 5), context)
    hard.refresh_from_db()
    assert hard.state_data["exit_reason_codes"] == ["HARD_STOP_LOSS"]
    assert hard.state_data["band_cooldown"]["stops"] == {"IRON_CONDOR": "2026-11-16T11:05:00+05:30"}

    calm, _ = base._holding_condor()
    context = _exit_context(monkeypatch, settings, calm, base._ist(2026, 11, 16, 14, 50), 6.0, "25209")
    assert context["exit_gate"]["action"] == "EXIT" and context["exit_gate"]["reason"] != "HARD_STOP_LOSS"
    base._bar(calm, base._ist(2026, 11, 16, 14, 50), context)
    calm.refresh_from_db()
    assert "band_cooldown" not in calm.state_data


@pytest.mark.django_db
def test_a_recorded_stop_survives_the_exit_reset_and_blocks_the_gate_later_that_session(monkeypatch, settings):
    from apps.strategies.framework import evaluate_instance
    from apps.strategies.models import StrategyAttributedPosition
    from apps.strategies.option_analytics import band_gate

    base = _live_helpers()
    instance, _ = base._holding_condor(parameters=ON)
    _entry_band(instance)
    context = _exit_context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 11, 0), 27.70, "25140")
    base._bar(instance, base._ist(2026, 11, 16, 11, 0), context)
    StrategyAttributedPosition.objects.filter(strategy_instance=instance).delete()      # the exit orders filled
    evaluate_instance(
        instance, bar={"bar_id": "after", "window_end": "2026-11-16T05:35:00+00:00", "is_final": True,
                       "option_context": {"status": "ENTRY_GATE_CLOSED", "reason": "RPS below floor"}},
        indicators={}, event_id="after",
    )
    instance.refresh_from_db()
    assert "exit_requested" not in instance.state_data and "legs" not in instance.state_data
    book = band_gate.cooldown_from_state(instance.state_data)
    config = band_engine.BandEngineConfig(check_cooldown=True)
    assert book.blocked("IRON_CONDOR", base._ist(2026, 11, 16, 12, 30), config)
    assert not book.blocked("IRON_CONDOR", base._ist(2026, 11, 17, 9, 30), config)


# ---------------------------------------------------------------------------------------------- replay
class _Chain:
    """Just what the replay's exit gate reads: the spot and each held leg's bid/ask."""

    max_quote_age = timedelta(minutes=5)

    def __init__(self, spot, cost):
        self._spot, self._cost = spot, cost

    def spot(self, at):
        return Decimal(str(self._spot))

    def leg_quote(self, expiration, strike, right, at):
        mids = {25800: 70.0, 25850: 100.0, 26100: 49.65, 26050: self._cost - 30.0 + 49.65}
        mid = mids[int(strike)]
        return {"bid": Decimal(str(mid - 0.5)), "ask": Decimal(str(mid + 0.5)), "observed_at": at}


def _replay_strategy(parameters, *, band=BAND):
    from datetime import time

    from apps.backtest.replay.strategy import ReplayStrategy
    from apps.strategies.option_analytics import session_band

    strategy = ReplayStrategy(definition_key="IRON_CONDOR", parameters={"lots": 1, **parameters}, timeframe="5m",
                              capital=Decimal("1000000"), broker=None, daily_fill_after=time(9, 15))
    record = session_band.BandRecord(
        session_date=band.session, band_id=band.band_id, k=0.75, prior_session_date=date(2026, 12, 14),
        prior_close=band.prior_close, atr14=band.atr14, support=band.sup, resistance=band.res,
        computed_at=datetime(2026, 12, 15, 9, 0, tzinfo=IST), stale=False,
    )
    legs = [{"key": f"{conid}", "role": role, "side": "BUY" if sign > 0 else "SELL", "right": right,
             "strike": str(strike), "expiration": EXPIRY.isoformat(), "lot_size": 65, "multiplier": "1",
             "quantity": Decimal(sign * 65), "entry_price": Decimal(str(price)), "open": True}
            for conid, strike, right, sign, price in LEGS
            for role in [("long_" if sign > 0 else "short_") + ("put" if right == "P" else "call")]]
    strategy.position = {
        "structure": "IRON_CONDOR", "expiry": EXPIRY.isoformat(), "opened_date": date(2026, 12, 15), "legs": legs,
        "gate": None, "gate_state": None, "exit": None, "atr14": 320.43, "band_id": band.band_id,
        "entry_band": record, "evidence": {}, "entry_score": "70", "decided_at": ist(15, 15, 0),
    }
    strategy.chain = _Chain(25791.15, 38.0)
    strategy._work_exit = lambda after: None
    return strategy


def test_replay_a_band_break_exits_and_records_the_stop_in_the_run_cooldown():
    strategy = _replay_strategy(ON)
    outcome = strategy._on_hold(ist(17, 10, 0))
    assert (outcome["status"], outcome["exit_code"]) == ("EXIT", "BAND_BREAK_DOWN")
    assert strategy.position["exit"]["evidence"]["metrics"]["bar_close"] == 25791.15
    assert strategy.cooldown_book.stops == {"IRON_CONDOR": ist(17, 10, 0)}


def test_replay_a_bar_that_is_not_a_15_minute_close_holds():
    strategy = _replay_strategy(ON)
    assert strategy._on_hold(ist(17, 10, 5))["status"] == "HOLD"
    assert strategy.cooldown_book.stops == {}


def test_replay_with_the_switch_off_the_same_bar_holds():
    strategy = _replay_strategy({})
    assert strategy._on_hold(ist(17, 10, 0))["status"] == "HOLD"


def test_replay_a_hard_stop_is_recorded_too_and_a_target_is_not():
    stop = _replay_strategy({})
    stop.chain = _Chain(25950.0, 46.0)
    assert stop._on_hold(ist(17, 10, 0))["exit_code"] == "HARD_STOP_LOSS"
    assert stop.cooldown_book.stops == {"IRON_CONDOR": ist(17, 10, 0)}
    target = _replay_strategy({"exit_profile": "BAND"})
    target.chain = _Chain(25950.0, 12.0)
    assert target._on_hold(ist(17, 10, 0))["exit_code"] == "PROFIT_TARGET_70"
    assert target.cooldown_book.stops == {}
