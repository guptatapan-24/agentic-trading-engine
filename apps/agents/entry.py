"""What the agents need to know about an option entry that is still being built (see
`apps.intelligence.services.entry_window`): while it is inside its wait, no agent cancels its orders, pauses the
strategy or treats the partial structure as a finished trade. Re-pricing a leg toward the market is still allowed.

Pausing is also refused for a strategy holding an open option trade, wait or no wait: a PAUSED strategy is held
(`rebalancing.coordinator._lifecycle_policy` -> HOLD), so its exits, stops and missing legs stop with it.
"""


def strategy_ids_of(intent):
    ids = {intent.strategy_instance_id} if intent.strategy_instance_id else set()
    ids |= set(intent.attributions.values_list("strategy_instance_id", flat=True))
    return {i for i in ids if i}


def order_entry_wait(order, now):
    """The EntryProgress of a strategy whose option entry this order is a leg of, while that entry is still inside its
    wait; else None."""
    from apps.intelligence.services.entry_window import entry_progress
    from apps.strategies.models import StrategyInstance

    intent = order.intent
    if intent.instrument.asset_class != "OPT":
        return None
    for instance in StrategyInstance.objects.filter(pk__in=strategy_ids_of(intent)):
        legs = {int(leg["instrument_id"]) for leg in ((instance.state_data or {}).get("legs") or [])
                if isinstance(leg, dict) and leg.get("instrument_id")}
        if intent.instrument_id not in legs:
            continue
        progress = entry_progress(instance, now)
        if progress is not None and progress.within_window(now):
            return progress
    return None


def entry_wait(instance_id, now):
    """The EntryProgress of this strategy's option entry while it is still inside its wait; else None."""
    from apps.intelligence.services.entry_window import entry_progress_for

    progress = entry_progress_for(instance_id, now)
    return progress if progress is not None and progress.within_window(now) else None


def holds_open_option_trade(instance_id):
    from apps.intelligence.models import TradeEpisode

    return TradeEpisode.objects.filter(instance_id=instance_id, status="OPEN", asset_family="OPTION").exists()


def trade_started_at(instance_id):
    """When the strategy's current trade began: its open trade's first fill, else the end of its last trade. Findings
    last seen before this belong to an earlier trade."""
    from apps.intelligence.models import TradeEpisode

    opened = (TradeEpisode.objects.filter(instance_id=instance_id, status="OPEN")
              .order_by("-opened_at").values_list("opened_at", flat=True).first())
    if opened is not None:
        return opened
    return (TradeEpisode.objects.filter(instance_id=instance_id, closed_at__isnull=False)
            .order_by("-closed_at").values_list("closed_at", flat=True).first())
