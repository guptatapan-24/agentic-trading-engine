"""Tick -> 5-second bar aggregation and candle resampling.

Windows are aligned to the Unix epoch (`stamp - stamp % seconds`, UTC), the
same rule the engine's Flink bar builder uses, so a gateway bar and an engine
bucket always describe the same interval. Daily candles start at 00:00 UTC of
the session date (the IST session lies inside that UTC day).
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

logger = logging.getLogger(__name__)
TIMEFRAME_SECONDS = {"5s": 5, "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "1d": 86400}


def timeframe_seconds(value):
    text = str(value or "").strip().lower()
    if text in TIMEFRAME_SECONDS:
        return TIMEFRAME_SECONDS[text]
    raise ValueError(f"Unsupported market-data timeframe {value}")


def window_start(moment, seconds):
    stamp = int(moment.timestamp())
    return datetime.fromtimestamp(stamp - stamp % seconds, tz=timezone.utc)


@dataclass
class Bar:
    token: int
    start: datetime
    seconds: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Decimal(0)

    @property
    def end(self):
        return self.start + timedelta(seconds=self.seconds)

    def merge(self, price, volume=Decimal(0)):
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        self.close = price
        self.volume += volume


class TickBarAggregator:
    """Builds closed 5 s bars per instrument token from ticks.

    A bar closes when a tick of a later window arrives, or when `flush(now)`
    runs `grace_seconds` after its window ended. Volume is the increase of the
    cumulative day volume; ticks for an already closed window are dropped.
    """

    def __init__(self, seconds=5, grace_seconds=1.0):
        self.seconds = seconds
        self.grace = timedelta(seconds=grace_seconds)
        self.open_bars = {}
        self.last_volume = {}
        self.closed_until = {}
        self.late_ticks = 0  # ticks dropped because their window had already closed
        self.late_ticks_by_token = {}

    def on_tick(self, token, price, moment, cumulative_volume=None):
        if price is None or price <= 0:
            return []
        token = int(token)
        start = window_start(moment, self.seconds)
        closed = []
        if self.closed_until.get(token) and start < self.closed_until[token]:
            self._count_late(token, moment)
            return []
        volume = Decimal(0)
        if cumulative_volume is not None:
            previous = self.last_volume.get(token)
            if previous is not None and cumulative_volume >= previous:
                volume = Decimal(cumulative_volume - previous)
            self.last_volume[token] = cumulative_volume
        current = self.open_bars.get(token)
        if current is not None and current.start != start:
            if start < current.start:
                self._count_late(token, moment)
                return []
            closed.append(self._close(token))
            current = None
        if current is None:
            self.open_bars[token] = Bar(token, start, self.seconds, price, price, price, price, volume)
        else:
            current.merge(price, volume)
        return closed

    def _count_late(self, token, moment):
        self.late_ticks += 1
        self.late_ticks_by_token[token] = self.late_ticks_by_token.get(token, 0) + 1
        if self.late_ticks == 1 or self.late_ticks % 100 == 0:
            logger.warning("finflock bar builder dropped %s late tick(s); latest token=%s exchange time=%s",
                           self.late_ticks, token, moment.isoformat())

    def _close(self, token):
        bar = self.open_bars.pop(token)
        self.closed_until[token] = bar.end
        return bar

    def flush(self, now):
        closed = []
        for token in list(self.open_bars):
            if now >= self.open_bars[token].end + self.grace:
                closed.append(self._close(token))
        return closed


def resample(candles, seconds):
    """Group (start, o, h, l, c, v) candles into epoch-aligned windows of `seconds`."""
    result = {}
    for start, open_, high, low, close, volume in sorted(candles, key=lambda row: row[0]):
        bucket = window_start(start, seconds)
        bar = result.get(bucket)
        if bar is None:
            result[bucket] = [bucket, open_, high, low, close, volume]
        else:
            bar[2] = max(bar[2], high)
            bar[3] = min(bar[3], low)
            bar[4] = close
            bar[5] += volume
    return [tuple(row) for row in sorted(result.values(), key=lambda row: row[0])]
