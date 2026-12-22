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

import re
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.utils import timezone

from apps.event_bus.tasks import operational_compaction_rules

GATEWAY_EVENT_TABLE = re.compile(r"^(ffb_[0-9a-f]{12}_)?gateway_service_gatewayevent$")
# Mirrors gateway_service.services.SNAPSHOT_EVENT_TYPES in both gateways.
SNAPSHOT_EVENT_TYPES = (
    "snapshot.accounts", "snapshot.account_summary", "snapshot.open_orders", "snapshot.completed_orders",
    "snapshot.executions", "snapshot.positions_all", "snapshot.positions",
)


class Command(BaseCommand):
    help = "Count (default) or delete (--apply) the compaction backlog, oldest first, in batches."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Delete. Without it nothing is changed.")
        parser.add_argument("--batch-size", type=int, default=20000)
        parser.add_argument("--sleep", type=float, default=1.0, help="Seconds to pause between batches.")
        parser.add_argument("--snapshot-hours", type=int, default=6)
        parser.add_argument("--event-days", type=int, default=7)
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
            if connection.vendor != "postgresql":
                self.stdout.write("gateway tables: skipped (not PostgreSQL)")
            else:
                now = timezone.now()
                snapshot_cutoff = now - timedelta(hours=options["snapshot_hours"])
                event_cutoff = now - timedelta(days=options["event_days"])
                for table in self._gateway_event_tables():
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

    def _gateway_event_tables(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name LIKE %s ORDER BY table_name",
                ["%gateway_service_gatewayevent"],
            )
            return [row[0] for row in cursor.fetchall() if GATEWAY_EVENT_TABLE.match(row[0])]

    def _compact_gateway_table(self, table, snapshot_cutoff, event_cutoff, batch, pause, apply):
        quoted = connection.ops.quote_name(table)
        with connection.cursor() as cursor:
            keep = []
            for event_type in SNAPSHOT_EVENT_TYPES:
                cursor.execute(f"SELECT id FROM {quoted} WHERE event_type = %s ORDER BY id DESC LIMIT 1", [event_type])
                row = cursor.fetchone()
                if row:
                    keep.append(row[0])
            # Rows written from now on are newer than both cutoffs, so this list never needs refreshing.
            eligible = (f"acknowledged AND ((event_type LIKE 'snapshot.%%' AND created_at < %s) OR created_at < %s) "
                        f"AND NOT (id = ANY(%s::bigint[]))")
            params = [snapshot_cutoff, event_cutoff, keep]
            if not apply:
                cursor.execute(f"SELECT count(*) FROM {quoted} WHERE {eligible}", params)
                count = cursor.fetchone()[0]
                self.stdout.write(f"{table}: {count} eligible (keeping newest snapshot ids {keep})")
                return count
        deleted = 0
        while True:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    f"DELETE FROM {quoted} WHERE id IN "
                    f"(SELECT id FROM {quoted} WHERE {eligible} ORDER BY id LIMIT %s)",
                    [*params, batch],
                )
                count = cursor.rowcount
            if not count:
                break
            deleted += count
            self.stdout.write(f"{table}: deleted {deleted}")
            time.sleep(pause)
        self.stdout.write(f"{table}: done, {deleted} deleted")
        return deleted
