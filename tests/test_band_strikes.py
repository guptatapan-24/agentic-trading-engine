"""Band-anchored condor strikes and the A3_BANDFIT switch (ATR band plan, phase 5). Every switch ships off.

The case is the 17 Dec 2026 10:00 entry: spot 25,522, band 25,417 to 25,887 (half 235.04), 3.88 trading days to the 22 Dec
expiry, ATM IV 14.6%. The template put the shorts two strikes from ATM (25,400 / 25,650), inside the band. The band
placement puts them at 25,050 / 26,000, beyond both edges, on the 50 grid, with the template's one-strike wings.
"""

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from apps.strategies import option_templates
from apps.strategies.option_analytics import band_engine, selection
from apps.strategies.option_analytics.runtime import selection_candidate
from apps.strategies.option_analytics.selection import MarketState, SelectionConfig, StrategyCandidate
from apps.strategies.option_execution import select_template_legs

D = Decimal
IST = ZoneInfo("Asia/Kolkata")
EXPIRY = date(2026, 12, 22)
DECIDED = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
SPOT = D("25522")
BAND = band_engine.BandContext(date(2026, 12, 17), 25652.2, 235.04 / 0.75, 0.75)
PARAMETERS = {"minimum_open_interest": 100, "minimum_volume": 1}
ON = {**PARAMETERS, "band_strike_mode": "BAND"}


def _row(strike, right, *, iv="0.20", oi=5000, volume=500, price="40"):
    price = D(price) if price is not None else None
    return {
        "strike": D(strike), "right": right, "price": price, "oi": oi, "volume": volume, "iv": D(iv),
        "bid": None if price is None else price - D("0.5"), "ask": None if price is None else price + D("0.5"),
        "lot_size": "65", "expiration": EXPIRY,
    }


def _rows(*, low=24500, high=26500, atm_iv=("0.150", "0.142"), changes=None):
    """Both rights on a 50 grid. The ATM strike (25,500) carries the IVs whose mean is 14.6%; every other strike 20%.
    `changes` maps (strike, right) to row overrides, `None` removes the row."""
    changes = changes or {}
    rows = []
    for strike in range(low, high + 1, 50):
        for right, atm in (("C", atm_iv[0]), ("P", atm_iv[1])):
            override = changes.get((strike, right), {})
            if override is None:
                continue
            rows.append({**_row(strike, right, iv=atm if strike == 25500 else "0.20"), **override})
    return rows


def _legs(rows, parameters=ON, key="IRON_CONDOR", **kwargs):
    kwargs.setdefault("band", BAND)
    kwargs.setdefault("decided_at", DECIDED)
    return select_template_legs(key, {"main": {"rows": rows, "expiration": EXPIRY}}, parameters, spot=SPOT, **kwargs)


def _strikes(legs):
    return [int(leg["strike"]) for leg in legs]


# --------------------------------------------------------------------------------------------- strike placement
def test_the_17_dec_condor_has_both_shorts_beyond_the_band_on_the_grid_with_the_template_wings():
    legs = _legs(_rows())
    assert [leg["role"] for leg in legs] == ["long_put", "short_put", "short_call", "long_call"]
    assert [leg["side"] for leg in legs] == ["BUY", "SELL", "SELL", "BUY"]
    assert _strikes(legs) == [25000, 25050, 26000, 26050]
    short_put, short_call = legs[1]["strike"], legs[2]["strike"]
    assert short_put <= D(str(BAND.sup)) and short_call >= D(str(BAND.res))
    assert all(int(leg["strike"]) % 50 == 0 for leg in legs)
    template = _legs(_rows(), PARAMETERS)
    assert legs[1]["strike"] - legs[0]["strike"] == template[1]["strike"] - template[0]["strike"] == 50
    assert legs[3]["strike"] - legs[2]["strike"] == template[3]["strike"] - template[2]["strike"] == 50


def test_the_template_puts_the_same_shorts_inside_the_band():
    assert _strikes(_legs(_rows(), PARAMETERS)) == [25350, 25400, 25600, 25650]   # why the report asks for this change


