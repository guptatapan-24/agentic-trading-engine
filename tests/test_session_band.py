"""One band per session: the stored band, who reads it, and the freshness alert.

The ledger and chart cases are the 17 Dec 2026 findings (Phase 0.1 and 0.2): a hold row showed the entry band, and the
chart drew the band of the first ledger row of the day.
"""

from datetime import date, datetime, time, timedelta, timezone as datetime_timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from apps.audit.models import AuditEvent
from apps.market_streams.models import MarketBar
from apps.strategies.framework import create_instance, evaluate_instance
from apps.strategies.models import OptionSelectionSnapshot, SessionBand
from apps.strategies.option_analytics import band_engine
from apps.strategies.option_analytics import rps as rps_engine
from tests.test_option_strategy_execution import _approved_entry, _flat_chain
from tests.test_strategy_reporting import _auto_selector, _enter_condor, _fill, _mark, _option, _portfolio, _underlying
from tests.test_strategy_reporting import EXPIRY

pytestmark = pytest.mark.django_db
UTC = datetime_timezone.utc
IST = ZoneInfo("Asia/Kolkata")
LAST_DAY = date(2026, 12, 18)       # a Friday
SESSION = date(2026, 12, 21)        # the next trading day
NOW = datetime(2026, 12, 21, 3, 30, tzinfo=UTC)   # 09:00 IST


def _bars(last_day, count=80, base=25000.0):
    days, day = [], last_day
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    bars, price = [], base
    for index, day in enumerate(reversed(days)):
        price += 40.0 if index % 2 else -35.0
        bars.append({
            "window_end": datetime(day.year, day.month, day.day, 10, 0, tzinfo=UTC), "open": price - 10,
            "high": price + 60, "low": price - 60, "close": price, "volume": 1_000_000,
        })
    return bars


def _features(last_day=LAST_DAY, base=25000.0):
    return rps_engine.daily_features(_bars(last_day, base=base))


def _glue():
    from apps.strategies.option_analytics import session_band
    return session_band


def _instrument():
    return _underlying()


# ---------------------------------------------------------------------------------------------- the glue
def test_current_band_builds_and_stores_one_row_from_the_last_prior_session():
    instrument, features = _instrument(), _features()
    band = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW)

    close, atr = float(features["close"].iloc[-1]), float(features["atr14"].iloc[-1])
    assert band.band_id == f"{SESSION:%Y%m%d}:{close:.2f}:{atr:.2f}"
    assert (band.support, band.resistance) == (close - 0.75 * atr, close + 0.75 * atr)
    assert (band.prior_close, band.atr14, band.k) == (close, atr, 0.75)
    assert band.prior_session_date == LAST_DAY and band.session_date == SESSION
    assert band.prior_close_source == "DAILY_BAR" and band.stale is False
    assert band.computed_at == NOW
    assert SessionBand.objects.count() == 1


def test_the_same_inputs_return_the_stored_band_unchanged():
    instrument, features = _instrument(), _features()
    first = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW)
    again = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW + timedelta(minutes=30))
    assert again.pk == first.pk and again.computed_at == NOW
    assert SessionBand.objects.count() == 1


def test_a_changed_daily_input_makes_a_new_band_with_a_later_time_and_keeps_the_old_one():
    instrument = _instrument()
    first = _glue().current_band(instrument, SESSION, features=_features(), k=0.75, now=NOW)
    later = NOW + timedelta(hours=2)
    second = _glue().current_band(instrument, SESSION, features=_features(base=25100.0), k=0.75, now=later)
    assert second.band_id != first.band_id and second.computed_at == later
    assert SessionBand.objects.filter(instrument=instrument, session_date=SESSION).count() == 2
    assert SessionBand.objects.get(pk=first.pk).computed_at == NOW


def test_two_multipliers_keep_two_bands_for_the_same_session():
    instrument, features = _instrument(), _features()
    narrow = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW)
    wide = _glue().current_band(instrument, SESSION, features=features, k=1.5, now=NOW)
    assert narrow.pk != wide.pk and wide.support < narrow.support


def test_a_band_not_built_from_the_previous_trading_day_is_stale():
    instrument = _instrument()
    # Thursday is the last daily row, but the session is Monday: Friday's bar is missing.
    band = _glue().current_band(instrument, SESSION, features=_features(date(2026, 12, 17)), k=0.75, now=NOW)
    assert band.stale is True and band.prior_session_date == date(2026, 12, 17)


