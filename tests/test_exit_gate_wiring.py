"""Engine wiring of the analyst's exit gate and two-sided selector (finflock_options).

The decision logic itself is covered by tests/test_finflock_options.py (the
analyst's 26 tests). These tests cover what the engine adds around it: building
the position and snapshot from attributed fills and IBKR quotes, persisting the
gate state idempotently, mapping decisions to EXIT/HOLD, the profiles per
definition, alerts, and the selector's entry path.
"""
from datetime import date, datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal

import pandas as pd
import pytest

from apps.audit.models import AuditEvent
from apps.instruments.models import Instrument
from apps.market_data.ibkr_options import IBKROptionDataUnavailable
from apps.portfolios.models import TradingPortfolio
from apps.strategies.framework import create_instance, evaluate_instance
from apps.strategies.models import OptionSelectionSnapshot, StrategyAttributedPosition
from apps.strategies.option_analytics import gate_runtime
from apps.strategies.option_analytics.finflock_options import IST, bs_price, year_fraction
from apps.strategies.option_execution import prepare_exit_context, prepare_option_context
from tests.test_option_strategy_execution import _option, _portfolio, _underlying


pytestmark = pytest.mark.django_db
D = Decimal
UTC = datetime_timezone.utc
EXPIRY = date(2026, 11, 17)
# Strategy B's live condor from the analyst's report: credit 38.10, max loss 11.90, stop at 44.05.
CONDOR = (("P", 25100, 65, "106.30", "long_put"), ("P", 25150, -65, "126.00", "short_put"),
          ("C", 25350, -65, "145.75", "short_call"), ("C", 25400, 65, "127.35", "long_call"))
TEMPLATE = {25100: 41.30, 25150: 60.00, 25350: 22.00, 25400: 13.00}   # cost to close 27.70


def _ist(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=IST)


def _base():
    portfolio = TradingPortfolio.objects.filter(name="Automatic options").first() or _portfolio()
    underlying = Instrument.objects.filter(symbol="NIFTY").first() or _underlying()
    return portfolio, underlying


def _holding_condor(definition_key="IRON_CONDOR", timeframe="5m", parameters=None):
    portfolio, underlying = _base()
    shift = StrategyAttributedPosition.objects.count()
    instruments = [
        Instrument.objects.filter(symbol=f"NIFTY-{EXPIRY:%Y%m%d}-{strike}-{right}").first()
        or _option(underlying, EXPIRY, strike, right, 40 + shift + index)
        for index, (right, strike, *_rest) in enumerate(CONDOR)
    ]
    instance, _ = create_instance(
        name=f"NIFTY gate {shift}", definition_key=definition_key, portfolio=portfolio,
        instrument_id=underlying.pk, timeframe=timeframe, parameters={"lots": 1, **(parameters or {})},
        target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False,
    )
    legs = [
        {"instrument_id": item.pk, "conid": item.broker_contract.conid, "role": role,
         "side": "BUY" if quantity > 0 else "SELL", "ratio": 1, "right": right, "strike": str(strike),
         "expiration": EXPIRY.isoformat(), "multiplier": "1", "lot_size": "65",
         "target_quantity": str(quantity)}
        for item, (right, strike, quantity, _cost, role) in zip(instruments, CONDOR)
    ]
    instance.enabled, instance.state = True, "LONG"
    instance.state_data = {"selected_strategy": "IRON_CONDOR", "opened_at": "2026-11-12",
                           "expiration": EXPIRY.isoformat(), "legs": legs, "atr14": "325.05"}
    instance.save()
    for item, (_right, _strike, quantity, cost, _role) in zip(instruments, CONDOR):
        StrategyAttributedPosition.objects.create(
            strategy_instance=instance, portfolio=portfolio, instrument=item,
            quantity=D(quantity), average_cost=D(cost),
        )
    return instance, legs


def _quotes_client(cost_mid, *, spot=25209, fail=False, observed=None):
    scale = cost_mid / 27.70

    class Client:
        def __init__(self, session, gateway=None):
            pass

        def underlying_price(self, instrument):
            if fail:
                raise IBKROptionDataUnavailable("gateway disconnected")
            return D(str(spot))

        def contract_quotes(self, contracts):
            rows = {}
            for contract in contracts:
                strike = Instrument.objects.get(broker_contract__conid=contract["conid"]).option_contract.strike
                mid = TEMPLATE[int(strike)] * scale
                rows[str(contract["conid"])] = {"bid": D(str(round(mid - 0.5, 4))), "ask": D(str(round(mid + 0.5, 4))),
                                                "close": D(str(mid)), "observed_at": observed}
            return rows

        def underlying_and_leg_quotes(self, instrument, contracts):
            return self.underlying_price(instrument), self.contract_quotes(contracts), None

    return Client


