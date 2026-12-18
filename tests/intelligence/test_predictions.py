"""Intelligence v2, phase 2: replays, forecasts, scoring, strategy fit, ideas and the learning engine."""
import math
import random
from datetime import date, datetime, timedelta, timezone as dt_utc
from decimal import Decimal

import pytest
from django.core.cache import cache

from apps.intelligence import tasks
from apps.intelligence.models import Forecast, MarketDay, MlModel, StrategyIdea, StudySetup, StudyTrade, TradeEpisode, TradeEpisodeLeg
from apps.intelligence.prediction import fit, forecasts, ideas, learning, studies, windows
from tests.intelligence import helpers as h

pytestmark = pytest.mark.django_db
UTC = dt_utc.utc
API = "/api/v1/intelligence/predictions"


@pytest.fixture(autouse=True)
def _on(settings):
    settings.INTELLIGENCE_ENABLED = settings.INTELLIGENCE_KNOWLEDGE_ENABLED = settings.INTELLIGENCE_PREDICTIONS_ENABLED = True
    settings.NFO_HOLIDAYS = ""
    cache.clear()


def weekdays(count, last=date(2026, 12, 17)):
    out, day = [], last
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day -= timedelta(days=1)
    return out[::-1]


def market(days, kinds=None, numbers=None, seed=1):
    rng, close, rows = random.Random(seed), 25000.0, []
    for i, day in enumerate(days):
        close *= math.exp(rng.gauss(0, 0.008))
        rows.append(MarketDay(underlying="NIFTY", day=day, market_type=(kinds[i] if kinds else "RANGE"), confidence=0.8, open=close, high=close * 1.004,
                              low=close * 0.996, close=close, method_version="1",
                              numbers=numbers[i] if numbers else {"actual_volatility_pct": 10 + rng.random() * 8, "iv_rank": rng.random() * 100,
                                                                  "trend_strength_adx": 15 + rng.random() * 20, "return_20_days_pct": rng.gauss(0, 3)}))
    MarketDay.objects.bulk_create(rows)
    return days


def setup(key="IRON_CONDOR", timeframe="15m", profile="NEUTRAL", first=None, last=date(2026, 12, 17), **extra):
    return StudySetup.objects.create(symbol="NIFTY", strategy_key=key, timeframe=timeframe, risk_profile=profile, version="v", active=True,
                                     parameters={"lots": 1, "rps_threshold": 38}, first_session=first, last_session=last, **extra)


def trades(row, results, units=65, max_loss=6500):
    """results: [(closed day, net)]; every trade opens the session before it closes."""
    StudyTrade.objects.bulk_create([StudyTrade(
        setup=row, structure=row.strategy_key, opened_at=datetime(d.year, d.month, d.day, 4, 0, tzinfo=UTC) - timedelta(days=1, minutes=i),
        closed_at=datetime(d.year, d.month, d.day, 9, 0, tzinfo=UTC), opened_day=d - timedelta(days=1), closed_day=d, expiry=d, units=units,
        gross_pnl=net, charges=0, net_pnl=net, max_loss=max_loss, exit_reason="X") for i, (d, net) in enumerate(results)])
    return row


# ---- replays ---------------------------------------------------------------------------------------------------------
class _History:
    """Three sessions of the replay engine's own test data, revealed one by one."""

    def __init__(self, sessions):
        from tests.backtest.test_replay import FakeReader

        self.sessions, self.reader, self.closed = sessions, FakeReader(), 0

    def completed_sessions(self, start, end):
        return self.sessions

    def __getattr__(self, name):
        return getattr(self.reader, name)


@pytest.fixture
def replayable(monkeypatch):
    from apps.backtest.replay import strategy as strategy_module
    from tests.backtest.test_replay import PARAMETERS

    monkeypatch.setattr(strategy_module.rps_engine, "build_observation",
                        lambda **kw: {"rps_base": 80.0, "atr14_daily": 120.0, "spot": kw["spot"], "atr_support": 23700.0, "atr_resistance": 24300.0})
    monkeypatch.setattr(strategy_module, "rank_candidates", lambda instance, found, **kw: ([{"strategy_key": next(iter(found))}], {"rankings": []}))
    monkeypatch.setattr(studies, "setups", lambda: [("IRON_CONDOR", "NEUTRAL", "1d", dict(PARAMETERS)), ("IRON_CONDOR", "NEUTRAL", "1h", dict(PARAMETERS))])