def test_no_usable_history_gives_no_band():
    import pandas as pd

    assert _glue().current_band(_instrument(), SESSION, features=pd.DataFrame(), k=0.75, now=NOW) is None
    assert _glue().current_band(_instrument(), date(2020, 1, 1), features=_features(), k=0.75, now=NOW) is None
    assert SessionBand.objects.count() == 0


def test_walls_are_read_once_and_never_overwritten():
    instrument, features = _instrument(), _features()
    band = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW)
    spot = float(features["close"].iloc[-1])
    rows = _flat_chain(spot, date(2026, 12, 29), oi_peak_strike=round(spot / 100) * 100)

    assert _glue().fill_walls(band, [], spot) is band and band.walls_observed_at is None   # no chain read yet
    _glue().fill_walls(band, rows, spot, observed_at=NOW)
    stored = SessionBand.objects.get(pk=band.pk)
    assert stored.walls_observed_at == NOW
    assert stored.put_wall is not None and stored.call_wall is not None and stored.put_wall < stored.call_wall
    assert stored.put_wall == rps_engine.weighted_oi_wall(rows, "P", spot)

    moved = [{**row, "oi": 1 if row["right"] == "P" else 9000} for row in rows]
    _glue().fill_walls(stored, moved, spot, observed_at=NOW + timedelta(hours=1))
    again = SessionBand.objects.get(pk=band.pk)
    assert (again.put_wall, again.call_wall, again.walls_observed_at) == (stored.put_wall, stored.call_wall, NOW)


def test_walls_that_cross_are_dropped_like_the_observation_does(monkeypatch):
    instrument, features = _instrument(), _features()
    band = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW)
    spot = float(features["close"].iloc[-1])
    # Heavy put OI above spot and heavy call OI below spot cannot be both walls.
    rows = [
        {"strike": spot - 100, "right": "P", "oi": 10, "price": 1}, {"strike": spot + 100, "right": "P", "oi": 10, "price": 1},
        {"strike": spot - 100, "right": "C", "oi": 10, "price": 1}, {"strike": spot + 100, "right": "C", "oi": 10, "price": 1},
    ]
    monkeypatch.setattr(rps_engine, "weighted_oi_wall",
                        lambda rows, right, spot, top_k=5: spot + 50 if right == "P" else spot - 50)
    _glue().fill_walls(band, rows, spot, observed_at=NOW)
    stored = SessionBand.objects.get(pk=band.pk)
    assert (stored.put_wall, stored.call_wall) == (None, None) and stored.walls_observed_at == NOW


def test_to_context_is_the_band_engine_object_in_ist():
    instrument, features = _instrument(), _features()
    band = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW)
    context = _glue().to_context(band)
    assert isinstance(context, band_engine.BandContext)
    assert context.band_id == band.band_id and (context.sup, context.res) == (band.support, band.resistance)
    assert context.session == SESSION and context.k == 0.75 and context.source == "DAILY_BAR"
    assert context.computed_at == NOW and context.computed_at.utcoffset() == timedelta(hours=5, minutes=30)


# ------------------------------------------------------------------------------------------ observation
def test_the_observation_is_identical_with_and_without_the_stored_band():
    instrument, features = _instrument(), _features()
    spot = float(features["close"].iloc[-1]) + 20
    rows = _flat_chain(spot, date(2026, 12, 29))
    band = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW)

    plain = rps_engine.build_observation(features=features, session_date=SESSION, spot=spot, chain_rows=rows, parameters={})
    banded = rps_engine.build_observation(
        features=features, session_date=SESSION, spot=spot, chain_rows=rows, parameters={}, band=band,
    )
    assert banded == plain
    assert plain["band_id"] == band.band_id


