"""errorfixx.md F8: one-time clean-up after the paper broker account was reset."""
from datetime import timedelta
from decimal import Decimal as D
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from apps.allocation.models import StrategySettlement
from apps.broker_gateway.models import BrokerPositionSnapshot
from apps.oms.models import Order, OrderIntent
from apps.portfolios.models import PortfolioPosition
from apps.strategies.models import StrategyAttributedPosition
from apps.strategies.reporting import attributed_fills
from tests.test_strategy_reporting import _auto_selector, _option, _portfolio, _underlying

pytestmark = pytest.mark.django_db


def _setup(*, enabled=False, fresh=True):
    portfolio, underlying = _portfolio(), _underlying()
    put, call = _option(underlying, 25900, "P", 1), _option(underlying, 26150, "C", 2)
    strategy = _auto_selector(portfolio, underlying, name="TEST")
    strategy.enabled = enabled
    strategy.save(update_fields=["enabled"])
    StrategyAttributedPosition.objects.create(strategy_instance=strategy, portfolio=portfolio, instrument=put,
                                              quantity=65, average_cost=D("111.20"))
    StrategyAttributedPosition.objects.create(strategy_instance=strategy, portfolio=portfolio, instrument=call,
                                              quantity=-65, average_cost=D("183.50"))
    PortfolioPosition.objects.create(portfolio=portfolio, instrument=call, quantity=-65)   # still at the broker
    intent = OrderIntent.objects.create(portfolio=portfolio, instrument=put, side="BUY", quantity=65,
                                        reference_price=277, eligible=True, idempotency_key="stuck")
    order = Order.objects.create(intent=intent, internal_id="ee3db0cb", status="CANCEL_PENDING", quantity=65)
    BrokerPositionSnapshot.objects.create(
        broker_account=portfolio.account, snapshot_key="fresh", complete=True, status="COMPLETED", positions=[],
        completed_at=timezone.now() - (timedelta(minutes=1) if fresh else timedelta(hours=3)))
    return portfolio, strategy, put, call, order


def test_dry_run_writes_nothing():
    portfolio, strategy, put, call, order = _setup()
    out = StringIO()
    call_command("void_stale_strategy_positions", portfolio=portfolio.pk, stdout=out)
    assert "Dry run" in out.getvalue() and "void" in out.getvalue()
    assert not StrategySettlement.objects.exists()
    order.refresh_from_db(); assert order.status == "CANCEL_PENDING"


def test_apply_voids_only_what_the_broker_lost_at_cost_and_closes_stuck_orders():
    portfolio, strategy, put, call, order = _setup()
    call_command("void_stale_strategy_positions", portfolio=portfolio.pk, apply=True, measured_from="2026-12-12",
                 stdout=StringIO())
    held = {row.instrument_id: row.quantity for row in StrategyAttributedPosition.objects.filter(strategy_instance=strategy)}
    assert held == {put.pk: 0, call.pk: -65}                  # the call the broker still holds is untouched
    settlement = StrategySettlement.objects.get()
    assert (settlement.reason, settlement.quantity, settlement.price) == ("VOIDED", D("-65"), D("111.20"))
    voided = [e for e in attributed_fills(strategy) if e.get("settlement") == "VOIDED"]
    assert len(voided) == 1 and voided[0]["price"] == D("111.20")          # closed at cost: no invented P&L
    order.refresh_from_db(); assert order.status == "CANCELLED"
    from apps.scorecard.instances import get_settings
    assert get_settings()["measured_from"] == {f"legacy:{strategy.pk}": "2026-12-12"}
    # Running it again changes nothing.
    call_command("void_stale_strategy_positions", portfolio=portfolio.pk, apply=True, measured_from="2026-12-12",
                 stdout=StringIO())
    assert StrategySettlement.objects.count() == 1


@pytest.mark.parametrize("kwargs, message", [({"enabled": True}, "Pause every strategy"),
                                             ({"fresh": False}, "not fresh")])
def test_refuses_while_strategies_run_or_broker_positions_are_old(kwargs, message):
    portfolio, *_ = _setup(**kwargs)
    with pytest.raises(CommandError, match=message):
        call_command("void_stale_strategy_positions", portfolio=portfolio.pk, apply=True, stdout=StringIO())


def test_button_api_previews_then_applies_only_the_confirmed_plan(client):
    portfolio, strategy, put, call, order = _setup()
    url = f"/api/v1/portfolios/{portfolio.pk}/books-cleanup"          # the frontend sends it without the slash
    plan = client.get(url).json()["data"]
    assert plan["can_apply"] and [row["symbol"] for row in plan["positions"]] == [put.symbol]
    assert [row["internal_id"] for row in plan["orders"]] == ["ee3db0cb"]
    assert not StrategySettlement.objects.exists()                      # the preview writes nothing
    assert client.post(url, {}, content_type="application/json").status_code == 400        # no confirmation
    stale = client.post(url, {"fingerprint": "not-the-preview"}, content_type="application/json")
    assert stale.status_code == 409 and not StrategySettlement.objects.exists()
    done = client.post(url, {"fingerprint": plan["fingerprint"]}, content_type="application/json").json()["data"]
    assert (done["voided_positions"], done["closed_orders"]) == (1, 1)
    after = client.get(url).json()["data"]
    assert after["positions"] == [] and after["orders"] == [] and not after["can_apply"]


def test_button_api_refuses_while_a_strategy_is_on(client):
    portfolio, *_ = _setup(enabled=True)
    url = f"/api/v1/portfolios/{portfolio.pk}/books-cleanup/"
    plan = client.get(url).json()["data"]
    assert not plan["can_apply"] and "Pause every strategy" in plan["blockers"][0]
    result = client.post(url, {"fingerprint": plan["fingerprint"]}, content_type="application/json")
    assert result.status_code == 409 and not StrategySettlement.objects.exists()