def _context(monkeypatch, settings, instance, when, cost_mid, **client):
    settings.OPTION_CHAIN_PROVIDER = "IBKR"
    monkeypatch.setattr("apps.strategies.option_execution.IBKROptionChainClient",
                        _quotes_client(cost_mid, observed=when - timedelta(seconds=5), **client))
    return prepare_exit_context(instance, {"window_end": when.astimezone(UTC).isoformat(), "close": "25209"})


# --- exit gate -------------------------------------------------------------------

def test_the_review_condor_holds_today_and_reports_its_stop(monkeypatch, settings):
    instance, _ = _holding_condor()
    context = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 14, 50), 27.70)
    gate = context["exit_gate"]
    assert (context["status"], gate["action"], gate["reason"]) == ("HOLDING", "HOLD", "HOLD")
    assert abs(gate["metrics"]["capture"] - 0.273) < 0.002
    assert gate["stop_cost_to_close"] == 44.05
    assert gate["profile"] == "FAVOURABLE"


def test_the_stop_fires_past_4405_and_alerts(monkeypatch, settings):
    instance, _ = _holding_condor()
    context = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 11, 0), 44.10)
    gate = context["exit_gate"]
    assert (context["status"], gate["reason"]) == ("EXIT_GATE_EXIT", "HARD_STOP_LOSS")
    assert [order["action"] for order in gate["orders"]] == ["BUY", "BUY", "SELL", "SELL"]
    assert AuditEvent.objects.filter(event_type="OPTION_EXIT_GATE_ALERT", aggregate_id=str(instance.pk)).exists()


def test_profiles_follow_the_analysts_recommendation(monkeypatch, settings):
    # Expiry eve 14:35, 82% captured: the favourable profile banks it, max-EV holds.
    condor, _ = _holding_condor()
    favourable = _context(monkeypatch, settings, condor, _ist(2026, 11, 16, 14, 35), 6.86)["exit_gate"]
    assert (favourable["profile"], favourable["reason"]) == ("FAVOURABLE", "FAVOURABLE_EXPIRY_EVE_LOCK")
    auto, _ = _holding_condor(definition_key="RPS_OPTIONS_AUTO_SELECTOR")
    max_ev = _context(monkeypatch, settings, auto, _ist(2026, 11, 16, 14, 35), 6.86)["exit_gate"]
    assert (max_ev["profile"], max_ev["action"]) == ("MAX_EV", "HOLD")
    forced, _ = _holding_condor(definition_key="RPS_OPTIONS_AUTO_SELECTOR", parameters={"exit_profile": "FAVOURABLE"})
    assert _context(monkeypatch, settings, forced, _ist(2026, 11, 16, 14, 35), 6.86)["exit_gate"]["action"] == "EXIT"


def test_a_retried_bar_does_not_double_count_the_gate_state(monkeypatch, settings):
    instance, _ = _holding_condor()
    when = _ist(2026, 11, 16, 11, 0)
    first = _context(monkeypatch, settings, instance, when, 20.0)["state_data"]["exit_gate_state"]
    instance.state_data = {**instance.state_data, "exit_gate_state": first}
    again = _context(monkeypatch, settings, instance, when, 20.0)["state_data"]["exit_gate_state"]
    assert again["after"]["bars_evaluated"] == 1 == first["after"]["bars_evaluated"]
    assert len(again["after"]["recent_spots"]) == 1


def test_a_quote_outage_defers_but_the_expiry_day_exit_still_fires(monkeypatch, settings):
    instance, _ = _holding_condor()
    deferred = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 11, 0), 27.70, fail=True)
    assert deferred["exit_gate"]["reason"] == "STALE_QUOTES_DEFERRED"
    assert "gateway disconnected" in deferred["exit_gate"]["quote_error"]
    timed = _context(monkeypatch, settings, instance, _ist(2026, 11, 17, 14, 45), 27.70, fail=True)
    assert (timed["status"], timed["exit_gate"]["reason"]) == ("EXIT_GATE_EXIT", "EXPIRY_DAY_TIME_EXIT")


def test_the_closing_print_is_never_acted_on(monkeypatch, settings):
    instance, _ = _holding_condor()
    context = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 15, 30), 60.0)
    assert context["exit_gate"]["reason"] == "CLOSING_PRINT_IGNORED"


def test_daily_strategies_keep_the_previous_lifecycle(monkeypatch, settings):
    instance, _ = _holding_condor(timeframe="1d")
    context = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 15, 30), 27.70)
    assert "exit_gate" not in context


def _bar(instance, when, option_context):
    name = f"gate-{instance.pk}-{when.isoformat()}"
    return evaluate_instance(
        instance, bar={"bar_id": name, "window_end": when.astimezone(UTC).isoformat(), "is_final": True,
                       "close": "25209", "option_context": option_context},
        indicators={}, event_id=name,
    )


