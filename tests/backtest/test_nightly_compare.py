"""Nightly replay: bar-by-bar comparison of live outcomes with the replay's."""

from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace

from apps.backtest.nightly import compare_entries
from apps.backtest.replay.data import IST

DAY = date(2026, 12, 11)


def at(hh, mm):
    return datetime.combine(DAY, time(hh, mm), tzinfo=IST)


def live(status, score=None, structure=None, legs=()):
    return SimpleNamespace(context_snapshot={"bar": {"option_context": {
        "status": status, "entry_score": score, "selected_strategy": structure, "legs": list(legs)}},
        "strategy_state_data": {}})


def mine(when, status, score=None, structure=None, legs=()):
    return {"at": when.isoformat(), "status": status, "entry_score": score, "structure": structure, "legs": list(legs)}


LEGS = [{"right": "P", "strike": "23800", "expiration": "2026-12-16"}]


def test_matching_day_passes():
    rows = [(at(9, 20), live("ENTRY_GATE_CLOSED", "55.10")), (at(9, 25), live("READY", "61.00", "IRON_CONDOR", LEGS)),
            (at(9, 30), live("HOLDING"))]
    decisions = [mine(at(9, 20), "ENTRY_GATE_CLOSED", "55.40"), mine(at(9, 25), "ENTER", "61.30", "IRON_CONDOR", LEGS),
                 mine(at(9, 30), "HOLD")]
    checks, mismatches = compare_entries(rows, decisions, tolerance=Decimal("1.0"))
    assert mismatches == []
    assert [row["result"] for row in checks] == ["MATCH", "MATCH", "NOT_COMPARED"]


def test_score_gap_and_divergence_are_reported():
    rows = [(at(9, 20), live("ENTRY_GATE_CLOSED", "50.00")), (at(9, 25), live("ENTRY_GATE_CLOSED", "59.00")),
            (at(9, 30), live("ENTRY_GATE_CLOSED", "59.00"))]
    decisions = [mine(at(9, 20), "ENTRY_GATE_CLOSED", "52.50"), mine(at(9, 25), "ENTER", "60.50", "IRON_CONDOR", LEGS),
                 mine(at(9, 30), "HOLD")]
    checks, mismatches = compare_entries(rows, decisions, tolerance=Decimal("1.0"))
    assert [item["check"] for item in mismatches] == ["RPS_SCORE", "ENTRY_DECISION", "DIVERGED"]
    assert len(checks) == 2   # comparison stops once the two sides hold different positions


def test_different_strikes_on_the_same_entry_are_a_mismatch():
    other = [{"right": "P", "strike": "23700", "expiration": "2026-12-16"}]
    rows = [(at(9, 25), live("READY", "61.00", "IRON_CONDOR", LEGS))]
    decisions = [mine(at(9, 25), "ENTER", "61.00", "IRON_CONDOR", other)]
    _, mismatches = compare_entries(rows, decisions, tolerance=Decimal("1.0"))
    assert [item["check"] for item in mismatches] == ["STRUCTURE"]
