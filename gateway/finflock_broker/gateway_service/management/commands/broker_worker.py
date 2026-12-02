"""The single process that owns the Kite connection, the ticker and the executor."""

import json
import logging
import os
import socket
import time
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import DatabaseError, close_old_connections
from django.utils import timezone

from broker.factory import create_adapter
from gateway_service.models import GatewayHealthSnapshot, GatewaySession
from gateway_service.services import (
    claim_next_command, command_timing, compact_gateway_operational_records, expire_abandoned_commands,
    fail_command, persist_event, process_command, recover_expired_commands,
)

logger = logging.getLogger(__name__)
timing_logger = logging.getLogger("gateway_service.timing")


def publish_snapshot(state):
    stamp = time.time_ns()
    for key in ("accounts", "account_summary", "open_orders", "completed_orders", "executions"):
        persist_event(f"snapshot:{key}:{stamp}", f"snapshot.{key}", {"value": state.get(key, [])})
    positions = state.get("positions", [])
    persist_event(f"snapshot:positions-all:{stamp}", "snapshot.positions_all",
                  {"value": positions, "complete": True, "snapshot_id": str(stamp)})
    account_ids = set()
    for account in state.get("accounts", []):
        account_id = account if isinstance(account, str) else account.get("account_id") or account.get("account")
        if account_id:
            account_ids.add(str(account_id))
    account_ids.update(str(row["account"]) for row in positions if row.get("account"))
    for account_id in sorted(account_ids):
        persist_event(f"snapshot:positions:{account_id}:{stamp}", "snapshot.positions",
                      {"value": [row for row in positions if str(row.get("account") or "") == account_id],
                       "account": account_id, "complete": True, "snapshot_id": f"{stamp}:{account_id}"})
    GatewaySession.objects.filter(pk=1).update(state="CONNECTED", reconciled=bool(state.get("reconciled")),
                                               last_callback_at=timezone.now())
    GatewayHealthSnapshot.objects.create(connected=True, reconciled=bool(state.get("reconciled")), details={
        "accounts": len(state.get("accounts", [])), "positions": len(positions),
        "open_orders": len(state.get("open_orders", [])), "executions": len(state.get("executions", []))})


def publish_adapter_events(adapter):
    for payload in adapter.drain_market_events():
        event_type = "market.error" if payload.get("event_kind") == "ERROR" else "market.raw"
        persist_event(f"market:{payload['source_event_id']}", event_type, payload)
    for payload in adapter.drain_order_events():
        persist_event(f"broker-order:{payload['source_event_id']}", "broker.order", payload)


class Command(BaseCommand):
    help = "Run the sole process allowed to own the Kite connection and the executor"

    def handle(self, *args, **options):
        lock = open("/tmp/finflock-broker-owner.lock", "w")
        try:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another broker connection owner is already running")
        except ImportError:  # local runs on Windows
            pass
        owner = f"{socket.gethostname()}:{os.getpid()}"
        adapter = create_adapter()
        GatewaySession.objects.update_or_create(pk=1, defaults={
            "state": "CONNECTING", "mode": settings.FINFLOCK_MODE, "reconciled": False, "connection_owner": owner})
        WorkerLoop(adapter, owner).run_forever()


