"""Option entries at the day boundary (OVERNIGHT_FIX_PLAN O1, O2)."""

from datetime import datetime, timezone as tz

from apps.strategies.option_execution import _entry_window_open

PARAMS = {"rps_market_open_time": "09:15", "rps_market_timezone": "Asia/Kolkata", "rps_entry_delay_minutes": 15}


def test_daily_bar_ending_at_utc_midnight_passes_the_entry_window():
    # A daily bar's window_end is 00:00 UTC = 05:30 IST the next day; the delay is for intraday bars only.
    assert _entry_window_open(PARAMS, datetime(2026, 12, 22, 0, 0, tzinfo=tz.utc), intraday=False) is True


def test_intraday_bar_before_the_delay_is_closed():
    # 09:20 IST = 03:50 UTC, delay ends 09:30
    assert _entry_window_open(PARAMS, datetime(2026, 12, 22, 3, 50, tzinfo=tz.utc), intraday=True) is False


def test_intraday_bar_after_the_delay_is_open():
    # 09:35 IST = 04:05 UTC
    assert _entry_window_open(PARAMS, datetime(2026, 12, 22, 4, 5, tzinfo=tz.utc), intraday=True) is True
