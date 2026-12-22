"""Mark validation in the exit wrapper, and the running P&L without part-filled points (ATR band plan, phase 6).

The gate fixture is trade 2 of the report (see `test_band_exit_wiring.py`): credit 40.00, wings 50, max loss 10.00, stop at
5.00 of loss (cost to close 45.00), 65 units. `band_marks_validation` ships off. With it off, no decision and no byte of
gate state may change.

The running-P&L fixture is the four-leg condor of `test_strategy_reporting.py`: entry prices 20 / 60 / 55 / 18, 50 per
contract, so the credit is 77 points on a width of 100 (max loss 23 points, 1,150 rupees; max profit 3,850).
"""

from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal

import pytest

from apps.allocation.models import OrderIntentAttribution
from apps.oms.models import Order, OrderIntent
from apps.oms.services import apply_execution
from apps.strategies.option_analytics import gate_runtime
from apps.strategies.option_analytics.finflock_options import IST, ExitAction, ExitGate, ExitReason
from tests.test_band_exit_wiring import BAND, EXPIRY, LEGS, ist, position
from tests.test_strategy_reporting import _auto_selector, _enter_condor, _mark, _option, _portfolio, _underlying

D = Decimal
UTC = datetime_timezone.utc

ON = {"band_marks_validation": True}


def quotes_for(when, cost, *, age=5, wide=(), skew=None):
    """Mids that close the structure for `cost` points (put spread 30, call side moves). `wide` legs get a 60% spread."""
    mids = {"LP": 70.0, "SP": 100.0, "LC": 49.65}
    mids["SC"] = cost - 30.0 + 49.65
    out = {}
    for conid, _k, _r, _s, _p in LEGS:
        half = mids[conid] * (0.30 if conid in wide else 0.005)
        out[conid] = {"bid": mids[conid] - half, "ask": mids[conid] + half,
                      "observed_at": when - timedelta(seconds=age)}
    return out


def run(when, cost, close, parameters=None, *, profile=None, wide=(), age=5, delayed=False, with_band=True):
    parameters = {**({"exit_profile": profile} if profile else {}), **(parameters or {})}
    config_profile, config = gate_runtime.exit_config(
        parameters, "IRON_CONDOR", lot_units=65, delayed_quotes=delayed, delayed_max_age=930.0 if delayed else None,
    )
    gate = ExitGate(config, gate_runtime.nse_calendar())
    snap = gate_runtime.build_snapshot(bar_end=when, spot=25900.0, quotes=quotes_for(when, cost, age=age, wide=wide),
                                       atr14=320.43)
    return gate_runtime.evaluate_exit_with_band(
        gate, position(), snap, None, entry_band=BAND if with_band else None, bar_close=close, bar_end=when,
        parameters=parameters,
    )


# ------------------------------------------------------------------------------------------------ the exit gate
def test_a_hard_stop_on_invalid_marks_is_deferred_not_taken():
    # Cost 46 is a 6-point loss: past the 5-point stop. One leg's book is 60% wide, so the marks cannot be trusted.
    decision, _ = run(ist(17, 10, 5), 46.0, 25950.0, ON, wide=("SC",))
    assert (decision.action, decision.reason.value) == (ExitAction.DEFER, "MARKS_INVALID")
    assert decision.alert is True and decision.orders == ()
    assert decision.metrics["marks_valid"] == 0.0
    assert "WIDE" in decision.detail and "HARD_STOP_LOSS" in decision.detail


def test_the_same_stop_on_valid_marks_exits():
    decision, _ = run(ist(17, 10, 5), 46.0, 25950.0, ON)
    assert (decision.action, decision.reason) == (ExitAction.EXIT, ExitReason.HARD_STOP_LOSS)
    assert decision.metrics["marks_valid"] == 1.0


def test_a_cost_to_close_beyond_the_width_is_invalid():
    # 52 points to close a 50-point structure cannot be a real price.
    decision, _ = run(ist(17, 10, 5), 52.0, 25950.0, ON)
    assert (decision.action, decision.reason.value) == (ExitAction.DEFER, "MARKS_INVALID")
    assert "COST_OUT_OF_RANGE" in decision.detail