# ----------------------------------------------------------------------------------------- live paths
def test_the_entry_stores_the_band_walls_and_id_on_the_snapshot(monkeypatch, settings):
    from apps.strategies.option_execution import prepare_option_context

    _, instance, version, now = _approved_entry(monkeypatch, settings)
    context = prepare_option_context(
        instance, version, {"bar_id": "approved-entry", "version": 1, "window_end": now.isoformat()}, {},
    )
    snapshot = OptionSelectionSnapshot.objects.get(strategy_instance=instance)
    band = SessionBand.objects.get(instrument=instance.instrument, session_date=now.date(), k=0.75)
    observation = snapshot.source_snapshot["rps_observation"]

    assert snapshot.band_id == band.band_id == observation["band_id"] == context["band_id"]
    assert (float(snapshot.atr_support), float(snapshot.atr_resistance)) == pytest.approx((band.support, band.resistance), abs=1e-6)
    assert band.walls_observed_at is not None
    assert band.put_wall == pytest.approx(observation["oi_support"], abs=1e-6)
    assert band.call_wall == pytest.approx(observation["oi_resistance"], abs=1e-6)
    assert SessionBand.objects.filter(instrument=instance.instrument, session_date=now.date()).count() == 1


def test_a_refused_entry_still_says_which_band_it_was_measured_against(monkeypatch, settings):
    from apps.strategies.option_execution import prepare_option_context

    _, instance, version, now = _approved_entry(monkeypatch, settings)
    instance.parameters = {**instance.parameters, "rps_threshold": 101}
    context = prepare_option_context(
        instance, version, {"bar_id": "refused", "version": 1, "window_end": now.isoformat()}, {},
    )
    assert context["status"] == "ENTRY_GATE_CLOSED"
    assert context["band_id"] == context["rps_observation"]["band_id"]
    assert SessionBand.objects.filter(band_id=context["band_id"]).count() == 1


def test_the_hold_view_reports_today_s_band_and_the_entry_band(monkeypatch, settings):
    from apps.strategies.option_execution import _live_hold_view

    _, instance, _, now = _approved_entry(monkeypatch, settings)
    instance.state_data = {"entry_band_id": "20260831:21000.00:300.00"}
    view = _live_hold_view(instance, {"window_end": now.isoformat()}, [], {}, 22000)
    band = SessionBand.objects.get(instrument=instance.instrument, session_date=now.date(), k=0.75)
    assert view["band_id"] == band.band_id and view["entry_band_id"] == "20260831:21000.00:300.00"
    assert (view["atr_support"], view["atr_resistance"]) == pytest.approx((band.support, band.resistance), abs=1e-6)


def test_the_plugin_keeps_the_entry_band_id_in_state():
    portfolio, underlying = _portfolio(), _underlying()
    legs_instruments = [_option(underlying, 21800, "P", 1), _option(underlying, 21900, "P", 2),
                        _option(underlying, 22100, "C", 3), _option(underlying, 22200, "C", 4)]
    instance, _ = create_instance(
        name="Band state", definition_key="IRON_CONDOR", portfolio=portfolio, instrument_id=underlying.pk,
        timeframe="1d", parameters={"lots": 1}, target_configuration={"target_weight": 0},
        execution_mode="PAPER", qualify=False,
    )
    instance.enabled, instance.state = True, "FLAT"
    instance.save(update_fields=["enabled", "state", "updated_at"])
    legs = [
        {"instrument_id": item.pk, "role": role, "side": side, "ratio": 1, "right": item.option_contract.right,
         "strike": str(item.option_contract.strike), "expiration": EXPIRY.isoformat(), "multiplier": "50"}
        for item, role, side in zip(legs_instruments, ("long_put", "short_put", "short_call", "long_call"),
                                    ("BUY", "SELL", "SELL", "BUY"))
    ]
    evaluate_instance(
        instance,
        bar={"bar_id": "band-entry", "window_end": "2026-09-01T10:00:00+00:00", "is_final": True,
             "option_context": {"status": "READY", "selected_strategy": "IRON_CONDOR", "entry_score": "75",
                                "reason": "ok", "legs": legs, "band_id": "20260901:22000.00:400.00"}},
        indicators={}, event_id="band-entry",
    )
    instance.refresh_from_db()
    assert instance.state_data["entry_band_id"] == "20260901:22000.00:400.00"


# --------------------------------------------------------------------------------------- freshness job
def _option_instance(underlying, portfolio):
    instance, _ = create_instance(
        name="Band watch", definition_key="IRON_CONDOR", portfolio=portfolio, instrument_id=underlying.pk,
        timeframe="5m", parameters={"lots": 1}, target_configuration={"target_weight": 0},
        execution_mode="PAPER", qualify=False,
    )
    instance.enabled, instance.state = True, "FLAT"
    instance.save(update_fields=["enabled", "state", "updated_at"])
    return instance


