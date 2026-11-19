"""Shared NSE trading calendar (spec 4.1).

Sources, all real: (1) manual admin edits (never overwritten), (2) the NSE holiday list the terminal already stores
from its calendar feed (Finnhub market holidays, exchange NS, in `intel_context_item`), (3) `NSE_TRADING_HOLIDAYS`,
(4) IBKR trading hours for the NIFTY index (open / closed days and the actual session close, about a week ahead).
When the holiday list and IBKR disagree, the holiday list wins and the day carries a conflict note (data quality).
Session close without an IBKR reading: 15:30 before 2026-08-03, 15:40 from then (both specs).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.db import transaction

LOG = logging.getLogger("scorecard.calendar")
OPEN = time(9, 15)
CLOSE_CHANGE = date(2026, 8, 3)


def rule_close(d: date) -> time:
    return time(15, 40) if d >= CLOSE_CHANGE else time(15, 30)


class Calendar:
    """Read model over `nse_trading_calendar`; days without a row fall back to weekday minus configured holidays."""

    def __init__(self, rows=None):
        from .models import NseTradingDay
        rows = rows if rows is not None else NseTradingDay.objects.all()
        self.rows = {r.date: r for r in rows}
        self.extra = set()
        for raw in getattr(settings, "NSE_TRADING_HOLIDAYS", []) or []:
            try:
                self.extra.add(date.fromisoformat(str(raw).strip()))
            except ValueError:
                continue

    def is_trading_day(self, d) -> bool:
        d = d.date() if isinstance(d, datetime) else d
        r = self.rows.get(d)
        if r is not None:
            return r.is_trading_day
        return d.weekday() < 5 and d not in self.extra

    def session_open(self, d) -> time:
        r = self.rows.get(d)
        return r.session_open if r and r.session_open else OPEN

    def session_close(self, d) -> time:
        r = self.rows.get(d)
        return r.session_close if r and r.session_close else rule_close(d)

    def trading_days(self, start: date, end: date) -> list:
        out, d = [], start
        while d <= end:
            if self.is_trading_day(d):
                out.append(d)
            d += timedelta(days=1)
        return out

    def previous_trading_day(self, d: date) -> date:
        x = d - timedelta(days=1)
        while not self.is_trading_day(x):
            x -= timedelta(days=1)
        return x

    def last_completed_session(self, now: datetime) -> date:
        d = now.date()
        if self.is_trading_day(d) and now.time() >= self.session_close(d):
            return d
        return self.previous_trading_day(d)

    def is_open(self, now: datetime) -> bool:
        d = now.date()
        return self.is_trading_day(d) and self.session_open(d) <= now.time() < self.session_close(d)

    def expected_bars(self, d: date, minutes: int = 5) -> int:
        """Bars per session on the engine's grid: every bar label from the open to the close, both included (the
        analyst's 76 at 09:15-15:30; 78 at 09:15-15:40). From the calendar, not a constant (spec 7.1)."""
        o, c = self.session_open(d), self.session_close(d)
        span = (datetime.combine(d, c) - datetime.combine(d, o)).total_seconds() / 60
        return int(span // minutes) + 1

    def next_year_missing(self, today: date) -> bool:
        """True in December when no holiday of next year is known (yearly reminder, spec 4.1)."""
        if today.month != 12:
            return False
        nxt = today.year + 1
        return not any(r.kind == "HOLIDAY" and r.date.year == nxt for r in self.rows.values())


def _ibkr_hours():
    """{date: (is_open, close_time)} from IBKR trading hours of the NIFTY index (through the Strategy Engine's gateway
    adapter, which already qualifies the index each day). Empty when IBKR is not reachable."""
    try:
        from apps.strategy_engine.service import engine
        idx = engine().gw._index_contract()
    except Exception as e:  # IBKR not connected: the other sources still apply
        LOG.info("calendar: IBKR trading hours unavailable (%s)", e)
        return {}
    out = {}
    for part in (idx.get("trading_hours") or "").split(";"):
        if len(part) < 8:
            continue
        try:
            d = date(int(part[:4]), int(part[4:6]), int(part[6:8]))
        except ValueError:
            continue
        if "CLOSED" in part:
            out[d] = (False, None)
            continue
        try:
            end = part.split("-")[-1]
            close = time(int(end[-4:-2]), int(end[-2:]))
        except (ValueError, IndexError):
            close = None
        out[d] = (True, close)
    return out


def _feed_holidays():
    """NSE holidays the terminal's calendar feed stored (Finnhub market holidays for exchange NS)."""
    try:
        from apps.intelligence.models import ContextItem
        rows = ContextItem.objects.filter(kind="HOLIDAY", external_id__startswith="holiday:NS:").values("external_id", "title")
    except Exception:
        return {}
    out = {}
    for r in rows:
        try:
            out[date.fromisoformat(r["external_id"].split(":")[2][:10])] = r["title"][:160]
        except (ValueError, IndexError):
            continue
    return out


@transaction.atomic
def sync(days_back: int = 400, days_ahead: int = 400) -> dict:
    """Rebuild calendar rows from the sources above. Manual rows are kept as they are."""
    from .models import NseTradingDay
    today = date.today()
    feed = _feed_holidays()
    conf = {}
    for raw in getattr(settings, "NSE_TRADING_HOLIDAYS", []) or []:
        try:
            conf[date.fromisoformat(str(raw).strip())] = "NSE_TRADING_HOLIDAYS"
        except ValueError:
            continue
    ibkr = _ibkr_hours()
    existing = {r.date: r for r in NseTradingDay.objects.filter(date__gte=today - timedelta(days=days_back),
                                                               date__lte=today + timedelta(days=days_ahead))}
    changed = conflicts = 0
    d = today - timedelta(days=days_back)
    while d <= today + timedelta(days=days_ahead):
        row = existing.get(d)
        if row is not None and row.source == "MANUAL":
            d += timedelta(days=1)
            continue
        holiday_name = feed.get(d) or (("Holiday (" + conf[d] + ")") if d in conf else "")
        src = []
        if d.weekday() >= 5:
            vals = {"is_trading_day": False, "kind": "WEEKEND", "name": "", "session_open": None, "session_close": None}
            src.append("weekday")
        elif holiday_name:
            vals = {"is_trading_day": False, "kind": "HOLIDAY", "name": holiday_name, "session_open": None, "session_close": None}
            src.append("finnhub NS" if d in feed else "settings")
        else:
            vals = {"is_trading_day": True, "kind": "NORMAL", "name": "", "session_open": OPEN, "session_close": rule_close(d)}
            src.append("rule")
        conflict = ""
        if d in ibkr:
            open_, close = ibkr[d]
            if open_ and vals["is_trading_day"] and close:
                vals["session_close"] = close
                src.append("IBKR hours")
            elif open_ != vals["is_trading_day"] and d.weekday() < 5:
                conflict = (f"IBKR trading hours say {'open' if open_ else 'closed'}, the holiday list says "
                            f"{'open' if vals['is_trading_day'] else 'closed'}; the holiday list is used")
                conflicts += 1
        vals.update(source=" + ".join(src), conflict=conflict)
        if row is None or any(getattr(row, k) != v for k, v in vals.items()):
            NseTradingDay.objects.update_or_create(date=d, defaults=vals)
            changed += 1
        d += timedelta(days=1)
    return {"changed": changed, "conflicts": conflicts, "feed_holidays": len(feed), "ibkr_days": len(ibkr)}

