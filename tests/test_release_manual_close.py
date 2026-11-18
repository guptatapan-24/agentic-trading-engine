"""release_manual_close (18 Nov 2026): a condor closed by hand in IBKR left its strategy holding 4 x 65 attributed
legs in FLATTEN_REQUESTED, undeletable. The command zeroes them without sending anything to the broker."""
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.audit.models import AuditEvent
from apps.execution.models import BrokerCommand
from apps.oms.models import Order, OrderIntent
from apps.rebalancing.coordinator import build_portfolio_target_snapshot
from apps.rebalancing.services import plan_rebalance
from apps.strategies.deletion import delete_strategy_instance
from apps.strategies.framework import flatten_instance
from apps.strategies.models import StrategyAttributedPosition, StrategyInstance
from tests.test_multi_strategy_fixes import _held_condor

pytestmark = pytest.mark.django_db


def _flatten_requested_and_disabled():
    portfolio, instance, legs = _held_condor()
    flatten_instance(instance)
    StrategyInstance.objects.filter(pk=instance.pk).update(enabled=False)
    instance.refresh_from_db()
    assert instance.state == "FLATTEN_REQUESTED"
    return portfolio, instance, legs


def _run(*args):
    out = StringIO()
    call_command("release_manual_close", *args, stdout=out)
    return out.getvalue()


def test_the_manually_closed_condor_is_released_without_any_order_and_can_then_be_deleted():
    _, instance, _ = _flatten_requested_and_disabled()
    orders, commands = Order.objects.count(), BrokerCommand.objects.count()

    output = _run("--instance-id", str(instance.pk), "--confirm-broker-flat", "--note", "closed by hand in IBKR")

    assert not StrategyAttributedPosition.objects.filter(strategy_instance=instance).exclude(quantity=0).exists()
    instance.refresh_from_db()
    assert instance.state == "DISABLED" and not instance.enabled
    assert instance.state_data["legs"] == [] and instance.state_data["manual_close"]["note"] == "closed by hand in IBKR"
    assert len(instance.state_data["manual_close"]["positions"]) == 4
    assert Order.objects.count() == orders and BrokerCommand.objects.count() == commands  # nothing sent
    event = AuditEvent.objects.get(event_type="strategy.manual_close.released", aggregate_id=str(instance.pk))
    assert {row["quantity"] for row in event.data["positions"]} == {"-1.00000000", "1.00000000"}
    assert "No order was sent" in output and "Nothing blocks delete now." in output
    assert delete_strategy_instance(instance.pk, instance.name)["id"] == instance.pk


def test_unsent_flatten_intents_are_cancelled_so_nothing_can_send_them_later():
    portfolio, instance, _ = _held_condor()
    flatten_instance(instance)
    snapshot = build_portfolio_target_snapshot(portfolio)
    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "flatten-condor", target_snapshot=snapshot, automatic=True)
    StrategyInstance.objects.filter(pk=instance.pk).update(enabled=False)
    pending = OrderIntent.objects.filter(rebalance=run, eligible=True, order__isnull=True)
    assert pending.exists()

    _run("--instance-id", str(instance.pk), "--confirm-broker-flat")

    assert set(OrderIntent.objects.filter(pk__in=[i.pk for i in pending]).values_list("operation_status", flat=True)) == {"USER_CANCELLED"}


def test_dry_run_changes_nothing():
    _, instance, _ = _flatten_requested_and_disabled()
    output = _run("--instance-id", str(instance.pk), "--dry-run")
    assert "nothing changed" in output
    assert StrategyAttributedPosition.objects.filter(strategy_instance=instance).exclude(quantity=0).count() == 4
    instance.refresh_from_db()
    assert instance.state == "FLATTEN_REQUESTED"
    assert not AuditEvent.objects.filter(event_type="strategy.manual_close.released").exists()


def test_refuses_an_enabled_strategy_and_a_run_without_the_broker_confirmation():
    _, instance, _ = _flatten_requested_and_disabled()
    with pytest.raises(CommandError, match="--confirm-broker-flat"):
        _run("--instance-id", str(instance.pk))
    StrategyInstance.objects.filter(pk=instance.pk).update(enabled=True)
    with pytest.raises(CommandError, match="enabled"):
        _run("--instance-id", str(instance.pk), "--confirm-broker-flat")
    assert StrategyAttributedPosition.objects.filter(strategy_instance=instance).exclude(quantity=0).count() == 4


# ---- the one-time deploy step (no terminal on the hosted backend) ---------------------------------------------
def _migration(monkeypatch, instance, legs):
    import importlib

    module = importlib.import_module("apps.strategies.migrations.0016_release_manual_close_iron_condor_test")
    monkeypatch.setattr(module, "INSTANCE_ID", instance.pk)
    monkeypatch.setattr(module, "NAME", instance.name)
    monkeypatch.setattr(module, "EXPECTED_LEGS", {leg.symbol: int(qty) for leg, qty in legs})
    return module


def _held_legs(instance):
    return [(row.instrument, row.quantity) for row in
            StrategyAttributedPosition.objects.filter(strategy_instance=instance).exclude(quantity=0).select_related("instrument")]


def test_the_deploy_step_releases_only_the_exact_18_nov_case(monkeypatch):
    from django.apps import apps as django_apps

    _, instance, _ = _flatten_requested_and_disabled()
    legs = _held_legs(instance)
    module = _migration(monkeypatch, instance, legs)

    monkeypatch.setattr(module, "EXPECTED_LEGS", {**module.EXPECTED_LEGS, "OTHER": 1})  # legs differ: no-op
    module.release(django_apps, None)
    assert len(_held_legs(instance)) == 4

    module = _migration(monkeypatch, instance, legs)
    StrategyInstance.objects.filter(pk=instance.pk).update(enabled=True)  # enabled: no-op
    module.release(django_apps, None)
    assert len(_held_legs(instance)) == 4

    StrategyInstance.objects.filter(pk=instance.pk).update(enabled=False)
    module.release(django_apps, None)  # exact match: released, nothing sent
    assert _held_legs(instance) == []
    instance.refresh_from_db()
    assert instance.state == "DISABLED" and "18 Nov" in instance.state_data["manual_close"]["note"]
    module.release(django_apps, None)  # a second run is harmless
    assert AuditEvent.objects.filter(event_type="strategy.manual_close.released").count() == 1


def test_the_deploy_step_is_a_no_op_on_a_database_without_that_strategy():
    import importlib

    from django.apps import apps as django_apps

    module = importlib.import_module("apps.strategies.migrations.0016_release_manual_close_iron_condor_test")
    module.release(django_apps, None)  # id 14 / name not present: nothing happens, nothing raises
    assert not AuditEvent.objects.filter(event_type="strategy.manual_close.released").exists()
