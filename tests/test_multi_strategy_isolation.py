"""One strategy's bad input must not stop the other strategies in the portfolio.

Before 2026-11-16 any rejected input rejected the whole portfolio snapshot, so
one strategy's stale target or one leg's missing price blocked every other
strategy's orders, exits included.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.allocation.models import PortfolioTargetCoordination
from apps.instruments.models import Instrument
from apps.market_streams.models import InstrumentMarketState
from apps.oms.models import OrderIntent
from apps.portfolios.models import PortfolioPosition
from apps.rebalancing.coordinator import build_portfolio_target_snapshot, coordinate_portfolio
from apps.rebalancing.services import plan_rebalance
from apps.strategies.models import StrategyAttributedPosition, StrategyRun, StrategyTarget
from tests.test_target_coordination import make_instrument, make_portfolio, make_strategy

pytestmark = pytest.mark.django_db


def _isolation(snapshot):
    return next((item for item in snapshot.rejected_targets if item.get("reason") == "ISOLATED"), None)


def _stale(portfolio, symbol, name):
    instrument = make_instrument(symbol)
    instance, *_ = make_strategy(portfolio, instrument, name,
                                 signal_time=timezone.now() - timedelta(minutes=30))
    return instance, instrument


def test_a_stale_strategy_no_longer_blocks_a_healthy_one():
    portfolio = make_portfolio("iso-stale")
    healthy_instrument = make_instrument("HEALTHY")
    healthy, *_ = make_strategy(portfolio, healthy_instrument, "healthy", weight="0.10")
    stale, stale_instrument = _stale(portfolio, "STALEX", "stale")

    snapshot = build_portfolio_target_snapshot(portfolio)

    assert snapshot.status == "READY", snapshot.rejected_targets
    assert Decimal(snapshot.net_targets[str(healthy_instrument.pk)]) == Decimal("0.10")
    assert str(stale_instrument.pk) not in snapshot.net_targets
    isolation = _isolation(snapshot)
    assert isolation["strategy_instance_ids"] == [stale.pk]
    assert isolation["instrument_ids"] == [stale_instrument.pk]
    assert any(item.get("reason") == "STALE_TARGET" for item in snapshot.rejected_targets)

    run = plan_rebalance(portfolio, "STRATEGY_TARGETS", "iso-stale", target_snapshot=snapshot, automatic=True)
    traded = set(OrderIntent.objects.filter(rebalance=run).values_list("instrument_id", flat=True))
    assert traded == {healthy_instrument.pk}


def test_a_missing_leg_price_holds_back_only_its_owner():
    portfolio = make_portfolio("iso-price")
    good_instrument = make_instrument("GOODLEG")
    make_strategy(portfolio, good_instrument, "good", weight="0.10")
    owner_instrument = make_instrument("OWNERLEG")
    owner, *_ = make_strategy(portfolio, owner_instrument, "owner", weight="0.10")
    dead = Instrument.objects.create(symbol="NIFTY26N2424800CE", exchange="NSE", currency="INR")
    InstrumentMarketState.objects.create(instrument=dead, status="STALE", reference_price=10,
        latest_event_at=timezone.now() - timedelta(days=1), stale_after_seconds=60)
    StrategyAttributedPosition.objects.create(strategy_instance=owner, instrument=dead,
        portfolio=portfolio, quantity=65)
    PortfolioPosition.objects.create(portfolio=portfolio, instrument=dead, quantity=65)

    snapshot = build_portfolio_target_snapshot(portfolio)

    assert snapshot.status == "READY", snapshot.rejected_targets
    assert set(snapshot.net_targets) == {str(good_instrument.pk)}
    isolation = _isolation(snapshot)
    assert isolation["strategy_instance_ids"] == [owner.pk]
    assert set(isolation["instrument_ids"]) == {dead.pk, owner_instrument.pk}


def test_strategies_sharing_a_contract_are_held_back_together():
    portfolio = make_portfolio("iso-shared")
    shared = make_instrument("SHARED")
    stale, *_ = make_strategy(portfolio, shared, "stale-on-shared",
                              signal_time=timezone.now() - timedelta(minutes=30))
    partner, *_ = make_strategy(portfolio, shared, "partner-on-shared", weight="0.10")
    other_instrument = make_instrument("OTHER")
    make_strategy(portfolio, other_instrument, "independent", weight="0.10")

    snapshot = build_portfolio_target_snapshot(portfolio)

    assert snapshot.status == "READY"
    # The partner's quantity on the shared contract never trades alone.
    assert str(shared.pk) not in snapshot.net_targets
    assert set(snapshot.net_targets) == {str(other_instrument.pk)}
    assert _isolation(snapshot)["strategy_instance_ids"] == sorted([stale.pk, partner.pk])


def test_a_flat_strategys_zero_hold_on_the_underlying_links_nobody():
    portfolio = make_portfolio("iso-underlying")
    underlying = make_instrument("NIFTYIDX")
    leg_good, leg_bad = make_instrument("LEGGOOD"), make_instrument("LEGBAD")
    good, good_version, *_ = make_strategy(portfolio, leg_good, "good", weight="0.10")
    bad, *_ = make_strategy(portfolio, leg_bad, "bad", signal_time=timezone.now() - timedelta(minutes=30))
    flat, *_ = make_strategy(portfolio, underlying, "flat", state="FLAT")
    StrategyTarget.objects.filter(strategy_instance=flat).delete()
    # Every strategy's own instrument is the shared underlying, as for NIFTY options.
    type(good).objects.filter(pk__in=[good.pk, bad.pk]).update(instrument=underlying)

    snapshot = build_portfolio_target_snapshot(portfolio)

    assert snapshot.status == "READY", snapshot.rejected_targets
    assert str(leg_good.pk) in snapshot.net_targets
    assert _isolation(snapshot)["strategy_instance_ids"] == [bad.pk]


def test_when_every_strategy_is_affected_the_snapshot_is_rejected_as_before():
    portfolio = make_portfolio("iso-all")
    _stale(portfolio, "ALL1", "stale-1")
    _stale(portfolio, "ALL2", "stale-2")

    snapshot = build_portfolio_target_snapshot(portfolio)

    assert snapshot.status == "REJECTED"
    assert _isolation(snapshot) is None


@override_settings(PORTFOLIO_TARGET_STRATEGY_ISOLATION=False)
def test_isolation_can_be_switched_off():
    portfolio = make_portfolio("iso-off")
    make_strategy(portfolio, make_instrument("OFF1"), "healthy", weight="0.10")
    _stale(portfolio, "OFF2", "stale")

    assert build_portfolio_target_snapshot(portfolio).status == "REJECTED"


def test_coordination_reports_who_was_held_back():
    portfolio = make_portfolio("iso-report")
    make_strategy(portfolio, make_instrument("REP1"), "healthy", weight="0.10")
    stale, _ = _stale(portfolio, "REP2", "stale")
    PortfolioTargetCoordination.objects.create(portfolio=portfolio, needs_coordination=True)

    coordinate_portfolio(portfolio.pk)

    coordination = PortfolioTargetCoordination.objects.get(portfolio=portfolio)
    assert coordination.status != "ERROR"
    assert f"[{stale.pk}]" in coordination.last_error