def test_a_band_break_still_exits_on_invalid_marks():
    decision, _ = run(ist(17, 10, 0), 46.0, 25791.15, {**ON, "band_exit_enabled": True}, wide=("SC",))
    assert (decision.action, decision.reason.value) == (ExitAction.EXIT, "BAND_BREAK_DOWN")


def test_a_band_break_without_the_band_switch_does_not_rescue_invalid_marks():
    decision, _ = run(ist(17, 10, 0), 46.0, 25791.15, ON, wide=("SC",))
    assert decision.reason.value == "MARKS_INVALID"


def test_the_expiry_day_time_exit_is_never_deferred():
    decision, _ = run(ist(22, 14, 45, 12), 20.0, 25900.0, ON, wide=("SC",))
    assert decision.reason == ExitReason.EXPIRY_TIME_EXIT and decision.action == ExitAction.EXIT


def test_a_hold_on_invalid_marks_stays_a_hold_and_reports_it():
    decision, _ = run(ist(17, 10, 5), 38.0, 25950.0, ON, wide=("SC",))
    assert (decision.action, decision.reason) == (ExitAction.HOLD, ExitReason.HOLD)
    assert decision.metrics["marks_valid"] == 0.0


def test_a_favourable_exit_on_invalid_marks_is_deferred():
    # 91% captured on the default favourable profile locks the profit on valid marks.
    valid, _ = run(ist(16, 10, 5), 3.6, 25950.0, ON)
    assert valid.reason == ExitReason.PROFIT_LOCK
    invalid, _ = run(ist(16, 10, 5), 3.6, 25950.0, ON, wide=("SC",))
    assert (invalid.action, invalid.reason.value) == (ExitAction.DEFER, "MARKS_INVALID")


def test_the_band_profile_target_is_deferred_on_invalid_marks_and_taken_on_valid_ones():
    params = {**ON, "exit_profile": "BAND"}
    assert run(ist(16, 10, 5), 12.0, 25950.0, params)[0].reason.value == "PROFIT_TARGET_70"
    assert run(ist(16, 10, 5), 12.0, 25950.0, params, wide=("SP",))[0].reason.value == "MARKS_INVALID"


def test_a_delayed_session_is_not_flagged_stale_by_the_marks_check():
    # 600 s old quotes are inside the engine's 930 s delayed allowance, which the gate honours; so must the marks check.
    decision, _ = run(ist(17, 10, 5), 46.0, 25950.0, ON, age=600, delayed=True)
    assert decision.reason == ExitReason.HARD_STOP_LOSS and decision.metrics["marks_valid"] == 1.0


def test_a_missing_marks_decision_never_defers_a_stale_quote_deferral_twice():
    decision, _ = run(ist(17, 10, 5), 46.0, 25950.0, ON, age=600)
    assert decision.reason == ExitReason.STALE_QUOTES_DEFERRED     # the gate's own deferral, untouched


@pytest.mark.parametrize("cost,close,profile", [(46.0, 25950.0, None), (38.0, 25950.0, None), (12.0, 25950.0, "BAND"),
                                                (46.0, 25791.15, None), (3.6, 25950.0, None)])
def test_with_the_switch_off_invalid_marks_change_nothing(cost, close, profile):
    when = ist(17, 10, 0)
    # The condor profit lock (22 Dec 2026) reads tradable prices, so a wide book moves its numbers; it is off here so the
    # test still isolates the marks switch. tests/test_condor_profit_lock.py covers the lock.
    base = {"band_exit_enabled": True, "condor_profit_lock_enabled": False}
    off, saved_off = run(when, cost, close, base, profile=profile, wide=("SC",))
    plain, saved_plain = run(when, cost, close, base, profile=profile)
    assert (off.action, off.reason, off.detail, off.orders) == (plain.action, plain.reason, plain.detail, plain.orders)
    assert "marks_valid" not in off.metrics
    assert saved_off == saved_plain


