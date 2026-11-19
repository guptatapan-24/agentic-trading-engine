import importlib
from datetime import timedelta

import pytest

from .fakes import NOW, FakeBroker, FakeEvents, FakeScores

CLOCK_MODULES = ["apps.strategy_engine.core.calendar", "apps.strategy_engine.core.data_hub",
                 "apps.strategy_engine.core.execution", "apps.strategy_engine.core.engine",
                 "apps.strategy_engine.core.strategies.exits", "apps.strategy_engine.core.strategies.options",
                 "apps.strategy_engine.core.strategies.futures"]


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now = self.now + timedelta(**kw)


@pytest.fixture
def clock(monkeypatch):
    c = Clock(NOW)
    for name in CLOCK_MODULES:
        mod = importlib.import_module(name)
        if hasattr(mod, "now_ist"):
            monkeypatch.setattr(mod, "now_ist", c)
    return c


@pytest.fixture
def make_engine(db, clock):
    from apps.strategies.option_analytics.finflock_options import NseCalendar
    from apps.strategy_engine.core.exit_gate import ExistingExitGate
    from apps.strategy_engine.service import _profiles, build_engine

    def build(broker=None, scores=None, events=None):
        broker = broker or FakeBroker()
        broker.clock = clock
        e = build_engine(gateway=broker, scores=scores or FakeScores(), events=events or FakeEvents())
        e.exit_gate = ExistingExitGate(lambda: NseCalendar(holidays=set()))
        # Test speed only: fewer Monte Carlo paths for the breach model (the shipped registry keeps 10,000).
        e.registry["breach_simulation_paths"]["value"] = 800
        return e
    return build


@pytest.fixture
def paper(monkeypatch):
    monkeypatch.delenv("FINFLOCK_EXECUTION_MODE", raising=False)
    monkeypatch.delenv("FINFLOCK_ALLOW_LIVE", raising=False)
