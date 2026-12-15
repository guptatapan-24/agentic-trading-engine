"""Read-only access to the historical market data in the remote TimescaleDB.

Uses the same read-only URL (`REMOTE_FEATURE_DB_URL`, the `app_ro` role) and the same connection rules as the live
`RemoteFeatureProvider`, which this subclasses without changing. Every statement carries a timeout so a long backtest can
never hold up the nightly ingestion that writes to the same database.

Point-in-time rule, applied here and nowhere else: a 1-minute candle stamped `t` becomes usable at
`floor(t, minute) + 1 minute`. That is correct whether the feed stamps a candle with its start (09:38:00) or with its last
tick (09:38:59), so no decision can see a price before its minute has closed.
"""

from __future__ import annotations

import threading
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings

from apps.market_data.remote_features import RemoteFeatureProvider, RemoteFeatureUnavailable, _number

IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)


# Exchange lot size by first contract expiry it applies to. The candle table's `contract_multiplier` is empty and
# `index_contract_spec` holds an unverified placeholder, so the replay carries its own table (override with the
# BACKTEST_LOT_SIZES setting: {"NIFTY": [["2000-01-01", 75], ["2025-12-31", 65]]}). NSE cut NIFTY from 75 to 65 for
# contracts expiring after 30 Dec 2025.
DEFAULT_LOT_SIZES = {
    "NIFTY": [["2000-01-01", 75], ["2025-12-31", 65]],
}


def lot_size_for(symbol: str, expiry: date) -> int:
    table = getattr(settings, "BACKTEST_LOT_SIZES", None) or DEFAULT_LOT_SIZES
    size = 0
    for start, value in sorted(table.get(str(symbol).upper(), []), key=lambda item: item[0]):
        if expiry >= date.fromisoformat(str(start)):
            size = int(value)
    return size


def available_at(stamp: datetime) -> datetime:
    return stamp.replace(second=0, microsecond=0) + timedelta(minutes=1)


