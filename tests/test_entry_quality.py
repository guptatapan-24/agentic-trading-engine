"""Entry quality rules and the stricter re-entry guard for 1-minute strategies (26 Dec 2026).

Analyst review of the 23-24 Dec NIFTY condor ledger: cost against credit, a TQS floor, every check passing on 5 bars in
a row, band-placed condor shorts with a 100-point wing, and no new entry after a losing exit. 1-minute only under AUTO.
"""

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from apps.strategies.option_analytics import entry_quality, reentry_guard

IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 12, 24)


def at(hour, minute, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


# ---------------------------------------------------------------------------------------------------- switching
@pytest.mark.parametrize("parameters, timeframe, expected", [
    ({}, "1m", True), ({}, "5m", False), ({}, "1d", False),
    ({"entry_quality_mode": "ON"}, "5m", True), ({"entry_quality_mode": "OFF"}, "1m", False),
])
def test_the_rules_are_on_for_one_minute_strategies_only(parameters, timeframe, expected):
    assert entry_quality.applies(parameters, timeframe) is expected


def test_the_config_reads_the_parameters_and_ignores_bad_values():
    cfg = entry_quality.Config.from_parameters({"entry_max_cost_to_credit": "0.2", "entry_min_tqs": 35,
                                                "entry_persist_bars": 3, "entry_band_strikes": "false",
                                                "entry_wing_points": 150})
    assert (cfg.max_cost_to_credit, cfg.min_tqs, cfg.persist_bars, cfg.band_strikes, cfg.wing_points) == \
        (0.2, 35.0, 3, False, 150.0)
    cfg = entry_quality.Config.from_parameters({"entry_min_tqs": "high", "entry_persist_bars": -1,
                                                "entry_wing_points": None})
    assert (cfg.min_tqs, cfg.persist_bars, cfg.wing_points) == (28.0, 5, 100.0)


# ------------------------------------------------------------------------------------------------------ strikes
def test_a_one_minute_condor_gets_band_strikes_and_a_100_point_wing():
    parameters = {"band_strike_mode": "TEMPLATE", "band_wing_points": None}
    chosen = entry_quality.strike_parameters(parameters, "1m")
    assert chosen["band_strike_mode"] == "BAND" and chosen["band_wing_points"] == 100.0
    assert parameters == {"band_strike_mode": "TEMPLATE", "band_wing_points": None}   # the stored ones are untouched


def test_an_explicit_wing_is_kept():
    assert entry_quality.strike_parameters({"band_wing_points": 150}, "1m")["band_wing_points"] == 150


@pytest.mark.parametrize("parameters, timeframe", [({}, "5m"), ({"entry_band_strikes": False}, "1m"),
                                                   ({"entry_quality_mode": "OFF"}, "1m")])
def test_strikes_are_unchanged_where_the_rule_is_off(parameters, timeframe):
    assert entry_quality.strike_parameters(parameters, timeframe) is parameters


def test_only_the_iron_condor_template_reads_band_strikes():
    """The butterfly keeps its template strikes (its wings are already 100 points on the NIFTY grid)."""
    from apps.strategies.option_execution import select_template_legs

    called = []
    rows = [{"strike": strike, "right": right, "bid": 10, "ask": 11, "price": 10.5, "oi": 1000, "volume": 1000,
             "lot_size": "65"} for strike in range(25000, 26050, 50) for right in ("P", "C")]
    chains = {"main": {"rows": rows, "expiration": DAY}}
    legs = select_template_legs("IRON_BUTTERFLY", chains, {"band_strike_mode": "BAND", "band_wing_points": 100,
                                                           "minimum_open_interest": 0, "minimum_volume": 0},
                                spot=25500, band=None, decided_at=None)
    called.append(legs)
    strikes = sorted(float(leg["strike"]) for leg in legs)
    assert strikes == [25400.0, 25500.0, 25500.0, 25600.0]


# --------------------------------------------------------------------------------------------------------- cost
def _condor(short_bid=40, short_ask=41, wing_bid=10, wing_ask=10.5, lot="65"):
    return [
        {"side": "SELL", "right": "P", "bid": short_bid, "ask": short_ask, "lot_size": lot},
        {"side": "SELL", "right": "C", "bid": short_bid, "ask": short_ask, "lot_size": lot},
        {"side": "BUY", "right": "P", "bid": wing_bid, "ask": wing_ask, "lot_size": lot},
        {"side": "BUY", "right": "C", "bid": wing_bid, "ask": wing_ask, "lot_size": lot},
    ]


def test_the_credit_is_at_tradable_prices_and_the_cost_counts_fees_both_ways_and_the_spread():
    costs = entry_quality.entry_costs(_condor(), 1)
    assert costs["credit_rs"] == round((40 + 40 - 10.5 - 10.5) * 65, 2)          # Rs 3,835
    spread = (1 + 1 + 0.5 + 0.5) * 65
    fees = sum(entry_quality.leg_charges(mid, 65, sell) + entry_quality.leg_charges(mid, 65, not sell)
               for mid, sell in ((40.5, True), (40.5, True), (10.25, False), (10.25, False)))
    assert costs["round_trip_cost_rs"] == round(fees + spread, 2)


def test_charges_match_the_zerodha_schedule():
    # one sell order of 65 at Rs 108.80: brokerage 20, exchange 0.03503%, SEBI, GST 18%, STT 0.15%
    turnover = 108.8 * 65
    expected = (20 + turnover * 0.0003503 + turnover * 1e-6) * 1.18 + turnover * 0.0015
    assert entry_quality.leg_charges(108.8, 65, True) == pytest.approx(expected)


def test_a_leg_without_a_quote_or_lot_cannot_be_measured():
    legs = _condor()
    legs[0]["bid"] = None
    assert entry_quality.entry_costs(legs, 1) is None
    assert entry_quality.entry_costs(_condor(lot=None), 1) is None


def _profile(tqs=40.0, key="IRON_CONDOR"):
    return {"strategy_key": key, "tqs": tqs}


def test_a_candidate_with_a_good_credit_and_tqs_passes():
    assert entry_quality.refusal(_profile(), _condor(), 1, entry_quality.Config()) is None


def test_costs_above_30_percent_of_the_credit_refuse_the_entry():
    # credit (12 + 12 - 9 - 9) x 65 = Rs 390; eight orders of brokerage alone are Rs 189
    why = entry_quality.refusal(_profile(), _condor(short_bid=12, short_ask=12.5, wing_bid=8.5, wing_ask=9), 1,
                                entry_quality.Config())
    assert why["status"] == "ENTRY_COST_TOO_HIGH" and "of the Rs 390 credit" in why["reason"]


def test_no_credit_at_tradable_prices_refuses_the_entry():
    why = entry_quality.refusal(_profile(), _condor(short_bid=10, short_ask=11, wing_bid=10, wing_ask=11), 1,
                                entry_quality.Config())
    assert why["status"] == "ENTRY_COST_TOO_HIGH" and "no credit" in why["reason"]


@pytest.mark.parametrize("tqs, refused", [(27.99, True), (28.0, False), (None, True)])
def test_the_tqs_floor_is_hard(tqs, refused):
    why = entry_quality.refusal(_profile(tqs=tqs), _condor(), 1, entry_quality.Config())
    assert (why is not None and why["status"] == "TQS_BELOW_MIN") is refused


def test_zero_turns_the_cost_and_tqs_checks_off():
    cfg = entry_quality.Config(max_cost_to_credit=0, min_tqs=0)
    assert entry_quality.refusal(_profile(tqs=None), _condor(short_bid=12, short_ask=12.5, wing_bid=8.5,
                                                              wing_ask=9), 1, cfg) is None


def test_screen_keeps_the_ranking_order_and_reports_the_rest():
    legs = {"IRON_CONDOR": _condor(), "IRON_BUTTERFLY": _condor()}
    kept, refused = entry_quality.screen([_profile(tqs=10, key="IRON_BUTTERFLY"), _profile(key="IRON_CONDOR")],
                                         legs, 1, entry_quality.Config())
    assert [item["strategy_key"] for item in kept] == ["IRON_CONDOR"]
    assert refused[0]["status"] == "TQS_BELOW_MIN"
    assert entry_quality.refused_context(refused)["status"] == "TQS_BELOW_MIN"


# ------------------------------------------------------------------------------------------------------- streak
def test_every_check_must_pass_on_5_bars_in_a_row():
    cfg, state, results = entry_quality.Config(), {}, []
    for minute in range(30, 35):
        book, ok = entry_quality.streak(state, at(10, minute), cfg, "1m")
        state[entry_quality.STATE_KEY] = book
        results.append((book["count"], ok))
    assert results == [(1, False), (2, False), (3, False), (4, False), (5, True)]


def test_a_gap_starts_the_streak_again():
    cfg = entry_quality.Config()
    state = {entry_quality.STATE_KEY: {"count": 4, "last": at(10, 30).isoformat()}}
    book, ok = entry_quality.streak(state, at(10, 32), cfg, "1m")      # 10:31 was refused or missing
    assert (book["count"], ok) == (1, False)


def test_the_same_bar_counts_once():
    cfg = entry_quality.Config()
    state = {entry_quality.STATE_KEY: {"count": 4, "last": at(10, 30).isoformat()}}
    assert entry_quality.streak(state, at(10, 30), cfg, "1m")[0]["count"] == 4


def test_a_damaged_streak_starts_at_one():
    for stored in ("x", {"count": "many", "last": "then"}, {"last": None}):
        book, _ = entry_quality.streak({entry_quality.STATE_KEY: stored}, at(10, 0), entry_quality.Config(), "1m")
        assert book["count"] == 1


# ------------------------------------------------------------------------------------ no entry after a losing exit
@pytest.mark.parametrize("metrics, loss", [
    ({"entry_credit": 36.7, "cost_to_close_exec": 40.1}, True),
    ({"entry_credit": 36.7, "cost_to_close_exec": 20.0}, False),
    ({"pnl_points_mid": -1.5}, True), ({"pnl_points_mid": 3.0}, False),
    ({}, False), (None, False), ({"entry_credit": "x", "cost_to_close_exec": 1}, False),
])
def test_a_loss_is_read_from_the_exit_bar_marks(metrics, loss):
    assert reentry_guard.exit_was_loss(metrics) is loss


def test_a_losing_exit_stops_new_entries_for_the_rest_of_the_session():
    cfg = reentry_guard.GuardConfig(wait_minutes=0, max_entries=0)
    state = {reentry_guard.STATE_KEY: reentry_guard.record_exit({}, at(10, 21), loss=True)}
    assert reentry_guard.check(state, at(14, 0), cfg)["status"] == "NO_ENTRY_AFTER_LOSS"
    assert reentry_guard.check(state, at(9, 30, date(2026, 12, 28)), cfg) is None      # next session
    later = {reentry_guard.STATE_KEY: reentry_guard.record_entry(state, at(9, 30, date(2026, 12, 28)))}
    assert "loss_day" not in later[reentry_guard.STATE_KEY]


def test_a_winning_exit_or_the_switch_off_does_not_stop_the_session():
    state = {reentry_guard.STATE_KEY: reentry_guard.record_exit({}, at(10, 21), loss=False)}
    assert reentry_guard.check(state, at(14, 0), reentry_guard.GuardConfig(wait_minutes=0, max_entries=0)) is None
    lost = {reentry_guard.STATE_KEY: reentry_guard.record_exit({}, at(10, 21), loss=True)}
    cfg = reentry_guard.GuardConfig(wait_minutes=0, max_entries=0, block_after_loss=False)
    assert reentry_guard.check(lost, at(14, 0), cfg) is None


def test_the_new_defaults_are_the_analysts():
    cfg = reentry_guard.GuardConfig.from_parameters({})
    assert (cfg.wait_minutes, cfg.max_entries, cfg.block_after_loss) == (60.0, 1, True)


def test_the_plugin_records_a_losing_gate_exit(monkeypatch):
    from apps.strategies.plugins.base import EvaluationContext
    from apps.strategies.plugins.options import OptionStrategyPlugin

    plugin = OptionStrategyPlugin()
    captured = {}
    monkeypatch.setattr(plugin, "_exit_decision", lambda state_data, *a, **k: captured.setdefault("state", state_data))
    held = (SimpleNamespace(instrument=SimpleNamespace(option_contract=SimpleNamespace(expiration=date(2026, 12, 29)))),)
    gate = {"action": "EXIT", "reason": "SPOT_GUARD", "metrics": {"entry_credit": 36.7, "cost_to_close_exec": 45.0}}
    context = EvaluationContext(
        strategy_instance=SimpleNamespace(timeframe="1m", parameters={}), strategy_version=None, instrument=None,
        bar={"window_end": at(10, 21).isoformat()}, indicators={}, previous_indicators={}, previous_state="LONG",
        state_data={},
    )
    plugin._evaluate_exit(context, held, {"opened_at": DAY.isoformat()}, {"exit_gate": gate})
    assert captured["state"][reentry_guard.STATE_KEY]["loss_day"] == DAY.isoformat()


# ---------------------------------------------------------------------------------------------- live entry path
@pytest.fixture
def approved(monkeypatch, settings, db):
    from tests import test_option_strategy_execution as base

    portfolio, instance, version, now = base._approved_entry(monkeypatch, settings)
    import apps.strategies.option_execution as execution

    original = execution.IBKROptionChainClient

    class WithLots:
        def __init__(self, inner):
            self.inner = inner
            self.provider, self.definitions = inner.provider, inner.definitions

        def expiries(self, *args):
            return self.inner.expiries(*args)

        def chain(self, *args):
            chain = self.inner.chain(*args)
            return {**chain, "rows": [{**row, "lot_size": "1"} for row in chain["rows"]]}

    monkeypatch.setattr(execution, "IBKROptionChainClient", lambda session, gateway=None: WithLots(original(session)))
    return instance, version, now


def _prepare(instance, version, now, key, **parameters):
    from apps.strategies.option_execution import prepare_option_context

    instance.parameters = {**instance.parameters, **parameters}
    instance.save(update_fields=["parameters"])
    return prepare_option_context(instance, version, {"bar_id": key, "version": 1, "window_end": now.isoformat()}, {})


def test_the_live_entry_refuses_a_costly_structure_before_locking_it(approved):
    from apps.strategies.models import OptionSelectionSnapshot

    instance, version, now = approved
    context = _prepare(instance, version, now, "costly", entry_quality_mode="ON", entry_band_strikes=False,
                       entry_min_tqs=0, entry_persist_bars=1, entry_max_cost_to_credit=0.0001)
    assert context["status"] == "ENTRY_COST_TOO_HIGH"
    assert not OptionSelectionSnapshot.objects.filter(strategy_instance=instance).exists()


def test_the_live_entry_waits_for_bars_in_a_row_and_keeps_the_streak(approved):
    instance, version, now = approved
    context = _prepare(instance, version, now, "streak", entry_quality_mode="ON", entry_band_strikes=False,
                       entry_min_tqs=0, entry_persist_bars=3, entry_max_cost_to_credit=10)
    assert context["status"] == "ENTRY_PERSIST" and "1 of 3" in context["reason"]
    assert context["state_data"][entry_quality.STATE_KEY]["count"] == 1


def test_with_the_rules_off_the_live_entry_is_as_before(approved):
    instance, version, now = approved   # a daily strategy: AUTO leaves it alone
    context = _prepare(instance, version, now, "off")
    assert context["status"] in {"READY", "WAITING_FOR_OPTION_QUOTES"}
    assert entry_quality.STATE_KEY not in (context.get("state_data") or {})


def test_the_ledger_and_the_assistant_name_the_new_refusals():
    from apps.intelligence.services.why_no_trade import GATES
    from apps.strategies.reporting import GATE_LABELS

    for status in ("NO_ENTRY_AFTER_LOSS", "ENTRY_COST_TOO_HIGH", "TQS_BELOW_MIN", "ENTRY_PERSIST"):
        assert status in GATE_LABELS and status in GATES


# ------------------------------------------------------------------------------------------------------ replay
def test_the_replay_builds_the_rules_for_one_minute_only():
    from decimal import Decimal
    from apps.backtest.replay.strategy import ReplayStrategy

    def replay(timeframe):
        return ReplayStrategy(definition_key="IRON_CONDOR", parameters={"rps_threshold": 60}, timeframe=timeframe,
                              capital=Decimal(100000), broker=None, daily_fill_after=datetime.min.time())

    assert replay("1m").quality == entry_quality.Config()
    assert replay("5m").quality is None