def _stored():
    return list(StudyTrade.objects.order_by("setup__timeframe", "opened_at").values_list(
        "setup__timeframe", "opened_at", "closed_at", "net_pnl", "exit_reason", "units"))


def test_a_study_built_night_by_night_equals_one_built_at_once_and_the_backtest(replayable):
    from apps.backtest.replay.runner import ReplayConfig, replay
    from tests.backtest.test_replay import D1, D2, D3, PARAMETERS, FakeReader

    for sessions in ([D1], [D1, D2], [D1, D2], [D1, D2, D3]):
        assert studies.run_slice(_History(sessions))["status"] == "READY"
    nightly = _stored()
    StudySetup.objects.all().delete()
    studies.run_slice(_History([D1, D2, D3]))
    assert nightly == _stored() and nightly
    for timeframe in ("1d", "1h"):
        strategy, _ = replay(ReplayConfig("NIFTY", "IRON_CONDOR", PARAMETERS, timeframe, studies.CAPITAL), FakeReader(), [D1, D2, D3])
        assert [t["net_pnl"] for t in strategy.trades] == [str(row[3]) for row in nightly if row[0] == timeframe]
    row = StudySetup.objects.get(timeframe="1d")
    assert (row.first_session, row.last_session, row.sessions, row.active) == (D1, D3, 3, True)


def test_old_replays_stay_in_use_until_the_new_ones_have_caught_up(replayable, monkeypatch):
    from tests.backtest.test_replay import D1, D2, D3

    studies.run_slice(_History([D1, D2, D3]))
    old = set(StudySetup.objects.values_list("pk", flat=True))
    monkeypatch.setattr(studies, "code_version", lambda: "changed trading logic")
    assert studies.run_slice(_History([D1, D2, D3]), seconds=-1)["status"] == "WORKING"
    assert set(StudySetup.objects.filter(active=True).values_list("pk", flat=True)) == old
    while studies.run_slice(_History([D1, D2, D3]), seconds=-1)["status"] != "READY":
        pass
    assert not StudySetup.objects.filter(pk__in=old).exists() and StudySetup.objects.filter(active=True).count() == 2


def test_the_real_setup_list_covers_every_option_strategy_with_valid_settings():
    from apps.strategies.option_templates import AUTO_OPTION_STRATEGY_KEY, OPTION_TEMPLATES

    found = studies.setups()
    assert {key for key, *_ in found} == {*OPTION_TEMPLATES, AUTO_OPTION_STRATEGY_KEY}
    assert len({(k, p, t) for k, p, t, _ in found}) == len(found)
    assert all(p["lots"] == 1 and "rps_threshold" in p and "exit_gate_enabled" in p for *_, p in found)
    assert studies.code_version() == studies.code_version()


def test_replays_never_write_engine_tables(replayable):
    from apps.backtest.models import BacktestRun
    from apps.strategies.models import StrategyInstance
    from tests.backtest.test_replay import D1, D2, D3

    studies.run_slice(_History([D1, D2, D3]))
    assert not BacktestRun.objects.exists() and not StrategyInstance.objects.exists() and not TradeEpisode.objects.exists()


# ---- the arithmetic --------------------------------------------------------------------------------------------------
def test_stretches_are_summed_by_hand():
    assert list(windows.stretch_sums([1, 2, 3, 4, 5], 2, 5)) == [3, 5, 7, 9]
    assert list(windows.stretch_sums([1, 2, 3, 4, 5], 2, 3)) == [3, 5]
    assert len(windows.stretch_sums([1, 2], 5, 2)) == 0


def test_weighted_quantiles():
    low, middle, high = windows.weighted_quantiles(list(range(1, 102)), [1.0] * 101)
    assert middle == pytest.approx(51) and low == pytest.approx(10.6, abs=0.2) and high == pytest.approx(91.4, abs=0.2)
    assert windows.weighted_quantiles([0, 100], [99, 1])[1] < 2


