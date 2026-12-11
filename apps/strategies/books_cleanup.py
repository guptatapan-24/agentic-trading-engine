"""One-time clean-up after a paper broker account was reset (errorfixx.md F8).

The FinFlock child kept its paper account inside its container until 11 Dec 2026; a redeploy recreated it empty.
The platform's strategy books still claimed the old positions. This brings one portfolio back in step with the
broker, without inventing profit or loss:

1. every strategy claim the broker does not hold is closed at the strategy's own average cost (StrategySettlement
   VOIDED, read by the P&L like a fill);
2. orders still open on the platform are closed as CANCELLED: the reset broker has no open orders, so none of them
   can ever fill;
3. the Scorecard measures of the affected strategies start on the clean-up day (history kept, not scored).

`preview` only reads. `apply` refuses while a strategy of the portfolio is enabled, while the broker's positions are
not fresh, or when the plan differs from the preview the person confirmed (fingerprint), so it never acts on a
moving, outdated or unseen picture. Used by the management command and by the app's clean-up button.
"""
import hashlib
import json
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

ACTIVE_ORDER_STATES = ["QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "CANCEL_PENDING", "UNKNOWN",
                       "BROKER_BLOCKED"]
NOTE = "Voided: the paper broker account was reset and no longer holds this position (errorfixx.md F8)"
DEFAULT_MAX_SNAPSHOT_AGE = timedelta(minutes=15)


class CleanupRefused(ValueError):
    pass


def contained(claim, broker):
    return (claim > 0 and Decimal(0) <= claim <= broker) or (claim < 0 and broker <= claim <= Decimal(0))


def _number(value):
    return format(Decimal(value).normalize(), "f")


def _plan(portfolio, max_age, now):
    from apps.broker_gateway.models import BrokerPositionSnapshot
    from apps.oms.models import Order
    from apps.portfolios.models import PortfolioPosition
    from apps.strategies.models import StrategyAttributedPosition, StrategyInstance

    enabled = list(StrategyInstance.objects.filter(portfolio=portfolio, enabled=True)
                   .order_by("name").values_list("name", flat=True))
    latest = BrokerPositionSnapshot.objects.filter(
        broker_account_id=portfolio.account_id, complete=True, status="COMPLETED",
    ).order_by("-completed_at").first()
    as_of = latest.completed_at if latest is not None else None
    fresh = as_of is not None and now - as_of <= max_age

    broker = {row.instrument_id: Decimal(row.quantity) for row in PortfolioPosition.objects.filter(portfolio=portfolio)}
    claims = {}
    for row in StrategyAttributedPosition.objects.filter(portfolio=portfolio).exclude(quantity=0).select_related(
            "instrument", "strategy_instance").order_by("instrument_id", "strategy_instance_id"):
        claims.setdefault(row.instrument, []).append(row)
    stale = {instrument: rows for instrument, rows in claims.items()
             if not contained(sum((Decimal(r.quantity) for r in rows), Decimal(0)), broker.get(instrument.pk, Decimal(0)))}
    orders = list(Order.objects.filter(intent__portfolio=portfolio, status__in=ACTIVE_ORDER_STATES,
                                       created_at__lte=now).select_related("intent__instrument").order_by("pk"))
    positions = [{
        "strategy_id": row.strategy_instance_id,
        "strategy": row.strategy_instance.name,
        "instrument_id": instrument.pk,
        "symbol": instrument.symbol,
        "quantity": _number(row.quantity),
        "average_cost": _number(row.average_cost or 0),
        "broker_quantity": _number(broker.get(instrument.pk, Decimal(0))),
    } for instrument, rows in stale.items() for row in rows]
    order_rows = [{
        "id": order.pk,
        "internal_id": order.internal_id,
        "side": order.intent.side,
        "quantity": _number(order.quantity),
        "symbol": order.intent.instrument.symbol,
        "status": order.status,
    } for order in orders]
    affected = sorted({row.strategy_instance_id for rows in stale.values() for row in rows})
    fingerprint = hashlib.sha256(json.dumps(
        {"positions": positions, "orders": order_rows}, sort_keys=True).encode()).hexdigest()[:16]
    blockers = []
    if enabled:
        blockers.append(f"Pause every strategy of this portfolio first. Still on: {', '.join(enabled)}.")
    if not fresh:
        blockers.append("The broker's positions are not fresh. Connect the Zerodha session, wait a minute for "
                        "the positions to update, then try again.")
    return {
        "portfolio_id": portfolio.pk,
        "broker_positions_as_of": as_of.isoformat() if as_of else None,
        "enabled_strategies": enabled,
        "positions": positions,
        "orders": order_rows,
        "affected_strategy_ids": affected,
        "fingerprint": fingerprint,
        "blockers": blockers,
        "can_apply": not blockers and bool(positions or order_rows),
    }, stale, orders


