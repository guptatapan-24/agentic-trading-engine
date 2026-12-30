"""Kite simulator: a stand-in for Kite Connect (REST and ticker) so the FinFlock broker runs without Zerodha.

Enabled with FINFLOCK_KITE_SIMULATOR=true, PAPER mode only. Only Kite's network side is replaced. The instrument
master, quotes, candles and ticks come from a seeded synthetic market. Everything behind them is the real code:
master parsing, the PaperExecutor and its fill engine, the 5-second bar builder, Black-76 greeks and the gateway
API. The login path is real too: the Backend pushes a token as usual (any well-formed token is accepted).

Market model (deterministic for a given seed, so warm-up history, REST quotes and live ticks agree, and a restart
does not make prices jump):

* Each underlying follows a daily log-return walk, anchored so that its close on ANCHOR_DATE is its reference
  price. INDIA VIX mean-reverts.
* Inside a session the minute closes form a Brownian bridge from the open (previous close times an overnight gap)
  to the day's close. Minute high and low extend the open/close by a random amount.
* Ticks follow each minute's open -> high/low -> close path, so 1-minute bars built from ticks match the
  historical minute candles.
* Futures are spot x e^(rT). Options are Black-76 on that forward, with an IV smile around the INDIA VIX level.
* Sessions follow market_calendar (09:15-15:30 IST, weekdays, NSE_TRADING_HOLIDAYS). There are no ticks outside a
  session, and REST quotes then show the last session's close, as Kite does.
"""

import csv
import hashlib
import io
import logging
import math
import os
import random
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from . import black76
from . import market_calendar as cal
from .kite_client import KiteError
from .quotes import Quote

logger = logging.getLogger(__name__)

MINUTES = 375  # 09:15-15:30
ANCHOR_DATE = date(2026, 12, 18)
HISTORY_START = date(2023, 1, 2)
HORIZON_DAYS = 400
INTERVAL_SECONDS = {"minute": 60, "3minute": 180, "5minute": 300, "10minute": 600, "15minute": 900,
                    "30minute": 1800, "60minute": 3600, "day": 86400}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
WEEKLY_MONTH = {**{m: str(m) for m in range(1, 10)}, 10: "O", 11: "N", 12: "D"}


