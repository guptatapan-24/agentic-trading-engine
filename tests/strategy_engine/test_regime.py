"""Market Regime Engine: classes, data preconditions, 24 dimensions, hysteresis with the Q5 fix (spec 5)."""
from datetime import date, timedelta

from .fakes import FakeBroker, FakeEvents, range_bars, trend_bars


def assess(e, trigger="scheduled", events=None):
    from apps.strategy_engine.core.data_hub import DataHub
    from apps.strategy_engine.core.regime import MarketRegimeEngine
    cfg = e.config()
    ms = DataHub(e.gw, cfg.registry, e.scores, events or e.events).collect(with_options=True)
    return MarketRegimeEngine(cfg, e.store, trigger).assess(ms)


def test_range_bound_with_all_dimensions(make_engine):
    r = assess(make_engine())
    assert r["observed"] == "RANGE_BOUND" and r["confirmed"] == "RANGE_BOUND"
    assert len(r["dimensions"]) == 24
    assert r["dimensions"]["breadth"] == {"value": None, "reading": "UNAVAILABLE", "available": False,
                                          "note": "No breadth / participation feed is configured; not estimated"}
    assert r["legacy_regime"] == "RANGE"


def test_strong_uptrend(make_engine):
    b = trend_bars()
    r = assess(make_engine(FakeBroker(daily=b, spot=b[-1].close - 10)))
    assert r["observed"] == "STRONG_UPTREND", r["evidence"]
    assert r["legacy_regime"] == "UP_TREND"


def test_event_today_is_high_volatility(make_engine):
    from .fakes import NOW
    e = make_engine(events=FakeEvents([(NOW.date(), "RBI policy")]))
    assert assess(e)["observed"] == "HIGH_VOLATILITY"


def test_disconnected_is_uncertain_immediately(make_engine):
    r = assess(make_engine(FakeBroker(connected=False)))
    assert r["observed"] == r["confirmed"] == "UNCERTAIN" and r["data_uncertain"]
    assert r["evidence"] == ["IBKR not connected"]


def test_short_history_is_uncertain(make_engine):
    r = assess(make_engine(FakeBroker(daily=range_bars(n=40))))
    assert r["confirmed"] == "UNCERTAIN" and "Only 40 completed sessions" in r["evidence"][0]


def test_stale_history_is_uncertain(make_engine):
    r = assess(make_engine(FakeBroker(daily=range_bars(end=date(2026, 11, 12)))))
    assert r["confirmed"] == "UNCERTAIN" and "previous session" in r["evidence"][0]


def test_hysteresis_counts_only_scheduled_in_session_cycles(make_engine, clock):
    """Q5: two quick manual evaluations must not confirm a regime change."""
    broker = FakeBroker()
    e = make_engine(broker)
    assert assess(e)["confirmed"] == "RANGE_BOUND"
    b = trend_bars()
    broker.daily, broker.spot = b, b[-1].close - 10
    clock.advance(minutes=5)
    for _ in range(2):
        r = assess(e, trigger="manual")
        assert r["confirmed"] == "RANGE_BOUND" and r["pending_regime"] == "STRONG_UPTREND" and not r["counted"]
    clock.advance(seconds=30)
    r = assess(e)                                     # scheduled, counted: 1 of 2
    assert r["confirmed"] == "RANGE_BOUND" and r["counted"] and r["pending_count"] == 1
    clock.advance(seconds=60)
    r = assess(e)                                     # scheduled but less than one cycle later: not counted
    assert r["confirmed"] == "RANGE_BOUND" and not r["counted"]
    clock.advance(minutes=5)
    r = assess(e)                                     # second counted observation confirms
    assert r["confirmed"] == "STRONG_UPTREND" and r["transition"]


def test_after_hours_cycles_do_not_confirm(make_engine, clock):
    broker = FakeBroker()
    e = make_engine(broker)
    assess(e)
    b = trend_bars()
    broker.daily, broker.spot = b, b[-1].close - 10
    clock.now = clock.now.replace(hour=20)
    for _ in range(3):
        clock.advance(minutes=10)
        assert assess(e)["confirmed"] == "RANGE_BOUND"


def test_data_uncertain_applies_at_once(make_engine):
    broker = FakeBroker()
    e = make_engine(broker)
    assess(e)
    broker.connected = False
    assert assess(e)["confirmed"] == "UNCERTAIN"
