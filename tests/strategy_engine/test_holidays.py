"""O6: the board engine's holiday list is the terminal's NSE_TRADING_HOLIDAYS, not a copy in registry.json."""
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from .fakes import FakeBroker

HOLIDAYS = "2026-12-25"


@pytest.fixture
def xmas(settings):
    settings.NSE_TRADING_HOLIDAYS = [HOLIDAYS]


def _calendar(e):
    from apps.strategy_engine.core.data_hub import DataHub
    cfg = e.config()
    return DataHub(e.gw, cfg.registry, e.scores, e.events).collect(with_options=False).calendar


def test_registry_holidays_come_from_the_terminal_setting(make_engine, xmas):
    node = make_engine().registry["market"]["known_exchange_holidays"]
    assert node["value"] == ["2026-12-25"]
    assert node["status"] == "TERMINAL_SETTING" and node["source"] == "NSE_TRADING_HOLIDAYS"


def test_christmas_is_not_a_trading_day(make_engine, xmas):
    assert not _calendar(make_engine()).is_trading_day(date(2026, 12, 25))
    assert _calendar(make_engine()).is_trading_day(date(2026, 12, 24))


def test_shipped_registry_has_no_hard_coded_dates():
    from apps.strategy_engine.core.config import load_registry
    assert load_registry()["market"]["known_exchange_holidays"]["value"] == []


def test_straddle_exits_on_24_dec_when_25_dec_is_a_holiday(make_engine, xmas, clock):
    from apps.strategy_engine.core.strategies.exits import _expiry_exit_due
    cal = _calendar(make_engine())
    ctx = SimpleNamespace(ms=SimpleNamespace(calendar=cal), cfg=make_engine().config(), now=datetime(2026, 12, 24, 10, 0))
    assert _expiry_exit_due(ctx, date(2026, 12, 29), 2)
    ctx.now = datetime(2026, 12, 23, 10, 0)
    assert _expiry_exit_due(ctx, date(2026, 12, 29), 2) is None


def test_regime_observation_on_a_holiday_does_not_count(make_engine, xmas, clock):
    from apps.strategy_engine.core.data_hub import DataHub
    from apps.strategy_engine.core.regime import MarketRegimeEngine
    e = make_engine()
    clock.now = datetime(2026, 12, 25, 10, 0)
    cfg = e.config()
    ms = DataHub(e.gw, cfg.registry, e.scores, e.events).collect(with_options=True)
    ms.as_of = clock.now
    r = MarketRegimeEngine(cfg, e.store, "scheduled").assess(ms)
    assert r.get("counted") is False
