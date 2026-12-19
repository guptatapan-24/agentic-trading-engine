"""Two additive read fields (ATR band plan, phase 8 follow-up).

`position_tag` on a strategy instance: what an option structure is, derived from the stored selection. The instance
state stays `LONG` (it is the state the engine evaluates by, see `test_option_position_state.py`); the screen's header
reads this instead. `prior_close_source` on a ledger row: where the band's centre came from (the daily bar or NSE's
official close).
"""

import pytest

from apps.strategies.models import SessionBand
from tests.test_session_band import _held_condor_with_two_bands
from tests.test_strategy_reporting import _auto_selector, _portfolio, _underlying

pytestmark = pytest.mark.django_db
CONDOR = {"kind": "MULTI_LEG", "structure": "IRON_CONDOR", "label": "Iron Condor", "legs": 4}


def test_a_held_condor_has_a_position_tag_and_keeps_its_state(client):
    _, _, instance, _, _, _ = _held_condor_with_two_bands()
    data = client.get(f"/api/v1/strategy-instances/{instance.pk}/").json()["data"]
    assert data["position_tag"] == CONDOR
    assert data["state"] == instance.state           # the engine's state is untouched


def test_the_list_rows_carry_the_tag_too(client):
    _, _, instance, _, _, _ = _held_condor_with_two_bands()
    rows = client.get("/api/v1/strategy-instances/").json()["data"]
    assert next(row for row in rows if row["id"] == instance.pk)["position_tag"] == CONDOR


def test_a_flat_option_strategy_has_no_tag(client):
    instance = _auto_selector(_portfolio(), _underlying())
    assert client.get(f"/api/v1/strategy-instances/{instance.pk}/").json()["data"]["position_tag"] is None


def test_the_tag_goes_when_the_structure_is_closed_and_state_is_reset(client):
    _, _, instance, _, _, _ = _held_condor_with_two_bands()
    instance.state_data = {"entered_expiries": ["2026-09-24"]}      # what an exit leaves behind
    instance.save(update_fields=["state_data", "updated_at"])
    assert client.get(f"/api/v1/strategy-instances/{instance.pk}/").json()["data"]["position_tag"] is None


def test_a_stock_strategy_never_gets_a_tag(client):
    from apps.strategies.framework import create_instance

    from apps.instruments.models import Instrument

    portfolio = _portfolio()
    stock = Instrument.objects.create(symbol="AAPL", asset_class="STK", exchange="SMART", currency="USD",
                                      trading_calendar="XNYS")
    instance, _ = create_instance(
        name="stock", definition_key="SMA_CROSSOVER", portfolio=portfolio, instrument_id=stock.pk, timeframe="1d",
        parameters={"fast_window": 5, "slow_window": 20}, target_configuration={"target_weight": 0.1},
        execution_mode="PAPER", qualify=False,
    )
    instance.state_data = {"selected_strategy": "IRON_CONDOR", "legs": [{}]}   # even with stray keys
    instance.save(update_fields=["state_data", "updated_at"])
    assert client.get(f"/api/v1/strategy-instances/{instance.pk}/").json()["data"]["position_tag"] is None


def test_ledger_rows_say_where_the_band_centre_came_from(client):
    from datetime import datetime, timezone

    from apps.strategies.framework import evaluate_instance

    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    SessionBand.objects.filter(pk=band_b.pk).update(prior_close_source="OFFICIAL_CLOSE")
    evaluate_instance(
        instance,
        bar={"bar_id": "hold-src", "window_end": datetime(2026, 9, 5, 10, 0, tzinfo=timezone.utc).isoformat(),
             "close": "22100", "is_final": True,
             "option_context": {"status": "HOLDING", "reason": "No exit",
                                "live_view": {"basis": "LIVE", "band_id": band_b.band_id}}},
        indicators={}, event_id="hold-src",
    )
    rows = client.get(f"/api/v1/strategy-instances/{instance.pk}/ledger/").json()["data"]
    hold = next(row for row in rows if row["decision"] == "HOLDING")
    entry = next(row for row in rows if row["decision"] == "ENTERED")
    assert hold["prior_close_source"] == "OFFICIAL_CLOSE"
    assert entry["prior_close_source"] == "DAILY_BAR"


def test_a_row_without_a_stored_band_has_no_source(client):
    from apps.strategies.framework import evaluate_instance

    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    evaluate_instance(
        instance,
        bar={"bar_id": "old-src", "window_end": "2026-09-05T10:00:00+00:00", "close": "22100", "is_final": True,
             "option_context": {"status": "HOLDING", "reason": "No exit"}},
        indicators={}, event_id="old-src",
    )
    rows = client.get(f"/api/v1/strategy-instances/{instance.pk}/ledger/").json()["data"]
    assert next(row for row in rows if row["decision"] == "HOLDING")["prior_close_source"] is None
