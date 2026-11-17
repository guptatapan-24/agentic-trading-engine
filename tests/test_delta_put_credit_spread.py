"""Delta Put Credit Spread ("Test delta"), 17 Nov 2026.

It never traded: at 20-45 DTE the -0.20 delta put lay below the 21-strike
window, so no hedge leg existed, and its key was not on the approved list.
It now trades the weekly expiry, is approved and routed as a put credit
spread, and refuses a short put that is far from its target delta.
"""
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from apps.strategies.option_analytics import gate_runtime, runtime
from apps.strategies.option_analytics.finflock_options import Structure
from apps.strategies.option_execution import DELTA_TOLERANCE, select_template_legs
from apps.strategies.option_templates import COMMON_DEFAULTS, OPTION_TEMPLATES

D = Decimal
KEY = "DELTA_PUT_CREDIT_SPREAD"
EXPIRY = date(2026, 11, 23)
DEFINITION = {"exchange": "NSE", "trading_class": "NIFTY", "multiplier": "1", "expirations": [EXPIRY.isoformat()], "strikes": []}


def _put(strike, delta, *, oi=5000, volume=500, price="20"):
    price = D(price)
    return {"conid": 700000 + strike, "strike": D(strike), "right": "P", "delta": D(str(delta)),
            "bid": price - D("0.5"), "ask": price + D("0.5"), "price": price, "oi": oi, "volume": volume,
            "iv": D("0.14"), "lot_size": "65", "expiration": EXPIRY, "chain_definition": DEFINITION}


def _chain(rows):
    return {"main": {"rows": rows, "expiration": EXPIRY}}


PARAMETERS = {**COMMON_DEFAULTS, **OPTION_TEMPLATES[KEY]["parameter_defaults"]}


def test_weekly_chain_gives_the_target_delta_short_and_a_hedge_100_below():
    rows = [_put(25050, -0.21), _put(25000, -0.17), _put(24950, -0.13), _put(25100, -0.26)]
    legs = select_template_legs(KEY, _chain(rows), PARAMETERS, spot=D("25400"))
    by_role = {leg["role"]: leg for leg in legs}
    assert by_role["short_put"]["strike"] == D(25050) and by_role["short_put"]["side"] == "SELL"
    assert by_role["long_put"]["strike"] == D(24950) and by_role["long_put"]["side"] == "BUY"


def test_a_short_far_from_the_target_delta_is_refused_not_traded():
    # The 20-45 DTE case: the -0.20 put lies below the window, the lowest fetched
    # put is -0.30. Before, it would have been shorted if a hedge existed below.
    rows = [_put(24900, -0.30), _put(24850, -0.27)]
    assert abs(D("-0.27") - D("-0.20")) > DELTA_TOLERANCE
    assert select_template_legs(KEY, _chain(rows), PARAMETERS, spot=D("25400")) == []


def test_defaults_are_the_weekly_expiry_and_the_team_lead_thresholds():
    defaults = OPTION_TEMPLATES[KEY]["parameter_defaults"]
    assert (defaults["entry_min_dte"], defaults["entry_max_dte"], defaults["hold_days"]) == (3, 10, 10)
    assert (defaults["rps_threshold"], defaults["rps_iv_score_threshold"], defaults["rps_tqs_threshold"]) == (35, 27, 28)
    assert defaults["rps_max_upper_breach_probability"] == defaults["rps_max_lower_breach_probability"] == 0.4
    # 18 Nov -> 23 Nov is 5 calendar days: inside 3-10
    assert defaults["entry_min_dte"] <= (EXPIRY - date(2026, 11, 18)).days <= defaults["entry_max_dte"]


@pytest.mark.django_db
def test_a_new_delta_strategy_gets_the_new_defaults_from_the_seeded_definition():
    from apps.strategies.models import StrategyDefinition
    from apps.strategies.plugins import get_plugin
    from apps.strategies.seeding import seed_option_strategy_definitions

    seed_option_strategy_definitions(StrategyDefinition)
    defaults = get_plugin(StrategyDefinition.objects.get(key=KEY)).default_parameters
    assert (defaults["entry_min_dte"], defaults["entry_max_dte"], defaults["rps_threshold"]) == (3, 10, 35)


def test_it_is_approved_and_routed_as_a_put_credit_spread(monkeypatch):
    legs = [
        {**_put(25050, -0.21), "role": "short_put", "side": "SELL"},
        {**_put(24950, -0.13, price="8"), "role": "long_put", "side": "BUY"},
    ]
    instance = SimpleNamespace(
        parameters={**PARAMETERS, "lots": 1},
        portfolio=SimpleNamespace(account=SimpleNamespace(net_liquidation=D("1000000"))),
    )
    signal = {"entry_allowed": True, "enabled": True, "available": True, "reasons": [],
              "upper_breach_probability": None, "lower_breach_probability": 0.15, "iv_rank": None}
    monkeypatch.setattr(runtime.DecisionEntrySignal, "evaluate", lambda self, **kwargs: dict(signal))
    profile = {"strategy_key": KEY, "expiry": EXPIRY.isoformat(), "strikes": [24950.0, 25050.0],
               "max_loss": 5720.0, "max_profit": 780.0, "expected_downside": 0.0, "risk_score": "1",
               "entry_cashflow": 780.0, "liquidity_penalty": 0.05, "minimum_open_interest": 5000,
               "minimum_volume": 500, "round_trip_cost": 80.0, "pop": 0.80, "pop_percent": 80.0,
               "probability_loss": 0.2, "expected_pnl": 150.0, "breakevens": [25038.0], "units": 65, "years": 0.014}
    monkeypatch.setattr(runtime, "candidate_profile", lambda *args, **kwargs: dict(profile))
    observation = {"rps_base": 50.0, "expected_move": 300.0, "support": 25100.0, "resistance": 25700.0,
                   "hv20": 0.14, "event_risk": 0, "pir": 0, "event_expiry_gap_sessions": 0, "atm_iv": 0.14,
                   "realized_volatility_20": 0.14}
    chain_rows = {EXPIRY: [{**leg} for leg in legs] + [
        {**_put(25400, -0.5), "right": "C"}, _put(25400, -0.5)]}
    _, evidence = runtime.rank_candidates(
        instance, {KEY: legs}, spot=25400.0, observation=observation, chains=chain_rows,
        observed_at=datetime(2026, 11, 18, 5, 0, tzinfo=dt_timezone.utc), expiration=EXPIRY,
    )
    ranking = next(item for item in evidence["rankings"] if item["strategy_key"] == KEY)
    assert ranking["rejection_reason"] not in {
        "strategy is not supported by the approved selector",
        "strategy was not routed by the approved market-state rules",
    }


def test_the_exit_gate_treats_it_as_a_put_credit_spread():
    assert gate_runtime.STRUCTURE_BY_KEY[KEY] == Structure.PUT_CREDIT_SPREAD
