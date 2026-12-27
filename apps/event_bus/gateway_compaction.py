"""Compaction of the gateway event tables that live in the Backend's own database.

The IB Gateway (gateway_service_gatewayevent) and each FinFlock Broker session (ffb_<12 hex>_gateway_service_gatewayevent)
write their event log into this schema. Their own compaction only changes with a new gateway image, so the Backend applies
the same rules here, on its own schedule:

- only acknowledged events: the Backend has consumed them (ack_events after its sync cursor passed them);
- snapshot.* events older than GATEWAY_SNAPSHOT_RETENTION_HOURS, every other event older than GATEWAY_EVENT_RETENTION_DAYS;
- the newest event of each snapshot type is never deleted, however old: the gateway serves it as the current accounts,
  positions and orders;
- oldest first, at most `limit` rows per table per call.
"""

import re

from django.db import connection, transaction

GATEWAY_EVENT_TABLE = re.compile(r"^(ffb_[0-9a-f]{12}_)?gateway_service_gatewayevent$")
# Mirrors gateway_service.services.SNAPSHOT_EVENT_TYPES in both gateways.
SNAPSHOT_EVENT_TYPES = (
    "snapshot.accounts", "snapshot.account_summary", "snapshot.open_orders", "snapshot.completed_orders",
    "snapshot.executions", "snapshot.positions_all", "snapshot.positions",
)
ELIGIBLE = ("acknowledged AND ((event_type LIKE 'snapshot.%%' AND created_at < %s) OR created_at < %s) "
            "AND NOT (id = ANY(%s::bigint[]))")


def available():
    return connection.vendor == "postgresql"


def gateway_event_tables():
    """The gateway event tables in the current schema (none outside PostgreSQL)."""
    if not available():
        return []
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name LIKE %s ORDER BY table_name",
            ["%gateway_service_gatewayevent"],
        )
        return [row[0] for row in cursor.fetchall() if GATEWAY_EVENT_TABLE.match(row[0])]


def _quoted(table):
    if not GATEWAY_EVENT_TABLE.match(table):
        raise ValueError(f"not a gateway event table: {table}")
    return connection.ops.quote_name(table)


def latest_snapshot_ids(table):
    """The newest event id of each snapshot type in the table (a backward primary-key scan per type)."""
    quoted = _quoted(table)
    keep = []
    with connection.cursor() as cursor:
        for event_type in SNAPSHOT_EVENT_TYPES:
            cursor.execute(f"SELECT id FROM {quoted} WHERE event_type = %s ORDER BY id DESC LIMIT 1", [event_type])
            row = cursor.fetchone()
            if row:
                keep.append(row[0])
    return keep


def count_eligible(table, snapshot_cutoff, event_cutoff, keep):
    quoted = _quoted(table)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT count(*) FROM {quoted} WHERE {ELIGIBLE}", [snapshot_cutoff, event_cutoff, keep])
        return cursor.fetchone()[0]


def delete_batch(table, snapshot_cutoff, event_cutoff, keep, limit):
    """Delete at most `limit` eligible rows, oldest first, in one transaction. Returns how many went."""
    quoted = _quoted(table)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            f"DELETE FROM {quoted} WHERE id IN (SELECT id FROM {quoted} WHERE {ELIGIBLE} ORDER BY id LIMIT %s)",
            [snapshot_cutoff, event_cutoff, keep, limit],
        )
        return cursor.rowcount
