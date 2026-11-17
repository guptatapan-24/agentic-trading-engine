"""The analyst's built-in exit-gate tests for finflock_options 1.0.0, unchanged.

Moved out of the single-file module so the vendored code under
apps/strategies/option_analytics/finflock_options.py runs exactly as delivered.
These are pure (no database). The selector tests were removed with the selector
(17 Nov 2026: the analyst sent only the exit gates).
"""

from datetime import date, datetime, timedelta

from apps.strategies.option_analytics.finflock_options import (
    IST, ExitAction, ExitGate, ExitPolicyConfig, ExitReason, Leg, LegQuote, MarketSnapshot, NseCalendar,
    Position, PositionState, Right, Side, Structure,
)

_LOT = 65


def _ist(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=IST)


def _sym(strike, right):
    return f"NIFTY26N17{int(strike)}{'PE' if right == Right.PUT else 'CE'}"


def _condor_now() -> Position:
    """Strategy B's live iron condor (12 Nov 14:50 fills, expiry 17 Nov)."""
    legs = (
        Leg(_sym(25100, Right.PUT), 25100, Right.PUT, Side.LONG, _LOT, 106.30),
        Leg(_sym(25150, Right.PUT), 25150, Right.PUT, Side.SHORT, _LOT, 126.00),
        Leg(_sym(25350, Right.CALL), 25350, Right.CALL, Side.SHORT, _LOT, 145.75),
        Leg(_sym(25400, Right.CALL), 25400, Right.CALL, Side.LONG, _LOT, 127.35),
    )
    return Position("B1", Structure.IRON_CONDOR, legs, date(2026, 11, 17), _ist(2026, 11, 12, 14, 50))


def _snap(position, ts, spot, cost_mid, spread=1.0, atr=325.0, age_s=5):
    """Quotes whose mid-price cost-to-close equals `cost_mid`."""
    template = {25100: 41.30, 25150: 60.00, 25350: 22.00, 25400: 13.00}   # cost 27.70
    scale = cost_mid / (60.00 + 22.00 - 41.30 - 13.00)
    qts = ts - timedelta(seconds=age_s)
    q = {leg.symbol: LegQuote(template[int(leg.strike)] * scale - spread / 2,
                              template[int(leg.strike)] * scale + spread / 2, qts) for leg in position.legs}
    return MarketSnapshot(ts, spot, q, atr)


# ---- exit gate tests ---------------------------------------------------------------------------
def test_position_economics():
    p = _condor_now()
    assert round(p.entry_credit, 2) == 38.10 and p.width == 50 and round(p.max_loss, 2) == 11.90
    assert ExitGate().stop_cost_to_close(p) == 44.05


def test_live_condor_holds_today():
    p = _condor_now()
    d = ExitGate().evaluate(p, _snap(p, _ist(2026, 11, 16, 14, 50), 25209, 27.70), PositionState())
    assert d.action == ExitAction.HOLD and d.reason == ExitReason.HOLD
    assert abs(d.metrics["capture"] - 0.273) < 0.002


def test_hard_stop():
    p = _condor_now()
    d = ExitGate().evaluate(p, _snap(p, _ist(2026, 11, 16, 11, 0), 25120, 44.10), PositionState())
    assert d.action == ExitAction.EXIT and d.reason == ExitReason.HARD_STOP_LOSS and d.alert
    assert [o.action for o in d.orders] == ["BUY", "BUY", "SELL", "SELL"]
    assert len(d.abandoned_legs) == 0


def test_expiry_eve_lock_only_inside_window():
    p, gate = _condor_now(), ExitGate()
    early = gate.evaluate(p, _snap(p, _ist(2026, 11, 16, 14, 25), 25250, 6.86), PositionState())
    assert early.action == ExitAction.HOLD
    late = gate.evaluate(p, _snap(p, _ist(2026, 11, 16, 14, 35), 25250, 6.86), PositionState())
    assert late.action == ExitAction.EXIT and late.reason == ExitReason.EXPIRY_EVE_PROFIT_LOCK


def test_profit_lock_before_expiry_day_only():
    p, gate = _condor_now(), ExitGate()
    fri = gate.evaluate(p, _snap(p, _ist(2026, 11, 13, 13, 0), 25250, 3.5), PositionState())
    assert fri.reason == ExitReason.PROFIT_LOCK
    tue = gate.evaluate(p, _snap(p, _ist(2026, 11, 17, 10, 0), 25250, 1.5), PositionState())
    assert tue.action == ExitAction.HOLD


def test_giveback_guard():
    p, gate = _condor_now(), ExitGate()
    st = PositionState(peak_capture=0.75)
    hold = gate.evaluate(p, _snap(p, _ist(2026, 11, 13, 12, 0), 25200, 38.10 * 0.55), st)
    assert hold.action == ExitAction.HOLD
    out = gate.evaluate(p, _snap(p, _ist(2026, 11, 13, 12, 5), 25190, 38.10 * 0.62), st)
    assert out.reason == ExitReason.PROFIT_GIVEBACK