def test_the_morning_job_builds_the_band_and_the_check_stays_quiet_when_it_is_fresh():
    underlying = _underlying()
    _option_instance(underlying, _portfolio())
    glue = _glue()
    glue.refresh_session_bands(NOW, load_features=lambda *args, **kwargs: _features())
    assert SessionBand.objects.get(instrument=underlying, session_date=SESSION).stale is False
    assert glue.check_session_bands(NOW + timedelta(minutes=16)) == 0
    assert not AuditEvent.objects.filter(event_type="BAND_STALE").exists()


def test_a_band_missing_the_prior_day_raises_one_stale_alert():
    underlying = _underlying()
    instance = _option_instance(underlying, _portfolio())
    glue = _glue()
    glue.refresh_session_bands(NOW, load_features=lambda *args, **kwargs: _features(date(2026, 12, 17)))
    assert SessionBand.objects.get(instrument=underlying, session_date=SESSION).stale is True

    check_at = NOW + timedelta(minutes=16)
    assert glue.check_session_bands(check_at) == 1
    assert glue.check_session_bands(check_at + timedelta(minutes=5)) == 0   # one alert a day, not one a minute
    alert = AuditEvent.objects.get(event_type="BAND_STALE")
    assert alert.aggregate_id == str(instance.pk) and alert.data["session_date"] == SESSION.isoformat()
    assert alert.data["reason"] == "STALE"


def test_no_band_at_all_also_raises_the_alert():
    underlying = _underlying()
    _option_instance(underlying, _portfolio())
    assert _glue().check_session_bands(NOW + timedelta(minutes=16)) == 1
    assert AuditEvent.objects.get(event_type="BAND_STALE").data["reason"] == "MISSING"


def test_the_job_only_acts_on_trading_days_inside_its_windows():
    underlying = _underlying()
    _option_instance(underlying, _portfolio())
    glue = _glue()
    load = lambda *args, **kwargs: _features()  # noqa: E731

    def ist(day, hour, minute):
        return datetime.combine(day, time(hour, minute), tzinfo=IST)

    assert glue.run_freshness(ist(date(2026, 12, 19), 9, 5), load_features=load)["action"] == "NOT_A_TRADING_DAY"
    assert glue.run_freshness(ist(SESSION, 8, 59), load_features=load)["action"] == "IDLE"
    assert glue.run_freshness(ist(SESSION, 9, 5), load_features=load)["action"] == "REFRESHED"
    assert SessionBand.objects.filter(session_date=SESSION).count() == 1
    assert glue.run_freshness(ist(SESSION, 9, 16), load_features=load)["action"] == "CHECKED"
    assert glue.run_freshness(ist(SESSION, 11, 0), load_features=load)["action"] == "IDLE"


def test_the_morning_job_is_on_the_beat_schedule():
    from django.conf import settings

    entry = settings.CELERY_BEAT_SCHEDULE["session-band-freshness"]
    assert entry["task"] == "apps.strategies.tasks.session_band_freshness" and entry["schedule"] <= 60.0


# ------------------------------------------------------------------------------- ledger (Phase 0.1)
def _band(instrument, session, band_id, support, resistance, *, computed_at, stale=False, k=0.75):
    centre = (support + resistance) / 2
    return SessionBand.objects.create(
        instrument=instrument, session_date=session, band_id=band_id, k=k, prior_session_date=session - timedelta(days=1),
        prior_close=centre, atr14=(resistance - support) / (2 * k), support=support, resistance=resistance,
        computed_at=computed_at, stale=stale,
    )