def test_the_atm_iv_is_the_mean_of_the_call_and_the_put():
    # 10% ATM IV caps the move at 316.7 points, tighter than the band's own 463, so the cap places the shorts.
    # A 12% call and an 8% put average to 10%; using either alone would give a different strike.
    assert _strikes(_legs(_rows(atm_iv=("0.10", "0.10")))) == [25150, 25200, 25900, 25950]
    assert _strikes(_legs(_rows(atm_iv=("0.12", "0.08")))) == [25150, 25200, 25900, 25950]


def test_a_missing_target_strike_moves_the_short_outward_and_keeps_the_wing():
    rows = _rows(changes={(25050, "P"): {"oi": 0}, (26000, "C"): {"price": None, "bid": None, "ask": None}})
    assert _strikes(_legs(rows)) == [24950, 25000, 26050, 26100]


def test_a_missing_strike_never_moves_a_short_inward():
    # 25,100 and 25,950 are eligible and nearer the money, but the band does not allow them.
    rows = _rows(changes={(25050, "P"): None, (25000, "P"): None, (26000, "C"): None, (26050, "C"): None})
    strikes = _strikes(_legs(rows))
    assert strikes == [24900, 24950, 26100, 26150]
    assert strikes[1] < 25050 and strikes[2] > 26000


def test_a_missing_wing_strike_moves_the_long_outward_too():
    rows = _rows(changes={(25000, "P"): None, (26050, "C"): None})
    assert _strikes(_legs(rows)) == [24950, 25050, 26000, 26100]


def test_no_eligible_strike_outward_gives_no_structure():
    assert _legs(_rows(low=25100)) == []                # no put at or below 25,050
    assert _legs(_rows(high=25950)) == []               # no call at or above 26,000


def test_the_wing_comes_from_band_wing_points_when_it_is_set():
    assert _strikes(_legs(_rows(), {**ON, "band_wing_points": 100})) == [24950, 25050, 26000, 26100]
    assert _strikes(_legs(_rows(), {**ON, "band_wing_points": None})) == [25000, 25050, 26000, 26050]


def test_a_band_a_decision_time_and_an_atm_iv_are_all_required():
    assert _legs(_rows(), band=None) == []
    assert _legs(_rows(), decided_at=None) == []
    assert _legs(_rows(atm_iv=("0.150", "0.00"))) == []
    blank = _rows()
    for row in blank:
        if row["strike"] == D(25500):
            row["iv"] = None
    assert _legs(blank) == []


def test_template_mode_returns_exactly_todays_legs():
    rows = _rows()
    today = select_template_legs("IRON_CONDOR", {"main": {"rows": rows, "expiration": EXPIRY}}, PARAMETERS, spot=SPOT)
    assert _legs(rows, {**PARAMETERS, "band_strike_mode": "TEMPLATE"}) == today
    assert _legs(rows, PARAMETERS) == today
    assert _legs(rows, PARAMETERS, band=None, decided_at=None) == today


def test_only_the_iron_condor_is_placed_by_the_band():
    rows = _rows()
    template = {**ON, "band_strike_mode": "TEMPLATE"}
    for key in ("PUT_CREDIT_SPREAD", "CALL_CREDIT_SPREAD", "IRON_BUTTERFLY", "LONG_ATM_STRADDLE"):
        assert _legs(rows, ON, key=key) == _legs(rows, template, key=key)


def test_an_unknown_strike_mode_is_refused():
    with pytest.raises(ValueError, match="band_strike_mode"):
        _legs(_rows(), {**ON, "band_strike_mode": "ANYWHERE"})


# ---------------------------------------------------------------------------------------------------- A3_BANDFIT
def _market(expected_move=462.0):
    return MarketState(
        rps=70.0, upper_breach_probability=0.1, lower_breach_probability=0.1, expected_move=expected_move,
        event_risk=10.0, pir=2.0, event_expiry_gap_sessions=3.0, iv_rank=40.0, iv_minus_realized=1.0,
        term_structure_slope=0.0, capital=100000.0,
    )


