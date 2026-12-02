"""NSE session calendar: 09:15-15:30 Asia/Kolkata, weekdays, minus NSE_TRADING_HOLIDAYS."""

import os
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)
MIS_SQUARE_OFF = time(15, 20)


def parse_holidays(raw):
    """Comma/space separated ISO dates (YYYY-MM-DD). Invalid entries raise ValueError."""
    result = set()
    for item in str(raw or "").replace(";", ",").replace("\n", ",").split(","):
        item = item.strip()
        if item:
            result.add(date.fromisoformat(item))
    return frozenset(result)


def configured_holidays():
    return parse_holidays(os.getenv("NSE_TRADING_HOLIDAYS", ""))


def to_ist(moment):
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(IST)


def is_trading_day(day, holidays=None):
    holidays = configured_holidays() if holidays is None else holidays
    return day.weekday() < 5 and day not in holidays


def session_bounds(day):
    """(open, close) of one session date as aware UTC datetimes."""
    start = datetime.combine(day, SESSION_OPEN, tzinfo=IST).astimezone(timezone.utc)
    end = datetime.combine(day, SESSION_CLOSE, tzinfo=IST).astimezone(timezone.utc)
    return start, end


def is_market_open(moment, holidays=None):
    local = to_ist(moment)
    if not is_trading_day(local.date(), holidays):
        return False
    return SESSION_OPEN <= local.time() < SESSION_CLOSE


def trading_sessions(end_day, days, holidays=None):
    """The last `days` trading sessions ending on or before `end_day`, oldest first."""
    holidays = configured_holidays() if holidays is None else holidays
    result, current, guard = [], end_day, 0
    while len(result) < days and guard < days * 3 + 30:
        if is_trading_day(current, holidays):
            result.append(current)
        current -= timedelta(days=1)
        guard += 1
    return list(reversed(result))


def expiry_close(expiry_day):
    """Contracts expire at the close of the expiry day (15:30 IST), as an aware UTC datetime."""
    return session_bounds(expiry_day)[1]
