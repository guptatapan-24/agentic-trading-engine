"""Whether an option strategy's entry is still being built, and how long it may take before anything acts on it.

An option structure fills leg by leg: the hedge (long) legs first, then the short legs once the hedges have filled
(`rebalancing.services._option_execution_stage`), and a leg can need the next bar of the strategy to be placed or
re-priced. Until every leg has filled, the trade looks like an uncovered short or a lone long leg: its strike
distance, loss and max loss are measured on part of the structure. The live monitor and the agents therefore wait
`entry_wait_bars` bars of the strategy's own timeframe (2 by default: 2 minutes on a 1-minute strategy, 10 on a
5-minute one, 30 on a 15-minute one), never less than `entry_wait_min_seconds` and never more than
`entry_wait_max_seconds`. The numbers are live-monitor thresholds (INTELLIGENCE_LIVE_THRESHOLDS), so one setting
moves the alerts and the agents together.

After the wait, the strategy's own rule takes over as before: once a leg's order is final and the structure is still
incomplete, the strategy closes it (LEG_MISSING in `strategies.option_execution`).
"""
from dataclasses import dataclass
from datetime import timedelta

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
DEFAULT_TIMEFRAME_SECONDS = 300


def timeframe_seconds(timeframe):
    value = str(timeframe or "").strip().lower()
    if len(value) < 2 or value[-1] not in UNITS or not value[:-1].isdigit():
        return None
    return int(value[:-1]) * UNITS[value[-1]]


def wait_seconds(timeframe):
    from .live import thresholds

    t = thresholds()
    bar = timeframe_seconds(timeframe) or DEFAULT_TIMEFRAME_SECONDS
    wanted = float(t["entry_wait_bars"]) * bar
    return int(min(max(wanted, float(t["entry_wait_min_seconds"])), float(t["entry_wait_max_seconds"])))


@dataclass
class EntryProgress:
    instance_id: int
    timeframe: str
    legs_expected: int
    legs_filled: int
    started_at: object      # first fill of the trade, or the first order of the entry when nothing has filled yet
    wait_seconds: int

    def waited_seconds(self, now):
        return max(0, int((now - self.started_at).total_seconds())) if self.started_at else 0

    def within_window(self, now):
        return self.waited_seconds(now) < self.wait_seconds

    def facts(self, now):
        return {"legs_filled": self.legs_filled, "legs_expected": self.legs_expected, "timeframe": self.timeframe,
                "waited_seconds": self.waited_seconds(now), "wait_seconds": self.wait_seconds,
                "still_waiting": self.within_window(now)}


def _first_entry_order_time(instance, leg_ids, now):
    from apps.intelligence.models import TradeEpisode
    from apps.oms.models import OrderIntent

    since = now - timedelta(days=1)
    closed = (TradeEpisode.objects.filter(instance_id=instance.pk, closed_at__isnull=False)
              .order_by("-closed_at").values_list("closed_at", flat=True).first())
    if closed and closed > since:
        since = closed
    return (OrderIntent.objects.filter(attributions__strategy_instance=instance, instrument_id__in=leg_ids,
                                       created_at__gte=since)
            .order_by("created_at").values_list("created_at", flat=True).first())


def entry_progress(instance, now, episode=None):
    """EntryProgress while the strategy's option entry is incomplete, else None.

    Incomplete means the strategy's selected structure (`state_data["legs"]`, two legs or more) has fewer filled legs
    in its open trade than it needs, or nothing has filled yet while the strategy is ENTRY_PENDING.
    """
    from apps.intelligence.models import TradeEpisode

    if instance is None:
        return None
    legs = list((instance.state_data or {}).get("legs") or [])
    if len(legs) < 2:
        return None
    if episode is None:
        episode = (TradeEpisode.objects.filter(instance_id=instance.pk, status="OPEN")
                   .order_by("-opened_at").first())
    filled = len([leg for leg in episode.legs.all() if leg.entry_quantity]) if episode is not None else 0
    if filled >= len(legs):
        return None
    if episode is None and instance.state != "ENTRY_PENDING":
        return None
    if episode is not None:
        started = episode.opened_at
    else:
        leg_ids = {int(leg["instrument_id"]) for leg in legs if isinstance(leg, dict) and leg.get("instrument_id")}
        started = _first_entry_order_time(instance, leg_ids, now) or now
    return EntryProgress(instance_id=instance.pk, timeframe=instance.timeframe or "", legs_expected=len(legs),
                         legs_filled=filled, started_at=started, wait_seconds=wait_seconds(instance.timeframe))


def entry_progress_for(instance_id, now, episode=None):
    from apps.strategies.models import StrategyInstance

    if not instance_id:
        return None
    return entry_progress(StrategyInstance.objects.filter(pk=instance_id).first(), now, episode)
