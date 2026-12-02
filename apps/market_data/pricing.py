from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from .primary import primary_provider


def effective_position_price(position, at=None):
    at = at or timezone.now()
    broker_price = Decimal(position.market_price)
    broker_fresh = bool(
        broker_price > 0 and position.updated_at
        and (at - position.updated_at).total_seconds() <= settings.MARKET_PRICE_STALE_SECONDS
    )
    # The broker position snapshot is labelled with the deployment's primary provider (IBKR or KITE).
    provider = primary_provider()
    snapshot_source = f"{provider.lower()}_position_snapshot"
    if broker_fresh:
        return broker_price, provider, snapshot_source
    state = getattr(position.instrument, "market_state", None)
    if state and state.is_usable(at) and state.reference_price is not None:
        return Decimal(state.reference_price), state.reference_price_provider or "CANONICAL", state.reference_price_source
    return broker_price, provider if broker_price > 0 else "NONE", snapshot_source if broker_price > 0 else ""
