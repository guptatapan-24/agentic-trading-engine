"""Strategy chains shared with the board, so only strategies request option data from IBKR.

`record_chain` is called by the engine's chain client after every successful chain fetch. It is a no-op unless
the board is on and its chain source is STRATEGIES, it writes inside its own savepoint, and it never raises:
a failed capture costs the board one data point and nothing else. `recent_chains` is the board's read side.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

#: What the board and the engine view read from a row's chain definition; the full definition carries every
#: listed expiry and strike and would make each captured row hundreds of entries long.
DEFINITION_KEYS = ("multiplier", "trading_class", "exchange")


def chain_source() -> str:
    return str(getattr(settings, "STRATEGY_SELECTION_CHAIN_SOURCE", "STRATEGIES") or "STRATEGIES").upper()


def capturing() -> bool:
    return bool(getattr(settings, "STRATEGY_SELECTION_ENABLED", False)) and chain_source() == "STRATEGIES"


def _trimmed(rows):
    return [{**row, "chain_definition": {k: (row.get("chain_definition") or {}).get(k) for k in DEFINITION_KEYS}}
            for row in rows]


def record_chain(session, instrument, expiration, chain, *, source_instance_id=None) -> bool:
    """Store the latest chain for (session, underlying, expiry). Never raises."""
    if not capturing():
        return False
    try:
        from .models import ChainCapture
        from .snapshot import encode

        rows = list(chain.get("rows") or [])
        if not rows or chain.get("spot") is None or chain.get("observed_at") is None:
            return False
        with transaction.atomic():
            ChainCapture.objects.update_or_create(
                gateway_session_id=str(session.pk), instrument_id=instrument.pk, expiry=expiration,
                defaults={
                    "captured_at": timezone.now(), "observed_at": chain["observed_at"], "spot": chain["spot"],
                    "strike_count": len({str(row.get("strike")) for row in rows}),
                    "rows": encode(_trimmed(rows)), "source_instance_id": source_instance_id,
                },
            )
        return True
    except Exception:  # noqa: BLE001 -- the board is advisory; the strategy must not notice
        logger.warning("strategy_selection: chain capture failed for instrument %s %s",
                       getattr(instrument, "pk", None), expiration, exc_info=True)
        return False


def recent_chains(session, instrument_id, *, today, max_expiries, max_dte_days, now=None):
    """Captured chains for the board, nearest expiry first: [(expiry, rows, spot, observed_at, captured_at, n)]."""
    from .models import ChainCapture
    from .snapshot import decode

    now = now or timezone.now()
    max_age = int(getattr(settings, "STRATEGY_SELECTION_CHAIN_MAX_AGE_SECONDS", 900))
    captures = ChainCapture.objects.filter(
        gateway_session_id=str(session.pk), instrument_id=instrument_id,
        captured_at__gte=now - timedelta(seconds=max_age),
        expiry__gte=today + timedelta(days=1), expiry__lte=today + timedelta(days=max_dte_days),
    ).order_by("expiry")[:max_expiries]
    return [(c.expiry, decode(c.rows), c.spot, c.observed_at, c.captured_at, c.source_instance_id) for c in captures]


def prune_captures(today) -> int:
    from .models import ChainCapture

    deleted, _ = ChainCapture.objects.filter(expiry__lt=today).delete()
    return deleted
