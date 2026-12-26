"""Market phases in IST. Weekends and NSE holidays (settings.NSE_TRADING_HOLIDAYS) count as NIGHT all day."""
from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.utils import timezone

IST = ZoneInfo("Asia/Kolkata")
PRE_OPEN_FROM = time(8, 30)
SESSION_FROM = time(9, 15)
SESSION_TO = time(15, 30)
POST_CLOSE_TO = time(22, 0)
PHASES = ("PRE_OPEN", "SESSION", "POST_CLOSE", "NIGHT")


def local(now=None):
    now = now or timezone.now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    return now.astimezone(IST)


def is_trading_day(day):
    from config import nse_holidays

    return day.weekday() < 5 and day not in nse_holidays.configured()


def phase(now=None):
    moment = local(now)
    if not is_trading_day(moment.date()):
        return "NIGHT"
    clock = moment.time()
    if PRE_OPEN_FROM <= clock < SESSION_FROM:
        return "PRE_OPEN"
    if SESSION_FROM <= clock < SESSION_TO:
        return "SESSION"
    if SESSION_TO <= clock < POST_CLOSE_TO:
        return "POST_CLOSE"
    return "NIGHT"


def parse_hhmm(value, default=time(0, 0)):
    try:
        hours, minutes = str(value).split(":")
        return time(int(hours), int(minutes))
    except (TypeError, ValueError):
        return default


def passed_today(hhmm, now=None):
    """True on a trading day once the IST clock is at or past `hhmm`."""
    moment = local(now)
    return is_trading_day(moment.date()) and moment.time() >= parse_hhmm(hhmm)


def at_today(hhmm, now=None):
    moment = local(now)
    return datetime.combine(moment.date(), parse_hhmm(hhmm), tzinfo=IST)


def today(now=None):
    return local(now).date()