def _held_condor_with_two_bands():
    """Entered on 4 Sep inside band A; on 5 Sep the live band is B."""
    portfolio, underlying = _portfolio(), _underlying()
    instance = _auto_selector(portfolio, underlying)
    legs = [_option(underlying, 21600, "P", 1), _option(underlying, 21700, "P", 2),
            _option(underlying, 22300, "C", 3), _option(underlying, 22400, "C", 4)]
    band_a = _band(underlying, date(2026, 9, 4), "20260904:22000.00:400.00", 21700.0, 22300.0,
                   computed_at=datetime(2026, 9, 4, 3, 30, tzinfo=UTC))
    band_b = _band(underlying, date(2026, 9, 5), "20260905:22150.00:450.00", 21812.5, 22487.5,
                   computed_at=datetime(2026, 9, 5, 3, 30, tzinfo=UTC))
    entered_at = datetime(2026, 9, 4, 10, 0, tzinfo=UTC)
    _enter_condor(portfolio, underlying, instance, legs, when=entered_at)
    OptionSelectionSnapshot.objects.filter(strategy_instance=instance).update(band_id=band_a.band_id)
    for item, side, key in zip(legs, ("BUY", "SELL", "SELL", "BUY"), ("a", "b", "c", "d")):
        _fill(portfolio, item, side, 1, 20, key, attributions=[(instance, Decimal(1 if side == "BUY" else -1))],
              when=entered_at + timedelta(minutes=2))
        _mark(item, 20)
    instance.refresh_from_db()
    instance.state_data = {**instance.state_data, "entry_band_id": band_a.band_id}
    instance.save(update_fields=["state_data", "updated_at"])
    return portfolio, underlying, instance, legs, band_a, band_b


def test_a_hold_row_shows_today_s_band_with_the_entry_band_beside_it(client):
    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    hold_at = datetime(2026, 9, 5, 10, 0, tzinfo=UTC)
    evaluate_instance(
        instance,
        bar={"bar_id": "hold-5sep", "window_end": hold_at.isoformat(), "close": "22100", "is_final": True,
             "option_context": {
                 "status": "HOLDING", "reason": "No exit",
                 "exit_gate": {"action": "HOLD", "reason": "NO_EXIT", "detail": "hold", "profile": "FAVOURABLE",
                               "metrics": {}, "band_id": band_b.band_id, "entry_band_id": band_a.band_id},
                 "live_view": {"basis": "LIVE", "band_id": band_b.band_id, "atr_support": 21812.5, "atr_resistance": 22487.5},
             }},
        indicators={}, event_id="hold-5sep",
    )
    rows = client.get(f"/api/v1/strategy-instances/{instance.pk}/ledger/").json()["data"]
    hold = rows[0]
    assert hold["decision"] == "HOLDING"
    # Today's band, not the entry snapshot's (21700 / 22300).
    assert (hold["band_id"], hold["band_stale"]) == (band_b.band_id, False)
    assert (float(hold["atr_support"]), float(hold["atr_resistance"])) == (21812.5, 22487.5)
    assert hold["position_in_band"] == pytest.approx((22100 - 21812.5) / (22487.5 - 21812.5), abs=0.005)
    assert (hold["to_support"], hold["to_resistance"]) == (pytest.approx(287.5), pytest.approx(387.5))
    assert hold["entry_band"] == {"band_id": band_a.band_id, "support": 21700.0, "resistance": 22300.0}

    entry = next(row for row in rows if row["decision"] == "ENTERED")
    assert entry["band_id"] == band_a.band_id and (float(entry["atr_support"]), float(entry["atr_resistance"])) == (21700.0, 22300.0)
    assert entry["entry_band"] is None


def test_a_hold_row_and_a_later_entry_row_of_one_session_report_the_same_band(client):
    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    hold_at = datetime(2026, 9, 5, 10, 0, tzinfo=UTC)
    evaluate_instance(
        instance,
        bar={"bar_id": "hold-10-00", "window_end": hold_at.isoformat(), "close": "22100", "is_final": True,
             "option_context": {"status": "HOLDING", "reason": "No exit",
                                "live_view": {"basis": "LIVE", "band_id": band_b.band_id}}},
        indicators={}, event_id="hold-10-00",
    )
    for item, side, key in zip(legs, ("SELL", "BUY", "BUY", "SELL"), ("e", "f", "g", "h")):
        _fill(portfolio, item, side, 1, 10, key, attributions=[(instance, Decimal(1 if side == "BUY" else -1))],
              when=hold_at + timedelta(minutes=1))
    instance.refresh_from_db()
    evaluate_instance(
        instance,
        bar={"bar_id": "entry-10-05", "window_end": (hold_at + timedelta(minutes=5)).isoformat(), "close": "22110",
             "is_final": True,
             "option_context": {"status": "NO_ELIGIBLE_STRUCTURE", "reason": "nothing passed",
                                "entry_score": "70", "entry_threshold": "60", "band_id": band_b.band_id,
                                "rps_observation": {"spot": 22110, "band_id": band_b.band_id,
                                                    "atr_support": 21812.5, "atr_resistance": 22487.5}}},
        indicators={}, event_id="entry-10-05",
    )
    rows = client.get(f"/api/v1/strategy-instances/{instance.pk}/ledger/").json()["data"]
    later, earlier = rows[0], rows[1]
    assert later["time"] > earlier["time"]
    assert later["band_id"] == earlier["band_id"] == band_b.band_id
    assert (later["atr_support"], later["atr_resistance"]) == (earlier["atr_support"], earlier["atr_resistance"])