def _condor(**changes):
    values = dict(strategy="IRON_CONDOR", expected_pnl=500.0, pop=0.6, max_loss=1500.0, margin=1500.0, net_credit=1300.0,
                  wing_width=50.0, round_trip_cost=40.0, max_profit=1300.0, liquidity_score=0.8)
    candidate = StrategyCandidate(**{**values, **changes})
    candidate.net_expected_pnl = 460.0         # `apply_gates` sets it; these tests score a candidate directly
    return candidate


ON_A3 = SelectionConfig.from_parameters({"rps_selection_a3_uses_shorts": True})


def test_a3_on_the_shorts_scores_above_zero_where_the_wing_formula_scores_zero():
    candidate = _condor(short_put_strike=25250.0, short_call_strike=25750.0)    # shorts +/- 250 from 25,500
    assert selection.calculate_factors(candidate, _market())["A3_BANDFIT"] == 0.0
    assert selection.calculate_factors(candidate, _market(), ON_A3)["A3_BANDFIT"] == pytest.approx(
        band_engine.a3_bandfit(25250.0, 25750.0, 462.0))
    assert selection.calculate_factors(candidate, _market(), ON_A3)["A3_BANDFIT"] > 0.0


def test_a3_with_the_switch_off_is_todays_value_whatever_the_shorts_are():
    near, far = _condor(), _condor(short_put_strike=25250.0, short_call_strike=25750.0)
    assert selection.calculate_factors(near, _market()) == selection.calculate_factors(far, _market())
    assert selection.calculate_factors(far, _market(), SelectionConfig())["A3_BANDFIT"] == 0.0
    wide = _condor(wing_width=500.0)
    assert selection.calculate_factors(wide, _market())["A3_BANDFIT"] == selection.band(250.0 / 462.0, 0.50, 0.80, 1.50, 3.50)


def test_a3_keeps_the_wing_formula_when_a_short_is_unknown():
    assert selection.calculate_factors(_condor(short_put_strike=25250.0), _market(), ON_A3) == selection.calculate_factors(
        _condor(), _market())
    assert selection.calculate_factors(_condor(), _market(), ON_A3) == selection.calculate_factors(_condor(), _market())


def test_a3_is_not_scored_without_an_expected_move():
    candidate = _condor(short_put_strike=25250.0, short_call_strike=25750.0)
    assert selection.calculate_factors(candidate, _market(0.0), ON_A3)["A3_BANDFIT"] is None


def test_the_switch_is_read_from_the_strategy_parameters():
    assert SelectionConfig().a3_uses_shorts is False
    assert SelectionConfig.from_parameters({}).a3_uses_shorts is False
    assert SelectionConfig.from_parameters({"rps_selection_a3_uses_shorts": "false"}).a3_uses_shorts is False
    assert SelectionConfig.from_parameters({"rps_selection_a3_uses_shorts": True}).a3_uses_shorts is True


def test_the_candidate_carries_the_shorts_of_a_condor_from_the_profile_strikes():
    profile = {"strategy_key": "IRON_CONDOR", "strikes": [25000.0, 25050.0, 26000.0, 26050.0], "expected_pnl": 1.0,
               "pop": 0.5, "max_loss": 100.0, "entry_cashflow": 10.0, "max_profit": 10.0}
    candidate = selection_candidate(profile)
    assert (candidate.short_put_strike, candidate.short_call_strike) == (25050.0, 26000.0)
    spread = selection_candidate({**profile, "strategy_key": "PUT_CREDIT_SPREAD", "strikes": [25000.0, 25050.0]})
    assert spread.short_put_strike is None and spread.short_call_strike is None


def test_the_selector_scores_a3_on_the_shorts_only_with_the_switch_on():
    def a3(config):
        candidate = _condor(short_put_strike=25250.0, short_call_strike=25750.0)
        selection.select_strategy(_market(), [candidate], tqs_threshold=0.0, config=config)
        return candidate.factors["A3_BANDFIT"]

    assert a3(SelectionConfig()) == 0.0
    assert a3(ON_A3) > 0.0