def test_similar_markets_count_more_and_missing_numbers_do_not_break():
    import numpy as np

    states = [(math.log(10), 10, 15, 0)] * 10 + [(math.log(30), 90, 40, -8)] * 10
    kernel = windows.similarity(states, (math.log(30), 88, 39, -8))
    assert kernel[10:].min() > 0.9 and kernel[:10].max() < 0.1
    weights = windows.weights_from(kernel)
    assert weights.sum() == pytest.approx(1) and weights[:10].min() > 0.01  # nothing is ever fully ignored
    assert np.all(np.isfinite(windows.similarity([(None, None, None, None)] * 3, (None, 5, None, None))))
    assert windows.similarity(states, (None,) * 4).tolist() == [windows.SIMILAR / 2] * 20


def test_a_forecast_never_looks_ahead():
    days = market(weekdays(120))
    history = forecasts.History()
    results = [(d, (-1) ** i * 100.0 + i) for i, d in enumerate(days) if i % 3 == 0]
    for end in (60, 90, 110):
        changed = [(d, v if d < days[end] else v * 1000) for d, v in results]
        for method in ("SIMILAR", "LONG_RUN"):
            assert forecasts.compute(history, results, 5, method=method, end=end) == forecasts.compute(history, changed, 5, method=method, end=end)


def test_longer_horizons_chain_weeks_and_are_repeatable():
    days = market(weekdays(120))
    history = forecasts.History()
    results = [(d, 100.0 if i % 2 else -80.0) for i, d in enumerate(days)]
    five, twenty = (forecasts.compute(history, results, n) for n in (5, 20))
    assert twenty == forecasts.compute(history, results, 20)
    assert twenty["high"] - twenty["low"] > five["high"] - five["low"] and twenty["middle"] > five["middle"]


def test_the_learning_engines_chance_is_respected():
    daily = [0.0] + [100.0, -100.0] * 50
    values, weights, _ = windows.outcomes(daily, [(None,) * 4] * len(daily), len(daily), 1, similar=False, chance=0.8)
    assert weights[values > 0].sum() / weights[values != 0].sum() == pytest.approx(0.8)


def test_the_range_is_right_about_eight_times_in_ten():
    days = market(weekdays(400, last=date(2026, 12, 17)))
    history, rng = forecasts.History(), random.Random(5)
    results = [(d, rng.gauss(20, 300)) for d in days]
    daily, hits, asked = history.daily(results), 0, 0
    for end in range(150, 395, 5):
        out = forecasts.compute(history, results, 5, end=end)
        hits += out["low"] <= sum(daily[end:end + 5]) <= out["high"]
        asked += 1
    assert 0.65 <= hits / asked <= 0.93


# ---- honesty rules ---------------------------------------------------------------------------------------------------
def test_confidence_and_too_few_trades():
    days = market(weekdays(200))
    history = forecasts.History()
    assert forecasts.compute(history, [(d, 1.0) for d in days[-7:]], 5) == {"status": "NOT_ENOUGH", "trades": 7, "needed": 8}
    row = trades(setup(first=days[0]), [(d, 650 if i % 3 else -1300) for i, d in enumerate(days[::10])])
    out = forecasts.for_setup(row)
    assert out["trades"] == 20 and out["confidence"] == "LOW" and out["source"] == "REPLAY"
    assert out["largest_loss"] == pytest.approx(6500) and out["low"] <= out["middle"] <= out["high"]
    trades(row, [(d, 650) for d in days[1::10]], units=65)
    assert forecasts.for_setup(row)["confidence"] == "MEDIUM"  # never HIGH without real trades


def test_results_are_compared_per_unit_because_the_lot_size_changed():
    days = market(weekdays(100))
    row = setup(first=days[0])
    trades(row, [(d, 750) for d in days[5:30:3]], units=75)
    trades(row, [(d, 650) for d in days[50:80:3]], units=65)
    assert {round(v, 6) for _, v in forecasts.setup_results(row)} == {10.0}


