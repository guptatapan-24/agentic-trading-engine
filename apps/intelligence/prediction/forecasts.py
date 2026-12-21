"""Forecasts as honest ranges, saved every trading morning and scored once their days have passed. No AI.

Replays and real trades are never mixed into one number: the range comes from replays of the same strategy type (or from
the strategy's own real trades when no replay exists), and the real trades are counted and compared beside it.
"""
import logging
from bisect import bisect_left
from datetime import datetime, time, timedelta

from django.utils import timezone

from apps.intelligence.services.market_day import IST, UNDERLYING, is_underlying

from . import windows

logger = logging.getLogger(__name__)
HORIZONS = (1, 5, 10, 20)
DAILY_HORIZON = 5
MIN_TRADES, LOW_CONFIDENCE_BELOW = 8, 30
MADE_BEFORE = time(9, 15)
MARKET_MIN_DAYS = 60


class History:
    """Market days in order, with the state of each close."""

    def __init__(self, before=None):
        from apps.intelligence.models import MarketDay

        rows = MarketDay.objects.filter(underlying=UNDERLYING).order_by("day")
        if before:
            rows = rows.filter(day__lt=before)
        self.rows = list(rows)
        self.days = [row.day for row in self.rows]
        self.states = [windows.state_of(row.numbers) for row in self.rows]

    def index(self, day):
        return bisect_left(self.days, day)

    def daily(self, results):
        """results: [(closed_day, amount)] -> one amount per market day. A result on a day we have no market data for is
        booked on the next market day, so that nothing is lost."""
        out = [0.0] * len(self.days)
        for day, amount in results:
            i = self.index(day)
            if i < len(out):
                out[i] += amount
        return out


def current_units(instance=None):
    """(lots, lot size) of one NIFTY position today."""
    from apps.backtest.replay.data import lot_size_for

    lots = 1
    if instance is not None:
        try:
            lots = max(int(float((instance.parameters or {}).get("lots", 1))), 1)
        except (TypeError, ValueError):
            lots = 1
    return lots, lot_size_for(UNDERLYING, timezone.localdate(timezone=IST) + timedelta(days=7))


def setup_for(instance):
    """(study setup, what differs from the strategy's own settings) or (None, reason)."""
    from apps.intelligence.models import StudySetup

    if not is_underlying(instance.instrument.symbol):
        return None, f"Replays exist for {UNDERLYING} options only"
    rows = list(StudySetup.objects.filter(active=True, strategy_key=instance.definition.key).order_by("pk"))
    if not rows:
        return None, "This strategy type has no replays yet"
    profile = (instance.target_configuration or {}).get("risk_profile")
    minutes = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "1d": 375}
    wanted = minutes.get(instance.timeframe, 375)

    def different(row):
        own = instance.parameters or {}
        return sorted(k for k, v in row.parameters.items() if k != "lots" and k in own and str(own[k]) != str(v))

    best = min(rows, key=lambda row: (abs(minutes[row.timeframe] - wanted), row.risk_profile != profile, len(different(row)), row.pk))
    notes = [k.replace("_", " ") for k in different(best)]
    if best.timeframe != instance.timeframe:
        notes.insert(0, f"timeframe (replayed on {best.timeframe})")
    return best, notes


def setup_results(setup):
    """[(closed day, net per unit)] of one replayed setup, oldest first."""
    return [(day, float(net) / units) for day, net, units in
            setup.trades.order_by("closed_at").values_list("closed_day", "net_pnl", "units")]


def real_results(instance_id):
    """Clean finished real trades: [(closed day, net, units, mode, currency)], oldest first."""
    from apps.intelligence.knowledge import trades

    found = trades.search(instance_id=instance_id)
    problems = trades.problems_of(found)
    out = []
    for episode in reversed(found):
        if trades.is_serious(problems.get(episode.pk, [])) or episode.closed_at is None:
            continue
        quantities = [abs(leg.entry_quantity) for leg in episode.legs.all() if leg.entry_quantity]
        out.append((episode.closed_at.astimezone(IST).date(), float(episode.net_pnl), float(min(quantities)) if quantities else 1.0,
                    episode.execution_mode, episode.currency))
    return out


def confidence_of(trades, real):
    if trades < LOW_CONFIDENCE_BELOW:
        return "LOW"
    return "HIGH" if real >= LOW_CONFIDENCE_BELOW else "MEDIUM"