def _truthy(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def enabled():
    return _truthy(os.getenv("FINFLOCK_KITE_SIMULATOR"))


@dataclass(frozen=True)
class Underlying:
    tradingsymbol: str
    name: str            # Kite `name` column
    token: int
    price: float         # close on ANCHOR_DATE
    vol: float           # annualised
    daily_volume: int    # shares a day; 0 for indices
    is_index: bool = False
    mean_revert: float = 0.0

    @property
    def key(self):
        return f"NSE:{self.tradingsymbol}"


#: Indices use their real Kite tokens; stock tokens are arbitrary but stable.
UNDERLYINGS = [
    Underlying("NIFTY 50", "NIFTY 50", 256265, 26000.0, 0.13, 0, True),
    Underlying("NIFTY BANK", "NIFTY BANK", 260105, 59000.0, 0.16, 0, True),
    Underlying("INDIA VIX", "INDIA VIX", 264969, 13.0, 0.80, 0, True, mean_revert=0.08),
    Underlying("RELIANCE", "RELIANCE INDUSTRIES", 738561, 1550.0, 0.22, 9_000_000),
    Underlying("TCS", "TATA CONSULTANCY SERV", 2953217, 3300.0, 0.20, 2_500_000),
    Underlying("HDFCBANK", "HDFC BANK", 341249, 990.0, 0.18, 14_000_000),
    Underlying("INFY", "INFOSYS", 408065, 1600.0, 0.24, 7_000_000),
    Underlying("ICICIBANK", "ICICI BANK", 1270529, 1380.0, 0.20, 10_000_000),
    Underlying("SBIN", "STATE BANK OF INDIA", 779521, 970.0, 0.25, 11_000_000),
    Underlying("ITC", "ITC", 424961, 405.0, 0.18, 12_000_000),
    Underlying("LT", "LARSEN & TOUBRO", 2939649, 4000.0, 0.22, 2_000_000),
    Underlying("AXISBANK", "AXIS BANK", 1510401, 1250.0, 0.24, 6_000_000),
    Underlying("KOTAKBANK", "KOTAK MAHINDRA BANK", 492033, 2150.0, 0.20, 3_000_000),
    Underlying("BHARTIARTL", "BHARTI AIRTEL", 2714625, 2100.0, 0.20, 5_000_000),
    Underlying("HINDUNILVR", "HINDUSTAN UNILEVER", 356865, 2350.0, 0.18, 1_500_000),
    Underlying("BAJFINANCE", "BAJAJ FINANCE", 81153, 1000.0, 0.30, 6_000_000),
    Underlying("MARUTI", "MARUTI SUZUKI INDIA", 2815745, 16500.0, 0.22, 400_000),
    Underlying("SUNPHARMA", "SUN PHARMACEUTICAL IND", 857857, 1800.0, 0.20, 2_000_000),
    Underlying("TITAN", "TITAN COMPANY", 897537, 3800.0, 0.22, 1_000_000),
    Underlying("WIPRO", "WIPRO", 969473, 260.0, 0.24, 9_000_000),
    Underlying("NTPC", "NTPC", 2977281, 330.0, 0.20, 12_000_000),
    Underlying("ONGC", "OIL AND NATURAL GAS CORP", 633601, 240.0, 0.24, 10_000_000),
    Underlying("TATASTEEL", "TATA STEEL", 895745, 165.0, 0.28, 30_000_000),
]

#: F&O name -> (underlying tradingsymbol, lot, strike step, strike band around the anchor price, weeklies?)
DERIVATIVES = {
    "NIFTY": ("NIFTY 50", 65, 50, 0.20, True),
    "BANKNIFTY": ("NIFTY BANK", 30, 100, 0.15, False),
}


@dataclass(frozen=True)
class SimInstrument:
    token: int
    tradingsymbol: str
    name: str
    exchange: str
    segment: str
    instrument_type: str   # EQ, CE, PE, FUT
    expiry: date | None
    strike: float
    tick: float
    lot: int
    underlying: Underlying

    @property
    def key(self):
        return f"{self.exchange}:{self.tradingsymbol}"

    @property
    def is_option(self):
        return self.instrument_type in {"CE", "PE"}

    @property
    def is_future(self):
        return self.instrument_type == "FUT"


def _tick_round(value, tick):
    if tick <= 0:
        return round(value, 2)
    steps = Decimal(str(value)) / Decimal(str(tick))
    return float(steps.quantize(Decimal(1), rounding=ROUND_HALF_UP) * Decimal(str(tick)))


def _dec(value):
    return Decimal(str(round(value, 2)))


def _strike_text(strike):
    return str(int(strike)) if float(strike).is_integer() else str(strike)


class SimMarket:
    """The synthetic market. Thread safe; one per process."""

    def __init__(self, seed=None, vol_scale=None, rate=None, holidays=None):
        self.seed = str(seed if seed is not None else os.getenv("FINFLOCK_SIM_SEED", "finflock-sim-1"))
        self.vol_scale = float(vol_scale if vol_scale is not None else os.getenv("FINFLOCK_SIM_VOL_SCALE", "1"))
        self.rate = float(rate if rate is not None else os.getenv("FINFLOCK_RISK_FREE_RATE", "0.065"))
        self.holidays = cal.configured_holidays() if holidays is None else frozenset(holidays)
        self.underlyings = {u.tradingsymbol: u for u in UNDERLYINGS}
        self.vix = self.underlyings["INDIA VIX"]
        self._lock = threading.RLock()
        self._walks = {}
        self._minutes = OrderedDict()
        self._daily = {}
        self._universe_day = None
        self._by_key, self._by_token = {}, {}
        days, current = [], HISTORY_START
        horizon = ANCHOR_DATE + timedelta(days=HORIZON_DAYS)
        while current <= horizon:
            if cal.is_trading_day(current, self.holidays):
                days.append(current)
            current += timedelta(days=1)
        self.days = days
        self.day_index = {d: i for i, d in enumerate(days)}
        for u in UNDERLYINGS:
            inst = SimInstrument(u.token, u.tradingsymbol, u.name, "NSE", "INDICES" if u.is_index else "NSE", "EQ",
                                 None, 0.0, 0.05, 0 if u.is_index else 1, u)
            self._by_key[inst.key], self._by_token[inst.token] = inst, inst

    # ------------------------------------------------------------ randomness
    def _rng(self, *parts):
        digest = hashlib.sha256(":".join(str(p) for p in (self.seed,) + parts).encode()).digest()
        return random.Random(int.from_bytes(digest[:8], "big"))

    def _unit(self, *parts):
        digest = hashlib.sha256(":".join(str(p) for p in (self.seed,) + parts).encode()).digest()
        return int.from_bytes(digest[:6], "big") / float(1 << 48)

    # ------------------------------------------------------------ daily walk
    def _daily_sigma(self, u):
        return u.vol * self.vol_scale / math.sqrt(252.0)

    def _walk(self, u):
        """(log close, overnight gap) per trading day, anchored to the reference price."""
        with self._lock:
            walk = self._walks.get(u.tradingsymbol)
            if walk is not None:
                return walk
            sigma = self._daily_sigma(u)
            closes, gaps, level = [], [], 0.0
            for day in self.days:
                rng = self._rng("day", u.tradingsymbol, day.isoformat())
                shock, gap = rng.gauss(0.0, sigma), rng.gauss(0.0, 0.3 * sigma)
                level = level * (1.0 - u.mean_revert) + shock if u.mean_revert else level + shock
                closes.append(level)
                gaps.append(gap)
            anchor = self.day_index.get(ANCHOR_DATE)
            if anchor is None:
                anchor = max(i for i, d in enumerate(self.days) if d <= ANCHOR_DATE)
            offset = math.log(u.price) - closes[anchor]
            walk = ([value + offset for value in closes], gaps)
            self._walks[u.tradingsymbol] = walk
            return walk

    def minutes(self, u, day):
        """375 minute rows (open, high, low, close, volume, t_high, t_low) for one trading day."""
        cache_key = (u.tradingsymbol, day)
        with self._lock:
            rows = self._minutes.get(cache_key)
            if rows is not None:
                self._minutes.move_to_end(cache_key)
                return rows
        index = self.day_index[day]
        closes, gaps = self._walk(u)
        log_close = closes[index]
        log_open = (closes[index - 1] if index else log_close) + gaps[index]
        rng = self._rng("minutes", u.tradingsymbol, day.isoformat())
        sigma_m = self._daily_sigma(u) * math.sqrt(0.75 / MINUTES)
        path, total = [0.0], 0.0
        for _ in range(MINUTES):
            total += rng.gauss(0.0, sigma_m)
            path.append(total)
        tick = 0.05
        previous = _tick_round(math.exp(log_open), tick)
        rows = []
        for i in range(1, MINUTES + 1):
            frac = i / MINUTES
            close = _tick_round(math.exp(log_open + (log_close - log_open) * frac + path[i] - path[-1] * frac), tick)
            if i == MINUTES:
                close = _tick_round(math.exp(log_close), tick)
            high = _tick_round(max(previous, close) * math.exp(abs(rng.gauss(0.0, 0.6 * sigma_m))), tick)
            low = _tick_round(min(previous, close) * math.exp(-abs(rng.gauss(0.0, 0.6 * sigma_m))), tick)
            high, low = max(high, previous, close), min(low, previous, close)
            if u.daily_volume:
                shape = 1.0 + 1.5 * ((i - 188) / 188.0) ** 2
                volume = max(1, int(u.daily_volume / MINUTES * shape / 1.5 * math.exp(rng.gauss(0.0, 0.4))))
            else:
                volume = 0
            rows.append((previous, high, low, close, volume, rng.uniform(0.1, 0.9), rng.uniform(0.1, 0.9)))
            previous = close
        with self._lock:
            self._minutes[cache_key] = rows
            while len(self._minutes) > 400:
                self._minutes.popitem(last=False)
        return rows

    def daily(self, u, day):
        """(open, high, low, close, volume) of a full trading day."""
        cache_key = (u.tradingsymbol, day)
        with self._lock:
            row = self._daily.get(cache_key)
        if row is None:
            rows = self.minutes(u, day)
            row = (rows[0][0], max(r[1] for r in rows), min(r[2] for r in rows), rows[-1][3], sum(r[4] for r in rows))
            with self._lock:
                self._daily[cache_key] = row
        return row

    # ------------------------------------------------------------ point-in-time prices
    def _session_position(self, moment):
        """(day, minute index, fraction of the minute) inside a session, or None."""
        local = cal.to_ist(moment)
        if not cal.is_trading_day(local.date(), self.holidays) or local.date() not in self.day_index:
            return None
        start, end = cal.session_bounds(local.date())
        if not start <= moment < end:
            return None
        seconds = (moment - start).total_seconds()
        return local.date(), int(seconds // 60), (seconds % 60) / 60.0

    def last_session(self, moment):
        """The latest trading day whose session has started on or before `moment`."""
        local = cal.to_ist(moment)
        day = local.date()
        start, _end = cal.session_bounds(day)
        if not (cal.is_trading_day(day, self.holidays) and moment >= start):
            day -= timedelta(days=1)
            while not cal.is_trading_day(day, self.holidays):
                day -= timedelta(days=1)
        return day

    def previous_session(self, day):
        index = self.day_index.get(day)
        return self.days[index - 1] if index else day - timedelta(days=1)

    def spot(self, u, moment):
        """(price, cumulative day volume, in_session) of an underlying at `moment`."""
        position = self._session_position(moment)
        if position is None:
            day = self.last_session(moment)
            row = self.daily(u, day)
            return row[3], row[4], False
        day, i, frac = position
        rows = self.minutes(u, day)
        open_, high, low, close, volume, t_high, t_low = rows[i]
        anchors = sorted([(0.0, open_), (t_high, high), (t_low, low), (1.0, close)])
        price = close
        for (t0, p0), (t1, p1) in zip(anchors, anchors[1:]):
            if t0 <= frac <= t1:
                span = (frac - t0) / (t1 - t0) if t1 > t0 else 0.0
                wiggle = (self._unit("wiggle", u.tradingsymbol, int(moment.timestamp())) - 0.5) * 0.3 * (high - low)
                price = p0 + (p1 - p0) * span + wiggle * math.sin(math.pi * span)
                break
        price = min(high, max(low, _tick_round(price, 0.05)))
        cumulative = sum(r[4] for r in rows[:i]) + int(volume * frac)
        return price, cumulative, True

    def prev_close(self, u, moment):
        day = self.last_session(moment)
        return self.daily(u, self.previous_session(day))[3]

    def atm_vol(self, moment):
        return max(0.06, self.spot(self.vix, moment)[0] / 100.0)

    def option_vol(self, inst, forward, years, atm):
        base = atm * (1.0 + 0.15 * math.exp(-years * 365.0 / 7.0))
        x = math.log(inst.strike / forward) / (base * math.sqrt(max(years, 1.0 / 365.0)))
        return min(3.0 * base, max(0.5 * base, base * (1.0 - 0.10 * x + 0.05 * x * x)))

    def derivative_price(self, inst, spot, moment, atm=None):
        if moment >= cal.expiry_close(inst.expiry):
            years = 0.0
        else:
            years = black76.years_between(moment, cal.expiry_close(inst.expiry))
        forward = spot * math.exp(self.rate * years)
        if inst.is_future:
            return _tick_round(forward, inst.tick)
        atm = atm if atm is not None else self.atm_vol(moment)
        vol = self.option_vol(inst, forward, years, atm) if years > 0 else 0.0
        premium = black76.black76_price(forward, inst.strike, years, self.rate, vol, inst.instrument_type == "CE")
        return max(inst.tick, _tick_round(premium, inst.tick))

    # ------------------------------------------------------------ instruments
    def _expiry(self, tuesday):
        day = tuesday
        while not cal.is_trading_day(day, self.holidays):
            day -= timedelta(days=1)
        return day

    def _expiries(self, today):
        weekly = sorted({self._expiry(today - timedelta(days=12) + timedelta(days=offset))
                         for offset in range(0, 140)
                         if (today - timedelta(days=12) + timedelta(days=offset)).weekday() == 1})
        monthly = {}
        for expiry in weekly:
            monthly[(expiry.year, expiry.month)] = max(expiry, monthly.get((expiry.year, expiry.month), expiry))
        return weekly, sorted(monthly.values())

    def _token(self, key):
        return 100_000_000 + int(hashlib.sha256(f"sim-token:{key}".encode()).hexdigest()[:12], 16) % 2_000_000_000

    def build_universe(self, today):
        """Every contract listed or recently expired around `today` (stable symbols and tokens)."""
        with self._lock:
            if self._universe_day == today:
                return
            weekly, monthly = self._expiries(today)
            for name, (underlying_symbol, lot, step, band, has_weekly) in DERIVATIVES.items():
                u = self.underlyings[underlying_symbol]
                months = [e for e in monthly if today - timedelta(days=12) <= e <= today + timedelta(days=100)][:4]
                weeks = [e for e in weekly if today - timedelta(days=12) <= e <= today + timedelta(days=40)] if has_weekly else []
                low = math.floor(u.price * (1 - band) / step) * step
                high = math.ceil(u.price * (1 + band) / step) * step
                strikes = [float(k) for k in range(int(low), int(high) + 1, int(step))]
                for expiry in sorted(set(months) | set(weeks)):
                    is_monthly = expiry in months
                    yy = expiry.strftime("%y")
                    prefix = f"{name}{yy}{MONTHS[expiry.month - 1]}" if is_monthly else \
                        f"{name}{yy}{WEEKLY_MONTH[expiry.month]}{expiry.day:02d}"
                    for strike in strikes:
                        for kind in ("CE", "PE"):
                            symbol = f"{prefix}{_strike_text(strike)}{kind}"
                            self._add(SimInstrument(self._token(f"NFO:{symbol}"), symbol, name, "NFO", "NFO-OPT", kind,
                                                    expiry, strike, 0.05, lot, u))
                for expiry in months[:4]:
                    symbol = f"{name}{expiry.strftime('%y')}{MONTHS[expiry.month - 1]}FUT"
                    self._add(SimInstrument(self._token(f"NFO:{symbol}"), symbol, name, "NFO", "NFO-FUT", "FUT",
                                            expiry, 0.0, 0.10, lot, u))
            self._universe_day = today

    def _add(self, inst):
        self._by_key.setdefault(inst.key, inst)
        self._by_token.setdefault(inst.token, inst)

    def by_key(self, key):
        return self._by_key.get(key)

    def by_token(self, token):
        return self._by_token.get(int(token))

    def master_csv(self, now):
        today = cal.to_ist(now).date()
        self.build_universe(today)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["instrument_token", "exchange_token", "tradingsymbol", "name", "last_price", "expiry",
                         "strike", "tick_size", "lot_size", "instrument_type", "segment", "exchange"])
        with self._lock:
            instruments = list(self._by_token.values())
        for inst in sorted(instruments, key=lambda item: (item.exchange, item.tradingsymbol)):
            if inst.expiry is not None and inst.expiry < today:
                continue
            writer.writerow([inst.token, inst.token >> 8, inst.tradingsymbol, inst.name, 0,
                             inst.expiry.isoformat() if inst.expiry else "", _strike_text(inst.strike) if inst.is_option else "0",
                             inst.tick if not (inst.segment == "INDICES") else 0, inst.lot, inst.instrument_type,
                             inst.segment, inst.exchange])
        return out.getvalue()

    # ------------------------------------------------------------ quotes
    def snapshot(self, inst, moment):
        """Everything a quote needs: price, prev close, volume, oi, depth, last trade time."""
        u = inst.underlying
        spot, spot_volume, live = self.spot(u, moment)
        if inst.segment in {"INDICES", "NSE"}:
            price, prev, volume = spot, self.prev_close(u, moment), spot_volume
        else:
            atm = self.atm_vol(moment)
            price = self.derivative_price(inst, spot, moment, atm)
            prev_day = self.previous_session(self.last_session(moment))
            prev_moment = cal.session_bounds(prev_day)[1] - timedelta(seconds=1)
            prev = self.derivative_price(inst, self.daily(u, prev_day)[3], prev_moment, self.atm_vol(prev_moment))
            elapsed = (moment - cal.session_bounds(self.last_session(moment))[0]).total_seconds()
            fraction = min(1.0, max(0.0, elapsed / (MINUTES * 60.0))) if live else 1.0
            moneyness = abs(math.log(inst.strike / spot)) if inst.is_option and spot > 0 else 0.0
            liquidity = math.exp(-moneyness * 25.0)
            lots = int(4000 * liquidity) + 20 if inst.is_option else 8000
            volume = int(lots * inst.lot * (0.2 + fraction))
        stamp = moment if live else cal.session_bounds(self.last_session(moment))[1] - timedelta(seconds=1)
        return price, prev, volume, live, stamp

    def depth(self, inst, price, moment):
        if inst.segment == "INDICES":
            return [], []
        tick = inst.tick
        if inst.is_option:
            half = max(tick, _tick_round(price * 0.0007, tick))
        elif inst.is_future:
            half = 2 * tick
        else:
            half = max(tick, _tick_round(price * 0.00005, tick))
        bid, ask = max(tick, _tick_round(price - half, tick)), _tick_round(price + half, tick)
        if ask <= bid:
            ask = _tick_round(bid + tick, tick)
        second = int(moment.timestamp())
        bids, asks = [], []
        unit = inst.lot if inst.lot > 1 else 1
        base = 12 if inst.is_option or inst.is_future else max(20, inst.underlying.daily_volume // 20_000)
        for level in range(5):
            size_b = unit * (1 + int(base * (0.5 + self._unit("bid", inst.token, second, level))))
            size_a = unit * (1 + int(base * (0.5 + self._unit("ask", inst.token, second, level))))
            if bid - level * tick > 0:
                bids.append((_tick_round(bid - level * tick, tick), size_b))
            asks.append((_tick_round(ask + level * tick, tick), size_a))
        return bids, asks

    def rest_quote(self, inst, moment):
        price, prev, volume, live, stamp = self.snapshot(inst, moment)
        bids, asks = self.depth(inst, price, moment)
        if inst.segment == "INDICES":
            lower = upper = 0
        elif inst.is_option:
            lower, upper = 0.05, _tick_round(prev * 4 + 200, 0.05)
        else:
            lower, upper = _tick_round(prev * 0.8, inst.tick), _tick_round(prev * 1.2, inst.tick)
        local = cal.to_ist(stamp).strftime("%Y-%m-%d %H:%M:%S")
        data = {
            "instrument_token": inst.token, "timestamp": local, "last_trade_time": local,
            "last_price": price, "last_quantity": inst.lot or 0, "average_price": price,
            "volume": volume if inst.segment != "INDICES" else 0, "buy_quantity": sum(q for _p, q in bids),
            "sell_quantity": sum(q for _p, q in asks), "net_change": round(price - prev, 2),
            "ohlc": {"open": prev, "high": max(prev, price), "low": min(prev, price), "close": prev},
            "lower_circuit_limit": lower, "upper_circuit_limit": upper,
            "depth": {"buy": [{"price": p, "quantity": q, "orders": 1} for p, q in bids],
                      "sell": [{"price": p, "quantity": q, "orders": 1} for p, q in asks]},
        }
        if inst.is_option or inst.is_future:
            moneyness = abs(math.log(inst.strike / inst.underlying.price)) if inst.is_option else 0.0
            data["oi"] = int(inst.lot * (2000 * math.exp(-moneyness * 20.0) + 10))
        return data

    def tick_quote(self, inst, moment):
        price, prev, volume, live, _stamp = self.snapshot(inst, moment)
        if not live:
            return None
        bids, asks = self.depth(inst, price, moment)
        index = inst.segment == "INDICES"
        return Quote(token=inst.token, last_price=Decimal(str(price)), last_quantity=0 if index else (inst.lot or 1),
                     volume=None if index else int(volume), bids=[(Decimal(str(p)), q) for p, q in bids],
                     asks=[(Decimal(str(p)), q) for p, q in asks], close=Decimal(str(prev)),
                     exchange_time=moment, received_at=moment, source="ticker")

    # ------------------------------------------------------------ candles
    def candles(self, inst, interval, start, end, now):
        """Kite-style candles [(start IST aware, o, h, l, c, v)] for start <= candle start <= end, closed by `now`."""
        seconds = INTERVAL_SECONDS.get(interval)
        if seconds is None:
            raise KiteError(f"invalid interval {interval}", status=400, error_type="InputException")
        start = start if start.tzinfo else start.replace(tzinfo=cal.IST)
        end = end if end.tzinfo else end.replace(tzinfo=cal.IST)
        u = inst.underlying
        rows = []
        day = cal.to_ist(start).date()
        last_day = min(cal.to_ist(end).date(), cal.to_ist(now).date())
        while day <= last_day:
            if day in self.day_index:
                rows.extend(self._day_candles(inst, u, day, seconds, now))
            day += timedelta(days=1)
        return [row for row in rows if start <= row[0] <= end]

    def _day_candles(self, inst, u, day, seconds, now):
        session_start, _session_end = cal.session_bounds(day)
        minutes = self.minutes(u, day)
        done = MINUTES
        if now < session_start + timedelta(minutes=MINUTES):
            done = max(0, int((now - session_start).total_seconds() // 60))
        if done <= 0:
            return []
        if seconds == 86400:
            groups = [(datetime(day.year, day.month, day.day, tzinfo=cal.IST), minutes[:done])]
        else:
            per = seconds // 60
            groups = []
            for first in range(0, done, per):
                chunk = minutes[first:min(first + per, done)]
                groups.append((cal.to_ist(session_start + timedelta(minutes=first)), chunk))
        out = []
        derivative = inst.segment not in {"INDICES", "NSE"}
        for stamp, chunk in groups:
            o, h, l, c = chunk[0][0], max(r[1] for r in chunk), min(r[2] for r in chunk), chunk[-1][3]
            v = sum(r[4] for r in chunk)
            if derivative:
                begin = stamp if seconds != 86400 else cal.to_ist(session_start)
                finish = begin + timedelta(minutes=len(chunk))
                atm = self.atm_vol(begin)
                prices = [self.derivative_price(inst, s, when, atm) for s, when in
                          ((o, begin), (h, begin), (l, begin), (c, finish))]
                o, c = prices[0], prices[3]
                h, l = max(prices), min(prices)
                v = inst.lot * len(chunk) * 40
            out.append((stamp, _dec(o), _dec(h), _dec(l), _dec(c), Decimal(int(v))))
        return out


_MARKET = None
_MARKET_LOCK = threading.Lock()


def market():
    global _MARKET
    with _MARKET_LOCK:
        if _MARKET is None:
            _MARKET = SimMarket()
            logger.warning("finflock Kite SIMULATOR active (seed=%s, vol_scale=%s): prices are synthetic",
                           _MARKET.seed, _MARKET.vol_scale)
        return _MARKET


class SimKiteClient:
    """Same methods as KiteClient, answered by the simulator."""

    def __init__(self, api_key, access_token, *, sim=None, clock=None):
        if not api_key or not access_token:
            raise KiteError("Kite login required", status=403, error_type="TokenException")
        self.api_key = api_key
        self.sim = sim or market()
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def profile(self):
        return {"user_id": "SIM", "user_name": "Kite simulator", "broker": "ZERODHA", "exchanges": ["NSE", "NFO"]}

    def instruments_csv(self):
        return self.sim.master_csv(self.clock())

    def quote(self, keys):
        now = self.clock()
        self.sim.build_universe(cal.to_ist(now).date())
        result = {}
        for key in dict.fromkeys(keys):
            inst = self.sim.by_key(key)
            if inst is not None:
                result[key] = self.sim.rest_quote(inst, now)
        return result

    def historical(self, token, interval, start, end, *, oi=False, continuous=False):
        # Simulated futures are spot x e^(rT) every day, so their history is already continuous.
        inst = self.sim.by_token(token)
        if inst is None:
            raise KiteError("invalid token", status=400, error_type="InputException")
        return self.sim.candles(inst, interval, start, end, self.clock())

    def basket_margins(self, orders, *, consider_positions=False):
        """Kite's /margins/basket answered by the margin model on the simulated market (margin plan M4).

        final = the basket with its hedge benefit; initial = each order margined alone; orders = one row per order.
        option_premium is net (+ paid, - received), as Kite reports it. Positions are never considered."""
        from .margin_model import Leg, MarginConfig, MarketSnapshot, ZerodhaMarginCalculator, ewma_vol

        now = self.clock()
        today = cal.to_ist(now).date()
        self.sim.build_universe(today)
        if not orders:
            raise KiteError("Kite simulator: the basket has no orders", status=400, error_type="InputException")
        legs, rows = [], []
        for order in orders:
            inst = self.sim.by_key(f"{order.get('exchange')}:{order.get('tradingsymbol')}")
            if inst is None or not (inst.is_option or inst.is_future):
                raise KiteError(f"Kite simulator: no F&O contract {order.get('tradingsymbol')}", status=400,
                                error_type="InputException")
            sign = 1 if str(order.get("transaction_type")).upper() == "BUY" else -1
            price = self.sim.snapshot(inst, now)[0]
            legs.append(Leg(inst.underlying.name.split(" ")[0] if inst.underlying.is_index else inst.name,
                            inst.expiry, inst.instrument_type, float(inst.strike or 0), sign * int(order["quantity"]),
                            float(price), lot_size=inst.lot))
            rows.append((order, inst))
        calc = ZerodhaMarginCalculator(cfg=MarginConfig.from_env())
        markets = {}

        def market_for(u):
            if u.tradingsymbol not in markets:
                closes = [self.sim.daily(u, day)[3] for day in self.sim.days if day < today][-260:]
                sigma = ewma_vol(closes) if len(closes) >= 2 else (None, None)
                markets[u.tradingsymbol] = MarketSnapshot(now=now, spot=self.sim.spot(u, now)[0],
                                                          prev_close=self.sim.prev_close(u, now),
                                                          sigma_daily=sigma[0], sigma_annual=sigma[1])
            return markets[u.tradingsymbol]

        def block(result):
            premium = result.premium_paid - result.premium_received
            return {"type": "", "span": round(result.span, 2), "exposure": round(result.exposure, 2),
                    "option_premium": round(premium, 2), "additional": round(result.expiry_day_elm, 2),
                    "bo": 0, "cash": 0, "var": 0, "pnl": {"realised": 0, "unrealised": 0}, "leverage": 1,
                    "total": round(result.blocked + premium, 2)}

        def add(blocks):
            out = {key: 0 for key in ("span", "exposure", "option_premium", "additional", "total")}
            for item in blocks:
                for key in out:
                    out[key] += item[key]
            return {**blocks[0], **{key: round(value, 2) for key, value in out.items()}} if blocks else {}

        per_order = []
        for leg, (order, inst) in zip(legs, rows):
            result = calc.margin([leg], market_for(inst.underlying), standalone=False)
            per_order.append({**block(result), "tradingsymbol": inst.tradingsymbol, "exchange": inst.exchange})
        groups = {}
        for leg, (_order, inst) in zip(legs, rows):
            groups.setdefault(inst.underlying.tradingsymbol, (inst.underlying, []))[1].append(leg)
        final = add([block(calc.margin(group, market_for(u), standalone=False)) for u, group in groups.values()])
        initial = add([{key: row[key] for key in ("span", "exposure", "option_premium", "additional", "total")}
                       for row in per_order])
        return {"initial": initial, "final": final, "orders": per_order}


class SimKiteTicker:
    """Same interface as KiteTicker: pushes simulated full-mode quotes for subscribed tokens during a session."""

    def __init__(self, api_key, access_token, on_quotes, *, sim=None, interval=None, clock=None):
        self.on_quotes = on_quotes
        self.sim = sim or market()
        self.interval = float(interval if interval is not None else os.getenv("FINFLOCK_SIM_TICK_SECONDS", "1"))
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._tokens = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.connected = False
        self.auth_failed = False
        self.last_message_at = None
        self.last_error = ""

    def subscribe(self, tokens):
        tokens = {int(token) for token in tokens} - {0}
        with self._lock:
            new = tokens - self._tokens
            self._tokens |= tokens
        return new

    def unsubscribe(self, tokens):
        with self._lock:
            self._tokens -= {int(token) for token in tokens}

    @property
    def tokens(self):
        with self._lock:
            return set(self._tokens)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="kite-sim-ticker", daemon=True)
        self._thread.start()
        self.connected = True

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.connected = False

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def _run(self):
        while not self._stop.is_set():
            started = time.monotonic()
            now = self.clock()
            try:
                if cal.is_market_open(now, self.sim.holidays):
                    quotes = []
                    for token in sorted(self.tokens):
                        inst = self.sim.by_token(token)
                        quote = self.sim.tick_quote(inst, now) if inst is not None else None
                        if quote is not None:
                            quotes.append(quote)
                    if quotes:
                        self.last_message_at = time.monotonic()
                        self.on_quotes(quotes)
            except Exception:  # noqa: BLE001 -- never kill the ticker thread
                logger.exception("finflock simulator tick failed")
            self._stop.wait(max(0.05, self.interval - (time.monotonic() - started)))


def factories():
    """(client_factory, ticker_factory) for FinFlockBrokerAdapter."""
    return (lambda key, token: SimKiteClient(key, token),
            lambda key, token, callback: SimKiteTicker(key, token, callback))
