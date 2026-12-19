"""ATR band plan, Phase 9 prerequisite: the ledger's hold view passes the band-break and marks figures through.

The exit gate already puts `lower_trigger`, `upper_trigger`, `band_check_ran`, `bar_close` (with `band_exit_enabled`) and
`marks_valid` (with `band_marks_validation`) into its metrics. `reporting._hold_view` copied only a fixed list of metric
keys, so the screens could not show where the band-break triggers were or whether the marks were valid.
"""
from apps.strategies.reporting import _hold_view

FIGURES = {"lower_trigger": 25590.0, "upper_trigger": 26130.0, "band_check_ran": 1.0, "bar_close": 25652.2, "marks_valid": 1.0}


def _gate(**metrics):
    return {"status": "HOLDING", "exit_gate": {"action": "HOLD", "reason": "HOLD", "profile": "DEFAULT", "metrics": metrics}}


def test_the_hold_view_carries_the_band_break_triggers_and_the_marks_check():
    view = _hold_view(_gate(capture=0.1, **FIGURES))
    for key, value in FIGURES.items():
        assert view[key] == value
    assert view["capture"] == 0.1


def test_a_bar_that_was_not_a_15_minute_close_says_so():
    assert _hold_view(_gate(**{**FIGURES, "band_check_ran": 0.0}))["band_check_ran"] == 0.0


def test_with_the_switches_off_the_figures_are_null_not_made_up():
    view = _hold_view(_gate(capture=0.1))
    for key in FIGURES:
        assert key in view and view[key] is None