def test_the_switch_does_not_move_the_gate_state():
    when = ist(17, 10, 5)
    assert run(when, 46.0, 25950.0, ON, wide=("SC",))[1] == run(when, 46.0, 25950.0, {}, wide=("SC",))[1]


def test_a_gate_decision_that_is_not_an_exit_is_not_touched_by_valid_marks():
    on, _ = run(ist(17, 10, 5), 38.0, 25950.0, ON)
    off, _ = run(ist(17, 10, 5), 38.0, 25950.0, {})
    assert (on.action, on.reason, on.detail) == (off.action, off.reason, off.detail)


# ------------------------------------------------------------------------------------------- the running P&L
def _condor():
    portfolio, underlying = _portfolio(), _underlying()
    instance = _auto_selector(portfolio, underlying)
    legs = [_option(underlying, 21600, "P", 1), _option(underlying, 21700, "P", 2),
            _option(underlying, 22300, "C", 3), _option(underlying, 22400, "C", 4)]
    start = datetime(2026, 9, 4, 10, 0, tzinfo=UTC)
    _enter_condor(portfolio, underlying, instance, legs, when=start)
    instance.refresh_from_db()
    return portfolio, underlying, instance, legs, start


def _run_fill(portfolio, instrument, side, quantity, price, key, *, instance, delta, when, run):
    """A fill that belongs to a rebalance run (the entry or the exit decision), as the engine's own fills do."""
    intent = OrderIntent.objects.create(
        portfolio=portfolio, instrument=instrument, side=side, quantity=quantity, reference_price=price, eligible=True,
        idempotency_key=key, rebalance=run,
    )
    OrderIntentAttribution.objects.create(order_intent=intent, strategy_instance=instance, target_delta=delta,
                                          allocated_quantity=delta)
    order = Order.objects.create(intent=intent, internal_id=key, status="ACKNOWLEDGED", quantity=quantity)
    apply_execution(order, {"execution_id": f"{key}-fill", "quantity": str(quantity), "price": str(price),
                            "commission": "2", "currency": "INR", "executed_at": when})


def _rebalance(portfolio, name):
    from apps.allocation.models import RebalanceRun

    fields = {field.name for field in RebalanceRun._meta.get_fields()}
    kwargs = {"portfolio": portfolio}
    for key, value in (("status", "COMPLETED"), ("phase", "COMPLETE"), ("idempotency_key", name), ("snapshot", {}),
                       ("trigger", "TEST"), ("reason", name)):
        if key in fields:
            kwargs[key] = value
    return RebalanceRun.objects.create(**kwargs)


def _trade_with_staged_exit(portfolio, instance, legs, start):
    long_put, short_put, short_call, long_call = legs
    entry, exit_ = _rebalance(portfolio, "entry"), _rebalance(portfolio, "exit")
    t = start + timedelta(minutes=2)
    # Entry: hedges first, shorts a minute later.
    _run_fill(portfolio, long_put, "BUY", 1, 20, "e-lp", instance=instance, delta=D(1), when=t, run=entry)
    _run_fill(portfolio, long_call, "BUY", 1, 18, "e-lc", instance=instance, delta=D(1), when=t + timedelta(seconds=5), run=entry)
    _run_fill(portfolio, short_put, "SELL", 1, 60, "e-sp", instance=instance, delta=D(-1), when=t + timedelta(minutes=1), run=entry)
    _run_fill(portfolio, short_call, "SELL", 1, 55, "e-sc", instance=instance, delta=D(-1), when=t + timedelta(minutes=1, seconds=5), run=entry)
    # Exit on 15 Dec's pattern: shorts bought back first, the wings sold six minutes later.
    x = start + timedelta(days=1)
    _run_fill(portfolio, short_put, "BUY", 1, 8, "x-sp", instance=instance, delta=D(1), when=x, run=exit_)
    _run_fill(portfolio, short_call, "BUY", 1, 6, "x-sc", instance=instance, delta=D(1), when=x + timedelta(seconds=7), run=exit_)
    _run_fill(portfolio, long_put, "SELL", 1, 3, "x-lp", instance=instance, delta=D(-1), when=x + timedelta(minutes=6), run=exit_)
    _run_fill(portfolio, long_call, "SELL", 1, 2, "x-lc", instance=instance, delta=D(-1), when=x + timedelta(minutes=6, seconds=2), run=exit_)
    return t, x


