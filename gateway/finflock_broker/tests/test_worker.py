from datetime import timedelta

import pytest
from django.utils import timezone

from broker.finflock_adapter import WaitingForLogin
from gateway_service.management.commands import broker_worker
from gateway_service.models import (
    GatewayCommand, GatewayCommandAttempt, GatewayEvent, GatewayOrderReference, GatewaySession,
)
from gateway_service.services import enqueue, recover_expired_commands

from .test_kite_adapter import Cred, connected, kite  # noqa: F401 -- fixtures
from django.test import override_settings
from django.utils import timezone as TZ
from gateway_service.services import compact_gateway_operational_records

pytestmark = pytest.mark.django_db


class FakeAdapter:
    def __init__(self):
        self.credential = None
        self.connected = False
        self.placed = []
        self.changed = False

    def is_connected(self):
        return self.connected

    def token_changed(self):
        return self.changed

    def connect(self):
        if self.credential is None:
            raise WaitingForLogin("Kite login required")
        self.connected = True

    def disconnect(self):
        self.connected = False

    def refresh_state(self):
        return {"accounts": [{"account_id": "FFP-AB1234"}], "account_summary": [], "positions": [],
                "open_orders": [], "completed_orders": [], "executions": [], "reconciled": True}

    def pump(self):
        return False

    def drain_market_events(self):
        return []

    def drain_order_events(self):
        return []

    def place_order(self, payload):
        self.placed.append(payload)
        return {"internal_id": payload["internal_id"], "broker_order_id": "100000000001",
                "permanent_id": "100000000001", "status": "Submitted"}

    def wait(self, seconds):
        pass


@pytest.fixture
def loop(monkeypatch):
    monkeypatch.setattr(broker_worker.time, "sleep", lambda s: None)
    GatewaySession.objects.create(pk=1, state="CONNECTING", mode="paper")
    return broker_worker.WorkerLoop(FakeAdapter(), "test-owner")


def test_waiting_for_login_then_connected(loop):
    loop.step()
    session = GatewaySession.objects.get(pk=1)
    assert session.state == "WAITING_FOR_LOGIN" and not session.reconciled
    assert not GatewayEvent.objects.filter(event_type="session.disconnected").exists()
    loop.adapter.credential = Cred(version=3)
    loop.step()
    session.refresh_from_db()
    assert session.state == "CONNECTED" and session.reconciled and session.token_version == 3
    types = set(GatewayEvent.objects.values_list("event_type", flat=True))
    assert {"session.connected", "snapshot.accounts", "snapshot.positions_all", "snapshot.positions"} <= types


def test_token_replacement_reconnects_with_new_generation(loop):
    loop.adapter.credential = Cred(version=1)
    loop.step()
    generation = GatewaySession.objects.get(pk=1).connection_generation
    loop.adapter.changed = True
    loop.adapter.credential = Cred(version=2)
    loop.step()
    loop.adapter.changed = False
    session = GatewaySession.objects.get(pk=1)
    assert session.connection_generation != generation and session.token_version == 2
    assert GatewayEvent.objects.filter(event_type="session.disconnected").count() == 1


def test_order_command_is_processed_once(loop):
    loop.adapter.credential = Cred()
    loop.step()
    payload = {"internal_id": "o-1", "account": "FFP-AB1234", "conid": 1, "side": "BUY", "quantity": "75"}
    command = enqueue("PLACE_ORDER", payload, "session:x:o-1")
    assert enqueue("PLACE_ORDER", payload, "session:x:o-1").pk == command.pk
    loop.step()
    loop.step()
    command.refresh_from_db()
    assert command.status == "COMPLETED" and len(loop.adapter.placed) == 1
    assert GatewayOrderReference.objects.get(internal_id="o-1").broker_order_id == "100000000001"
    assert GatewayEvent.objects.filter(event_type="command.place_order.completed").count() == 1