class TimescaleReader(RemoteFeatureProvider):
    """`RemoteFeatureProvider` plus the option-candle and ingestion-ledger reads the replay needs.

    A backtest issues thousands of reads, so each thread keeps one open read-only connection instead of opening a new
    TLS connection per query (the live provider's pattern, which costs ~0.3 s a read). `close()` releases them.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._local = threading.local()
        self._connections = []
        self._lock = threading.Lock()

    def _query(self, query, arguments):
        connection = getattr(self._local, "connection", None)
        if connection is None or connection.closed:
            connection = self._local.connection = self._connect()
            with self._lock:
                self._connections.append(connection)
        try:
            with connection.cursor() as cursor:
                cursor.execute(query, arguments)
                return cursor.fetchall()
        except RemoteFeatureUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - psycopg raises several unrelated types
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass
            self._local.connection = None
            raise RemoteFeatureUnavailable(f"Remote feature query failed: {exc}") from exc

    def close(self):
        with self._lock:
            for connection in self._connections:
                try:
                    connection.close()
                except Exception:  # noqa: BLE001
                    pass
            self._connections.clear()

    def _connect(self):
        import psycopg

        timeout_ms = int(getattr(settings, "BACKTEST_STATEMENT_TIMEOUT_MS", 120000))
        try:
            return psycopg.connect(
                self.url,
                connect_timeout=int(getattr(settings, "REMOTE_FEATURE_CONNECT_TIMEOUT", 10)),
                autocommit=True,
                options=f"-c statement_timeout={timeout_ms} -c default_transaction_read_only=on",
            )
        except Exception as exc:  # noqa: BLE001 - psycopg raises several unrelated types
            raise RemoteFeatureUnavailable(f"Remote market-data database is unavailable: {exc}") from exc

    def completed_sessions(self, start: date, end: date) -> list[date]:
        rows = self._query(
            "SELECT DISTINCT session_date FROM nfo_ingestion_batch "
            "WHERE state = 'COMPLETE' AND session_date >= %s AND session_date <= %s ORDER BY session_date",
            (start, end),
        )
        return [row[0] for row in rows]

    def history_bounds(self):
        rows = self._query(
            "SELECT MIN(session_date), MAX(session_date) FROM nfo_ingestion_batch WHERE state = 'COMPLETE'", (),
        )
        return rows[0] if rows else (None, None)

    def daily_bars(self, symbol: str, start: date, end: date):
        """Per-session OHLCV of the 1-minute underlying candles, oldest first.

        `rps.daily_features` reduces whatever candles it is given to one row per session (first open, highest high,
        lowest low, last close, summed volume). Reducing here first and handing it the daily rows gives the same frame
        it builds from the minutes live reads, at a fraction of the transfer.
        """
        rows = self._query(
            "SELECT (observed_at AT TIME ZONE 'Asia/Kolkata')::date AS session, "
            "  (array_agg(COALESCE(open, close) ORDER BY observed_at))[1], MAX(COALESCE(high, close)), "
            "  MIN(COALESCE(low, close)), (array_agg(close ORDER BY observed_at DESC))[1], SUM(volume) "
            "FROM index_underlying_candle "
            "WHERE underlying = %s AND close IS NOT NULL AND observed_at >= %s AND observed_at < %s "
            "GROUP BY 1 ORDER BY 1",
            (symbol, datetime.combine(start, time(0, 0), tzinfo=IST),
             datetime.combine(end + timedelta(days=1), time(0, 0), tzinfo=IST)),
        )
        return [{
            "session": session, "window_end": datetime.combine(session, SESSION_CLOSE, tzinfo=IST),
            "open": open_, "high": high, "low": low, "close": close, "volume": volume,
        } for session, open_, high, low, close, volume in rows]

    def underlying_minutes(self, symbol: str, session: date):
        start = datetime.combine(session, time(0, 0), tzinfo=IST)
        return self._query(
            "SELECT observed_at, close FROM index_underlying_candle "
            "WHERE underlying = %s AND observed_at >= %s AND observed_at < %s ORDER BY observed_at",
            (symbol, start, start + timedelta(days=1)),
        )

    def session_expiries(self, symbol: str, session: date) -> list[date]:
        start = datetime.combine(session, time(0, 0), tzinfo=IST)
        rows = self._query(
            "SELECT DISTINCT expiry FROM index_option_candle "
            "WHERE underlying = %s AND observed_at >= %s AND observed_at < %s ORDER BY expiry",
            (symbol, start, start + timedelta(days=1)),
        )
        return [row[0] for row in rows]

    OPTION_COLUMNS = ("observed_at, ticker, strike, option_type, close, volume, open_interest, derived_iv, delta, "
                      "contract_multiplier")

    def option_candles(self, symbol: str, session: date, expiry: date, low=None, high=None):
        """One session's candles of one expiry; only strikes in [low, high] when a band is given."""
        start = datetime.combine(session, time(0, 0), tzinfo=IST)
        band = " AND strike >= %s AND strike <= %s" if low is not None and high is not None else ""
        arguments = (symbol, expiry, start, start + timedelta(days=1)) + ((low, high) if band else ())
        return self._query(
            f"SELECT {self.OPTION_COLUMNS} FROM index_option_candle "
            f"WHERE underlying = %s AND expiry = %s AND observed_at >= %s AND observed_at < %s{band} "
            "ORDER BY observed_at",
            arguments,
        )

    def contract_candles(self, symbol: str, session: date, expiry: date, strike, right: str):
        """One contract's candles for one session (a held leg the strike band did not cover)."""
        start = datetime.combine(session, time(0, 0), tzinfo=IST)
        return self._query(
            f"SELECT {self.OPTION_COLUMNS} FROM index_option_candle "
            "WHERE underlying = %s AND expiry = %s AND strike = %s AND option_type = %s "
            "AND observed_at >= %s AND observed_at < %s ORDER BY observed_at",
            (symbol, expiry, float(strike), "CALL" if right == "C" else "PUT", start, start + timedelta(days=1)),
        )

    def chain_feature_table(self, symbol: str, start: date, end: date) -> dict:
        """Every session's chain-feature row in [start, end), chosen exactly as `chain_features` chooses it.

        Live asks, per decision, for the last row of the latest session strictly before the decision day (front expiry,
        latest observation). One query here returns that row for every session; `chain_features_before` then picks the
        latest session strictly before each decision day, which is the same answer without a query per day.
        """
        rows = self._query(
            "SELECT DISTINCT ON (observed_at::date) observed_at::date, atm_iv, iv_rank_252, iv_percentile_252, "
            "  realized_volatility_20, iv_rv_ratio, term_structure_slope, put_25d_iv, call_25d_iv "
            "FROM index_chain_feature "
            "WHERE underlying = %s AND observed_at::date >= %s AND observed_at::date < %s "
            "  AND expiry >= observed_at::date "
            "ORDER BY observed_at::date DESC, expiry ASC, observed_at DESC",
            (symbol, start, end),
        )
        table = {}
        for (session, atm_iv, iv_rank, iv_percentile, realized, iv_rv, term_structure, put_25d, call_25d) in rows:
            table[session] = {
                "session_date": session,
                "atm_iv": _number(atm_iv),
                "iv_rank_252": _number(iv_rank),
                "iv_percentile_252": _number(iv_percentile),
                "realized_volatility_20": _number(realized),
                "iv_rv_ratio": _number(iv_rv),
                "term_structure_slope": _number(term_structure),
                "skew_25d": (_number(put_25d) - _number(call_25d)
                             if put_25d is not None and call_25d is not None else None),
            }
        return table