@pytest.mark.django_db
def test_the_running_pnl_has_no_point_between_the_first_and_last_fill_of_an_entry_or_exit():
    from apps.strategies.reporting import strategy_pnl

    portfolio, _u, instance, legs, start = _condor()
    entry_end, exit_start = _trade_with_staged_exit(portfolio, instance, legs, start)
    old = strategy_pnl(instance, complete_structures_only=False)["series"]
    new = strategy_pnl(instance)["series"]
    assert len(old) == 9                       # eight fills and the current mark
    # The old series spikes between the first and last exit fill: the sold wings are still marked at their entry price.
    final = D(old[-1]["total"])
    assert max(abs(D(point["total"]) - final) for point in old[4:7]) > 1000     # the three points inside the exit
    assert [point["mark_basis"] for point in new] == ["LAST_FILL", "LAST_FILL", "CURRENT_MARK"]
    assert new[0]["time"] == entry_end + timedelta(minutes=1, seconds=5)
    assert new[1]["time"] == exit_start + timedelta(minutes=6, seconds=2)


@pytest.mark.django_db
def test_every_point_that_stays_is_the_point_the_old_series_had_and_the_final_figure_is_identical():
    from apps.strategies.reporting import strategy_pnl

    portfolio, _u, instance, legs, start = _condor()
    _trade_with_staged_exit(portfolio, instance, legs, start)
    old_pnl, new_pnl = strategy_pnl(instance, complete_structures_only=False), strategy_pnl(instance)
    old_by_time = {point["time"]: point for point in old_pnl["series"][:-1]}
    for point in new_pnl["series"][:-1]:
        assert point == old_by_time[point["time"]]
    for key in ("running_pnl", "realized_pnl", "gross_realized_pnl", "unrealized_pnl", "commissions", "fill_count",
                "legs", "marks_fresh", "marks_complete", "open_position"):
        assert new_pnl[key] == old_pnl[key]
    assert new_pnl["series"][-1] == {**old_pnl["series"][-1], "time": new_pnl["series"][-1]["time"]}
    assert D(new_pnl["running_pnl"]) == D(new_pnl["series"][-2]["total"])      # flat: the last fill is the final figure


@pytest.mark.django_db
def test_an_open_entry_gets_one_point_after_its_last_fill():
    from apps.strategies.reporting import strategy_pnl

    portfolio, _u, instance, legs, start = _condor()
    long_put, short_put, short_call, long_call = legs
    entry = _rebalance(portfolio, "entry-only")
    t = start + timedelta(minutes=2)
    for index, (leg, side, price, delta) in enumerate(((long_put, "BUY", 20, 1), (long_call, "BUY", 18, 1),
                                                        (short_put, "SELL", 60, -1), (short_call, "SELL", 55, -1))):
        _run_fill(portfolio, leg, side, 1, price, f"o-{index}", instance=instance, delta=D(delta),
                  when=t + timedelta(seconds=index), run=entry)
    series = strategy_pnl(instance)["series"]
    assert [point["mark_basis"] for point in series] == ["LAST_FILL", "CURRENT_MARK"]
    assert series[0]["time"] == t + timedelta(seconds=3)


