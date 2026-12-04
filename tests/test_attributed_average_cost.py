"""Attributed average cost for long and short legs (the exit gate reads a short leg's sale price from it)."""
from decimal import Decimal

import pytest

from apps.oms.services import apply_attributed_quantity
from tests.test_target_coordination import make_instrument, make_portfolio, make_strategy

pytestmark = pytest.mark.django_db


def _setup():
    portfolio = make_portfolio("AvgCost")
    instrument = make_instrument("LEG")
    instance = make_strategy(portfolio, instrument, "avg-cost")[0]
    return instance, portfolio, instrument


def _apply(ctx, qty, price):
    instance, portfolio, instrument = ctx
    return apply_attributed_quantity(instance, portfolio, instrument, Decimal(qty), Decimal(price))


def test_opening_a_short_records_its_sale_price():
    ctx = _setup()
    position = _apply(ctx, "-65", "145.35")
    assert position.quantity == Decimal("-65")
    assert position.average_cost == Decimal("145.35")


def test_adding_to_a_short_weights_the_sale_prices():
    ctx = _setup()
    _apply(ctx, "-10", "100")
    position = _apply(ctx, "-30", "120")
    assert position.average_cost == Decimal("115")


def test_reducing_a_short_keeps_its_cost_and_closing_resets_it():
    ctx = _setup()
    _apply(ctx, "-20", "100")
    assert _apply(ctx, "5", "80").average_cost == Decimal("100")
    assert _apply(ctx, "15", "70").average_cost == Decimal("0")


def test_long_positions_unchanged():
    ctx = _setup()
    _apply(ctx, "10", "100")
    assert _apply(ctx, "10", "120").average_cost == Decimal("110")
    assert _apply(ctx, "-5", "130").average_cost == Decimal("110")


def test_crossing_zero_restarts_cost_at_the_fill_price():
    ctx = _setup()
    _apply(ctx, "10", "100")
    position = _apply(ctx, "-15", "90")
    assert position.quantity == Decimal("-5")
    assert position.average_cost == Decimal("90")
