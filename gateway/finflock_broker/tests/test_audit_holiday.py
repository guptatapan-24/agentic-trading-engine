"""Regression tests: nothing trades, squares off or cancels on an NSE holiday (audit B1)."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from broker.finflock import market_calendar as cal
from broker.finflock.market import quote_from_rest
from broker.finflock.quotes import Quote
from gateway_service.models import PaperFill, PaperOrder

from .conftest import INFY, NIFTY_CE, order

pytestmark = pytest.mark.django_db

HOLIDAY = date(2026, 12, 25)
HOLIDAY_OPEN = datetime(2026, 12, 25, 4, 30, tzinfo=timezone.utc)  # 10:00 IST


def test_holiday_in_the_list_is_not_a_market_day():
    assert not cal.is_market_open(HOLIDAY_OPEN, frozenset({HOLIDAY}))
    assert cal.is_market_open(HOLIDAY_OPEN, frozenset())


def test_quote_age_uses_exchange_time_not_arrival_time():
    now = HOLIDAY_OPEN
    quote = quote_from_rest(1, {"last_price": 1500.1, "timestamp": "2026-12-24 15:29:59"}, received_at=now)
    assert quote.age_seconds(now) > 3600


def test_quote_without_exchange_time_still_ages_from_arrival():
    now = HOLIDAY_OPEN
    quote = Quote(token=1, last_price=D("10"), received_at=now - timedelta(seconds=4))
    assert quote.age_seconds(now) == 4


def test_old_exchange_time_quote_does_not_fill_a_market_order(make_executor, market, clock):
    clock.now = HOLIDAY_OPEN
    ex = make_executor()
    quote = market.set_quote(INFY, 1500, bids=[(1499.95, 500)], asks=[(1500, 500)])
    quote.exchange_time = HOLIDAY_OPEN - timedelta(hours=19)
    market.quotes[INFY.token] = quote
    with pytest.raises(Exception) as err:
        ex.place(order(INFY, "BUY", 10))
    assert "FFP_STALE_QUOTE" in str(err.value) or getattr(err.value, "code", "") == "FFP_STALE_QUOTE"
    assert PaperFill.objects.count() == 0


def test_holiday_runs_no_square_off_and_no_day_cancel(make_executor, market, clock):
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499.95, 500)], asks=[(1500, 500)])
    ex.place(order(INFY, "BUY", 10, "LMT", limit=1400))
    ex2 = make_executor(holidays=frozenset({HOLIDAY}))
    clock.now = datetime(2026, 12, 25, 10, 5, tzinfo=timezone.utc)  # 15:35 IST, after the close
    ex2.periodic(clock.now)
    assert PaperOrder.objects.filter(status__in=["Submitted", "PreSubmitted"]).count() == 1
