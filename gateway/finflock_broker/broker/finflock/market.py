"""Kite-backed MarketAccess for the executors, plus REST quote parsing and historical candles."""

import logging
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from .bars import resample
from .kite_client import KiteError, KiteTokenError, parse_kite_time
from .executor import MarketAccess
from .market_calendar import IST, session_bounds
from .quotes import Quote

logger = logging.getLogger(__name__)

#: Kite interval per engine timeframe (seconds). 1h is resampled from minutes
#: onto epoch-aligned windows, like the engine's own bar builder.
NATIVE_INTERVALS = {60: "minute", 300: "5minute", 900: "15minute", 86400: "day"}
#: Days per historical request. TODO-verify: Kite's documented page gives no
#: limit; these are the limits published on the Kite forum.
MAX_DAYS_PER_REQUEST = {"minute": 60, "5minute": 100, "15minute": 200, "60minute": 400, "day": 2000}


def _dec(value):
    if value in (None, ""):
        return None
    try:
        number = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return None
    return number if number.is_finite() else None


def quote_from_rest(token, data, received_at=None):
    depth = data.get("depth") or {}

    def levels(side):
        rows = []
        for level in depth.get(side) or []:
            price, quantity = _dec(level.get("price")), int(level.get("quantity") or 0)
            if price and price > 0 and quantity > 0:
                rows.append((price, quantity))
        return rows

    ohlc = data.get("ohlc") or {}
    stamp = data.get("timestamp")
    return Quote(
        token=int(token), last_price=_dec(data.get("last_price")), last_quantity=int(data.get("last_quantity") or 0),
        volume=int(data["volume"]) if data.get("volume") is not None else None,
        oi=int(data.get("oi") or data.get("open_interest") or 0) if (data.get("oi") is not None or data.get("open_interest") is not None) else None,
        bids=levels("buy"), asks=levels("sell"),
        lower_circuit=_dec(data.get("lower_circuit_limit")) or None, upper_circuit=_dec(data.get("upper_circuit_limit")) or None,
        close=_dec(ohlc.get("close")), exchange_time=parse_kite_time(stamp).astimezone(timezone.utc) if stamp else None,
        received_at=received_at or datetime.now(timezone.utc), source="rest")


def _ist_naive(moment):
    return moment.astimezone(IST).replace(tzinfo=None)


def fetch_candles(client, inst, seconds, start, end, *, now=None, continuous=False):
    """Closed candles (start_utc, o, h, l, c, v) for `seconds` windows between start and end (aware datetimes)."""
    now = now or datetime.now(timezone.utc)
    interval = NATIVE_INTERVALS.get(seconds, "minute" if seconds == 3600 else None)
    if interval is None:
        raise ValueError(f"Kite has no historical candles for {seconds}s bars")
    span = timedelta(days=MAX_DAYS_PER_REQUEST[interval])
    candles, cursor = {}, start
    while cursor < end:
        chunk_end = min(end, cursor + span)
        extra = {"continuous": True} if continuous else {}
        for row in client.historical(inst.token, interval, _ist_naive(cursor), _ist_naive(chunk_end), **extra):
            stamp = row[0]
            if interval == "day":
                local = stamp.astimezone(IST) if stamp.tzinfo else stamp
                stamp = datetime(local.year, local.month, local.day, tzinfo=timezone.utc)
            else:
                stamp = stamp.astimezone(timezone.utc)
            candles[stamp] = (stamp, *row[1:])
        cursor = chunk_end + timedelta(seconds=1)
    rows = sorted(candles.values(), key=lambda row: row[0])
    if seconds == 3600:
        rows = resample(rows, 3600)
    # A candle still forming is not a closed bar. A day candle (stamped 00:00 UTC of its IST date) closes at
    # 15:30 IST of that date, not 24h after its stamp.
    if interval == "day":
        return [row for row in rows if session_bounds(row[0].date())[1] <= now]
    width = timedelta(seconds=seconds)
    return [row for row in rows if row[0] + width <= now]


