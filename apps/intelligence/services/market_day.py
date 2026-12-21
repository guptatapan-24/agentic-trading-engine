"""Market type of each trading day, from the nightly market-history database (read-only). Plain arithmetic, no AI.

Every number for day D uses D's own candles and earlier days only, so a label may be used from the next morning on.
Kept separate from the Strategy Engine's regime; nothing in the trading path reads it.
"""
import logging
import math
from datetime import datetime, time, timedelta, timezone as dt_utc
from zoneinfo import ZoneInfo

from django.utils import timezone

logger = logging.getLogger(__name__)
METHOD_VERSION = "1"
IST = ZoneInfo("Asia/Kolkata")
UNDERLYING = "NIFTY"
# The strategies trade the index as "NIFTY50" (strategy_engine.broker_adapter); our market history and replays call it "NIFTY".
# Same mapping as apps.scorecard.benchmark.UNDERLYING_BY_SYMBOL.
SAME_INDEX = frozenset({"NIFTY", "NIFTY50", "NIFTY 50"})


def is_underlying(symbol):
    """True when an instrument symbol is the index our market history and replays describe."""
    return str(symbol or "").strip().upper() in SAME_INDEX
UPTREND, DOWNTREND, RANGE, QUIET_RANGE, HIGH_VOLATILITY, UNCLEAR = (
    "UPTREND", "DOWNTREND", "RANGE", "QUIET_RANGE", "HIGH_VOLATILITY", "UNCLEAR")
PLAIN = {UPTREND: "Uptrend", DOWNTREND: "Downtrend", RANGE: "Range", QUIET_RANGE: "Quiet range",
         HIGH_VOLATILITY: "High volatility", UNCLEAR: "Unclear"}
MIN_DAYS = 50                 # the 50-day average must exist
MIN_PERCENTILE_DAYS = 60
ADX_TREND, ADX_RANGE, EFFICIENCY_RANGE = 25, 20, 0.35
SHOCK_ATR, EXTREME_PERCENTILE, QUIET_PERCENTILE, MIN_CONFIDENCE = 1.5, 0.9, 0.25, 0.6

DAILY_SQL = """
SELECT (observed_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
       (array_agg(open ORDER BY observed_at))[1], max(high), min(low),
       (array_agg(close ORDER BY observed_at DESC))[1], count(*)
FROM index_underlying_candle WHERE underlying = %s AND observed_at < %s GROUP BY 1 ORDER BY 1"""
# Last reading of the day for the nearest expiry after that day: an option on its own expiry day says little.
CHAIN_SQL = """
SELECT DISTINCT ON (day) day, expiry, atm_iv, iv_rank_252, iv_percentile_252, realized_volatility_20, iv_rv_ratio,
       term_structure_slope, implied_move_one_session_pct
FROM (SELECT (observed_at AT TIME ZONE 'Asia/Kolkata')::date AS day, * FROM index_chain_feature
      WHERE underlying = %s AND observed_at < %s) t
WHERE expiry > day ORDER BY day, expiry, observed_at DESC"""


def _wilder(values, n):
    out, current = [], None
    for i, value in enumerate(values):
        if i + 1 < n:
            out.append(None)
            continue
        current = sum(values[:n]) / n if current is None else current + (value - current) / n
        out.append(current)
    return out


def _mean(values):
    return sum(values) / len(values)


def _percentile(value, history):
    """Share of earlier values below this one, 0 to 1."""
    return None if len(history) < MIN_PERCENTILE_DAYS else sum(h < value for h in history) / len(history)


def _round(value, digits=2):
    return None if value is None or not math.isfinite(value) else round(value, digits)


