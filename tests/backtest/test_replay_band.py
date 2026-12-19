"""The replay builds one band per session with the live function, on an in-memory store (no database)."""

from __future__ import annotations

from datetime import date, timedelta

from apps.backtest.replay import strategy as strategy_module
from apps.backtest.replay.runner import replay

from .test_replay import D1, D2, D3, PARAMETERS, FakeReader, _config, at


class BandReader(FakeReader):
    """Sixty weekday daily bars ending on the Friday before D1, so the ATR is defined."""

    def daily_bars(self, symbol, start, end):
        days, day = [], date(2026, 3, 27)
        while len(days) < 60:
            if day.weekday() < 5:
                days.append(day)
            day -= timedelta(days=1)
        rows = []
        for index, session in enumerate(reversed(days)):
            price = 24000 + (40 if index % 2 else -35)
            rows.append({"session": session, "window_end": at(session, 15, 30), "open": price - 10, "high": price + 60,
                         "low": price - 60, "close": price, "volume": 0})
        return rows


def _stub(monkeypatch, seen):
    def observation(**kwargs):
        band = kwargs.get("band")
        seen.append((kwargs["session_date"], band))
        return {"rps_base": 80.0, "atr14_daily": 120.0, "spot": kwargs["spot"], "atr_support": 23700.0,
                "atr_resistance": 24300.0, "band_id": band.band_id if band else None}

    monkeypatch.setattr(strategy_module.rps_engine, "build_observation", observation)
    monkeypatch.setattr(strategy_module, "rank_candidates",
                        lambda instance, candidates, **kwargs: ([{"strategy_key": next(iter(candidates))}],
                                                                {"rankings": []}))


def test_every_decision_reads_the_band_of_its_own_session(monkeypatch):
    seen = []
    _stub(monkeypatch, seen)
    replay(_config(PARAMETERS), BandReader(), [D1, D2, D3])

    assert seen and all(band is not None for _, band in seen)
    by_session = {}
    for session, band in seen:
        assert band.session_date == session
        by_session.setdefault(session, set()).add(band.band_id)
    assert all(len(ids) == 1 for ids in by_session.values())
    assert len({next(iter(ids)) for ids in by_session.values()}) == len(by_session)   # a new band each session


def test_entry_and_exit_record_the_band_they_were_decided_in(monkeypatch):
    seen = []
    _stub(monkeypatch, seen)
    strategy, _ = replay(_config(PARAMETERS), BandReader(), [D1, D2, D3])
    trade = strategy.trades[0]
    bands = {row.session_date: row.band_id for row in strategy.band_store.rows}
    assert set(bands) == {D1, D2, D3}
    assert trade["entry_band_id"] == bands[D1]      # decided on D1's close, filled on D2
    assert trade["exit_band_id"] == bands[D2]       # the expiry rule fired on D2's close


def test_a_session_without_history_has_no_band_and_nothing_breaks(monkeypatch):
    seen = []
    _stub(monkeypatch, seen)
    strategy, _ = replay(_config(PARAMETERS), FakeReader(), [D1, D2, D3])   # two daily bars: no ATR
    assert seen and all(band is None for _, band in seen)
    assert len(strategy.trades) == 1 and strategy.trades[0]["entry_band_id"] is None


# ------------------------------------------------------------------------------------------ official close (phase 8)
def test_the_replay_centres_the_band_on_the_official_close_when_asked(monkeypatch):
    seen = []
    _stub(monkeypatch, seen)
    monkeypatch.setattr(strategy_module.session_band, "official_close_from_benchmark",
                        lambda session, prior_day: (24002.0, "test table"))
    strategy, _ = replay(_config({**PARAMETERS, "band_anchor": "OFFICIAL_CLOSE"}), BandReader(), [D1, D2, D3])
    rows = strategy.band_store.rows
    assert {row.session_date for row in rows} == {D1, D2, D3}
    assert all(row.prior_close_source == "OFFICIAL_CLOSE" and row.prior_close == 24002.0 for row in rows)
    assert "BAND_ANCHOR_OFFICIAL_CLOSE_MISSING" not in strategy.warnings
    # 24002 is more than 5 points from the daily bar's close (23965 or 24035): the offset is counted, not hidden.
    assert strategy.warnings.get("BAND_ANCHOR_ANCHOR_OFFSET", 0) >= 1


def test_a_session_without_an_official_close_uses_the_daily_bar_and_is_counted(monkeypatch):
    seen = []
    _stub(monkeypatch, seen)
    monkeypatch.setattr(strategy_module.session_band, "official_close_from_benchmark", lambda session, prior_day: None)
    strategy, _ = replay(_config({**PARAMETERS, "band_anchor": "OFFICIAL_CLOSE"}), BandReader(), [D1, D2, D3])
    assert all(row.prior_close_source == "DAILY_BAR" for row in strategy.band_store.rows)
    assert strategy.warnings["BAND_ANCHOR_OFFICIAL_CLOSE_MISSING"] == 3


def test_the_default_anchor_never_reads_the_benchmark_table(monkeypatch):
    seen = []
    _stub(monkeypatch, seen)

    def forbidden(session, prior_day):
        raise AssertionError("the benchmark table must not be read when band_anchor is DAILY_BAR")

    monkeypatch.setattr(strategy_module.session_band, "official_close_from_benchmark", forbidden)
    strategy, _ = replay(_config(PARAMETERS), BandReader(), [D1, D2, D3])
    assert all(row.prior_close_source == "DAILY_BAR" for row in strategy.band_store.rows)
