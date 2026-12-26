"""1-minute strategy fixes of 26 Dec 2026: the re-entry guard, fast exits and the exit-not-filled alert.

Each rule is on for 1-minute strategies only (AUTO); a 5-minute strategy decides, prices and times out as before.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.oms import option_pricing
from apps.strategies.option_analytics import reentry_guard

IST = ZoneInfo("Asia/Kolkata")
D = Decimal
DAY = date(2026, 12, 24)


def at(hour, minute, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


# ------------------------------------------------------------------------------------------- re-entry guard (pure)
@pytest.mark.parametrize("parameters, timeframe, expected", [
    ({}, "1m", True), ({}, "5m", False), ({}, "15m", False), ({}, "1d", False),
    ({"reentry_guard_mode": "ON"}, "5m", True), ({"reentry_guard_mode": "OFF"}, "1m", False),
    ({"reentry_guard_mode": "nonsense"}, "1m", True), ({"reentry_guard_mode": "nonsense"}, "5m", False),
])
def test_the_guard_is_on_for_one_minute_strategies_only(parameters, timeframe, expected):
    assert reentry_guard.applies(parameters, timeframe) is expected


def test_an_empty_book_never_refuses():
    assert reentry_guard.check({}, at(10, 0), reentry_guard.GuardConfig()) is None
    assert reentry_guard.check(None, at(10, 0), reentry_guard.GuardConfig()) is None


def test_a_new_entry_waits_after_an_exit_then_is_allowed():
    cfg = reentry_guard.GuardConfig(wait_minutes=30, max_entries=5)
    state = {reentry_guard.STATE_KEY: reentry_guard.record_exit({}, at(10, 21))}
    refused = reentry_guard.check(state, at(10, 29), cfg)   # 23 Dec: it re-entered 8 minutes after the exit
    assert refused["status"] == "REENTRY_WAIT"
    assert "10:21" in refused["reason"] and "10:51" in refused["reason"]
    assert reentry_guard.check(state, at(10, 50), cfg)["status"] == "REENTRY_WAIT"
    assert reentry_guard.check(state, at(10, 51), cfg) is None


def test_an_exit_on_an_earlier_session_never_blocks():
    cfg = reentry_guard.GuardConfig(wait_minutes=30)
    state = {reentry_guard.STATE_KEY: reentry_guard.record_exit({}, at(15, 20, date(2026, 12, 23)))}
    assert reentry_guard.check(state, at(9, 20), cfg) is None


def test_the_daily_cap_counts_entries_of_this_session_only():
    cfg = reentry_guard.GuardConfig(wait_minutes=0, max_entries=2)
    state = {}
    state[reentry_guard.STATE_KEY] = reentry_guard.record_entry(state, at(9, 30))
    assert reentry_guard.check(state, at(9, 40), cfg) is None
    state[reentry_guard.STATE_KEY] = reentry_guard.record_entry(state, at(11, 0))
    refused = reentry_guard.check(state, at(12, 0), cfg)
    assert refused["status"] == "DAILY_ENTRY_CAP" and "2 of 2" in refused["reason"]
    # the next session starts again from zero
    assert reentry_guard.check(state, at(9, 30, date(2026, 12, 28)), cfg) is None
    assert reentry_guard.record_entry(state, at(9, 30, date(2026, 12, 28)))["entries"] == 1


def test_zero_turns_each_rule_off():
    cfg = reentry_guard.GuardConfig(wait_minutes=0, max_entries=0)
    state = {reentry_guard.STATE_KEY: {"date": DAY.isoformat(), "entries": 9, "last_exit_at": at(10, 0).isoformat()}}
    assert reentry_guard.check(state, at(10, 1), cfg) is None


def test_a_damaged_book_is_read_as_empty():
    cfg = reentry_guard.GuardConfig()
    for stored in ("x", {"date": DAY.isoformat(), "entries": "lots", "last_exit_at": "yesterday"}, {"entries": None}):
        assert reentry_guard.check({reentry_guard.STATE_KEY: stored}, at(10, 0), cfg) is None


def test_the_config_reads_the_parameters_and_ignores_bad_values():
    cfg = reentry_guard.GuardConfig.from_parameters({"reentry_wait_minutes": "45", "max_entries_per_day": 1})
    assert (cfg.wait_minutes, cfg.max_entries) == (45.0, 1)
    cfg = reentry_guard.GuardConfig.from_parameters({"reentry_wait_minutes": "soon", "max_entries_per_day": -3})
    assert (cfg.wait_minutes, cfg.max_entries) == (60.0, 1)


def test_the_new_parameters_are_in_the_templates_with_their_defaults():
    from apps.strategies.option_templates import COMMON_DEFAULTS, option_parameter_schema

    properties = option_parameter_schema()["properties"]
    for key, value in {"reentry_guard_mode": "AUTO", "reentry_wait_minutes": 60, "max_entries_per_day": 1,
                       "reentry_block_after_loss": True, "fast_exit_mode": "AUTO", "entry_quality_mode": "AUTO",
                       "entry_max_cost_to_credit": 0.30, "entry_min_tqs": 28, "entry_persist_bars": 5,
                       "entry_band_strikes": True, "entry_wing_points": 100}.items():
        assert COMMON_DEFAULTS[key] == value and properties[key]["default"] == value


# ------------------------------------------------------------------------------------- re-entry guard (plugin)
def _plugin_context(timeframe, state, *, window_end, option_context=None, parameters=None):
    from apps.strategies.plugins.base import EvaluationContext

    instance = SimpleNamespace(timeframe=timeframe, parameters={"rps_threshold": 60, **(parameters or {})})
    return EvaluationContext(
        strategy_instance=instance, strategy_version=None, instrument=None,
        bar={"window_end": window_end, "option_context": option_context or {"status": "REENTRY_WAIT", "reason": "w"}},
        indicators={}, previous_indicators={}, previous_state="FLAT", state_data=state,
    )


def _plugin():
    from apps.strategies.plugins.options import OptionStrategyPlugin
    return OptionStrategyPlugin()


@pytest.mark.parametrize("timeframe, kept", [("1m", True), ("5m", True)])
def test_the_book_survives_the_reset_after_an_exit(timeframe, kept):
    book = {"date": DAY.isoformat(), "entries": 1, "last_exit_at": at(10, 21).isoformat()}
    state = {"exit_requested": True, "entered_expiries": ["2026-12-29"], "legs": [{"instrument_id": 1}],
             reentry_guard.STATE_KEY: book}
    decision = _plugin().evaluate(_plugin_context(timeframe, state, window_end=at(10, 22).isoformat()))
    assert decision.signal_type == "NO_ACTION"
    assert decision.state_data[reentry_guard.STATE_KEY] == book
    assert "legs" not in decision.state_data


def test_the_reset_adds_no_book_when_there_was_none():
    state = {"exit_requested": True, "entered_expiries": []}
    decision = _plugin().evaluate(_plugin_context("5m", state, window_end=at(10, 22).isoformat()))
    assert reentry_guard.STATE_KEY not in decision.state_data


@pytest.mark.parametrize("timeframe, recorded", [("1m", True), ("5m", False)])
def test_the_entry_and_exit_are_recorded_for_one_minute_strategies_only(timeframe, recorded):
    plugin = _plugin()
    context = _plugin_context(timeframe, {}, window_end=at(10, 21).isoformat())
    entry = plugin._reentry_record(context, {}, reentry_guard.record_entry)
    exit_ = plugin._reentry_record(context, {}, reentry_guard.record_exit)
    if recorded:
        assert entry == {reentry_guard.STATE_KEY: {"date": DAY.isoformat(), "entries": 1}}
        assert exit_[reentry_guard.STATE_KEY]["last_exit_at"] == at(10, 21).isoformat()
    else:
        assert entry == {} and exit_ == {}


def test_a_gate_exit_on_a_one_minute_strategy_records_the_exit_time(monkeypatch):
    plugin = _plugin()
    captured = {}
    monkeypatch.setattr(plugin, "_exit_decision", lambda state_data, *a, **k: captured.setdefault("state", state_data))
    held = (SimpleNamespace(instrument=SimpleNamespace(option_contract=SimpleNamespace(expiration=date(2026, 12, 29)))),)
    option_context = {"exit_gate": {"action": "EXIT", "reason": "SPOT_GUARD", "ledger_text": "spot guard"}}
    for timeframe in ("1m", "5m"):
        captured.clear()
        context = _plugin_context(timeframe, {}, window_end=at(10, 21).isoformat(), option_context=option_context)
        plugin._evaluate_exit(context, held, {"opened_at": DAY.isoformat(), "selected_strategy": "IRON_BUTTERFLY"},
                              option_context)
        book = captured["state"].get(reentry_guard.STATE_KEY)
        if timeframe == "1m":
            assert book["last_exit_at"] == at(10, 21).isoformat()
        else:
            assert book is None


# ------------------------------------------------------------------------------- re-entry guard (live entry path)
@pytest.mark.django_db
@pytest.mark.parametrize("timeframe", ["1m", "5m"])
def test_the_live_entry_refuses_before_the_chain_is_read_on_one_minute_only(timeframe):
    from apps.strategies.framework import create_instance
    from apps.strategies.option_execution import prepare_option_context
    from tests.test_option_strategy_execution import _portfolio, _underlying

    portfolio, underlying = _portfolio(), _underlying()
    instance, _ = create_instance(
        name=f"IB {timeframe}", definition_key="IRON_BUTTERFLY", portfolio=portfolio, instrument_id=underlying.pk,
        timeframe=timeframe, parameters={"lots": 1}, target_configuration={"target_weight": 0},
        execution_mode="PAPER", qualify=False,
    )
    instance.state_data = {reentry_guard.STATE_KEY: reentry_guard.record_exit({}, at(10, 21))}
    instance.save(update_fields=["state_data"])
    version = instance.versions.get(version=instance.version)

    class ChainRead(Exception):
        pass

    class Client:
        def expiries(self, instrument, parameters):
            raise ChainRead

    bar = {"bar_id": f"guard-{timeframe}", "version": 1, "window_end": at(10, 29).isoformat()}
    if timeframe == "1m":
        context = prepare_option_context(instance, version, bar, {}, dhan_client=Client(), gateway=None)
        assert context["status"] == "REENTRY_WAIT"
    else:
        with pytest.raises(ChainRead):   # 5-minute: no guard, the entry goes on to read the chain as before
            prepare_option_context(instance, version, bar, {}, dhan_client=Client(), gateway=None)


def test_the_ledger_names_the_new_refusals():
    from apps.strategies.reporting import GATE_LABELS

    assert GATE_LABELS["REENTRY_WAIT"] == "Wait after exit"
    assert GATE_LABELS["DAILY_ENTRY_CAP"] == "Entries per day"


# ------------------------------------------------------------------------------------- re-entry guard (replay)
def _replay(timeframe, parameters=None):
    from apps.backtest.replay.strategy import ReplayStrategy

    return ReplayStrategy(definition_key="IRON_BUTTERFLY", parameters={"rps_threshold": 60, **(parameters or {})},
                          timeframe=timeframe, capital=D(100000), broker=None,
                          daily_fill_after=datetime.min.time())


def test_the_replay_applies_the_same_guard():
    replay = _replay("1m")
    assert replay.reentry_on
    replay.reentry_state[reentry_guard.STATE_KEY] = reentry_guard.record_exit({}, at(10, 21))
    assert replay._entry(at(10, 29))["status"] == "REENTRY_WAIT"


@pytest.mark.parametrize("timeframe, parameters", [("5m", {}), ("1m", {"reentry_guard_mode": "OFF"})])
def test_the_replay_has_no_guard_where_it_is_off(timeframe, parameters):
    assert _replay(timeframe, parameters).reentry_on is False


# ----------------------------------------------------------------------------------------- fast exits (pricing)
@pytest.mark.parametrize("side, bid, ask", [("BUY", "40", "41"), ("SELL", "40", "41"), ("BUY", "3", "3.2"),
                                            ("SELL", "2.85", "3")])
def test_without_fast_exit_the_price_is_exactly_as_before(side, bid, ask):
    band = D("0.02")
    anchor = D(ask) if side == "BUY" else D(bid)
    expected = option_pricing.round_to_tick(anchor * (1 + band if side == "BUY" else 1 - band), D("0.05"), side)
    assert option_pricing.marketable_limit_price(side, tick=D("0.05"), band=band, bid=D(bid), ask=D(ask)) == expected


def test_fast_exit_room_is_the_wider_of_the_percent_and_the_points():
    price = option_pricing.marketable_limit_price
    # Rs 41 ask: 5% (2.05) beats Rs 1
    assert price("BUY", tick=D("0.05"), band=D("0.05"), ask=D("41"), min_points=D("1")) == D("43.05")
    # Rs 3 bid: Rs 1 beats 5% (0.15)
    assert price("SELL", tick=D("0.05"), band=D("0.05"), bid=D("3"), min_points=D("1")) == D("2.00")
    # never below one tick
    assert price("SELL", tick=D("0.05"), band=D("0.05"), bid=D("0.50"), min_points=D("1")) == D("0.05")


@override_settings(OPTION_FAST_EXIT_BAND_PCT=1, OPTION_MARKETABLE_LIMIT_BAND_PCT=2)
def test_the_fast_exit_band_is_never_narrower_than_the_normal_band():
    assert option_pricing.fast_exit_band() == D("0.02")


@pytest.mark.parametrize("current, target, closing", [
    (-65, 0, True), (65, 0, True), (-130, -65, True), (0, -65, False), (-65, -130, False), (-65, 65, False),
    (65, 65, False),
])
def test_only_an_order_that_reduces_the_position_is_an_exit(current, target, closing):
    assert option_pricing.closes_position(D(current), D(target)) is closing


@pytest.mark.parametrize("parameters, timeframe, fast", [
    ({}, "1m", True), ({}, "5m", False), ({"fast_exit_mode": "ON"}, "5m", True), ({"fast_exit_mode": "OFF"}, "1m", False),
])
def test_fast_exits_are_on_for_one_minute_strategies_only(parameters, timeframe, fast):
    assert option_pricing.fast_exit_strategy(parameters, timeframe) is fast


@pytest.mark.django_db
@override_settings(OPTION_MARKETABLE_LIMIT_ALWAYS=True)
def test_the_protected_order_uses_the_fast_room_only_when_asked(monkeypatch):
    monkeypatch.setattr(option_pricing, "latest_quote", lambda instrument: (D("3"), D("3.2")))
    instrument = SimpleNamespace(asset_class="OPT", min_tick=D("0.05"))
    normal = option_pricing.protected_option_order(None, instrument, "SELL", "MKT", None, D("3.1"))
    fast = option_pricing.protected_option_order(None, instrument, "SELL", "MKT", None, D("3.1"), fast_exit=True)
    assert normal[1] == D("2.90") and "fast_exit" not in normal[2]
    assert fast[1] == D("2.00") and fast[2]["fast_exit"] is True


# --------------------------------------------------------------------------------- fast exits (planner, timeout)
def _held_condor(timeframe):
    from apps.allocation.models import RebalancePolicy
    from apps.market_streams.models import InstrumentMarketState
    from apps.portfolios.models import PortfolioPosition
    from apps.strategies.framework import create_instance
    from apps.strategies.models import StrategyAttributedPosition
    from tests.test_option_strategy_execution import _option, _portfolio, _underlying

    portfolio, underlying = _portfolio(), _underlying()
    RebalancePolicy.objects.create(portfolio=portfolio, mode="PAPER", instrument_drift_threshold="0.01",
                                   minimum_trade_notional=1, fee_buffer=0, cash_buffer_percent=0, maximum_turnover=2)
    instance, _ = create_instance(name="IC", definition_key="IRON_CONDOR", portfolio=portfolio,
                                  instrument_id=underlying.pk, timeframe=timeframe, parameters={"lots": 1},
                                  target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False)
    expiry = date.today() + timedelta(days=6)
    legs = {}
    for index, (strike, right, quantity, price) in enumerate(
            [(22000, "P", -1, 30), (21000, "P", 1, 10), (24000, "C", -1, 30), (25000, "C", 1, 10)]):
        leg = _option(underlying, expiry, strike, right, 40 + index)
        InstrumentMarketState.objects.create(instrument=leg, status="FRESH", reference_price=price,
                                             latest_event_at=timezone.now(), stale_after_seconds=3600)
        StrategyAttributedPosition.objects.create(strategy_instance=instance, portfolio=portfolio, instrument=leg,
                                                  quantity=quantity, average_cost=price)
        PortfolioPosition.objects.create(portfolio=portfolio, instrument=leg, quantity=quantity, average_cost=price)
        legs[(strike, right)] = leg
    return portfolio, instance, legs


def _flatten_run(timeframe, key):
    from apps.rebalancing.coordinator import build_portfolio_target_snapshot
    from apps.rebalancing.services import plan_rebalance
    from apps.strategies.framework import flatten_instance

    portfolio, instance, legs = _held_condor(timeframe)
    flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    assert snapshot.status == "READY", snapshot.rejected_targets
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", key, target_snapshot=snapshot, automatic=True)
    return run, legs


@pytest.mark.django_db
@pytest.mark.parametrize("timeframe, fast", [("1m", True), ("5m", False)])
def test_the_planner_marks_a_one_minute_exit_as_fast(timeframe, fast):
    run, legs = _flatten_run(timeframe, f"flatten-{timeframe}")
    marked = set(run.snapshot.get("fast_exit_instruments") or ())
    assert marked == ({leg.pk for leg in legs.values()} if fast else set())


def _send(intent):
    from apps.oms.services import create_order, transition

    order = create_order(intent)
    transition(order, "QUEUED", "test", f"t:{order.pk}:2")
    transition(order, "SUBMITTED", "test", f"t:{order.pk}:3")
    return order


def _age(model, pk, seconds):
    model.objects.filter(pk=pk).update(created_at=timezone.now() - timedelta(seconds=seconds))


@pytest.mark.django_db
@override_settings(REBALANCE_ORDER_TIMEOUT_SECONDS=300, OPTION_FAST_EXIT_TIMEOUT_SECONDS=30)
@pytest.mark.parametrize("timeframe", ["1m", "5m"])
def test_a_one_minute_exit_order_is_replaced_after_30_seconds_a_5_minute_one_after_300(timeframe):
    from apps.oms.models import OrderIntent
    from apps.rebalancing.services import time_out_fast_exits, time_out_stuck_rebalance

    run, legs = _flatten_run(timeframe, f"timeout-{timeframe}")
    short = OrderIntent.objects.get(rebalance=run, instrument=legs[(22000, "P")])
    order = _send(short)
    _age(OrderIntent, short.pk, 45)
    _age(type(order), order.pk, 45)

    swept = time_out_fast_exits()
    order.refresh_from_db()
    if timeframe == "1m":
        assert swept == 1 and order.status == "CANCEL_PENDING"
        history = order.status_history.order_by("-pk").first()
        assert history.reason_code == "REBALANCE_ORDER_TIMEOUT" and "30s" in history.reason
    else:
        assert swept == 0 and order.status == "SUBMITTED"
        assert time_out_stuck_rebalance(run) == []   # 45 s is well inside 300 s


@pytest.mark.django_db
@override_settings(REBALANCE_ORDER_TIMEOUT_SECONDS=300, OPTION_FAST_EXIT_TIMEOUT_SECONDS=30)
def test_an_unsent_wing_of_a_fast_exit_keeps_the_normal_limit():
    from apps.oms.models import OrderIntent
    from apps.rebalancing.services import time_out_fast_exits, time_out_stuck_rebalance

    run, legs = _flatten_run("1m", "timeout-wing")
    wing = OrderIntent.objects.get(rebalance=run, instrument=legs[(21000, "P")])
    OrderIntent.objects.filter(pk=wing.pk).update(eligible=True)
    _age(OrderIntent, wing.pk, 120)
    time_out_fast_exits()
    assert time_out_stuck_rebalance(run) == []
    wing.refresh_from_db()
    assert wing.operation_status == "PENDING"


def test_the_fast_exit_sweep_is_scheduled_on_the_coordination_queue():
    from django.conf import settings

    assert settings.CELERY_BEAT_SCHEDULE["time-out-fast-exits"]["schedule"] == 15.0
    assert "apps.rebalancing.tasks.time_out_fast_exits" in settings.REBALANCING_TASK_ROUTES


# ----------------------------------------------------------------------------------------------- the alert
def _exiting(timeframe, exit_at, *, held=True, name="IB 1m"):
    from apps.strategies.framework import create_instance
    from apps.strategies.models import StrategyAttributedPosition
    from tests.test_option_strategy_execution import _option, _portfolio, _underlying

    portfolio, underlying = _portfolio(), _underlying()
    instance, _ = create_instance(name=name, definition_key="IRON_BUTTERFLY", portfolio=portfolio,
                                  instrument_id=underlying.pk, timeframe=timeframe, parameters={"lots": 1},
                                  target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False)
    instance.state_data = {"exit_requested": True,
                           reentry_guard.STATE_KEY: reentry_guard.record_exit({}, exit_at)}
    instance.save(update_fields=["state_data"])
    if held:
        leg = _option(underlying, date(2026, 12, 29), 25800, "P", 1)
        StrategyAttributedPosition.objects.create(strategy_instance=instance, portfolio=portfolio, instrument=leg,
                                                  quantity=-65, average_cost=40)
    return instance


def _alert_codes(now):
    from apps.core.operator_alerts import compute_alerts
    return {a["code"]: a for a in compute_alerts(now=now)}


@pytest.mark.django_db
@override_settings(OPTION_EXIT_STUCK_ALERT_SECONDS=90)
def test_an_exit_still_holding_a_leg_raises_an_alert():
    _exiting("1m", at(10, 21))
    assert "OPTION_EXIT_NOT_FILLED" not in _alert_codes(at(10, 22))      # 60 s after the bar: still working
    alert = _alert_codes(at(10, 23))["OPTION_EXIT_NOT_FILLED"]           # 120 s
    assert alert["severity"] == "CRITICAL" and "IB 1m" in alert["detail"]


@pytest.mark.django_db
@pytest.mark.parametrize("timeframe, held", [("5m", True), ("1m", False)])
def test_no_alert_for_a_five_minute_strategy_or_a_finished_exit(timeframe, held):
    _exiting(timeframe, at(10, 21), held=held)
    assert "OPTION_EXIT_NOT_FILLED" not in _alert_codes(at(10, 30))
