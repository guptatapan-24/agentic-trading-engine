"""Chart markers carry their reason and band (ATR band plan, phase 8, step 2).

Every entry marker says which structure was selected, every exit marker says why it left (the exit reason codes), and
both carry the band they were decided in. The 14 to 17 Dec shape is three entries and two exits: five markers.
"""

from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal

import pytest

from apps.strategies.framework import evaluate_instance
from apps.strategies.reporting import chart_trade_markers
from tests.test_session_band import _band, _held_condor_with_two_bands
from tests.test_strategy_reporting import _auto_selector, _fill, _option, _portfolio, _underlying

pytestmark = pytest.mark.django_db
UTC = datetime_timezone.utc
T0 = datetime(2026, 12, 14, 4, 0, tzinfo=UTC)


def _row(kind, when, **extra):
    base = {"id": f"run:{when.timestamp():.0f}", "time": when, "decision": kind, "band_id": None, "entry_band": None,
            "selected_strategy": None, "exit_reason_codes": None}
    return {**base, **extra}


def _cycle(portfolio, instance, legs, tag, entered, exited=None):
    sides = ("BUY", "SELL", "SELL", "BUY")
    for item, side, key in zip(legs, sides, "abcd"):
        _fill(portfolio, item, side, 1, 20, f"{tag}-in-{key}", attributions=[(instance, Decimal(1 if side == "BUY" else -1))],
              when=entered + timedelta(minutes=1))
    if exited is not None:
        for item, side, key in zip(legs, ("SELL", "BUY", "BUY", "SELL"), "efgh"):
            _fill(portfolio, item, side, 1, 10, f"{tag}-out-{key}", attributions=[(instance, Decimal(1 if side == "BUY" else -1))],
                  when=exited + timedelta(minutes=1))


def _three_entries_and_two_exits():
    portfolio, underlying = _portfolio(), _underlying()
    instance = _auto_selector(portfolio, underlying)
    legs = [_option(underlying, 21600, "P", 1), _option(underlying, 21700, "P", 2),
            _option(underlying, 22300, "C", 3), _option(underlying, 22400, "C", 4)]
    # entry 1 14 Dec, exit 1 15 Dec, entry 2 15 Dec, exit 2 17 Dec, entry 3 17 Dec (still open)
    times = {"in1": T0, "out1": T0 + timedelta(days=1, hours=5), "in2": T0 + timedelta(days=1, hours=6),
             "out2": T0 + timedelta(days=3), "in3": T0 + timedelta(days=3, minutes=5)}
    _cycle(portfolio, instance, legs, "one", times["in1"], times["out1"])
    _cycle(portfolio, instance, legs, "two", times["in2"], times["out2"])
    _cycle(portfolio, instance, legs, "three", times["in3"])
    return instance, times


def _ledger(times):
    """Newest first, as `strategy_ledger` returns it. Exit 2 has a later 'exit in progress' row with no code of its own."""
    rows = [
        _row("ENTERED", times["in1"] - timedelta(minutes=1), selected_strategy="IRON_CONDOR", band_id="B14"),
        _row("HOLDING", times["in1"] + timedelta(hours=1), band_id="B14"),
        _row("EXITED", times["out1"] - timedelta(minutes=1), band_id="B15", exit_reason_codes=["EXPIRY_DAY_TIME_EXIT"],
             entry_band={"band_id": "B14", "support": 1.0, "resistance": 2.0}),
        _row("ENTERED", times["in2"] - timedelta(minutes=1), selected_strategy="IRON_CONDOR", band_id="B15"),
        _row("EXITED", times["out2"] - timedelta(minutes=2), band_id="B17", exit_reason_codes=["HARD_STOP_LOSS"],
             entry_band={"band_id": "B15", "support": 1.0, "resistance": 2.0}),
        _row("EXITED", times["out2"] - timedelta(minutes=1), band_id="B17", exit_reason_codes=[]),   # exit in progress
        _row("ENTERED", times["in3"] - timedelta(minutes=1), selected_strategy="IRON_CONDOR", band_id="B17"),
    ]
    return sorted(rows, key=lambda row: row["time"], reverse=True)