@pytest.mark.django_db
def test_fills_without_a_rebalance_run_and_stock_fills_keep_one_point_each():
    from apps.instruments.models import Instrument
    from apps.strategies.reporting import strategy_pnl
    from tests.test_strategy_reporting import _fill

    portfolio, underlying, instance, legs, start = _condor()
    # Option fills with no run behind them (a manual or internal fill) are their own group.
    _fill(portfolio, legs[0], "BUY", 1, 20, "solo-1", attributions=[(instance, D(1))], when=start + timedelta(minutes=1))
    _fill(portfolio, legs[1], "SELL", 1, 60, "solo-2", attributions=[(instance, D(-1))], when=start + timedelta(minutes=2))
    assert len(strategy_pnl(instance)["series"]) == 3
    # A stock fill is never grouped, even inside a run.
    stock = Instrument.objects.create(symbol="XYZ", asset_class="STK", exchange="NSE", currency="INR", trading_calendar="XNSE")
    run = _rebalance(portfolio, "stock")
    for index in range(2):
        _run_fill(portfolio, stock, "BUY", 1, 100 + index, f"s-{index}", instance=instance, delta=D(1),
                  when=start + timedelta(minutes=10 + index), run=run)
    assert len(strategy_pnl(instance)["series"]) == 5


@pytest.mark.django_db
def test_marks_valid_is_true_for_ordinary_marks_and_false_for_an_unrealised_gain_beyond_the_credit():
    from apps.strategies.reporting import strategy_pnl

    portfolio, _u, instance, legs, start = _condor()
    entry = _rebalance(portfolio, "entry-marks")
    t = start + timedelta(minutes=2)
    for index, (leg, side, price, delta) in enumerate(((legs[0], "BUY", 20, 1), (legs[3], "BUY", 18, 1),
                                                        (legs[1], "SELL", 60, -1), (legs[2], "SELL", 55, -1))):
        _run_fill(portfolio, leg, side, 1, price, f"m-{index}", instance=instance, delta=D(delta),
                  when=t + timedelta(seconds=index), run=entry)
    for item, price in zip(legs, (12, 40, 50, 15)):
        _mark(item, price)
    ordinary = strategy_pnl(instance)
    assert ordinary["marks_valid"] is True
    assert D(ordinary["unrealized_pnl"]) == (D(-8) + D(20) + D(5) + D(-3)) * 50
    # Shorts marked at 0 and the long put at 130: +9,000 on a structure that can make at most 3,850.
    for item, price in zip(legs, (130, 0, 0, 18)):
        _mark(item, price)
    broken = strategy_pnl(instance)
    assert D(broken["unrealized_pnl"]) > 3850 + 10
    assert broken["marks_valid"] is False
    # marks_fresh keeps its own meaning.
    assert broken["marks_fresh"] == ordinary["marks_fresh"]


@pytest.mark.django_db
def test_marks_valid_is_false_for_a_loss_beyond_the_maximum_loss():
    from apps.strategies.reporting import strategy_pnl

    portfolio, _u, instance, legs, start = _condor()
    entry = _rebalance(portfolio, "entry-loss")
    t = start + timedelta(minutes=2)
    for index, (leg, side, price, delta) in enumerate(((legs[0], "BUY", 20, 1), (legs[3], "BUY", 18, 1),
                                                        (legs[1], "SELL", 60, -1), (legs[2], "SELL", 55, -1))):
        _run_fill(portfolio, leg, side, 1, price, f"l-{index}", instance=instance, delta=D(delta),
                  when=t + timedelta(seconds=index), run=entry)
    for item, price in zip(legs, (0, 160, 55, 18)):           # the short put at 160: -5,000 against a 1,150 maximum loss
        _mark(item, price)
    assert strategy_pnl(instance)["marks_valid"] is False


@pytest.mark.django_db
def test_marks_valid_is_true_when_flat_and_unknown_for_a_half_open_structure_or_a_stock():
    from apps.strategies.reporting import strategy_pnl

    portfolio, _u, instance, legs, start = _condor()
    assert strategy_pnl(instance)["marks_valid"] is True                     # nothing open, nothing to check
    entry = _rebalance(portfolio, "half")
    _run_fill(portfolio, legs[0], "BUY", 1, 20, "h-0", instance=instance, delta=D(1), when=start + timedelta(minutes=2), run=entry)
    assert strategy_pnl(instance)["marks_valid"] is None                     # not a structure the check understands