def classify(days):
    """days: [{day, open, high, low, close}] oldest first. Returns one {market_type, confidence, numbers} per day."""
    closes = [d["close"] for d in days]
    tr = [d["high"] - d["low"] if i == 0 else max(d["high"] - d["low"], abs(d["high"] - closes[i - 1]),
                                                 abs(d["low"] - closes[i - 1])) for i, d in enumerate(days)]
    up_moves = [0.0] + [days[i]["high"] - days[i - 1]["high"] for i in range(1, len(days))]
    down_moves = [0.0] + [days[i - 1]["low"] - days[i]["low"] for i in range(1, len(days))]
    plus_dm = [u if u > d and u > 0 else 0.0 for u, d in zip(up_moves, down_moves)]
    minus_dm = [d if d > u and d > 0 else 0.0 for u, d in zip(up_moves, down_moves)]
    atr, plus, minus = _wilder(tr, 14), _wilder(plus_dm, 14), _wilder(minus_dm, 14)
    dx = [abs(p - m) / (p + m) * 100 if a and p + m > 0 else 0.0 for a, p, m in zip(atr, plus, minus) if a is not None]
    adx = [None] * (len(days) - len(dx)) + _wilder(dx, 14)
    atr_pct = [a / c * 100 if a is not None else None for a, c in zip(atr, closes)]

    out = []
    for i in range(len(days)):
        if i + 1 < MIN_DAYS or adx[i] is None:
            out.append({"market_type": UNCLEAR, "confidence": 0.0, "numbers": {"days_of_history": i + 1}})
            continue
        close, sma20, sma50 = closes[i], _mean(closes[i - 19:i + 1]), _mean(closes[i - 49:i + 1])
        slope = sma20 - _mean(closes[i - 24:i - 4])
        roc20 = close / closes[i - 20] - 1
        path = sum(abs(closes[j] - closes[j - 1]) for j in range(i - 9, i + 1))
        efficiency = abs(close - closes[i - 10]) / path if path else 0.0
        votes = [close > sma20, sma20 > sma50, slope > 0, roc20 > 0, plus[i] > minus[i]]
        ups, downs = sum(votes), len(votes) - sum(votes)
        percentile = _percentile(atr_pct[i], [a for a in atr_pct[max(0, i - 252):i] if a is not None])
        shock = tr[i] / atr[i - 1]
        expanding = atr[i] > atr[i - 5]
        numbers = {
            "days_of_history": i + 1, "average_20": _round(sma20), "average_50": _round(sma50),
            "return_20_days_pct": _round(roc20 * 100), "trend_strength_adx": _round(adx[i], 1),
            "typical_daily_range_pct": _round(atr_pct[i]), "range_vs_past_year_pct": _round(percentile * 100, 0) if percentile is not None else None,
            "days_range_vs_typical": _round(shock), "straightness_10_days": _round(efficiency), "up_signals": ups, "down_signals": downs,
        }
        if shock > SHOCK_ATR:
            kind, confidence = HIGH_VOLATILITY, 1.0
        elif percentile is not None and percentile >= EXTREME_PERCENTILE and expanding:
            kind, confidence = HIGH_VOLATILITY, 0.8
        elif adx[i] >= ADX_TREND and max(ups, downs) >= 4:
            kind, confidence = (UPTREND if ups > downs else DOWNTREND), max(ups, downs) / 5
        else:
            sideways = [adx[i] < ADX_RANGE, efficiency <= EFFICIENCY_RANGE, abs(roc20 * 100) < 2 * atr_pct[i],
                        not expanding, 2 <= ups <= 3]
            trend, range_ = max(ups, downs) / 5 - 0.1, sum(sideways) / 5  # a trend without strength is worth a little less
            if range_ >= trend:
                kind, confidence = (QUIET_RANGE if percentile is not None and percentile <= QUIET_PERCENTILE else RANGE), range_
            else:
                kind, confidence = (UPTREND if ups > downs else DOWNTREND), trend
            if confidence < MIN_CONFIDENCE:
                kind = UNCLEAR
        out.append({"market_type": kind, "confidence": round(confidence, 2),
                    "numbers": {k: v for k, v in numbers.items() if v is not None}})
    return out


def _completed_before(now):
    """Start (UTC) of the first day that may be incomplete: today counts only after the market has closed."""
    local = now.astimezone(IST)
    day = local.date() + timedelta(days=1) if local.time() >= time(15, 45) else local.date()
    return datetime.combine(day, time(0), tzinfo=IST).astimezone(dt_utc.utc)