def compute(history, results, horizon, *, scale=1.0, method="LONG_RUN", first_day=None, end=None, seed=0, chance=None):
    """One forecast from [(closed day, amount)] results. `end` is the index of the first forecast session."""
    similar = method == "SIMILAR"
    end = len(history.days) if end is None else end
    start = history.index(first_day) if first_day else 0
    known = [(day, amount) for day, amount in results if end == len(history.days) or day < history.days[end]]
    if len(known) < MIN_TRADES:
        return {"status": "NOT_ENOUGH", "trades": len(known), "needed": MIN_TRADES}
    daily = history.daily(known)[start:]
    values, weights, kernel = windows.outcomes(daily, history.states[start:], end - start, horizon, similar, seed, chance)
    if len(values) < MIN_TRADES:
        return {"status": "NOT_ENOUGH", "trades": len(known), "needed": MIN_TRADES}
    low, middle, high = (v * scale for v in windows.weighted_quantiles(values, weights))
    length = min(horizon, windows.BLOCK)
    alike = set()
    for i in (kernel >= windows.SIMILAR).nonzero()[0] if similar else ():
        alike.update(range(int(i) + 1, int(i) + 1 + length))
    closed = [history.index(day) - start for day, _ in known]
    return {"status": "RANGE", "low": low, "middle": middle, "high": high, "trades": len(known),
            "chance_positive": float(weights[values > 0].sum() / weights.sum()),
            "chance_no_result": float(weights[values == 0].sum() / weights.sum()),
            "similar_trades": sum(i in alike for i in closed) if similar else None, "stretches": len(kernel)}


def simple_method():
    """Weighting by similar markets is used only while its exam on unseen weeks says it helps."""
    from .learning import latest

    exam = latest("SIMILARITY")
    return "SIMILAR" if exam is not None and exam.passed else "LONG_RUN"


def preferred_method():
    """The method people see. The learning engine is used only while every unlock condition holds."""
    from .learning import progress

    return "ML" if progress()["unlocked"] else simple_method()


def _chance(method, history, setup):
    """(method, chance) to compute with; falls back to the simple method when the engine does not know this setup."""
    if method != "ML":
        return method, None
    from .learning import chance_for

    chance = chance_for(setup, history.rows[-1].numbers) if history.rows else None
    return (simple_method(), None) if chance is None else (method, chance)


def for_instance(instance, horizon=DAILY_HORIZON, history=None, method=None):
    """The forecast of one real strategy, ready to show. Amounts are in the strategy's currency, after charges."""
    history = history or History()
    method = method or preferred_method()
    real = real_results(instance.pk)
    modes = {mode: sum(r[3] == mode for r in real) for mode in sorted({r[3] for r in real})}
    base = {"strategy_key": instance.definition.key, "instance_id": instance.pk, "name": instance.name, "horizon": horizon,
            "real_trades": len(real), "real_by_mode": modes}
    setup, notes = setup_for(instance)
    if setup is not None:
        lots, size = current_units(instance)
        scale = lots * size
        results = setup_results(setup)
        method, chance = _chance(method, history, setup)
        out = compute(history, results, horizon, scale=scale, method=method, first_day=setup.first_session, seed=instance.pk, chance=chance)
        out.update(source="REPLAY", method=method, currency="INR", replay_trades=len(results), setup_id=setup.pk, differs=notes,
                   risk_profile=setup.risk_profile, timeframe=setup.timeframe, lots=lots, lot_size=size,
                   largest_loss=_largest_loss(setup, scale))
        mine = [r for r in real if r[4] == "INR"]
        if len(mine) >= 5:
            same_days = [amount for day, amount in results if day >= mine[0][0]]
            out["real_vs_replay"] = {"real_average": sum(r[1] / r[2] for r in mine) / len(mine) * scale, "real_trades": len(mine),
                                     "replay_average": sum(same_days) / len(same_days) * scale if same_days else None,
                                     "replay_trades": len(same_days)}
    else:
        currencies = {r[4] for r in real}
        if len(currencies) > 1:
            out = {"status": "NOT_ENOUGH", "trades": len(real), "needed": MIN_TRADES}
        else:
            out = compute(history, [(r[0], r[1]) for r in real], horizon, first_day=real[0][0] if real else None, seed=instance.pk)
        out.update(source="REAL", method="LONG_RUN", currency=next(iter(currencies), "INR"), replay_trades=0, note=notes)
    if out["status"] == "RANGE":
        out["confidence"] = confidence_of(out["trades"], len(real))
    return {**base, **out}