def _option_strategy(lots=2, timeframe="15m", key="IRON_CONDOR", profile="NEUTRAL"):
    from apps.strategies.models import StrategyInstance

    instance = h.stock_strategy(h.portfolio(), h.aapl(), name="Weekly condor")
    instance.instrument.symbol = "NIFTY"
    instance.instrument.save(update_fields=["symbol"])
    definition = type(instance.definition).objects.get(key=key)
    StrategyInstance.objects.filter(pk=instance.pk).update(definition=definition, timeframe=timeframe, enabled=True, parameters={"lots": lots, "rps_threshold": 35},
                                                           target_configuration={"risk_profile": profile})
    return StrategyInstance.objects.select_related("definition", "instrument").get(pk=instance.pk)


def _real(instance, day, net, units=130, mode="PAPER"):
    closed = datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC)
    key = f"r{day}{net}{mode}"
    episode = TradeEpisode.objects.create(
        strategy_key=instance.definition.key, instance_id=instance.pk, instance_name=instance.name, instrument_symbol="NIFTY", asset_family="OPTION",
        execution_mode=mode, currency="INR", direction="NET_CREDIT", status="CLOSED", opened_at=closed - timedelta(days=1), closed_at=closed,
        gross_pnl=Decimal(net), commissions=0, net_pnl=net, first_fill_execution_id=key, idempotency_key=key)
    TradeEpisodeLeg.objects.create(episode=episode, instrument_id=1, symbol="L", entry_side="SELL", entry_quantity=units, exit_quantity=units)
    return episode


def test_a_strategys_forecast_uses_its_lots_and_says_what_differs():
    days = market(weekdays(200))
    trades(setup(first=days[0]), [(d, 650 if i % 3 else -1300) for i, d in enumerate(days[::5])])
    instance = _option_strategy(lots=2)
    out = forecasts.for_instance(instance)
    one = forecasts.for_setup(StudySetup.objects.get())
    assert out["low"] == pytest.approx(2 * one["low"]) and out["largest_loss"] == pytest.approx(2 * one["largest_loss"])
    assert out["differs"] == ["rps threshold"] and out["real_trades"] == 0 and out["replay_trades"] == 40
    for i in range(6):
        _real(instance, days[-30 + i * 2], 260)
    _real(instance, days[-5], 99999).__class__.objects.filter(net_pnl=99999).update(gross_pnl=1)  # a broken record is left out
    out = forecasts.for_instance(instance)
    assert out["real_by_mode"] == {"PAPER": 6} and out["real_vs_replay"]["real_average"] == pytest.approx(260)
    assert out["trades"] == 40  # real trades are counted beside the replays, never mixed into them


def test_a_strategy_without_replays_uses_only_its_own_trades():
    days = market(weekdays(60))
    instance = _option_strategy(key="SMA_CROSSOVER")
    assert forecasts.for_instance(instance)["status"] == "NOT_ENOUGH"
    for i in range(12):
        _real(instance, days[i * 4], 100 - 30 * i)
    out = forecasts.for_instance(instance)
    assert out["status"] == "RANGE" and out["source"] == "REAL" and out["confidence"] == "LOW"


def test_a_different_timeframe_is_named():
    market(weekdays(60))
    trades(setup(timeframe="1h"), [(date(2026, 12, 1), 1)])
    row, notes = forecasts.setup_for(_option_strategy(timeframe="15m"))
    assert row.timeframe == "1h" and notes[0] == "timeframe (replayed on 1h)"


def test_market_range():
    days = market(weekdays(300))
    out = forecasts.for_market(5)
    last = MarketDay.objects.get(day=days[-1]).close
    assert out["low"] < last < out["high"] and 0.01 < (out["high"] - out["low"]) / last < 0.12
    assert forecasts.for_market(20)["high"] > out["high"]
    MarketDay.objects.filter(day__gt=days[40]).delete()
    assert forecasts.for_market(5)["status"] == "NOT_ENOUGH"


