"""O3: the board engine raises engine:disconnected while it holds positions and has no broker connection."""
import pytest

from .fakes import FakeBroker


def _open_position():
    from apps.strategy_engine.models import EnginePosition
    from django.utils import timezone
    EnginePosition.objects.create(position_id="P1", strategy="iron_butterfly", opened_at=timezone.now(), status="OPEN",
                                  legs=[], exit_plan={})


def _active(key="engine:disconnected"):
    from apps.strategy_engine.models import EngineAlert
    return EngineAlert.objects.filter(key=key, active=True).first()


@pytest.fixture
def engine_with(make_engine, monkeypatch):
    from apps.strategy_engine import service

    def build(broker):
        e = make_engine(broker=broker)
        monkeypatch.setattr(service, "engine", lambda: e)
        return e
    return build


def test_disconnected_cycle_with_a_position_raises_then_reconnect_clears(engine_with):
    from apps.strategy_engine import service
    broker = FakeBroker(connected=False)
    engine_with(broker)
    _open_position()
    service.run_cycle("manual")
    alert = _active()
    assert alert is not None and alert.level == "RED" and "1" in alert.message
    broker.connected = True
    service.run_cycle("manual")
    assert _active() is None


def test_disconnected_cycle_without_positions_raises_nothing(engine_with):
    from apps.strategy_engine import service
    engine_with(FakeBroker(connected=False))
    service.run_cycle("manual")
    assert _active() is None


def test_monitor_while_disconnected_raises_the_same_alert(engine_with):
    from apps.strategy_engine import service
    broker = FakeBroker(connected=False)
    engine_with(broker)
    _open_position()
    service.run_cycle("manual")
    from apps.strategy_engine.models import EngineAlert
    EngineAlert.objects.update(active=False)
    out = service.run_monitor()
    assert "skipped" in out
    assert _active() is not None