def for_setup(setup, horizon=DAILY_HORIZON, history=None, method=None):
    """The forecast of a strategy type for one lot, from replays only."""
    history = history or History()
    method = method or preferred_method()
    _, size = current_units()
    results = setup_results(setup)
    method, chance = _chance(method, history, setup)
    out = compute(history, results, horizon, scale=size, method=method, first_day=setup.first_session, chance=chance)
    if out["status"] == "RANGE":
        out["confidence"] = confidence_of(out["trades"], 0)
    return {"strategy_key": setup.strategy_key, "risk_profile": setup.risk_profile, "timeframe": setup.timeframe, "horizon": horizon,
            "source": "REPLAY", "currency": "INR", "real_trades": 0, "replay_trades": len(results), "lots": 1, "lot_size": size,
            "method": method, "largest_loss": _largest_loss(setup, size), **out}


def _largest_loss(setup, scale):
    """The largest possible loss of one trade, from the last 20 replayed trades of this type."""
    recent = [float(loss) / units for loss, units in setup.trades.order_by("-closed_at").values_list("max_loss", "units")[:20] if loss is not None]
    return max(recent) * scale if recent else None


def for_market(horizon=DAILY_HORIZON, history=None, end=None):
    """Where NIFTY may be after `horizon` sessions: its own past moves, rescaled from the volatility then to today's."""
    import numpy as np

    history = history or History()
    end = len(history.rows) if end is None else end
    rows = history.rows[:end]
    if len(rows) < MARKET_MIN_DAYS + horizon:
        return {"status": "NOT_ENOUGH", "horizon": horizon, "days": len(rows), "needed": MARKET_MIN_DAYS + horizon}
    closes = np.array([row.close for row in rows])
    returns = np.diff(np.log(closes))
    volatility = np.array([np.std(returns[max(0, i - 20):i]) if i >= 10 else np.nan for i in range(len(closes))])
    moves = np.log(closes[horizon:] / closes[:-horizon]) / volatility[:-horizon]
    moves = moves[np.isfinite(moves)]
    low, middle, high = windows.weighted_quantiles(moves, np.ones(len(moves)))
    last, now = closes[-1], volatility[-1]
    level = lambda move: float(last * np.exp(move * now))  # noqa: E731
    return {"status": "RANGE", "horizon": horizon, "last_close": float(last), "last_day": rows[-1].day, "low": level(low), "middle": level(middle),
            "high": level(high), "chance_positive": float((moves > 0).mean()), "stretches": len(moves),
            "volatility_pct": round(float(now * np.sqrt(252) * 100), 2), "confidence": "MEDIUM" if len(moves) >= 200 else "LOW"}


# ---- saving and scoring ------------------------------------------------------------------------------------------------
def is_trading_day(day):
    from apps.market_data.ingestion_status import configured_holidays

    return day.weekday() < 5 and day not in configured_holidays()


def make_daily(now=None):
    """Save this morning's forecasts, once, before the market opens. Every method is saved, so that they
    can be compared: this is also the silent running of the learning engine."""
    from apps.intelligence.models import Forecast, StudySetup
    from apps.strategies.models import StrategyInstance

    local = (now or timezone.now()).astimezone(IST)
    day = local.date()
    if not is_trading_day(day) or local.time() >= MADE_BEFORE:
        return {"skipped": "not before the open of a trading day"}
    history = History(before=day)
    if not history.days or (day - history.days[-1]).days > 7:
        return {"skipped": "no recent market history"}
    made = 0

    def save(key, target, method, result, **identity):
        nonlocal made
        details = {k: v for k, v in result.items() if k not in ("status", "low", "middle", "high", "chance_positive", "confidence", "name", "last_day")}
        _, created = Forecast.objects.get_or_create(key=key, defaults=dict(
            target=target, method=method, made_on=day, horizon=result["horizon"], status=result["status"], low=result.get("low"),
            middle=result.get("middle"), high=result.get("high"), chance_positive=result.get("chance_positive"),
            confidence=result.get("confidence", ""), details=details, currency=result.get("currency", "INR"), **identity))
        made += created

    save(f"{day}:MARKET:{DAILY_HORIZON}", "MARKET", "LONG_RUN", for_market(history=history))
    from .learning import latest

    for method in ("SIMILAR", "LONG_RUN", *(["ML"] if latest("WIN_CHANCE") else [])):
        for setup in StudySetup.objects.filter(active=True, risk_profile__in=("NEUTRAL", "DEFAULT")):
            result = for_setup(setup, history=history, method=method)
            save(f"{day}:SETUP:{setup.strategy_key}:{setup.risk_profile}:{setup.timeframe}:{DAILY_HORIZON}:{method}", "SETUP", method, result,
                 strategy_key=setup.strategy_key, risk_profile=setup.risk_profile, timeframe=setup.timeframe)
        for instance in StrategyInstance.objects.filter(enabled=True).select_related("definition", "instrument"):
            result = for_instance(instance, history=history, method=method)
            save(f"{day}:INSTANCE:{instance.pk}:{DAILY_HORIZON}:{method}", "INSTANCE", method, result, strategy_key=instance.definition.key,
                 instance_id=instance.pk, instance_name=instance.name, risk_profile=result.get("risk_profile", ""), timeframe=instance.timeframe)
    return {"made": made}