def warmup_lookback_days(count, seconds):
    if seconds >= 86400:
        bars_per_day = 1
    elif seconds == 3600:
        bars_per_day = 7
    else:
        bars_per_day = max(1, (375 * 60) // seconds)
    trading_days = math.ceil(max(1, count) / bars_per_day)
    return min(3000 if seconds >= 86400 else 400, trading_days * 7 // 5 + 5)


class KiteMarket(MarketAccess):
    def __init__(self, client, master, book, *, ticker=None, clock=None, stale_seconds=10):
        self.client, self.master, self.book, self.ticker = client, master, book, ticker
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.stale_seconds = stale_seconds
        self._circuits_day = {}

    def refresh(self, instruments):
        """One REST /quote call for these instruments; updates the book."""
        instruments = [inst for inst in instruments if inst is not None]
        if not instruments:
            return {}
        now = self.clock()
        data = self.client.quote([inst.key for inst in instruments])
        result = {}
        today = now.astimezone(IST).date()
        for inst in instruments:
            row = data.get(inst.key)
            if not row:
                continue
            quote = quote_from_rest(inst.token, row, now)
            self.book.update(quote)
            self._circuits_day[inst.token] = today
            result[inst.token] = self.book.get(inst.token)
        return result

    def quote(self, instrument, *, max_age_seconds=None):
        if instrument is None:
            return None
        max_age = self.stale_seconds if max_age_seconds is None else max_age_seconds
        now = self.clock()
        cached = self.book.get(instrument.token)
        circuits_known = self._circuits_day.get(instrument.token) == now.astimezone(IST).date() or instrument.is_index
        if cached is not None and cached.age_seconds(now) <= max_age and circuits_known:
            return cached
        try:
            fresh = self.refresh([instrument]).get(instrument.token)
        except KiteTokenError:
            raise
        except KiteError as exc:
            logger.warning("finflock REST quote failed for %s: %s", instrument.key, exc)
            fresh = None
        if fresh is not None:
            return fresh
        return cached if cached is not None and cached.age_seconds(now) <= max_age else None

    def cached_quote(self, token):
        return self.book.get(token) if token else None

    def underlying_price(self, contract):
        conid = (contract or {}).get("underlying_conid")
        inst = self.master.by_conid_or_none(conid) if conid else None
        if inst is None:
            return None
        quote = self.quote(inst, max_age_seconds=self.stale_seconds)
        return quote.last_price if quote is not None else None

    def underlying_close(self, contract, day):
        """Close of the underlying's daily candle for `day` (Kite), or None if it is not there yet."""
        conid = (contract or {}).get("underlying_conid")
        inst = self.master.by_conid_or_none(conid) if conid else None
        if inst is None:
            return None
        try:
            candles = self.client.historical(inst.token, "day", datetime(day.year, day.month, day.day),
                                             datetime(day.year, day.month, day.day, 23, 59, 59))
        except KiteTokenError:
            raise
        except KiteError as exc:
            logger.warning("finflock daily close unavailable for %s on %s: %s", inst.key, day, exc)
            return None
        for stamp, _open, _high, _low, close, _volume in candles:
            local = stamp.astimezone(IST) if stamp.tzinfo else stamp
            if local.date() == day:
                return close
        return None

    def underlying_daily_closes(self, contract, last_day, count):
        """Daily closes of a derivative's underlying up to and including `last_day`, oldest first, at most `count`."""
        conid = (contract or {}).get("underlying_conid")
        inst = self.master.by_conid_or_none(conid) if conid else None
        if inst is None:
            return []
        start = last_day - timedelta(days=count * 7 // 5 + 20)
        candles = self.client.historical(inst.token, "day", datetime(start.year, start.month, start.day),
                                         datetime(last_day.year, last_day.month, last_day.day, 23, 59, 59))
        closes = {}
        for stamp, _open, _high, _low, close, _volume in candles:
            local = stamp.astimezone(IST) if stamp.tzinfo else stamp
            if local.date() <= last_day:
                closes[local.date()] = close
        return [closes[day] for day in sorted(closes)][-count:]

    def ensure_streaming(self, instruments):
        if self.ticker is not None:
            self.ticker.subscribe([inst.token for inst in instruments if inst is not None])

    def basket_margin(self, legs):
        orders = [{"exchange": inst.exchange, "tradingsymbol": inst.tradingsymbol, "transaction_type": side,
                   "variety": "regular", "product": "NRML", "order_type": "MARKET", "quantity": int(quantity),
                   "price": float(price or 0), "trigger_price": 0} for inst, side, quantity, price in legs]
        return self.client.basket_margins(orders, consider_positions=False)

    def resolve(self, conid):
        return self.master.by_conid_or_none(conid)
