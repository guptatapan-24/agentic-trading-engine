"""Clear the compaction backlog once, in batches, with the same rules the scheduled compaction uses.

Dry run by default: it only counts. With --apply it deletes oldest first, one batch per transaction, pausing between
batches, and stops at the retention limit, so nothing newer than the retention window is ever touched.

Backend tables: the rules of apps.event_bus.tasks.operational_compaction_rules (published outbox events and completed
position snapshots past OUTBOX_RETENTION_DAYS / BROKER_SNAPSHOT_RETENTION_DAYS; each account's newest snapshot kept).

Gateway event tables that live in this database (gateway_service_gatewayevent and each FinFlock session's
ffb_<12 hex>_gateway_service_gatewayevent): the gateways' own compaction rules. Only acknowledged events (the Backend
has consumed them); snapshot.* events past --snapshot-hours, everything else past --event-days; the newest event of
each snapshot type is always kept, because the gateway serves it as the current accounts, positions and orders.

    python manage.py compact_backlog                       # dry run: what would go
    python manage.py compact_backlog --apply               # delete, 20000 a batch
"""

import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.event_bus import gateway_compaction
from apps.event_bus.tasks import operational_compaction_rules


class Command(BaseCommand):
    help = "Count (default) or delete (--apply) the compaction backlog, oldest first, in batches."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Delete. Without it nothing is changed.")
        parser.add_argument("--batch-size", type=int, default=20000)
        parser.add_argument("--sleep", type=float, default=1.0, help="Seconds to pause between batches.")
        parser.add_argument("--snapshot-hours", type=int, default=settings.GATEWAY_SNAPSHOT_RETENTION_HOURS)
        parser.add_argument("--event-days", type=int, default=settings.GATEWAY_EVENT_RETENTION_DAYS)
        parser.add_argument("--skip-gateway", action="store_true", help="Only the Backend's own tables.")

    def handle(self, *args, **options):
        batch = max(1, options["batch_size"])
        if options["snapshot_hours"] < 1 or options["event_days"] < 1:
            raise ValueError("--snapshot-hours and --event-days must be at least 1")
        apply = options["apply"]
        self.stdout.write(("APPLY" if apply else "DRY RUN") + f": batch {batch}, pause {options['sleep']}s")
        total = 0
        for name, query in operational_compaction_rules():
            total += self._compact_queryset(name, query, batch, options["sleep"], apply)
        if not options["skip_gateway"]:
            if not gateway_compaction.available():
                self.stdout.write("gateway tables: skipped (not PostgreSQL)")
            else:
                now = timezone.now()
                snapshot_cutoff = now - timedelta(hours=options["snapshot_hours"])
                event_cutoff = now - timedelta(days=options["event_days"])
                for table in gateway_compaction.gateway_event_tables():
                    total += self._compact_gateway_table(
                        table, snapshot_cutoff, event_cutoff, batch, options["sleep"], apply)
        self.stdout.write(f"{'deleted' if apply else 'would delete'} in total: {total}")

    def _compact_queryset(self, name, query, batch, pause, apply):
        if not apply:
            count = query.count()
            self.stdout.write(f"{name}: {count} eligible")
            return count
        deleted = 0
        while True:
            ids = list(query.order_by("pk").values_list("pk", flat=True)[:batch])
            if not ids:
                break
            with transaction.atomic():
                query.model.objects.filter(pk__in=ids).delete()
            deleted += len(ids)
            self.stdout.write(f"{name}: deleted {deleted}")
            time.sleep(pause)
        self.stdout.write(f"{name}: done, {deleted} deleted")
        return deleted

    def _compact_gateway_table(self, table, snapshot_cutoff, event_cutoff, batch, pause, apply):
        # Rows written from now on are newer than both cutoffs, so this list never needs refreshing.
        keep = gateway_compaction.latest_snapshot_ids(table)
        if not apply:
            count = gateway_compaction.count_eligible(table, snapshot_cutoff, event_cutoff, keep)
            self.stdout.write(f"{table}: {count} eligible (keeping newest snapshot ids {keep})")
            return count
        deleted = 0
        while True:
            count = gateway_compaction.delete_batch(table, snapshot_cutoff, event_cutoff, keep, batch)
            if not count:
                break
            deleted += count
            self.stdout.write(f"{table}: deleted {deleted}")
            time.sleep(pause)
        self.stdout.write(f"{table}: done, {deleted} deleted")
        return deleted