def _events():
    """High-impact Indian events and central-bank decisions per day, from stored outside context."""
    from apps.intelligence.models import ContextItem

    out = {}
    rows = ContextItem.objects.filter(kind="EVENT", event_time__isnull=False).filter(region__in=["IN", "US"])
    for item in rows.values("title", "event_time", "impact", "event_type", "region"):
        if item["impact"] == "high" or item["event_type"] == "CENTRAL_BANK":
            names = out.setdefault(item["event_time"].astimezone(IST).date(), [])
            label = f"{item['region']}: {item['title']}"[:140]
            if label not in names:
                names.append(label)
    return out


def refresh(underlying=UNDERLYING, now=None, provider=None):
    """Rebuild all days and store what changed. Raises RemoteFeatureUnavailable when the history cannot be read."""
    from apps.intelligence.models import MarketDay
    from apps.market_data.remote_features import RemoteFeatureProvider

    provider = provider or RemoteFeatureProvider()
    before = _completed_before(now or timezone.now())
    days = [dict(zip(("day", "open", "high", "low", "close", "minutes"), row))
            for row in provider._query(DAILY_SQL, (underlying, before))]
    chain = {row[0]: row[1:] for row in provider._query(CHAIN_SQL, (underlying, before))}
    events = _events()
    stored = {row.day: row for row in MarketDay.objects.filter(underlying=underlying)}
    written = 0
    for i, (day, label) in enumerate(zip(days, classify(days))):
        numbers = dict(label["numbers"], minutes_recorded=day["minutes"])
        if day["day"] in chain:
            expiry, iv, rank, pct, rv, ratio, slope, move = chain[day["day"]]
            numbers.update({k: v for k, v in {
                "option_expiry": expiry.isoformat(), "implied_volatility_pct": _round(iv * 100) if iv is not None else None,
                "iv_rank": _round(rank, 1) if rank is not None else None, "iv_percentile": _round(pct, 1) if pct is not None else None,
                "actual_volatility_pct": _round(rv * 100) if rv is not None else None,
                "implied_vs_actual": _round(ratio) if ratio is not None else None,
                "term_structure_slope": _round(slope) if slope is not None else None,
                "expected_move_one_day_pct": _round(move) if move is not None else None}.items() if v is not None})
        values = dict(market_type=label["market_type"], confidence=label["confidence"], open=day["open"], high=day["high"],
                      low=day["low"], close=day["close"], numbers=numbers,
                      change_pct=_round((day["close"] / days[i - 1]["close"] - 1) * 100) if i else None,
                      # Old events are pruned from outside context after 120 days: keep what was recorded at the time.
                      events=events.get(day["day"]) or getattr(stored.get(day["day"]), "events", []), method_version=METHOD_VERSION)
        row = stored.get(day["day"])
        if row is None or any(getattr(row, name) != value for name, value in values.items()):
            MarketDay.objects.update_or_create(underlying=underlying, day=day["day"], defaults=values)
            written += 1
    return {"days": len(days), "written": written, "latest": days[-1]["day"].isoformat() if days else None}


def known_before(moment, underlying=UNDERLYING):
    """The last completed day a decision at `moment` could have known, or None (also when the newest day is too old)."""
    from apps.intelligence.models import MarketDay

    day = moment.astimezone(IST).date()
    return MarketDay.objects.filter(underlying=underlying, day__lt=day, day__gte=day - timedelta(days=7)).order_by("-day").first()


def describe(row):
    """One plain sentence about a market day."""
    n = row.numbers
    text = f"{row.underlying} on {row.day:%d %b %Y}: {PLAIN.get(row.market_type, row.market_type).lower()}, closed at {row.close:,.0f}"
    if row.change_pct is not None:
        text += f" ({row.change_pct:+.2f}%)"
    if "iv_rank" in n:
        text += f", IV rank {n['iv_rank']:.0f}"
    return text + "."