class WorkerLoop:
    def __init__(self, adapter, owner):
        self.adapter, self.owner = adapter, owner
        self.backoff = 1
        self.last_refresh = 0.0
        self.last_compaction = 0.0
        self.was_connected = False

    def run_forever(self):
        while True:
            close_old_connections()
            try:
                self.step()
            except DatabaseError as exc:
                logger.warning("Gateway database error in broker loop: %s", exc)
                time.sleep(1)

    def _mark_disconnected(self, exc, *, waiting):
        state = "WAITING_FOR_LOGIN" if waiting else "DISCONNECTED"
        GatewaySession.objects.filter(pk=1).update(state=state, reconciled=False, token_version=0,
                                                   last_callback_at=timezone.now())
        # While waiting for a login this runs every second: record health at most once a minute.
        if self.was_connected or time.monotonic() - getattr(self, "_last_down_record", -1e9) >= 60:
            self._last_down_record = time.monotonic()
            GatewayHealthSnapshot.objects.create(connected=False, reconciled=False, details={"error": str(exc)[:500]})
        if self.was_connected:
            persist_event(f"disconnected:{time.time_ns()}", "session.disconnected",
                          {"error": str(exc)[:500], "occurred_at": timezone.now().isoformat()})
        self.was_connected = False

    def step(self):
        adapter = self.adapter
        token_changed = getattr(adapter, "token_changed", lambda: False)
        try:
            if adapter.is_connected() and token_changed():
                adapter.disconnect()
            if not adapter.is_connected():
                if self.was_connected:
                    adapter.disconnect()
                    self._mark_disconnected(RuntimeError("Kite session ended (token expired or replaced)"), waiting=True)
                adapter.connect()
                state = adapter.refresh_state()
                credential = getattr(adapter, "credential", None)
                GatewaySession.objects.filter(pk=1).update(connection_generation=uuid.uuid4(),
                                                           token_version=getattr(credential, "version", 0) or 0)
                publish_snapshot(state)
                self.last_refresh = time.monotonic()
                persist_event(f"connected:{time.time_ns()}", "session.connected", {"reconciled": state.get("reconciled", False)})
                self.backoff = 1
                self.was_connected = True
            filled = adapter.pump() if hasattr(adapter, "pump") else False
            if filled or time.monotonic() - self.last_refresh >= settings.BROKER_REFRESH_SECONDS:
                publish_adapter_events(adapter)
                publish_snapshot(adapter.refresh_state())
                self.last_refresh = time.monotonic()
            recover_expired_commands(adapter)
            if time.monotonic() - self.last_compaction >= settings.GATEWAY_COMPACTION_SECONDS:
                compact_gateway_operational_records()
                self.last_compaction = time.monotonic()
            expire_abandoned_commands()
            command = claim_next_command(self.owner)
            if command:
                try:
                    process_command(command, adapter)
                except Exception as exc:  # noqa: BLE001
                    command = fail_command(command, exc)
                    persist_event(f"command:{command.pk}:failed", "command.failed", {
                        "command_id": command.pk, "command_type": command.command_type, "payload": command.payload,
                        "error": command.last_error, "retryable": command.retryable})
                try:
                    command.refresh_from_db()
                    timing_logger.info("gateway_command_timing %s", json.dumps(command_timing(command), separators=(",", ":")))
                except Exception:  # noqa: BLE001
                    pass
            else:
                adapter.wait(0.2)
            publish_adapter_events(adapter)
        except DatabaseError:
            raise
        except Exception as exc:  # noqa: BLE001
            from broker.finflock.kite_client import KiteTokenError
            from broker.finflock_adapter import WaitingForLogin
            if isinstance(exc, KiteTokenError):
                # Kite revoked the token mid-session: drop it and wait for a new login.
                credential = getattr(adapter, "credential", None)
                if credential is not None and hasattr(adapter, "_expire_rejected_token"):
                    adapter._expire_rejected_token(credential)
                adapter.disconnect()
            waiting = isinstance(exc, (WaitingForLogin, KiteTokenError))
            if not waiting and adapter.is_connected():
                # A failed step (one REST call, one bad row) is not a lost connection: reporting it as
                # one would make the Backend fail over every live subscription.
                logger.exception("FinFlock broker step failed while connected")
                time.sleep(1)
                return
            if not waiting:
                logger.warning("FinFlock broker loop error: %s", type(exc).__name__)
            self._mark_disconnected(exc, waiting=waiting)
            # Poll quickly for a new login; back off on real failures.
            time.sleep(1 if waiting else min(self.backoff, 30))
            if not waiting:
                self.backoff = min(self.backoff * 2, 30)