def test_three_entries_and_two_exits_give_five_markers_each_with_its_reason_and_band():
    instance, times = _three_entries_and_two_exits()
    markers = chart_trade_markers(instance, _ledger(times))

    assert [marker["type"] for marker in markers] == ["ENTRY", "EXIT", "ENTRY", "EXIT", "ENTRY"]
    assert [marker["status"] for marker in markers] == ["FILLED"] * 5
    assert [marker["band_id"] for marker in markers] == ["B14", "B15", "B15", "B17", "B17"]
    assert [marker["reason_code"] for marker in markers] == [
        "IRON_CONDOR", "EXPIRY_DAY_TIME_EXIT", "IRON_CONDOR", "HARD_STOP_LOSS", "IRON_CONDOR"]
    assert markers[1]["entry_band_id"] == "B14" and markers[3]["entry_band_id"] == "B15"
    assert markers[0]["entry_band_id"] is None
    assert markers[3]["reason_codes"] == ["HARD_STOP_LOSS"]


def test_an_exit_takes_its_reason_from_the_first_exit_decision_not_from_the_rows_that_follow_it():
    instance, times = _three_entries_and_two_exits()
    exit_two = chart_trade_markers(instance, _ledger(times))[3]
    assert exit_two["reason_code"] == "HARD_STOP_LOSS"


def test_a_marker_with_no_ledger_row_has_no_reason_and_nothing_is_guessed():
    instance, times = _three_entries_and_two_exits()
    markers = chart_trade_markers(instance, [])          # an empty window, for example older than the ledger's 500 rows
    assert len(markers) == 5
    assert all(marker["reason_code"] is None and marker["band_id"] is None and marker["reason_codes"] == [] for marker in markers)


def test_a_pending_signal_marker_carries_the_same_fields():
    portfolio, underlying = _portfolio(), _underlying()
    instance = _auto_selector(portfolio, underlying)
    when = T0
    ledger = [_row("ENTERED", when, selected_strategy="IRON_CONDOR", band_id="B14")]
    (marker,) = chart_trade_markers(instance, ledger)
    assert (marker["status"], marker["type"], marker["reason_code"], marker["band_id"]) == ("PENDING", "ENTRY", "IRON_CONDOR", "B14")


def test_the_chart_endpoint_markers_name_the_structure_the_exit_reason_and_the_band(client):
    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    exit_at = datetime(2026, 9, 5, 10, 0, tzinfo=UTC)
    evaluate_instance(
        instance,
        bar={"bar_id": "stop-5sep", "window_end": exit_at.isoformat(), "close": "22100", "is_final": True,
             "option_context": {
                 "status": "EXIT_GATE_EXIT", "reason": "stop",
                 "exit_gate": {"action": "EXIT", "reason": "HARD_STOP_LOSS", "detail": "stop", "profile": "FAVOURABLE",
                               "metrics": {}, "band_id": band_b.band_id, "entry_band_id": band_a.band_id},
                 "live_view": {"basis": "LIVE", "band_id": band_b.band_id},
             }},
        indicators={}, event_id="stop-5sep",
    )
    for item, side, key in zip(legs, ("SELL", "BUY", "BUY", "SELL"), ("e", "f", "g", "h")):
        _fill(portfolio, item, side, 1, 10, key, attributions=[(instance, Decimal(1 if side == "BUY" else -1))],
              when=exit_at + timedelta(minutes=1))

    markers = client.get(f"/api/v1/strategy-instances/{instance.pk}/chart/").json()["data"]["trade_markers"]
    entry, exit_ = markers
    assert (entry["type"], entry["reason_code"], entry["band_id"]) == ("ENTRY", "IRON_CONDOR", band_a.band_id)
    assert (exit_["type"], exit_["reason_code"], exit_["band_id"], exit_["entry_band_id"]) == (
        "EXIT", "HARD_STOP_LOSS", band_b.band_id, band_a.band_id)


def test_ledger_rows_carry_the_exit_reason_codes(client):
    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    evaluate_instance(
        instance,
        bar={"bar_id": "stop-codes", "window_end": "2026-09-05T10:00:00+00:00", "close": "22100", "is_final": True,
             "option_context": {"status": "EXIT_GATE_EXIT", "reason": "stop",
                                "exit_gate": {"action": "EXIT", "reason": "BAND_BREAK_DOWN", "metrics": {}}}},
        indicators={}, event_id="stop-codes",
    )
    rows = client.get(f"/api/v1/strategy-instances/{instance.pk}/ledger/").json()["data"]
    exited = next(row for row in rows if row["decision"] == "EXITED")
    entered = next(row for row in rows if row["decision"] == "ENTERED")
    assert exited["exit_reason_codes"] == ["BAND_BREAK_DOWN"]
    assert entered["exit_reason_codes"] is None
