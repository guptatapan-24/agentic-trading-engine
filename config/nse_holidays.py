"""The one NSE trading-holiday list. Backend code reads it here; the FinFlock broker child gets it as an env var."""

from datetime import date, datetime


def parse(raw):
    """ISO dates from a comma/semicolon/newline string or an iterable. Blank and invalid entries are skipped."""
    if isinstance(raw, str):
        raw = raw.replace(";", ",").replace("\n", ",").split(",")
    out = set()
    for item in raw or []:
        if isinstance(item, datetime):
            item = item.date()
        if isinstance(item, date):
            out.add(item)
            continue
        try:
            out.add(date.fromisoformat(str(item).strip()))
        except ValueError:
            continue
    return out


def configured():
    """Holidays from settings.NSE_TRADING_HOLIDAYS (set from the environment)."""
    from django.conf import settings
    return parse(getattr(settings, "NSE_TRADING_HOLIDAYS", []))


def as_env(holidays=None):
    """Comma-separated ISO dates, the form the broker child reads."""
    return ",".join(d.isoformat() for d in sorted(configured() if holidays is None else holidays))


def warnings(today=None, holidays=None):
    """Warnings (never blockers) when the list does not cover this year, or next year from December."""
    today = today or date.today()
    holidays = configured() if holidays is None else holidays
    years = {d.year for d in holidays}
    out = []
    if today.year not in years:
        out.append({"code": "NSE_HOLIDAYS_MISSING_CURRENT_YEAR",
                    "message": f"NSE_TRADING_HOLIDAYS has no {today.year} dates; holidays will be treated as trading days"})
    elif today.month == 12 and today.year + 1 not in years:
        out.append({"code": "NSE_HOLIDAYS_MISSING_NEXT_YEAR",
                    "message": f"NSE_TRADING_HOLIDAYS has no {today.year + 1} dates yet; add them from the NSE circular"})
    return out