def test_expired_submission_recovers_from_reference_without_resubmitting(loop):
    payload = {"internal_id": "o-2", "account": "FFP-AB1234", "conid": 1, "side": "BUY", "quantity": "75"}
    command = enqueue("PLACE_ORDER", payload, "session:x:o-2")
    command.status, command.attempt_count = "PROCESSING", 1
    command.lease_expires_at = timezone.now() - timedelta(seconds=1)
    command.save()
    GatewayCommandAttempt.objects.create(command=command, attempt_number=1, claimed_by="dead", submission_state="SUBMITTING")
    GatewayOrderReference.objects.create(internal_id="o-2", broker_order_id="100000000009", permanent_id="100000000009",
                                         last_status="Submitted")
    assert recover_expired_commands(loop.adapter) == 1
    command.refresh_from_db()
    assert command.status == "COMPLETED" and command.result["broker_order_id"] == "100000000009"
    assert loop.adapter.placed == []


def test_failed_place_becomes_command_failed_event(connected, monkeypatch):  # noqa: F811
    monkeypatch.setattr(broker_worker.time, "sleep", lambda s: None)
    GatewaySession.objects.create(pk=1, state="CONNECTED", mode="paper")
    worker = broker_worker.WorkerLoop(connected, "test-owner")
    worker.was_connected = True
    command = enqueue("PLACE_ORDER", {"internal_id": "o-3", "account": "FFP-AB1234", "conid": 42, "side": "BUY",
                                      "quantity": "1"}, "session:x:o-3")
    worker.step()
    command.refresh_from_db()
    assert command.status == "FAILED" and not command.retryable
    assert GatewayEvent.objects.filter(event_type="command.failed").exists()


def test_revoked_token_mid_session_waits_for_login(loop):
    from broker.finflock.kite_client import KiteTokenError
    loop.adapter.credential = Cred()
    loop.step()

    def revoked():
        raise KiteTokenError("Token is invalid or has expired.")
    loop.adapter.pump = revoked
    loop.step()
    assert not loop.adapter.connected
    assert GatewaySession.objects.get(pk=1).state == "WAITING_FOR_LOGIN"
    assert GatewayEvent.objects.filter(event_type="session.disconnected").count() == 1


def test_transient_error_while_connected_is_not_a_disconnect(loop):
    loop.adapter.credential = Cred()
    loop.step()

    def flaky():
        raise RuntimeError("one REST call failed")
    loop.adapter.pump = flaky
    loop.step()
    assert loop.adapter.connected and GatewaySession.objects.get(pk=1).state == "CONNECTED"
    assert not GatewayEvent.objects.filter(event_type="session.disconnected").exists()


@override_settings(GATEWAY_SNAPSHOT_RETENTION_HOURS=6,GATEWAY_EVENT_RETENTION_DAYS=7,GATEWAY_COMPACTION_BATCH_SIZE=100)
def test_gateway_compaction_drops_old_snapshots_but_keeps_newest_and_unacknowledged():
    now=TZ.now()
    def make(key,event_type,age,acknowledged=True):
        item=GatewayEvent.objects.create(event_key=key,event_type=event_type,acknowledged=acknowledged)
        GatewayEvent.objects.filter(pk=item.pk).update(created_at=now-age); return item.pk
    stale=make("pos-1","snapshot.positions_all",timedelta(hours=30))
    newest=make("pos-2","snapshot.positions_all",timedelta(hours=20))
    fresh=make("acct-1","snapshot.accounts",timedelta(hours=1))
    newer_acct=make("acct-2","snapshot.accounts",timedelta(minutes=1))
    unacked=make("orders-1","snapshot.open_orders",timedelta(hours=30),acknowledged=False)
    newer_orders=make("orders-2","snapshot.open_orders",timedelta(minutes=1))
    command=make("cmd-1","command.option_quotes.completed",timedelta(days=2))
    deleted=compact_gateway_operational_records(now=now)
    left=set(GatewayEvent.objects.values_list("pk",flat=True))
    assert stale not in left and deleted["acknowledged_snapshots"]==1
    assert {newest,fresh,newer_acct,unacked,newer_orders,command} <= left