def test_rows_without_a_band_id_keep_the_old_numbers(client):
    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    evaluate_instance(
        instance,
        bar={"bar_id": "old-hold", "window_end": "2026-09-05T10:00:00+00:00", "close": "22100", "is_final": True,
             "option_context": {"status": "HOLDING", "reason": "No exit"}},
        indicators={}, event_id="old-hold",
    )
    row = client.get(f"/api/v1/strategy-instances/{instance.pk}/ledger/").json()["data"][0]
    assert row["decision"] == "HOLDING" and row["band_id"] is None
    snapshot = OptionSelectionSnapshot.objects.get(strategy_instance=instance)
    assert (row["atr_support"], row["atr_resistance"]) == (str(snapshot.atr_support), str(snapshot.atr_resistance))


# -------------------------------------------------------------------------------- chart (Phase 0.2)
def _chart_bar(instrument, name, when):
    MarketBar.objects.create(
        instrument=instrument, bar_id=name, interval="1d", window_start=when - timedelta(minutes=5), window_end=when,
        open=22000, high=22100, low=21900, close=22000, volume=1000, version=1, is_final=True,
        source_event_count=1, produced_at=when,
    )


def test_the_chart_draws_the_session_band_not_the_band_of_the_first_ledger_row(client):
    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    # The first row of 5 Sep has no band of its own, so the ledger falls back to the entry band (the old defect).
    evaluate_instance(
        instance,
        bar={"bar_id": "first-5sep", "window_end": "2026-09-05T04:00:00+00:00", "close": "22100", "is_final": True,
             "option_context": {"status": "HOLDING", "reason": "No exit"}},
        indicators={}, event_id="first-5sep",
    )
    for name, when in (("c1", datetime(2026, 9, 4, 10, 0, tzinfo=UTC)), ("c2", datetime(2026, 9, 5, 10, 0, tzinfo=UTC))):
        _chart_bar(underlying, name, when)

    bands = client.get(f"/api/v1/strategy-instances/{instance.pk}/chart/").json()["data"]["atr_bands"]
    by_time = {item["time"]: item for item in bands}
    drawn = by_time["2026-09-05T10:00:00Z"]
    assert (float(drawn["support"]), float(drawn["resistance"])) == (21812.5, 22487.5)
    assert drawn["band_id"] == band_b.band_id and drawn["stale"] is False
    assert by_time["2026-09-04T10:00:00Z"]["band_id"] == band_a.band_id


def test_a_band_rebuilt_during_the_session_shows_as_a_step(client):
    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    band_c = _band(underlying, date(2026, 9, 5), "20260905:22200.00:450.00", 21862.5, 22537.5,
                   computed_at=datetime(2026, 9, 5, 10, 30, tzinfo=UTC), stale=True)
    for name, hour in (("s1", 9), ("s2", 10), ("s3", 11), ("s4", 12)):
        _chart_bar(underlying, name, datetime(2026, 9, 5, hour, 0, tzinfo=UTC))
    bands = client.get(f"/api/v1/strategy-instances/{instance.pk}/chart/").json()["data"]["atr_bands"]
    got = [(item["time"][11:13], item["band_id"], item["stale"]) for item in bands if item["time"].startswith("2026-09-05")]
    assert got == [("09", band_b.band_id, False), ("10", band_b.band_id, False),
                   ("11", band_c.band_id, True), ("12", band_c.band_id, True)]


def test_a_bar_before_the_first_band_of_its_session_takes_that_session_s_first_band(client):
    portfolio, underlying, instance, legs, band_a, band_b = _held_condor_with_two_bands()
    _chart_bar(underlying, "early", datetime(2026, 9, 5, 2, 0, tzinfo=UTC))   # before B was computed at 03:30
    bands = client.get(f"/api/v1/strategy-instances/{instance.pk}/chart/").json()["data"]["atr_bands"]
    assert [item["band_id"] for item in bands if item["time"].startswith("2026-09-05")] == [band_b.band_id]