def preview(portfolio, *, max_age=DEFAULT_MAX_SNAPSHOT_AGE):
    plan, _stale, _orders = _plan(portfolio, max_age, timezone.now())
    return plan


def apply(portfolio, *, fingerprint=None, measured_from="", max_age=DEFAULT_MAX_SNAPSHOT_AGE):
    from apps.allocation.models import StrategySettlement
    from apps.oms.services import ALLOWED, settle_strategy_claims, transition
    from apps.scorecard.recorder import IST

    now = timezone.now()
    plan, stale, orders = _plan(portfolio, max_age, now)
    if plan["blockers"]:
        raise CleanupRefused(" ".join(plan["blockers"]))
    if fingerprint is not None and fingerprint != plan["fingerprint"]:
        raise CleanupRefused("The positions or orders changed since the preview. Look at the new preview and "
                             "confirm again.")
    measured_from = measured_from or now.astimezone(IST).date().isoformat()
    reference = f"reset-{portfolio.pk}-{measured_from}"
    with transaction.atomic():
        for instrument in stale:
            settle_strategy_claims(portfolio, instrument, reason=StrategySettlement.Reason.VOIDED,
                                   reference=reference, when=now, note=NOTE)
        for order in orders:
            # Through the order state machine only: a state without a direct CANCELLED goes via CANCEL_PENDING
            # (QUEUED, SUBMITTED) or UNKNOWN (BROKER_BLOCKED).
            if "CANCELLED" not in ALLOWED.get(order.status, set()):
                step = next(s for s in ("CANCEL_PENDING", "UNKNOWN") if s in ALLOWED.get(order.status, set()))
                order = transition(order, step, "system", f"void-reset:{order.internal_id}:{step}",
                                   NOTE, reason_code="BROKER_ACCOUNT_RESET")
            transition(order, "CANCELLED", "system", f"void-reset:{order.internal_id}", NOTE,
                       reason_code="BROKER_ACCOUNT_RESET")
        if plan["affected_strategy_ids"]:
            from apps.scorecard.instances import get_settings, set_setting
            current = dict(get_settings().get("measured_from") or {})
            current.update({f"legacy:{pk}": measured_from for pk in plan["affected_strategy_ids"]})
            set_setting("measured_from", current, "books_cleanup")
    from apps.rebalancing.services import advance_rebalance
    from apps.risk.services import settle_order_reservation
    for order in orders:
        order.refresh_from_db()
        settle_order_reservation(order, "CANCELLED")
        if order.intent.rebalance_id:
            advance_rebalance(order.intent.rebalance)
    from apps.audit.models import AuditEvent
    AuditEvent.objects.get_or_create(idempotency_key=f"audit:books_cleanup:{reference}:{plan['fingerprint']}", defaults={
        "event_type": "strategy.books_cleanup.applied", "actor": "operator", "aggregate_type": "trading_portfolio",
        "aggregate_id": str(portfolio.pk), "data": {"positions": plan["positions"], "orders": plan["orders"],
                                                     "measured_from": measured_from}})
    return {**plan, "applied": True, "measured_from": measured_from,
            "voided_positions": len(plan["positions"]), "closed_orders": len(plan["orders"])}
