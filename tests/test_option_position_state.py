"""Why a held option structure reports the instance state "LONG" (ATR band plan, phase 8, step 3).

The plugin's last argument to `StrategyDecision` is the instance's next *state*, not a direction. "LONG" is the only
holding state an instance can be in and still be evaluated: `MULTI_LEG` is not a state at all. These tests pin that, so
nobody renames the state for a nicer label and silently stops the strategy from evaluating (and exiting) while it holds.
The label for the screen belongs in a derived field, not in the state.
"""

import pytest

from apps.market_streams import services as market_streams
from apps.strategies import evaluation_jobs, framework
from apps.strategies.models import StrategyInstance


def test_multi_leg_is_not_an_instance_state():
    assert "LONG" in dict(StrategyInstance.STATES)
    assert "MULTI_LEG" not in dict(StrategyInstance.STATES)


def test_every_place_that_decides_whether_a_strategy_is_evaluated_lists_long_and_not_multi_leg():
    for states in (framework.EVALUATION_READY_STATES, evaluation_jobs.ACTIVE_STRATEGY_STATES,
                   set(market_streams.ACTIVE_STRATEGY_STATES)):
        assert "LONG" in states and "MULTI_LEG" not in states


@pytest.mark.django_db
def test_a_holding_option_structure_keeps_the_long_state(monkeypatch, settings):
    from tests.test_exit_gate_wiring import _bar, _context, _holding_condor, _ist

    instance, _ = _holding_condor()
    hold = _context(monkeypatch, settings, instance, _ist(2026, 11, 16, 11, 0), 27.70)
    assert _bar(instance, _ist(2026, 11, 16, 11, 0), hold).signal.signal_type == "HOLD_OPTIONS"
    instance.refresh_from_db()
    assert instance.state == "LONG"