def score_due(now=None):
    """Fill in what really happened for every saved range whose days are complete."""
    from apps.intelligence.models import Forecast, StudySetup

    history, scored = History(), 0
    if not history.days:
        return {"scored": 0}
    now = now or timezone.now()
    setups = {(s.strategy_key, s.risk_profile, s.timeframe): s for s in StudySetup.objects.filter(active=True)}
    cache = {}
    for row in Forecast.objects.filter(scored_at__isnull=True, status="RANGE", made_on__lte=history.days[-1]):
        first = history.index(row.made_on)
        days = history.days[first:first + row.horizon]
        if len(days) < row.horizon:
            continue
        if row.target == "MARKET":
            actual = history.rows[first + row.horizon - 1].close
        elif row.target == "SETUP":
            setup = setups.get((row.strategy_key, row.risk_profile, row.timeframe))
            if setup is None or setup.last_session is None or setup.last_session < days[-1]:
                continue
            results = cache.setdefault(("S", setup.pk), setup_results(setup))
            actual = sum(amount for day, amount in results if row.made_on <= day <= days[-1]) * row.details["lot_size"]
        else:
            # A real trade may be stored a little after its last fill: wait a day before judging.
            if now.astimezone(IST).date() <= days[-1]:
                continue
            results = cache.setdefault(("I", row.instance_id), real_results(row.instance_id))
            actual = sum(r[1] for r in results if row.made_on <= r[0] <= days[-1] and r[4] == row.currency)
        Forecast.objects.filter(pk=row.pk).update(actual=actual, in_range=row.low - 1e-6 <= actual <= row.high + 1e-6, scored_at=now)
        scored += 1
    return {"scored": scored}


def track_record(target=None, strategy_key=None, instance_id=None, weeks=26):
    """How often the shown range was right, one forecast per week (the week's first), so that weeks do not overlap."""
    from apps.intelligence.models import Forecast

    rows = Forecast.objects.filter(scored_at__isnull=False, horizon=DAILY_HORIZON, made_on__gte=timezone.localdate() - timedelta(weeks=weeks))
    for name, value in (("target", target), ("strategy_key", strategy_key), ("instance_id", instance_id)):
        if value:
            rows = rows.filter(**{name: value})
    if target != "MARKET":
        rows = rows.filter(method=preferred_method()).exclude(target="MARKET")
    first = {}
    for row in rows.order_by("made_on", "pk"):
        first.setdefault((row.target, row.strategy_key, row.risk_profile, row.timeframe, row.instance_id, row.made_on.isocalendar()[:2]), row)
    picked = list(first.values())
    return {"forecasts": len(picked), "right": sum(bool(row.in_range) for row in picked),
            "weeks": len({row.made_on.isocalendar()[:2] for row in picked}), "expected_share": round(windows.HIGH - windows.LOW, 2)}


def open_trade_scenarios(episode, spot, moves=(-3, -2, -1, 0, 1, 2, 3)):
    """What an open option trade pays if held to expiry and NIFTY ends at each level: exact arithmetic on its legs, before
    closing charges. None when it is not a single-expiry option trade."""
    legs = [leg for leg in episode.legs.all() if leg.entry_quantity > leg.exit_quantity]
    if not legs or any(leg.strike is None or leg.right not in ("C", "P") for leg in legs) or len({leg.expiration for leg in legs}) != 1:
        return None
    booked = float(episode.net_pnl)

    def result(level):
        total = booked
        for leg in legs:
            worth = max(level - float(leg.strike), 0) if leg.right == "C" else max(float(leg.strike) - level, 0)
            sign = 1 if leg.entry_side == "BUY" else -1
            total += sign * (worth - float(leg.entry_avg_price)) * float(leg.entry_quantity - leg.exit_quantity) * float(leg.multiplier)
        return round(total, 2)

    return {"expiry": legs[0].expiration, "spot": spot, "points": [{"move_pct": m, "level": round(spot * (1 + m / 100), 2),
                                                                    "result": result(spot * (1 + m / 100))} for m in moves]}
