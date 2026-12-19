"""Official-close anchor for the session band (ATR band plan, phase 8, step 1).

`band_anchor` = "OFFICIAL_CLOSE" centres the band on the previous trading day's close from `sc_benchmark_closes` (NIFTY 50
only). The default, "DAILY_BAR", is today's behaviour byte for byte. A missing official close falls back to the daily bar
and writes an alert; a centre more than 5 points away from the daily bar's close writes an alert with both values.
"""

from datetime import date, datetime, timedelta, timezone as datetime_timezone

import pytest

from apps.audit.models import AuditEvent
from apps.instruments.models import Instrument
from apps.scorecard.models import ScBenchmarkClose
from apps.strategies.models import SessionBand
from apps.strategies.option_analytics import rps as rps_engine
from tests.test_session_band import LAST_DAY, NOW, SESSION, _features, _glue, _instrument
from tests.test_strategy_reporting import _auto_selector, _portfolio

pytestmark = pytest.mark.django_db
UTC = datetime_timezone.utc
OFFICIAL = "OFFICIAL_CLOSE"


def _official(close, day=LAST_DAY, source="NSE ind_close_all"):
    return ScBenchmarkClose.objects.create(symbol="NIFTY50", date=day, close=close, source=source)


def _alerts(kind=None):
    rows = AuditEvent.objects.filter(event_type="BAND_ANCHOR").order_by("pk")
    return [row for row in rows if kind is None or row.data["reason"] == kind]


def _band(instrument, features, **extra):
    return _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW, anchor=OFFICIAL, **extra)


# ---------------------------------------------------------------------------------------------- the anchor
def test_the_default_anchor_ignores_the_official_close():
    instrument, features = _instrument(), _features()
    _official(float(features["close"].iloc[-1]) + 3.0)
    band = _glue().current_band(instrument, SESSION, features=features, k=0.75, now=NOW)
    assert band.prior_close == float(features["close"].iloc[-1]) and band.prior_close_source == "DAILY_BAR"
    assert _alerts() == []


def test_the_official_close_centres_the_band_and_keeps_the_daily_atr():
    instrument, features = _instrument(), _features()
    bar_close, atr = float(features["close"].iloc[-1]), float(features["atr14"].iloc[-1])
    official = bar_close + 3.0
    _official(official)

    band = _band(instrument, features)

    assert (band.prior_close, band.prior_close_source) == (official, OFFICIAL)
    assert band.atr14 == atr
    assert (band.support, band.resistance) == (official - 0.75 * atr, official + 0.75 * atr)
    assert band.band_id == f"{SESSION:%Y%m%d}:{official:.2f}:{atr:.2f}"
    assert band.prior_session_date == LAST_DAY and band.stale is False
    assert _alerts() == []          # 3 points is inside the 5 point tolerance


def test_the_observation_follows_the_anchor():
    instrument, features = _instrument(), _features()
    official = float(features["close"].iloc[-1]) + 3.0
    _official(official)
    band = _band(instrument, features)
    observation = rps_engine.build_observation(
        features=features, session_date=SESSION, spot=official, chain_rows=[], parameters={}, band=band,
    )
    assert observation is not None
    assert (observation["atr_support"], observation["atr_resistance"]) == (band.support, band.resistance)
    assert observation["band_id"] == band.band_id


def test_a_centre_far_from_the_daily_bar_writes_one_alert_with_both_values():
    instrument, features = _instrument(), _features()
    bar_close = float(features["close"].iloc[-1])
    _official(bar_close + 14.7)

    band = _band(instrument, features)
    _band(instrument, features)       # the stored band is returned; no second alert

    assert band.prior_close_source == OFFICIAL and band.prior_close == pytest.approx(bar_close + 14.7)
    (alert,) = _alerts("ANCHOR_OFFSET")
    assert alert.data["official_close"] == pytest.approx(bar_close + 14.7)
    assert alert.data["daily_bar_close"] == bar_close
    assert alert.data["offset_pts"] == pytest.approx(14.7)
    assert alert.data["max_offset_pts"] == 5.0
    assert alert.data["session_date"] == SESSION.isoformat() and alert.data["band_id"] == band.band_id


