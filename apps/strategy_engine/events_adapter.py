"""Event calendar for the Strategy Engine, read from the terminal's stored calendar (replaces FINFLOCK_EVENTS_URL).

IBKR has no economic calendar, so this is the one non-IBKR input. It is read-only from the rows the Intelligence
context poller already stores (`intel_context_item`, kind EVENT / ANNOUNCEMENT). Wiring choices (QUANT_CHANGES.md):
  * only India (region IN) events with HIGH impact, and central-bank announcements, count as "events" for the regime's
    event rule and the board's D4 / R1c checks; low / medium macro prints (PMI, FX reserves) do not;
  * the calendar is AVAILABLE only when the source's last successful fetch is no older than the configured age;
    otherwise every event rule reports UNAVAILABLE. Nothing is assumed.
"""
from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .core.calendar import IST
from .core.models import ScheduledEvent
from .core.sources import EventSource


class TerminalEventCalendar(EventSource):
    url = "intel_context_item"

    def __init__(self):
        self.last_error = None

    def fetch(self):
        try:
            from apps.intelligence.models import ContextItem, ContextSource
        except Exception as e:  # pragma: no cover
            self.last_error = f"Calendar store unavailable: {e}"
            return None
        max_age = timedelta(hours=float(getattr(settings, "STRATEGY_ENGINE_EVENTS_MAX_AGE_HOURS", 26)))
        sources = list(ContextSource.objects.filter(name__in=["finnhub", "rbi"]).values("name", "last_success_at"))
        fresh = [s["last_success_at"] for s in sources if s["last_success_at"] and timezone.now() - s["last_success_at"] <= max_age]
        if not fresh:
            self.last_error = ("Event calendar not refreshed in the last "
                               f"{max_age.total_seconds() / 3600:.0f} h (Intelligence context poller)")
            return None
        now = timezone.now()
        rows = ContextItem.objects.filter(
            kind__in=["EVENT", "ANNOUNCEMENT"], event_time__gte=now - timedelta(days=1), event_time__lte=now + timedelta(days=21)
        ).filter(region="IN").values("title", "event_time", "impact", "event_type", "kind")
        events = []
        for r in rows:
            high = str(r["impact"] or "").lower() == "high" or r["event_type"] == "CENTRAL_BANK"
            if not high:
                continue
            events.append(ScheduledEvent(r["event_time"].astimezone(IST).date(), r["title"][:120],
                                         "HIGH" if str(r["impact"]).lower() == "high" else str(r["event_type"])))
        self.last_error = None
        return {"as_of": max(fresh).astimezone(IST).date(), "events": sorted(events, key=lambda e: e.event_date)}