def test_the_plugin_exits_on_the_gate_and_never_reverses_an_exit(monkeypatch, settings):
    instance, _ = _holding_condor()
    hold = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 11, 0), 27.70)
    run = _bar(instance, _ist(2026, 11, 16, 11, 0), hold)
    assert run.signal.signal_type == "HOLD_OPTIONS"
    instance.refresh_from_db()
    assert instance.state_data["exit_gate_state"]["after"]["bars_evaluated"] == 1
    assert instance.state_data["exit_gate_last"]["reason"] == "HOLD"

    stop = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 11, 5), 44.10)
    run = _bar(instance, _ist(2026, 11, 16, 11, 5), stop)
    assert run.signal.signal_type == "EXIT_OPTIONS"
    assert set(run.targets.values_list("target_quantity", flat=True)) == {D(0)}
    instance.refresh_from_db()
    assert instance.state_data["exit_reason_codes"] == ["HARD_STOP_LOSS"]

    # Legs still held while the exit orders work: a calmer bar must not undo the exit.
    calm = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 11, 10), 27.70)
    run = _bar(instance, _ist(2026, 11, 16, 11, 10), calm)
    assert run.signal.signal_type == "EXIT_OPTIONS"
    assert "Exit in progress" in run.signal.reason


# --- selector ---------------------------------------------------------------------

SEL_TS = _ist(2026, 11, 16, 10, 10)
EXPIRIES = [date(2026, 11, 17), date(2026, 11, 23)]
OBSERVATION = {
    "spot": 25309.0, "atr_support": 25144.30 - 0.75 * 325.05, "atr_resistance": 25144.30 + 0.75 * 325.05,
    "support": 25144.30 - 0.75 * 325.05, "resistance": 25144.30 + 0.75 * 325.05,
    "feature_cutoff": "2026-11-13T00:00:00", "atr14_daily": 325.05, "adx14": 4.96, "rps_base": 49.87,
    "oi_support": 25175.68, "oi_resistance": 25502.15, "atm_iv": None,
}


def _selector_chain(expiration):
    t = year_fraction(SEL_TS, expiration)
    definition = {"exchange": "NSE", "trading_class": "NIFTY", "multiplier": "1",
                  "expirations": [e.isoformat() for e in EXPIRIES], "strikes": []}
    rows = []
    for index, strike in enumerate(range(23500, 27201, 50)):
        for right in ("P", "C"):
            price = bs_price(25309.0, strike, 0.16, t, right)
            rows.append({"conid": 990000 + index * 2 + (right == "C"), "strike": D(strike), "right": right,
                         "bid": D(str(round(max(0.0, price - 0.5), 4))), "ask": D(str(round(price + 0.5, 4))),
                         "price": D(str(round(price, 4))), "oi": 1000, "volume": 100, "iv": D("0.16"),
                         "lot_size": "65", "expiration": expiration, "chain_definition": definition})
    definition["strikes"] = sorted({str(row["strike"]) for row in rows})
    return rows


def _selector_entry_setup(monkeypatch, settings, definition_key, *, expiries=EXPIRIES, bias=0.0):
    settings.OPTION_CHAIN_PROVIDER = "IBKR"
    portfolio, underlying = _base()
    instance, _ = create_instance(
        name=f"NIFTY selector {definition_key}", definition_key=definition_key, portfolio=portfolio,
        instrument_id=underlying.pk, timeframe="5m", parameters={"lots": 1, "rps_threshold": 35},
        target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False,
    )

    class Chain:
        provider = "IBKR"
        definitions = None

        def expiries(self, instrument, parameters):
            return list(expiries)

        def chain(self, instrument, parameters, expiration):
            assert parameters["option_strike_count"] == 41
            return {"provider": "IBKR", "spot": D("25309"), "expiration": expiration,
                    "observed_at": SEL_TS.astimezone(UTC), "rows": _selector_chain(expiration)}

    qualified = []

    def qualify(**payload):
        qualified.append(payload)
        strike = int(D(payload["strike"]))
        expiration = date.fromisoformat(payload["expiration"])
        item = _option(underlying, expiration, strike, payload["right"], 500 + len(qualified))
        return item, item.broker_contract, item.option_contract

    monkeypatch.setattr("apps.strategies.option_execution.IBKROptionChainClient", lambda session, gateway=None: Chain())
    monkeypatch.setattr("apps.strategies.option_execution.qualify_option_contract", qualify)
    monkeypatch.setattr("apps.strategies.option_execution._ensure_option_leases", lambda *args: None)
    monkeypatch.setattr("apps.strategies.option_execution._observation_with_features",
                        lambda *args, **kwargs: (dict(OBSERVATION), None))
    monkeypatch.setattr("apps.strategies.option_analytics.gate_runtime.history_extras",
                        lambda *args, **kwargs: {"hv10": 0.09, "directional_bias": bias, "two_session_move_atr": 0.0})
    return instance, instance.versions.get(version=instance.version)