def test_a_missing_official_close_falls_back_to_the_daily_bar_and_says_so_once():
    instrument, features = _instrument(), _features()
    _official(25000.0, day=LAST_DAY - timedelta(days=3))       # an older day only

    band = _band(instrument, features)
    again = _band(instrument, features)

    assert again.pk == band.pk
    assert (band.prior_close, band.prior_close_source) == (float(features["close"].iloc[-1]), "DAILY_BAR")
    (alert,) = _alerts("OFFICIAL_CLOSE_MISSING")
    assert alert.data["expected_date"] == LAST_DAY.isoformat() and alert.data["band_id"] == band.band_id


def test_the_official_close_arriving_later_makes_a_new_band_and_keeps_the_old_one():
    instrument, features = _instrument(), _features()
    first = _band(instrument, features)
    _official(float(features["close"].iloc[-1]) + 2.0)
    second = _glue().current_band(instrument, SESSION, features=features, k=0.75,
                                  now=NOW + timedelta(minutes=30), anchor=OFFICIAL)
    assert second.pk != first.pk and second.prior_close_source == OFFICIAL
    assert second.computed_at > first.computed_at
    assert SessionBand.objects.count() == 2


def test_strategies_with_different_anchors_do_not_make_each_other_roll_the_band():
    instrument, features = _instrument(), _features()
    _official(float(features["close"].iloc[-1]) + 2.0)
    for step in range(3):
        later = NOW + timedelta(minutes=step)
        _glue().current_band(instrument, SESSION, features=features, k=0.75, now=later)
        _glue().current_band(instrument, SESSION, features=features, k=0.75, now=later, anchor=OFFICIAL)
    assert SessionBand.objects.count() == 2
    assert sorted(SessionBand.objects.values_list("prior_close_source", flat=True)) == ["DAILY_BAR", OFFICIAL]


def test_only_nifty_50_uses_the_official_close():
    features = _features()
    other = Instrument.objects.create(symbol="RELIANCE", asset_class="STK", exchange="NSE", currency="INR",
                                      trading_calendar="XNSE")
    _official(float(features["close"].iloc[-1]) + 3.0)
    band = _band(other, features)
    assert (band.prior_close, band.prior_close_source) == (float(features["close"].iloc[-1]), "DAILY_BAR")
    assert _alerts() == []


def test_the_deployed_symbol_nifty50_counts_as_nifty_50():
    features = _features()
    deployed = Instrument.objects.create(symbol="NIFTY50", asset_class="IND", exchange="NSE", currency="INR",
                                         trading_calendar="XNSE")
    _official(float(features["close"].iloc[-1]) + 1.0)
    assert _band(deployed, features).prior_close_source == OFFICIAL


def test_a_stale_band_is_not_compared_with_a_different_day():
    instrument, stale_features = _instrument(), _features(last_day=LAST_DAY - timedelta(days=7))
    _official(25000.0)
    band = _band(instrument, stale_features)
    assert band.stale is True and band.prior_session_date == LAST_DAY - timedelta(days=7)
    assert band.prior_close_source == OFFICIAL and band.prior_close == 25000.0
    assert _alerts("ANCHOR_OFFSET") == []      # the stale-band alert already says the daily input is old


def test_an_injected_lookup_is_used_instead_of_the_table():
    instrument, features = _instrument(), _features()
    seen = []

    def lookup(session, prior_day):
        seen.append((session, prior_day))
        return 24999.0, "test"

    band = _band(instrument, features, official_close=lookup)
    assert seen == [(SESSION, LAST_DAY)] and band.prior_close == 24999.0 and band.prior_close_source == OFFICIAL