def test_open_trade_scenarios_by_hand():
    episode = TradeEpisode.objects.create(
        strategy_key="PUT_CREDIT_SPREAD", instance_id=1, instance_name="x", instrument_symbol="NIFTY", asset_family="OPTION", execution_mode="PAPER",
        currency="INR", direction="NET_CREDIT", status="OPEN", opened_at=datetime(2026, 12, 17, tzinfo=UTC), net_pnl=-50, commissions=50,
        first_fill_execution_id="o", idempotency_key="o")
    for i, (side, strike, price) in enumerate((("SELL", 24800, 60), ("BUY", 24700, 35))):
        TradeEpisodeLeg.objects.create(episode=episode, instrument_id=i, symbol="L", right="P", strike=strike, expiration=date(2026, 12, 22),
                                       entry_side=side, entry_quantity=65, entry_avg_price=price)
    points = {p["move_pct"]: p["result"] for p in forecasts.open_trade_scenarios(episode, 25000)["points"]}
    assert points[0] == points[3] == (60 - 35) * 65 - 50           # both puts expire worthless: the credit is kept
    assert points[-3] == (60 - 35 - 100) * 65 - 50                 # below both strikes: the largest loss
    assert points[-1] == round((60 - 35 - 50) * 65 - 50, 2)        # 24,750 is halfway between the strikes
    TradeEpisodeLeg.objects.filter(instrument_id=1).update(expiration=date(2027, 1, 5))
    assert forecasts.open_trade_scenarios(TradeEpisode.objects.get(pk=episode.pk), 25000) is None


# ---- saving and scoring ----------------------------------------------------------------------------------------------
def _ist(day, hour, minute=0):
    from apps.intelligence.services.market_day import IST

    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


def test_morning_forecasts_are_saved_once_before_the_open_and_scored_when_the_days_are_over():
    days = weekdays(206)
    known = market(days[:200])
    row = trades(setup(first=days[0], last=days[199]), [(d, 650 if i % 3 else -1300) for i, d in enumerate(known[::5])])
    morning = days[200]
    assert "skipped" in forecasts.make_daily(_ist(morning, 9, 15)) and "skipped" in forecasts.make_daily(_ist(date(2026, 12, 12), 8))
    assert forecasts.make_daily(_ist(morning, 8))["made"] == 3       # the market, and both simple methods for the setup
    before = list(Forecast.objects.order_by("pk").values_list("low", "high"))
    trades(row, [(days[199], 99999)])
    assert forecasts.make_daily(_ist(morning, 8, 30))["made"] == 0
    assert before == list(Forecast.objects.order_by("pk").values_list("low", "high"))

    assert forecasts.score_due(_ist(days[204], 8)) == {"scored": 0}
    market(days[200:205], seed=9)
    trades(row, [(days[202], 6500), (days[205], 6500)], units=65)     # the second one closes after the five days
    StudySetup.objects.update(last_session=days[203])
    assert forecasts.score_due(_ist(days[205], 8))["scored"] == 1     # only the market: the replays have not caught up
    StudySetup.objects.update(last_session=days[204])
    assert forecasts.score_due(_ist(days[205], 8))["scored"] == 2
    scored = Forecast.objects.filter(target="SETUP").first()
    assert scored.actual == pytest.approx(6500) and scored.in_range is False
    assert forecasts.score_due(_ist(days[205], 9)) == {"scored": 0}


def test_a_real_strategys_forecast_is_scored_on_its_real_trades():
    days = weekdays(206)
    market(days)
    instance = _option_strategy()
    Forecast.objects.create(key="k", target="INSTANCE", method="LONG_RUN", strategy_key="IRON_CONDOR", instance_id=instance.pk, made_on=days[200],
                            horizon=5, status="RANGE", low=-100, middle=0, high=300)
    _real(instance, days[199], 1000)
    _real(instance, days[201], 120)
    _real(instance, days[204], 130, mode="LIVE")
    _real(instance, days[205], 1000)
    forecasts.score_due(_ist(days[205] + timedelta(days=1), 8))
    row = Forecast.objects.get()
    assert row.actual == pytest.approx(250) and row.in_range is True


