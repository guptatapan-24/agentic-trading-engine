"""Option entries at the day boundary (OVERNIGHT_FIX_PLAN O1, O2)."""

import pytest
from datetime import datetime, timezone as tz

from apps.strategies.option_execution import _entry_window_open

pytestmark = pytest.mark.django_db

PARAMS = {"rps_market_open_time": "09:15", "rps_market_timezone": "Asia/Kolkata", "rps_entry_delay_minutes": 15}


def test_daily_bar_ending_at_utc_midnight_passes_the_entry_window():
    # A daily bar's window_end is 00:00 UTC = 05:30 IST the next day; the delay is for intraday bars only.
    assert _entry_window_open(PARAMS, datetime(2026, 12, 22, 0, 0, tzinfo=tz.utc), intraday=False) is True


def test_intraday_bar_before_the_delay_is_closed():
    # 09:20 IST = 03:50 UTC, delay ends 09:30
    assert _entry_window_open(PARAMS, datetime(2026, 12, 22, 3, 50, tzinfo=tz.utc), intraday=True) is False


def test_intraday_bar_after_the_delay_is_open():
    # 09:35 IST = 04:05 UTC
    assert _entry_window_open(PARAMS, datetime(2026, 12, 22, 4, 5, tzinfo=tz.utc), intraday=True) is True


# ----------------------------------------------------------------------------- O2
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.instruments.models import Instrument
from apps.market_streams.models import InstrumentMarketState, StrategyEvaluationJob
from apps.strategies.evaluation_jobs import (
    option_entry_wait_expired,
    process_strategy_evaluation_jobs,
    recover_stuck_strategy_evaluation_jobs,
    resume_option_quote_evaluation_jobs,
)
from tests.test_strategy_evaluation_jobs import instrument, portfolio, schedule_fixed_job  # noqa: F401

IST_OFFSET = timedelta(hours=5, minutes=30)


def ist(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=tz.utc) - IST_OFFSET


def test_intraday_job_expires_at_the_close():
    start, end = ist(2026, 12, 21, 15, 10), ist(2026, 12, 21, 15, 15)
    assert option_entry_wait_expired("5m", start, end, ist(2026, 12, 22, 9, 16)) is True
    assert option_entry_wait_expired("5m", start, end, ist(2026, 12, 21, 15, 31)) is True
    assert option_entry_wait_expired("5m", start, end, ist(2026, 12, 21, 15, 20)) is False


def test_intraday_job_expires_after_the_maximum_bars():
    start, end = ist(2026, 12, 22, 10, 0), ist(2026, 12, 22, 10, 5)
    assert option_entry_wait_expired("5m", start, end, ist(2026, 12, 22, 10, 10)) is False  # 1 bar
    assert option_entry_wait_expired("5m", start, end, ist(2026, 12, 22, 10, 16)) is True   # 3 bars


def test_daily_job_runs_the_next_trading_day_and_expires_the_one_after():
    start, end = datetime(2026, 12, 21, 0, 0, tzinfo=tz.utc), datetime(2026, 12, 22, 0, 0, tzinfo=tz.utc)
    assert option_entry_wait_expired("1d", start, end, ist(2026, 12, 22, 10, 0)) is False
    assert option_entry_wait_expired("1d", start, end, ist(2026, 12, 22, 15, 31)) is True
    assert option_entry_wait_expired("1d", start, end, ist(2026, 12, 23, 10, 0)) is True


def test_daily_job_skips_the_holiday_and_the_weekend():
    # Thu 24 Dec bar; 25 Dec is a holiday, 26-27 the weekend, so the next trading day is Mon 28 Dec.
    start, end = datetime(2026, 12, 24, 0, 0, tzinfo=tz.utc), datetime(2026, 12, 25, 0, 0, tzinfo=tz.utc)
    with override_settings(NSE_TRADING_HOLIDAYS="2026-12-25"):
        assert option_entry_wait_expired("1d", start, end, ist(2026, 12, 28, 10, 0)) is False
        assert option_entry_wait_expired("1d", start, end, ist(2026, 12, 28, 15, 31)) is True