def test_a_failing_table_read_falls_back_and_never_raises():
    instrument, features = _instrument(), _features()

    def broken(session, prior_day):
        raise RuntimeError("database away")

    band = _band(instrument, features, official_close=broken)
    assert band.prior_close_source == "DAILY_BAR"
    assert len(_alerts("OFFICIAL_CLOSE_MISSING")) == 1


# ------------------------------------------------------------------------------------------ live and replay
def test_the_live_band_reads_the_anchor_from_the_strategy_parameters():
    portfolio, underlying = _portfolio(), _instrument()
    features = _features()
    official = float(features["close"].iloc[-1]) + 2.5
    _official(official)

    plain = _auto_selector(portfolio, underlying, name="plain")
    anchored = _auto_selector(portfolio, underlying, name="anchored")
    anchored.parameters = {**anchored.parameters, "band_anchor": OFFICIAL}
    anchored.save(update_fields=["parameters", "updated_at"])

    from apps.strategies.option_analytics import session_band

    assert session_band.live_band(plain, SESSION, features).prior_close_source == "DAILY_BAR"
    assert session_band.live_band(anchored, SESSION, features).prior_close == official
    assert session_band.live_band(plain, SESSION, features).prior_close_source == "DAILY_BAR"
    assert SessionBand.objects.count() == 2


def test_the_morning_job_builds_one_band_per_anchor():
    portfolio, underlying = _portfolio(), _instrument()
    features = _features()
    _official(float(features["close"].iloc[-1]) + 2.0)
    for name, anchor in (("a", "DAILY_BAR"), ("b", OFFICIAL)):
        item = _auto_selector(portfolio, underlying, name=name)
        item.parameters = {**item.parameters, "band_anchor": anchor}
        item.save(update_fields=["parameters", "updated_at"])

    from apps.strategies.option_analytics import session_band

    assert session_band.refresh_session_bands(NOW, load_features=lambda instance, now: features) == 2
    assert sorted(SessionBand.objects.values_list("prior_close_source", flat=True)) == ["DAILY_BAR", OFFICIAL]


def test_the_anchor_is_a_strategy_parameter_defaulting_to_the_daily_bar():
    import json
    from pathlib import Path

    from apps.strategies import option_templates

    base = json.loads((Path(option_templates.__file__).parent / "risk_profile_presets.json").read_text())["base"]
    properties = option_templates.option_parameter_schema()["properties"]
    assert base["band_anchor"] == "DAILY_BAR" and option_templates.COMMON_DEFAULTS["band_anchor"] == "DAILY_BAR"
    assert properties["band_anchor"]["enum"] == ["DAILY_BAR", "OFFICIAL_CLOSE"]
    assert properties["band_anchor"]["default"] == "DAILY_BAR"


def test_the_replay_uses_the_anchor_and_counts_the_fallback(monkeypatch):
    from apps.backtest.replay import strategy as strategy_module
    from apps.strategies.option_analytics import session_band

    features = _features()
    seen = []
    official = float(features["close"].iloc[-1]) + 2.0
    band = session_band.current_band(
        None, SESSION, features=features, k=0.75, now=NOW, store=session_band.MemoryBandStore(), anchor=OFFICIAL,
        official_close=lambda session, prior_day: (official, "lab"), on_alert=lambda kind, data: seen.append(kind),
    )
    assert (band.prior_close, band.prior_close_source) == (official, OFFICIAL) and seen == []

    missing = session_band.current_band(
        None, SESSION, features=features, k=0.75, now=NOW, store=session_band.MemoryBandStore(), anchor=OFFICIAL,
        official_close=lambda session, prior_day: None, on_alert=lambda kind, data: seen.append(kind),
    )
    assert missing.prior_close_source == "DAILY_BAR" and seen == ["OFFICIAL_CLOSE_MISSING"]
    assert strategy_module.session_band.official_close_from_benchmark is session_band.official_close_from_benchmark