def test_the_track_record_counts_one_forecast_a_week():
    from django.utils import timezone

    monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday() + 21)
    for i in range(10):
        Forecast.objects.create(key=str(i), target="SETUP", method="LONG_RUN", strategy_key="A", made_on=monday + timedelta(days=i + 2 * (i // 5)),
                                horizon=5, status="RANGE", low=0, middle=1, high=2, actual=1 if i == 0 else 9, in_range=i == 0, scored_at=timezone.now())
    record = forecasts.track_record()
    assert (record["forecasts"], record["right"], record["weeks"]) == (2, 1, 2)


# ---- strategy fit and ideas --------------------------------------------------------------------------------------------
def _fit_world(good=1, bad=-1):
    """40 weeks: a condor that always wins in ranges and a spread that always loses in them."""
    days = market(weekdays(200), kinds=["RANGE"] * 200)
    fridays = [d for d in days if d.weekday() == 4]
    rng = random.Random(3)
    trades(setup("IRON_CONDOR", first=days[0]), [(d, good * (900 + rng.random() * 400)) for d in fridays])
    trades(setup("PUT_CREDIT_SPREAD", first=days[0]), [(d, bad * (900 + rng.random() * 400)) for d in fridays])
    noise = setup("CALL_CREDIT_SPREAD", first=days[0])
    trades(noise, [(d, rng.choice([-1000, 1000])) for d in fridays])
    few = setup("IRON_BUTTERFLY", first=days[0])
    trades(few, [(d, 1000) for d in fridays[:5]])
    return days


def test_fit_needs_strong_evidence():
    _fit_world()
    verdicts = {key: row["verdict"] for (key, _, _), row in fit.table().items()}
    assert verdicts == {"IRON_CONDOR": "SUITS", "PUT_CREDIT_SPREAD": "DOES_NOT_SUIT", "CALL_CREDIT_SPREAD": "NOT_SURE", "IRON_BUTTERFLY": "NOT_SURE"}


def test_noise_alone_almost_never_gets_a_verdict():
    days = market(weekdays(250), kinds=[["RANGE", "UPTREND", "DOWNTREND", "HIGH_VOLATILITY"][(i // 5) % 4] for i in range(250)])
    rng = random.Random(2)
    for i in range(12):
        trades(setup(f"S{i}", first=days[0]), [(d, rng.gauss(0, 1000)) for d in days[1::2]])
    verdicts = [row["verdict"] for row in fit.table().values()]
    assert len(verdicts) == 48 and sum(v != "NOT_SURE" for v in verdicts) <= 2


def test_ideas_need_evidence_stay_at_two_and_do_not_repeat():
    _fit_world()
    instance = _option_strategy(key="PUT_CREDIT_SPREAD")
    now = _ist(date(2026, 12, 18), 8)
    assert ideas.make_daily(now) == {"made": 2} and ideas.make_daily(now) == {"made": 0}
    review, create = StrategyIdea.objects.order_by("pk")
    assert review.kind == "REVIEW" and review.instance_id == instance.pk and review.link == f"/strategies/{instance.pk}"
    assert create.kind == "CREATE" and create.link == "/strategies/new?definition=IRON_CONDOR&timeframe=15m&underlying=NIFTY&risk_profile=NEUTRAL"
    assert "100% won" in create.why and create.evidence["weeks"] == 39  # the first of 40 weeks has no earlier market day
    market([date(2026, 12, 18)], seed=4)
    assert ideas.make_daily(_ist(date(2026, 12, 21), 8)) == {"made": 0}    # same ideas within a week
    assert "skipped" in ideas.make_daily(_ist(date(2026, 12, 19), 8))      # Saturday


def test_no_idea_without_evidence_and_never_a_type_that_cannot_trade():
    days = market(weekdays(200))
    setup("LONG_ATM_STRADDLE", first=days[0])          # replayed, but never entered a trade
    assert ideas.candidates(_ist(date(2026, 12, 18), 8)) == []


# ---- the learning engine -----------------------------------------------------------------------------------------------
def _learning_world(signal, weeks=60):
    """Results that depend on the IV rank (signal) or on nothing at all (noise)."""
    days = weekdays(weeks * 5)
    rng = random.Random(8)
    level, numbers = 50.0, []
    for i in range(len(days)):
        if i % 5 == 0:
            level = rng.random() * 100
        numbers.append({"actual_volatility_pct": 12 + rng.random(), "iv_rank": level, "trend_strength_adx": 20 + rng.random(), "return_20_days_pct": rng.gauss(0, 2)})
    market(days, numbers=numbers)
    for n, key in enumerate(("IRON_CONDOR", "PUT_CREDIT_SPREAD", "CALL_CREDIT_SPREAD")):
        for timeframe in ("15m", "1h"):
            rows = []
            for i in range(5, len(days) - 1, 5):
                favourable = numbers[i - 1]["iv_rank"] > 50 if signal else rng.random() > 0.5
                rows.append((days[i + 2 + n % 3], 1000 if favourable == (rng.random() > 0.08) else -1000))
            trades(setup(key, timeframe, first=days[0]), rows)
    return days


def test_the_engine_finds_a_real_pattern_and_passes_its_exam():
    _learning_world(signal=True)
    result = learning.train()
    model = learning.latest("WIN_CHANCE")
    assert result["win_chance"] is True and model.passed and model.exam["low"] > 0 and model.exam["weeks"] >= 12
    row = StudySetup.objects.first()
    high, low = (learning.chance_for(row, {"actual_volatility_pct": 12.5, "iv_rank": v, "trend_strength_adx": 20.5, "return_20_days_pct": 0}) for v in (95, 5))
    assert high > 0.65 and low < 0.35
    progress = learning.progress()
    assert progress["unlocked"] is False                         # one passed exam is not enough
    assert [c["passed"] for c in progress["conditions"]] == [False, False, False, True, False]
    assert forecasts.preferred_method() != "ML"


def test_noise_does_not_pass_the_exam():
    _learning_world(signal=False)
    result = learning.train()
    assert result["win_chance"] is False and not learning.latest("WIN_CHANCE").passed


def test_exam_answers_never_reach_the_training():
    _learning_world(signal=True, weeks=45)
    data = learning.Data()
    end = data.questions()[3]
    market_before, names, won = data.examples(end)
    for row, daily, *_ in data.setups:
        daily[end:] = 12345.0
    again = data.examples(end)
    import numpy as np

    assert np.array_equal(market_before, again[0], equal_nan=True) and np.array_equal(won, again[2]) and names == again[1]


def test_it_unlocks_by_itself_and_locks_itself_again(monkeypatch):
    MlModel.objects.create(kind="WIN_CHANCE", version="a", trained_to=date(2026, 12, 17), examples=6000, weeks=120, passed=True, exam={"weeks": 60})
    monkeypatch.setattr(learning, "_real_progress", lambda: (70, 9))
    monkeypatch.setattr(learning, "silent_running", lambda: {"weeks": 9, "improvement": 0.02})
    assert learning.progress()["unlocked"] and forecasts.preferred_method() == "ML"
    monkeypatch.setattr(learning, "silent_running", lambda: {"weeks": 9, "improvement": -0.01})
    assert not learning.progress()["unlocked"] and forecasts.preferred_method() == "LONG_RUN"
    monkeypatch.setattr(learning, "silent_running", lambda: {"weeks": 9, "improvement": 0.02})
    MlModel.objects.create(kind="WIN_CHANCE", version="b", trained_to=date(2026, 12, 17), examples=6000, weeks=121, passed=False)
    assert not learning.progress()["unlocked"]


def test_silent_running_compares_the_same_mornings():
    from django.utils import timezone

    monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday() + 28)
    for week in range(3):
        for method, high in (("LONG_RUN", 100), ("ML", 60)):
            Forecast.objects.create(key=f"{week}{method}", target="SETUP", method=method, strategy_key="A", made_on=monday + timedelta(weeks=week), horizon=5,
                                    status="RANGE", low=0, middle=50, high=high, actual=50, in_range=True, scored_at=timezone.now())
    out = learning.silent_running()
    assert out["weeks"] == 3 and out["improvement"] > 0   # the narrower range that was also right is the better one


def test_volatility_exam_runs_and_is_honest_on_constant_volatility():
    market(weekdays(300))
    exam, parameters = learning.volatility_exam(forecasts.History())
    assert exam["weeks"] >= 30 and len(parameters["beta"]) == 5


# ---- tasks and endpoints -----------------------------------------------------------------------------------------------
def test_switched_off_means_nothing_happens(client, settings):
    settings.INTELLIGENCE_PREDICTIONS_ENABLED = False
    assert tasks.study_replays() == tasks.morning_forecasts() == {"skipped": "disabled"}
    for path in ("forecast/", "market/", "fit/", "ideas/", "learning/"):
        assert client.get(f"{API}/{path}").status_code == 503
    settings.INTELLIGENCE_PREDICTIONS_ENABLED, settings.INTELLIGENCE_KNOWLEDGE_ENABLED = True, False
    assert tasks.study_replays() == {"skipped": "disabled"}


def test_replays_stay_out_of_market_hours_and_failures_stay_inside(monkeypatch):
    ran = []
    monkeypatch.setattr(studies, "run_slice", lambda: ran.append(1) or {"status": "WORKING"})
    for hour, minute, day, expected in ((10, 0, 18, False), (16, 0, 18, False), (3, 0, 18, True), (11, 0, 19, True)):
        monkeypatch.setattr(tasks.timezone, "now", lambda h=hour, m=minute, d=day: _ist(date(2026, 12, d), h, m))
        assert ("skipped" not in tasks.study_replays()) is expected
    assert len(ran) == 2

    def broken():
        raise RuntimeError("database gone")

    monkeypatch.setattr(studies, "run_slice", broken)
    assert tasks.study_replays(force=True) == {"error": True}


def test_replays_run_on_the_backtest_worker_not_on_a_trading_one():
    from config.celery import app

    options = app.amqp.router.route({"queue": "backtest"}, "apps.intelligence.tasks.study_replays")
    assert options["queue"].name == "backtest"


def test_endpoints(client):
    days = market(weekdays(200))
    trades(setup(first=days[0]), [(d, 650 if i % 3 else -1300) for i, d in enumerate(days[::5])])
    instance = _option_strategy()
    data = client.get(f"{API}/forecast/?instance={instance.pk}").json()["data"]
    assert data["status"] == "RANGE" and data["track_record"]["forecasts"] == 0
    assert client.get(f"{API}/forecast/?strategy=iron_condor&horizon=20").json()["data"]["horizon"] == 20
    assert client.get(f"{API}/market/").json()["data"]["status"] == "RANGE"
    assert client.get(f"{API}/fit/").json()["data"]["rows"]
    learned = client.get(f"{API}/learning/").json()["data"]
    assert learned["unlocked"] is False and len(learned["conditions"]) == 5 and learned["replays"]["trades"] == 40
    for bad, code in (("forecast/?instance=999999", 404), ("forecast/?instance=x", 404), ("forecast/?strategy=NOPE", 404), ("market/?horizon=7", 400),
                      ("scenarios/999/", 404)):
        assert client.get(f"{API}/{bad}").status_code == code, bad


def test_deciding_on_an_idea_changes_only_the_idea(client):
    idea = StrategyIdea.objects.create(key="i", day=date(2026, 12, 18), kind="CREATE", strategy_key="IRON_CONDOR", title="t", why="w", risk="r")
    url = f"{API}/ideas/{idea.pk}/decide/"
    assert client.post(url, {"status": "FOLLOWED"}, content_type="application/json").status_code == 400  # needs an Idempotency-Key
    assert client.post(url, {"status": "X"}, content_type="application/json", HTTP_IDEMPOTENCY_KEY="a").status_code == 400
    assert client.post(url, {"status": "FOLLOWED"}, content_type="application/json", HTTP_IDEMPOTENCY_KEY="b").json()["data"]["status"] == "FOLLOWED"
    assert client.get(f"{API}/ideas/").json()["data"][0]["status"] == "FOLLOWED"
