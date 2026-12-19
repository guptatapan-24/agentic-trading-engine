"""Exit audit and "if closed now" on the fill basis (ATR band plan, phase 7). Reporting only: no decision may change.

Trade 2 of the report: credit 40.35, close cost at mid 45.70, filled for a debit of 44.90, so the mark said a 5.35-point
loss and the fills booked 4.55 (a 0.80-point gap in the trader's favour, 65 units).

The gate fixture is the one of `test_band_marks.py` (credit 40, wings 50, 65 units). The ledger fixture is the holding
condor of `test_exit_gate_wiring.py` (credit 38.10).
"""

from dataclasses import replace
from datetime import datetime, timezone as datetime_timezone
from decimal import Decimal

import pytest

from apps.strategies.option_analytics import gate_runtime
from apps.strategies.option_analytics.finflock_options import ExitAction, ExitGate, ExitReason
from tests.test_band_exit_wiring import BAND, position
from tests.test_band_marks import ist, quotes_for

D = Decimal
UTC = datetime_timezone.utc


def _exit_audit(row):
    from apps.strategies import reporting

    return reporting._exit_audit(row)


def _gate_run(cost, *, when=None, parameters=None, wrapper=True):
    parameters = parameters or {}
    when = when or ist(17, 10, 5)
    _profile, config = gate_runtime.exit_config(parameters, "IRON_CONDOR", lot_units=65)
    gate = ExitGate(config, gate_runtime.nse_calendar())
    snap = gate_runtime.build_snapshot(bar_end=when, spot=25900.0, quotes=quotes_for(when, cost), atr14=320.43)
    if not wrapper:
        return gate_runtime.evaluate_exit(gate, position(), snap, None), snap
    return gate_runtime.evaluate_exit_with_band(
        gate, position(), snap, None, entry_band=BAND, bar_close=25950.0, bar_end=when, parameters=parameters,
    ), snap


def _real_exit_fees(snap, when):
    """What closing at the quoted ask (shorts) and bid (longs) really costs in charges, leg by leg."""
    from apps.backtest.replay.charges import DatedCharges

    charges, total = DatedCharges(), D(0)
    for leg in position().legs:
        quote = snap.quotes[leg.symbol]
        side, price = ("BUY", quote.ask) if leg.sign < 0 else ("SELL", quote.bid)
        total += charges.option_fill(when.astimezone(gate_runtime.IST).date(), side, D(str(price)), D(65))["total"]
    return float(total)


# ------------------------------------------------------------------------------------- locked_profit_exec_rs
def test_the_gate_reports_what_closing_now_would_book_at_the_bid_and_ask():
    (decision, _), snap = _gate_run(44.0)
    m = decision.metrics
    assert "locked_profit_exec_rs" in m
    fees = _real_exit_fees(snap, ist(17, 10, 5))
    cost_exec = sum(snap.quotes[leg.symbol].ask if leg.sign < 0 else -snap.quotes[leg.symbol].bid
                    for leg in position().legs)
    assert m["locked_profit_exec_rs"] == pytest.approx((position().entry_credit - cost_exec) * 65 - fees, abs=0.01)


def test_the_fill_basis_is_worse_than_the_mid_basis_by_the_half_spreads_and_real_fees():
    (decision, _), _ = _gate_run(30.0)
    m = decision.metrics
    assert m["cost_to_close_exec"] > m["cost_to_close_mid"]
    assert m["locked_profit_exec_rs"] < (m["entry_credit"] - m["cost_to_close_mid"]) * 65


def test_the_vendored_locked_profit_is_unchanged():
    (with_wrapper, _), _ = _gate_run(30.0)
    (gate_only, _), _ = _gate_run(30.0, wrapper=False)
    assert with_wrapper.metrics["locked_profit_after_close_rs"] == gate_only.metrics["locked_profit_after_close_rs"]


@pytest.mark.parametrize("cost, parameters", [
    (30.0, {}), (46.0, {}), (46.0, {"band_marks_validation": True}), (30.0, {"exit_profile": "BAND"}),
    (4.0, {"exit_profile": "BAND"}), (46.0, {"band_exit_enabled": True}),
])
def test_the_new_metric_changes_no_decision(monkeypatch, cost, parameters):
    (new, new_state), _ = _gate_run(cost, parameters=parameters)
    monkeypatch.setattr(gate_runtime, "exec_locked_profit_rs", lambda *_a, **_k: None)
    (old, old_state), _ = _gate_run(cost, parameters=parameters)
    assert "locked_profit_exec_rs" in new.metrics and "locked_profit_exec_rs" not in old.metrics
    assert new_state == old_state
    assert {k: v for k, v in new.metrics.items() if k != "locked_profit_exec_rs"} == old.metrics
    assert replace(new, metrics={}) == replace(old, metrics={})