def chain_features_before(table: dict, day: date):
    earlier = [session for session in table if session < day]
    return table[max(earlier)] if earlier else None


@dataclass
class Candle:
    ready: datetime          # when the candle may be used (see `available_at`)
    close: Decimal
    cumulative_volume: int   # session-to-date, the meaning a live quote's volume has
    open_interest: int
    iv: Decimal | None
    delta: Decimal | None
    lot_size: int


@dataclass
class Contract:
    ticker: str
    expiry: date
    strike: Decimal
    right: str                       # "C" or "P"
    candles: list[Candle] = field(default_factory=list)
    _ready: list[datetime] = field(default_factory=list, repr=False)

    def latest(self, at: datetime, max_age: timedelta):
        """The newest candle usable at `at`, or None when there is none or it is older than `max_age`."""
        index = bisect_right(self._ready, at) - 1
        if index < 0:
            return None
        candle = self.candles[index]
        return candle if at - candle.ready <= max_age else None

    def next_after(self, at: datetime, max_wait: timedelta):
        """The first candle that becomes usable strictly after `at`, within `max_wait` (the fill candle)."""
        index = bisect_right(self._ready, at)
        if index >= len(self.candles):
            return None
        candle = self.candles[index]
        return candle if candle.ready - at <= max_wait else None


def _decimal(value):
    return None if value is None else Decimal(str(value))


def build_contracts(rows, expiry: date, *, default_lot_size: int = 0) -> dict[tuple[Decimal, str], Contract]:
    contracts: dict[tuple[Decimal, str], Contract] = {}
    for observed_at, ticker, strike, option_type, close, volume, oi, iv, delta, multiplier in rows:
        if close is None or close <= 0:
            continue
        right = "C" if str(option_type).upper().startswith("C") else "P"
        key = (Decimal(str(strike)), right)
        contract = contracts.get(key)
        if contract is None:
            contract = contracts[key] = Contract(ticker=str(ticker), expiry=expiry, strike=key[0], right=right)
        previous = contract.candles[-1].cumulative_volume if contract.candles else 0
        stamp = observed_at.astimezone(IST)
        contract.candles.append(Candle(
            ready=available_at(stamp), close=Decimal(str(close)),
            cumulative_volume=previous + int(volume or 0), open_interest=int(oi or 0),
            iv=_decimal(iv), delta=_decimal(delta), lot_size=int(multiplier or 0) or default_lot_size,
        ))
        contract._ready.append(contract.candles[-1].ready)
    return contracts


FROZEN_MINUTES = 3        # the stored spot repeating the same value this many minutes in a row counts as frozen
PARITY_MAX_AGE = timedelta(minutes=2)