def test_peak_is_tracked_across_bars():
    p, gate, st = _condor_now(), ExitGate(), PositionState()
    gate.evaluate(p, _snap(p, _ist(2026, 11, 13, 10, 0), 25250, 38.10 * 0.28), st)
    assert abs(st.peak_capture - 0.72) < 1e-6
    d = gate.evaluate(p, _snap(p, _ist(2026, 11, 13, 10, 5), 25180, 38.10 * 0.64), st)
    assert d.reason == ExitReason.PROFIT_GIVEBACK


def test_giveback_still_guards_on_expiry_morning():
    p = _condor_now()
    st = PositionState(peak_capture=0.80)
    d = ExitGate().evaluate(p, _snap(p, _ist(2026, 11, 17, 11, 0), 25160, 38.10 * 0.60), st)
    assert d.reason == ExitReason.PROFIT_GIVEBACK


def test_time_exit_abandons_worthless_far_otm_verticals():
    p, ts = _condor_now(), _ist(2026, 11, 17, 14, 45)
    q = {p.legs[0].symbol: LegQuote(0.05, 0.15, ts), p.legs[1].symbol: LegQuote(0.40, 0.60, ts),
         p.legs[2].symbol: LegQuote(7.50, 8.50, ts), p.legs[3].symbol: LegQuote(1.00, 1.40, ts)}
    d = ExitGate().evaluate(p, MarketSnapshot(ts, 25320, q, 325), PositionState())
    assert d.reason == ExitReason.EXPIRY_TIME_EXIT
    assert set(d.abandoned_legs) == {p.legs[0].symbol, p.legs[1].symbol}
    assert [o.symbol for o in d.orders] == [p.legs[2].symbol, p.legs[3].symbol]


def test_closing_print_is_ignored():
    p = _condor_now()
    d = ExitGate().evaluate(p, _snap(p, _ist(2026, 11, 16, 15, 30), 25255, 60.0), PositionState())
    assert d.reason == ExitReason.CLOSING_PRINT_IGNORED


def test_stale_quotes_defer_then_alert_then_emergency():
    p, gate, st = _condor_now(), ExitGate(), PositionState()
    d1 = gate.evaluate(p, _snap(p, _ist(2026, 11, 16, 11, 0), 25200, 30, age_s=300), st)
    assert d1.action == ExitAction.DEFER and not d1.alert
    d2 = gate.evaluate(p, _snap(p, _ist(2026, 11, 16, 11, 5), 25190, 30, age_s=300), st)
    assert d2.action == ExitAction.DEFER and d2.alert
    d3 = gate.evaluate(p, _snap(p, _ist(2026, 11, 16, 11, 10), 24980, 30, age_s=300), st)
    assert d3.reason == ExitReason.STALE_QUOTES_EMERGENCY_EXIT


def test_frozen_feed_in_last_half_hour():
    p, gate, st = _condor_now(), ExitGate(), PositionState()
    for m in (15, 20):
        gate.evaluate(p, _snap(p, _ist(2026, 11, 16, 15, m), 25139.25, 30), st)
    d = gate.evaluate(p, _snap(p, _ist(2026, 11, 16, 15, 25), 25139.25, 30), st)
    assert d.reason == ExitReason.FROZEN_FEED_DEFERRED


def test_profiles():
    p = _condor_now()
    snap = _snap(p, _ist(2026, 11, 16, 14, 35), 25250, 6.86)
    assert ExitGate(ExitPolicyConfig.max_expected_value()).evaluate(p, snap, PositionState()).action == ExitAction.HOLD
    loss = _snap(p, _ist(2026, 11, 16, 11, 0), 25100, 47.0)
    assert ExitGate(ExitPolicyConfig.current_behaviour()).evaluate(p, loss, PositionState()).action == ExitAction.HOLD


def test_config_from_dict():
    cfg = ExitPolicyConfig.from_dict({"stop_loss_fraction_of_max_loss": 0.4, "expiry_day_exit_time": "14:30"})
    assert cfg.stop_loss_fraction_of_max_loss == 0.4 and cfg.expiry_day_exit_time.hour == 14


def test_state_roundtrip():
    st = PositionState(peak_capture=0.5, bars_evaluated=3, recent_spots=[("x", 1.0)])
    assert PositionState.from_dict(st.to_dict()) == st


def test_holiday_shifted_expiry_eve():
    cal = NseCalendar()
    assert cal.weekly_expiry(date(2026, 11, 24)) == date(2026, 11, 23)
    assert cal.is_expiry_eve(_ist(2026, 11, 20, 14, 40), date(2026, 11, 23))
    assert cal.weekly_expiry(date(2026, 11, 10)) == date(2026, 11, 9)