def test_the_auto_selector_opens_the_analysts_condor_on_the_23_nov_expiry(monkeypatch, settings):
    instance, version = _selector_entry_setup(monkeypatch, settings, "RPS_OPTIONS_AUTO_SELECTOR")
    context = prepare_option_context(instance, version, {"bar_id": "sel", "version": 1,
                                                         "window_end": SEL_TS.astimezone(UTC).isoformat()}, {})
    snapshot = OptionSelectionSnapshot.objects.get(strategy_instance=instance)
    assert snapshot.selected_strategy == "IRON_CONDOR" and snapshot.expiration == date(2026, 11, 23)
    strikes = {(leg["right"], leg["role"]): D(leg["strike"]) for leg in snapshot.selected_legs}
    assert strikes[("P", "short_put")] <= 24900 and strikes[("C", "short_call")] >= 25550
    assert strikes[("P", "short_put")] - strikes[("P", "long_put")] == 200
    assert strikes[("C", "long_call")] - strikes[("C", "short_call")] == 200
    evidence = snapshot.source_snapshot["selection_evidence"]
    assert evidence["model"] == "finflock-structure-selector-1.0.0"
    assert any(line.startswith("route: IRON_CONDOR") for line in evidence["reasons"])
    assert context["atr14"] == "325.05000000" or float(context["atr14"]) == 325.05


def test_one_day_to_expiry_is_refused(monkeypatch, settings):
    instance, version = _selector_entry_setup(monkeypatch, settings, "RPS_OPTIONS_AUTO_SELECTOR",
                                              expiries=[date(2026, 11, 17)])
    context = prepare_option_context(instance, version, {"bar_id": "sel1", "version": 1,
                                                         "window_end": SEL_TS.astimezone(UTC).isoformat()}, {})
    assert context["status"] == "NO_EXPIRY" and "2-7 trading days" in context["reason"]


def test_a_fixed_definition_opens_only_its_own_structure(monkeypatch, settings):
    instance, version = _selector_entry_setup(monkeypatch, settings, "PUT_CREDIT_SPREAD")
    prepare_option_context(instance, version, {"bar_id": "selp", "version": 1,
                                               "window_end": SEL_TS.astimezone(UTC).isoformat()}, {})
    snapshot = OptionSelectionSnapshot.objects.get(strategy_instance=instance)
    assert snapshot.selected_strategy == "PUT_CREDIT_SPREAD" and len(snapshot.selected_legs) == 2
    route = [line for line in snapshot.source_snapshot["selection_evidence"]["reasons"] if line.startswith("route:")]
    assert route == ["route: PUT_CREDIT_SPREAD (fixed by the strategy definition; ADX 5.0, bias +0.00)"]


def test_history_extras_measure_ten_day_vol_and_the_two_session_bias():
    days = pd.date_range("2026-10-26", periods=14, freq="B")
    closes = [25000 * (1.006 if index % 2 else 0.995) ** 1 + index for index in range(14)]
    frame = pd.DataFrame({"close": closes}, index=days)
    extras = gate_runtime.history_extras(frame, date(2026, 11, 16), closes[-2] + 325.05 * 1.25, 325.05)
    assert extras["hv10"] and extras["hv10"] > 0
    assert extras["directional_bias"] == pytest.approx(1.0)
    flat = gate_runtime.history_extras(frame, date(2026, 11, 16), closes[-2], 325.05)
    assert flat["directional_bias"] == pytest.approx(0.0)


def test_the_hold_also_records_a_live_view_without_another_gateway_call(monkeypatch, settings):
    from apps.strategies import option_execution

    instance, _ = _holding_condor()
    calls = []
    original = option_execution._observation
    monkeypatch.setattr(option_execution, "_observation",
                        lambda *a, **k: calls.append(k.get("chain_rows")) or original(*a, **k))
    context = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 14, 50), 27.70)
    assert context["status"] == "HOLDING"
    view = context["live_view"]
    assert view["basis"] == "LIVE"
    assert calls == [[]]  # RPS now uses no chain: the hold fetched only spot + the held legs
    assert "rps" in view or "rps_unavailable" in view


def test_a_failing_live_view_never_changes_the_hold_decision(monkeypatch, settings):
    from apps.strategies import option_execution

    instance, _ = _holding_condor()
    monkeypatch.setattr(option_execution, "_observation", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    context = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 14, 50), 27.70)
    assert (context["status"], context["exit_gate"]["action"]) == ("HOLDING", "HOLD")
    assert context["live_view"]["rps_unavailable"] == "db down"