# ------------------------------------------------------------------------------------------------------ parameters
def test_the_new_parameters_are_in_the_presets_and_the_schema_at_their_off_defaults():
    base = json.loads((Path(option_templates.__file__).parent / "risk_profile_presets.json").read_text())["base"]
    defaults = {"band_strike_mode": "TEMPLATE", "band_wing_points": None, "rps_selection_a3_uses_shorts": False}
    properties = option_templates.option_parameter_schema()["properties"]
    for key, value in defaults.items():
        assert base[key] == value and option_templates.COMMON_DEFAULTS[key] == value and key in properties
    assert properties["band_strike_mode"]["enum"] == ["TEMPLATE", "BAND"]
    assert properties["rps_selection_a3_uses_shorts"]["type"] == "boolean"


# ------------------------------------------------------------------------------------------------------- wiring
@pytest.mark.django_db
def test_with_the_switch_off_the_live_entry_calls_the_strike_selector_as_before(monkeypatch, settings):
    from apps.strategies.option_execution import prepare_option_context
    from tests.test_option_strategy_execution import _approved_entry

    _, instance, version, now = _approved_entry(monkeypatch, settings)
    calls = []
    real = select_template_legs
    monkeypatch.setattr("apps.strategies.option_execution.select_template_legs",
                        lambda key, chains, parameters, **kwargs: calls.append(kwargs) or real(key, chains, parameters, **kwargs))
    prepare_option_context(instance, version, {"bar_id": "strikes-off", "version": 1, "window_end": now.isoformat()}, {})
    assert calls and all(set(kwargs) == {"spot"} for kwargs in calls)


@pytest.mark.django_db
def test_with_the_switch_on_the_live_entry_gives_the_selector_the_session_band_and_the_decision_time(monkeypatch, settings):
    from apps.strategies.option_execution import prepare_option_context
    from tests.test_option_strategy_execution import _approved_entry

    _, instance, version, now = _approved_entry(monkeypatch, settings)
    instance.parameters = {**instance.parameters, "band_strike_mode": "BAND"}
    calls = []
    real = select_template_legs
    monkeypatch.setattr("apps.strategies.option_execution.select_template_legs",
                        lambda key, chains, parameters, **kwargs: calls.append(kwargs) or real(key, chains, parameters, **kwargs))
    context = prepare_option_context(
        instance, version, {"bar_id": "strikes-on", "version": 1, "window_end": now.isoformat()}, {})
    assert calls and all(set(kwargs) == {"spot", "band", "decided_at"} for kwargs in calls)
    assert all(kwargs["decided_at"] == now for kwargs in calls)
    assert all(kwargs["band"] is not None and kwargs["band"].band_id == context["band_id"] for kwargs in calls)


def test_the_replay_gives_the_selector_the_session_band_only_with_the_switch_on(monkeypatch):
    from apps.backtest.replay import strategy as strategy_module
    from apps.backtest.replay.runner import replay

    from tests.backtest.test_replay import D1, D2, D3, PARAMETERS as REPLAY_PARAMETERS, _config
    from tests.backtest.test_replay_band import BandReader, _stub

    real = strategy_module.select_template_legs

    def run(parameters):
        calls = []
        monkeypatch.setattr(strategy_module, "select_template_legs",
                            lambda key, chains, parameters, **kwargs: calls.append(kwargs) or real(key, chains, parameters, **kwargs))
        _stub(monkeypatch, [])
        strategy, _ = replay(_config(parameters), BandReader(), [D1, D2, D3])
        return strategy, calls

    _, off = run(REPLAY_PARAMETERS)
    assert off and all(set(kwargs) == {"spot"} for kwargs in off)
    strategy, on = run({**REPLAY_PARAMETERS, "band_strike_mode": "BAND"})
    assert on and all(set(kwargs) == {"spot", "band", "decided_at"} for kwargs in on)
    by_session = {row.session_date: row for row in strategy.band_store.rows}
    assert all(kwargs["band"].session == kwargs["decided_at"].date() for kwargs in on)
    assert all(kwargs["band"].band_id == by_session[kwargs["decided_at"].date()].band_id for kwargs in on)