def test_a_charges_failure_leaves_the_decision_and_omits_the_metric(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("charges table missing")

    monkeypatch.setattr("apps.backtest.replay.charges.DatedCharges.option_fill", boom)
    (decision, _), _ = _gate_run(46.0)
    assert (decision.action, decision.reason) == (ExitAction.EXIT, ExitReason.HARD_STOP_LOSS)
    assert "locked_profit_exec_rs" not in decision.metrics


# ------------------------------------------------------------------------------------------------ exit audit
def _order(symbol, side, price, *, quantity="65", status="FILLED", commission="0", allocated=None):
    return {"id": f"o-{symbol}", "symbol": symbol, "side": side, "quantity": quantity, "filled_quantity": quantity,
            "average_fill_price": str(price), "status": status, "attributed_quantity": allocated or quantity,
            "commission": commission}


TRADE_2 = [  # shorts bought back, wings sold: debit 400.00 + 25.20 - 359.45 - 20.85 = 44.90
    _order("NIFTY26D2225850PE", "BUY", "400.00", commission="45.10"),
    _order("NIFTY26D2226050CE", "BUY", "25.20", commission="21.10"),
    _order("NIFTY26D2225800PE", "SELL", "359.45", commission="48.20"),
    _order("NIFTY26D2226100CE", "SELL", "20.85", commission="21.30"),
]


def _exit_row(orders, **hold):
    return {"decision": "EXITED", "orders": orders,
            "hold": {"source": "EXIT_GATE", "cost_to_close_mid": 45.70, "entry_credit": 40.35, **hold}}


def test_trade_2_exit_audit_matches_the_report():
    audit = _exit_audit(_exit_row(TRADE_2))
    assert (audit["mark_loss"], audit["fill_loss"], audit["fill_vs_mark"]) == (5.35, 4.55, -0.80)
    assert audit["units"] == 65 and audit["fees_rs"] == pytest.approx(135.70)
    # -(44.90 - 40.35) x 65 - 135.70
    assert audit["booked_rs"] == pytest.approx(-295.75 - 135.70)
    assert audit["fill_debit"] == 44.90 and audit["cost_to_close_mid"] == 45.70 and audit["entry_credit"] == 40.35


@pytest.mark.parametrize("row, why", [
    ({"decision": "EXITED", "orders": [], "hold": {"cost_to_close_mid": 45.7, "entry_credit": 40.35}}, "no exit orders"),
    (_exit_row(TRADE_2[:3]), "legs"),
    (_exit_row([*TRADE_2[:3], _order("NIFTY26D2226100CE", "SELL", "20.85", status="WORKING")]), "not filled"),
    (_exit_row([*TRADE_2[:3], _order("NIFTY26D2226100CE", "SELL", "20.85", allocated="30")]), "quantit"),
    (_exit_row(TRADE_2, cost_to_close_mid=None), "mid"),
    ({"decision": "EXITED", "orders": TRADE_2, "hold": {"unavailable": "stale quotes"}}, "stale quotes"),
    ({"decision": "EXITED", "orders": TRADE_2, "hold": None}, "exit check"),
])
def test_the_audit_says_what_is_missing_and_never_fills_it_in(row, why):
    audit = _exit_audit(row)
    assert set(audit) == {"unavailable"} and why in audit["unavailable"]


def test_only_exited_rows_get_an_audit():
    assert _exit_audit({"decision": "HOLDING", "orders": TRADE_2, "hold": {"cost_to_close_mid": 1}}) is None
    assert _exit_audit({"decision": "ENTERED", "orders": TRADE_2, "hold": None}) is None


# ------------------------------------------------------------------------------ on a real ledger (database)
@pytest.mark.django_db
def test_the_ledger_row_of_a_stop_exit_carries_the_audit(monkeypatch, settings):
    from datetime import timedelta
    from apps.strategies.reporting import strategy_ledger
    from tests import test_exit_gate_wiring as base
    from tests.test_strategy_reporting import _fill

    instance, _ = base._holding_condor()
    when = base._ist(2026, 11, 16, 11, 5)
    stop = base._context(monkeypatch, settings, instance, when, 44.10)
    assert stop["exit_gate"]["reason"] == "HARD_STOP_LOSS"
    assert base._bar(instance, when, stop).signal.signal_type == "EXIT_OPTIONS"

    portfolio = instance.portfolio
    legs = {leg["role"]: leg for leg in instance.state_data["legs"]}
    from apps.instruments.models import Instrument

    def instrument(role):
        return Instrument.objects.get(pk=legs[role]["instrument_id"])

    now = datetime.now(UTC)
    # debit = 80.00 + 35.00 - 40.00 - 31.80 = 43.20 against a 44.10 mid
    for role, side, price in (("short_put", "BUY", 80), ("short_call", "BUY", 35), ("long_put", "SELL", 40),
                              ("long_call", "SELL", "31.80")):
        sign = D(65) if side == "BUY" else D(-65)
        _fill(portfolio, instrument(role), side, 65, price, f"exit-{role}", attributions=[(instance, sign)],
              when=now + timedelta(seconds=1))
    row = next(item for item in strategy_ledger(instance) if item["decision"] == "EXITED")
    audit = row["exit_audit"]
    assert audit["mark_loss"] == 6.00 and audit["fill_loss"] == 5.10 and audit["fill_vs_mark"] == -0.90
    assert audit["units"] == 65 and audit["fees_rs"] == 8.0          # 2 per fill in the fixture, four fills
    assert audit["booked_rs"] == pytest.approx(-5.10 * 65 - 8.0)
    assert any("Exit fills" in item for item in row["reason_details"])


@pytest.mark.django_db
def test_hold_rows_show_the_fill_basis_profit(monkeypatch, settings):
    from tests import test_exit_gate_wiring as base
    from apps.strategies.reporting import _hold_line, _hold_view

    instance, _ = base._holding_condor()
    context = base._context(monkeypatch, settings, instance, base._ist(2026, 11, 16, 14, 50), 27.70)
    metrics = context["exit_gate"]["metrics"]
    assert "locked_profit_exec_rs" in metrics
    line = _hold_line(_hold_view({"status": "HOLDING", "exit_gate": context["exit_gate"]}))
    assert "if closed at bid/ask" in line
