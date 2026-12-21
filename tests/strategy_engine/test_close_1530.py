"""O4: NSE closes at 15:30 IST on every date; there is no 15:40 rule."""
from datetime import date, datetime, time
from types import SimpleNamespace


def test_board_calendar_is_closed_at_1535():
    from apps.strategy_engine.core.calendar import SessionCalendar
    cal = SessionCalendar([])
    assert cal.is_open(datetime(2026, 12, 22, 15, 29))
    assert not cal.is_open(datetime(2026, 12, 22, 15, 35))


def test_session_close_is_1530_for_every_date():
    from apps.strategy_engine.core.calendar import session_close_for
    for d in (date(2026, 7, 31), date(2026, 8, 3), date(2026, 12, 22)):
        assert session_close_for(d) == time(15, 30)


def test_time_to_expiry_on_expiry_day_uses_thirty_minutes():
    from apps.strategy_engine.core.strategies.options import years_to
    ctx = SimpleNamespace(ms=SimpleNamespace(as_of=datetime(2026, 12, 22, 15, 0)))
    assert round(years_to(ctx, date(2026, 12, 22)) * 365 * 86400) == 30 * 60


def test_registry_has_a_single_close():
    from apps.strategy_engine.core.config import load_registry
    m = load_registry()["market"]
    assert m["session_close"]["value"] == "15:30"
    assert "session_close_from_2026_08_03" not in m and "session_close_before_2026_08_03" not in m
