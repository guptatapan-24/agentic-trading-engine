"""Record that a strategy's legs were closed by hand at the broker, so the strategy can be deleted.

Finflock credits a position to a strategy only when that strategy's own orders fill. When the legs are closed
by hand (for example in IBKR Client Portal while the broker refuses API orders, 18 Nov 2026), the broker sync
imports those fills as BROKER_IMPORT orders that belong to no strategy: the account becomes flat but the
strategy keeps its attributed legs, delete stays blocked (NON_ZERO_POSITIONS), and a pending FLATTEN_REQUESTED
would try to "close" legs that no longer exist once orders are accepted again.

This command sends nothing to the broker. For one DISABLED strategy whose legs the operator has confirmed are
flat at the broker, it:
  * sets each non-zero attributed position to 0,
  * marks the strategy's eligible intents that were never sent as USER_CANCELLED (so nothing can send them),
  * leaves the strategy DISABLED (no pending flatten) with `legs` cleared and a `manual_close` record in state_data,
  * writes an AuditEvent with every position it changed.

Usage (inside the backend container):
    python manage.py release_manual_close --instance-id 14 --confirm-broker-flat --note "closed by hand in IBKR"
    add --dry-run to see what would change without changing it.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.oms.models import Order, OrderIntent
from apps.strategies.deletion import ACTIVE_ORDER_STATES, FINISHED_UNSENT_INTENT_STATUSES, _blockers, _matches_instance
from apps.strategies.models import StrategyAttributedPosition, StrategyInstance


class Command(BaseCommand):
    help = "Zero a disabled strategy's attributed legs after they were closed by hand at the broker (sends no orders)."

    def add_arguments(self, parser):
        parser.add_argument("--instance-id", type=int, required=True)
        parser.add_argument("--confirm-broker-flat", action="store_true",
                            help="Required: you have checked at the broker that these legs are closed.")
        parser.add_argument("--note", default="", help="Free text kept in the audit record.")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        if not options["confirm_broker_flat"] and not options["dry_run"]:
            raise CommandError("Check the broker first, then pass --confirm-broker-flat (or use --dry-run).")
        with transaction.atomic():
            try:
                instance = StrategyInstance.objects.select_for_update().get(pk=options["instance_id"])
            except StrategyInstance.DoesNotExist as exc:
                raise CommandError(f"Strategy instance {options['instance_id']} does not exist") from exc
            if instance.enabled:
                raise CommandError(f"'{instance.name}' is enabled. Pause it first; an enabled strategy can trade.")
            version_ids = list(instance.versions.values_list("pk", flat=True))
            intent_match = _matches_instance(instance, version_ids)
            open_orders = list(Order.objects.filter(
                intent_id__in=OrderIntent.objects.filter(intent_match).values("pk"),
                status__in=ACTIVE_ORDER_STATES).values_list("internal_id", flat=True).distinct())
            if open_orders:
                raise CommandError(f"'{instance.name}' still has open orders at the broker: {open_orders}. "
                                   "Cancel them or wait for a final status first.")

            positions = list(StrategyAttributedPosition.objects.select_for_update()
                             .filter(strategy_instance=instance).exclude(quantity=0).select_related("instrument"))
            unsent = list(OrderIntent.objects.filter(intent_match, eligible=True, order__isnull=True)
                          .exclude(operation_status__in=FINISHED_UNSENT_INTENT_STATUSES).distinct())
            released = [{"instrument_id": row.instrument_id, "symbol": row.instrument.symbol,
                         "quantity": str(row.quantity), "average_cost": str(row.average_cost)} for row in positions]
            for row in released:
                self.stdout.write(f"  {row['symbol']}: attributed {row['quantity']} -> 0")
            for intent in unsent:
                self.stdout.write(f"  unsent intent {intent.pk} ({intent.side} {intent.quantity}) -> USER_CANCELLED")
            if options["dry_run"]:
                self.stdout.write(f"Dry run for '{instance.name}' (state {instance.state}): nothing changed.")
                transaction.set_rollback(True)
                return

            now = timezone.now()
            for row in positions:
                row.quantity = 0
                row.average_cost = 0
                row.save(update_fields=["quantity", "average_cost", "updated_at"])
            for intent in unsent:
                intent.operation_status = "USER_CANCELLED"
                intent.retryable = False
                intent.operation_error = "Legs closed by hand at the broker (release_manual_close)"[:255]
                intent.save(update_fields=["operation_status", "retryable", "operation_error"])
            record = {"at": now.isoformat(), "previous_state": instance.state, "positions": released,
                      "cancelled_intents": [intent.pk for intent in unsent], "note": options["note"][:500]}
            state_data = dict(instance.state_data or {})
            state_data.update({"legs": [], "exit_requested": False, "manual_close": record})
            instance.state = "DISABLED"
            instance.state_data = state_data
            instance.block_reason = "Legs closed by hand at the broker"
            instance.save(update_fields=["state", "state_data", "block_reason", "updated_at"])
            AuditEvent.objects.create(
                event_type="strategy.manual_close.released", actor="operator:release_manual_close",
                aggregate_type="strategy_instance", aggregate_id=str(instance.pk),
                data={"strategy_name": instance.name, **record},
                idempotency_key=f"strategy-manual-close:{instance.pk}:{now.isoformat()}"[:128],
            )
            remaining = _blockers(instance, version_ids)
        self.stdout.write(self.style.SUCCESS(
            f"'{instance.name}': {len(released)} leg(s) set to 0, {len(unsent)} unsent intent(s) cancelled, "
            "state DISABLED. No order was sent."))
        if remaining:
            self.stdout.write("Still blocking delete: " + " ".join(item["message"] for item in remaining))
        else:
            self.stdout.write("Nothing blocks delete now.")
