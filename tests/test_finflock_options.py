"""The analyst's 26 built-in tests for finflock_options 1.0.0, unchanged.

Moved out of the single-file module so the vendored code under
apps/strategies/option_analytics/finflock_options.py runs exactly as delivered.
These are pure (no database).
"""
from dataclasses import replace
from datetime import date, datetime, timedelta

from apps.strategies.option_analytics.finflock_options import (
    IST, ExitAction, ExitGate, ExitPolicyConfig, ExitReason, Leg, LegQuote, MarketSnapshot, NseCalendar,
    Position, PositionState, Right, SelectorConfig, SelectorInputs, Side, Structure, StructureSelector,
    bs_price, year_fraction,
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


def _chain(spot, ts, expiries, iv=0.16, lo=23500, hi=27200, step=50, half_spread=0.5):
    chain = {}
    for e in expiries:
        t = year_fraction(ts, e)
        book = {}
        for k in range(lo, hi + 1, step):
            for r in ("P", "C"):
                px = bs_price(spot, k, iv, t, r)
                book[(float(k), r)] = LegQuote(max(0.0, px - half_spread), px + half_spread, ts)
        chain[e] = book
    return chain


_SEL_TS = _ist(2026, 11, 16, 10, 10)
_SEL_EXP = [date(2026, 11, 17), date(2026, 11, 23)]


def _todays_inputs(**kw) -> SelectorInputs:
    """16 Nov 10:10 selector screen: ADX 4.96, band 24,900-25,388, OI walls 25,176-25,502."""
    base = SelectorInputs(
        ts=_SEL_TS, spot=25309.0, prior_close=25144.30, prior_close_date=date(2026, 11, 13), atr14=325.05,
        adx=4.96, directional_bias=0.0, rps_score=49.87, iv_atm=0.16, available_expiries=_SEL_EXP,
        chain=_chain(25309.0, _SEL_TS, _SEL_EXP), oi_put_wall=25175.68, oi_call_wall=25502.15,
        realised_vol_10d=0.09, iv_score=45.0)
    return replace(base, **kw)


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


# ---- selector tests ------------------------------------------------------------------------------
def test_range_day_routes_to_iron_condor_on_next_week():
    c = StructureSelector().select(_todays_inputs())
    assert c.structure == Structure.IRON_CONDOR, c.reasons
    assert c.expiry == date(2026, 11, 23)
    puts = sorted(l.strike for l in c.legs if l.right == Right.PUT)
    calls = sorted(l.strike for l in c.legs if l.right == Right.CALL)
    short_put = [l.strike for l in c.legs if l.right == Right.PUT and l.side == Side.SHORT][0]
    short_call = [l.strike for l in c.legs if l.right == Right.CALL and l.side == Side.SHORT][0]
    assert short_put <= 24900 and short_call >= 25550
    assert puts[1] - puts[0] == 200 and calls[1] - calls[0] == 200
    assert c.breach_prob_put <= 0.30 and c.breach_prob_call <= 0.30
    assert c.est_credit > 0 and abs(c.max_loss - (200 - c.est_credit)) < 0.01


def test_one_day_to_expiry_is_rejected():
    c = StructureSelector().select(_todays_inputs(available_expiries=[date(2026, 11, 17)]))
    assert c.structure == Structure.NO_TRADE and "trading days" in c.reasons[-1]


def test_uptrend_sells_puts_downtrend_sells_calls():
    assert StructureSelector().select(_todays_inputs(adx=30, directional_bias=0.6)).structure == Structure.PUT_CREDIT_SPREAD
    assert StructureSelector().select(_todays_inputs(adx=30, directional_bias=-0.6)).structure == Structure.CALL_CREDIT_SPREAD


def test_condor_disabled_falls_back_to_a_spread():
    c = StructureSelector(SelectorConfig(allow_iron_condor=False)).select(_todays_inputs())
    assert c.structure == Structure.PUT_CREDIT_SPREAD


def test_stale_band_blocks_entry():
    ts = _ist(2026, 11, 6, 13, 45)
    exps = [date(2026, 11, 9), date(2026, 11, 17)]
    x = _todays_inputs(ts=ts, spot=24751.65, prior_close=23960.60, prior_close_date=date(2026, 10, 30),
                       atr14=296.7, chain=_chain(24751.65, ts, exps), available_expiries=exps)
    c = StructureSelector().select(x)
    assert c.structure == Structure.NO_TRADE and "stale band" in c.reasons[-1]


def test_spot_outside_band_blocks_entry():
    ts = _ist(2026, 11, 6, 13, 45)
    exps = [date(2026, 11, 9), date(2026, 11, 17)]
    x = _todays_inputs(ts=ts, spot=24751.65, prior_close=23960.60, prior_close_date=date(2026, 11, 5),
                       atr14=296.7, chain=_chain(24751.65, ts, exps), available_expiries=exps)
    c = StructureSelector().select(x)
    assert c.structure == Structure.NO_TRADE and "outside band" in c.reasons[-1]


def test_no_volatility_premium_blocks_entry():
    c = StructureSelector().select(_todays_inputs(realised_vol_10d=0.15))
    assert c.structure == Structure.NO_TRADE and "IV/RV" in c.reasons[-1]


def test_rps_and_open_position_gates():
    assert StructureSelector().select(_todays_inputs(rps_score=20)).structure == Structure.NO_TRADE
    assert StructureSelector().select(_todays_inputs(has_open_position=True)).structure == Structure.NO_TRADE


def test_low_net_credit_blocks_entry():
    c = StructureSelector(SelectorConfig(min_net_credit_per_lot=50000)).select(_todays_inputs())
    assert c.structure == Structure.NO_TRADE and "net credit" in c.reasons[-1]


def test_warmup_without_realised_vol_uses_iv_score():
    assert StructureSelector().select(_todays_inputs(realised_vol_10d=None, iv_score=45.0)).structure != Structure.NO_TRADE
    assert StructureSelector().select(_todays_inputs(realised_vol_10d=None, iv_score=20.0)).structure == Structure.NO_TRADE
