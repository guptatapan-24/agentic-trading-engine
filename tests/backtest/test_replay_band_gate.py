"""The replay applies the band entry gate the way live does: one cool-down book for the run, the session's band with walls."""

from __future__ import annotations

from apps.backtest.replay import strategy as strategy_module
from apps.backtest.replay.runner import replay
from apps.strategies.option_analytics import band_engine

from .test_replay import D1, D2, D3, PARAMETERS, FakeReader, _config
from .test_replay_band import BandReader, _stub


def _capture(monkeypatch):
    calls = []
    original = strategy_module.rank_candidates

    def spy(instance, candidates, **kwargs):
        calls.append(kwargs)
        return original(instance, candidates, **kwargs)

    monkeypatch.setattr(strategy_module, "rank_candidates", spy)
    return calls


def test_with_every_switch_off_the_ranker_is_called_as_before(monkeypatch):
    _stub(monkeypatch, [])
    calls = _capture(monkeypatch)
    replay(_config(PARAMETERS), BandReader(), [D1, D2, D3])
    assert calls and all("band" not in kwargs and "cooldown" not in kwargs for kwargs in calls)


def test_with_a_switch_on_the_ranker_gets_the_session_band_and_one_cooldown_book_for_the_run(monkeypatch):
    _stub(monkeypatch, [])
    calls = _capture(monkeypatch)
    strategy, _ = replay(_config({**PARAMETERS, "band_gate_cooldown": True}), BandReader(), [D1, D2, D3])
    assert calls
    assert all(isinstance(kwargs["cooldown"], band_engine.CooldownBook) for kwargs in calls)
    assert len({id(kwargs["cooldown"]) for kwargs in calls}) == 1 and calls[0]["cooldown"] is strategy.cooldown_book
    by_session = {row.session_date: row for row in strategy.band_store.rows}
    assert all(kwargs["band"] is by_session[kwargs["observed_at"].date()] for kwargs in calls)


def test_the_replay_records_the_session_walls_from_its_first_chain_read(monkeypatch):
    _stub(monkeypatch, [])
    _capture(monkeypatch)
    strategy, _ = replay(_config({**PARAMETERS, "band_gate_walls": True}), BandReader(), [D1, D2, D3])
    first = next(row for row in strategy.band_store.rows if row.session_date == D1)
    assert first.walls_observed_at is not None


def test_a_session_without_a_band_is_refused_by_the_gate_not_skipped(monkeypatch):
    _stub(monkeypatch, [])
    calls = _capture(monkeypatch)
    replay(_config({**PARAMETERS, "band_gate_cooldown": True}), FakeReader(), [D1, D2, D3])
    assert calls and all(kwargs["band"] is None for kwargs in calls)