@dataclass
class SessionData:
    """One trading session: the spot path, the listed expiries, and option contracts loaded per expiry on first use
    (live only ever reads the nearest expiry in its DTE window, a far one for calendars, and the held expiry).

    Spot repair: the stored index series sometimes repeats one value for many minutes (16 Nov - 4 Dec 2026 it stood
    still every day from about 15:14 to 15:28) while the options kept trading. Live reads a moving broker feed there,
    so feeding the frozen value to the exit gate would make it see a dead feed live never saw. For those minutes only,
    spot is read off the same minute's at-the-money call and put of the nearest expiry by put-call parity
    (spot = strike + call - put). Every repaired minute is counted (`repaired_minutes`) and reported with the run.
    """

    session: date
    spot_ready: list[datetime]
    spot_close: list[Decimal]
    expiries: list[date]
    loader: object = None
    contract_loader: object = None
    repair_spot: bool = True
    _contracts: dict = field(default_factory=dict, repr=False)
    _frozen: list = field(default_factory=list, repr=False)
    _repaired: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        closes = self.spot_close
        self._frozen = [index >= FROZEN_MINUTES - 1 and all(closes[index - k] == closes[index]
                                                            for k in range(1, FROZEN_MINUTES))
                        for index in range(len(closes))]
        # The whole frozen run is repaired, including its first minutes, once the run is long enough to be a freeze.
        for index in range(len(closes) - 1, 0, -1):
            if self._frozen[index] and closes[index - 1] == closes[index]:
                self._frozen[index - 1] = True

    def contracts(self, expiry: date) -> dict[tuple[Decimal, str], Contract]:
        if expiry not in self._contracts:
            self._contracts[expiry] = self.loader(expiry) if self.loader else {}
        return self._contracts[expiry]

    def contract(self, expiry: date, strike, right: str):
        """One contract; one outside the loaded strike band (a held leg after a big move) is fetched on its own."""
        contracts = self.contracts(expiry)
        key = (Decimal(str(strike)), right)
        if key not in contracts and self.contract_loader is not None:
            contracts[key] = self.contract_loader(expiry, key[0], right).get(key)
        return contracts.get(key)

    def stored_spot_at(self, at: datetime):
        index = bisect_right(self.spot_ready, at) - 1
        return self.spot_close[index] if index >= 0 else None

    def spot_at(self, at: datetime):
        index = bisect_right(self.spot_ready, at) - 1
        if index < 0:
            return None
        if self.repair_spot and self._frozen[index]:
            repaired = self._parity_spot(at, self.spot_close[index])
            if repaired is not None:
                self._repaired[self.spot_ready[index]] = repaired
                return repaired
        return self.spot_close[index]

    def _parity_spot(self, at: datetime, near: Decimal):
        expiries = [expiry for expiry in self.expiries if expiry >= self.session]
        if not expiries:
            return None
        contracts = self.contracts(expiries[0])
        strikes = sorted({strike for strike, _ in contracts}, key=lambda value: abs(value - near))
        for strike in strikes[:4]:
            call, put = contracts.get((strike, "C")), contracts.get((strike, "P"))
            call = call.latest(at, PARITY_MAX_AGE) if call else None
            put = put.latest(at, PARITY_MAX_AGE) if put else None
            if call is not None and put is not None:
                return (strike + call.close - put.close).quantize(Decimal("0.05"))
        return None

    @property
    def repaired_minutes(self) -> int:
        return len(self._repaired)

    def last_spot(self):
        return self.spot_close[-1] if self.spot_close else None


def load_session(reader: TimescaleReader, symbol: str, session: date, *, strike_pad=None) -> SessionData:
    """A session's spot and expiries now; option candles per expiry on first use, limited to strikes within
    `strike_pad` points of the day's spot range (the live chain only ever holds the strikes nearest spot)."""
    minutes = reader.underlying_minutes(symbol, session)
    closes = [Decimal(str(close)) for _, close in minutes]
    pad = Decimal(str(strike_pad if strike_pad is not None else getattr(settings, "BACKTEST_STRIKE_PAD", 1200)))
    low = float(min(closes) - pad) if closes and pad > 0 else None
    high = float(max(closes) + pad) if closes and pad > 0 else None
    return SessionData(
        session=session,
        spot_ready=[available_at(stamp.astimezone(IST)) for stamp, _ in minutes],
        spot_close=closes,
        expiries=reader.session_expiries(symbol, session),
        loader=lambda expiry: build_contracts(reader.option_candles(symbol, session, expiry, low, high), expiry,
                                             default_lot_size=lot_size_for(symbol, expiry)),
        contract_loader=lambda expiry, strike, right: build_contracts(
            reader.contract_candles(symbol, session, expiry, strike, right), expiry,
            default_lot_size=lot_size_for(symbol, expiry)),
    )