def _waiting_job(portfolio, instrument, *, window_end, lock=True):
    instance, _, job = schedule_fixed_job(portfolio, instrument)
    bar = job.bar
    bar.window_start = window_end - timedelta(minutes=5)
    bar.window_end = window_end
    bar.save(update_fields=["window_start", "window_end"])
    legs = [{"instrument_id": instrument.pk}]
    if lock:
        instance.state_data = {"selection_snapshot_id": 7, "legs": legs, "keep": 1}
        instance.save(update_fields=["state_data"])
    StrategyEvaluationJob.objects.filter(pk=job.pk).update(
        status="WAITING_FOR_INPUT", error_code="MISSING_INPUT",
        error_details={"input_kind": "OPTION_QUOTES", "selection_snapshot_id": 7, "instrument_ids": [instrument.pk]},
    )
    InstrumentMarketState.objects.create(
        instrument=instrument, status="FRESH", reference_price=100,
        latest_event_at=timezone.now(), stale_after_seconds=300,
        reference_price_provider="IBKR", reference_price_source="ibkr_realtime", market_data_type="LIVE",
    )
    return instance, job


def test_job_waiting_from_the_previous_session_is_not_resumed_and_its_lock_is_cleared(portfolio, instrument):
    instance, job = _waiting_job(portfolio, instrument, window_end=ist(2026, 12, 21, 15, 15))
    assert resume_option_quote_evaluation_jobs(instrument.pk, now=ist(2026, 12, 22, 9, 16)) == 0
    job.refresh_from_db()
    instance.refresh_from_db()
    assert job.status == "FAILED" and job.error_code == "STALE_INPUT"
    assert job.error_details["reason"] == "OPTION_ENTRY_WAIT_EXPIRED"
    assert "selection_snapshot_id" not in instance.state_data and "legs" not in instance.state_data
    assert instance.state_data["keep"] == 1
    assert instance.state != "ERROR"


def test_waiting_job_is_resumed_inside_the_wait_limit(portfolio, instrument):
    _, job = _waiting_job(portfolio, instrument, window_end=ist(2026, 12, 22, 10, 0))
    assert resume_option_quote_evaluation_jobs(instrument.pk, now=ist(2026, 12, 22, 10, 5)) == 1
    job.refresh_from_db()
    assert job.status == "PENDING"


def test_sweep_expires_a_waiting_job_no_quote_touched(portfolio, instrument):
    instance, job = _waiting_job(portfolio, instrument, window_end=ist(2026, 12, 22, 15, 10))
    recover_stuck_strategy_evaluation_jobs(now=ist(2026, 12, 22, 15, 31))
    job.refresh_from_db()
    instance.refresh_from_db()
    assert job.status == "FAILED" and job.error_details["reason"] == "OPTION_ENTRY_WAIT_EXPIRED"
    assert "legs" not in instance.state_data


def test_lock_is_kept_when_an_order_already_exists_for_the_selection(portfolio, instrument):
    from apps.oms.models import OrderIntent  # noqa: F401
    instance, job = _waiting_job(portfolio, instrument, window_end=ist(2026, 12, 21, 15, 15))
    from apps.strategies import evaluation_jobs
    orig = evaluation_jobs._entry_order_exists
    evaluation_jobs._entry_order_exists = lambda *a, **k: True
    try:
        resume_option_quote_evaluation_jobs(instrument.pk, now=ist(2026, 12, 22, 9, 16))
    finally:
        evaluation_jobs._entry_order_exists = orig
    instance.refresh_from_db()
    assert instance.state_data.get("legs")


def test_a_held_instance_is_never_expired(portfolio, instrument):
    from decimal import Decimal
    from apps.strategies.models import StrategyAttributedPosition
    instance, job = _waiting_job(portfolio, instrument, window_end=ist(2026, 12, 21, 15, 15))
    StrategyAttributedPosition.objects.create(
        strategy_instance=instance, portfolio=instance.portfolio, instrument=instrument, quantity=Decimal(50),
    )
    assert resume_option_quote_evaluation_jobs(instrument.pk, now=ist(2026, 12, 22, 9, 16)) == 1


def test_coordinator_rejects_a_locked_entry_target_from_the_previous_session_and_keeps_exits():
    from apps.rebalancing.coordinator import entry_target_is_from_expired_wait
    now = ist(2026, 12, 22, 9, 16)
    run_time = ist(2026, 12, 21, 15, 15)
    entry = SimpleNamespace(metadata={"lifecycle_locked": True}, timeframe="5m", bar_window=(run_time - timedelta(minutes=5), run_time))
    exit_ = SimpleNamespace(metadata={"lifecycle_locked": True, "exit": True}, timeframe="5m", bar_window=entry.bar_window)
    assert entry_target_is_from_expired_wait(entry.metadata, "5m", *entry.bar_window, now) is True
    assert entry_target_is_from_expired_wait(exit_.metadata, "5m", *exit_.bar_window, now) is False
