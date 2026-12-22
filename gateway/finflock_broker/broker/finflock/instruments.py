"""Kite instrument master: daily CSV cache, search, exact qualification and option chains.

Rows are turned into the same contract-row shape the IBKR gateway returns
(`_contract_data`), so the Backend records them unchanged. Quantities are in
Kite units (shares / option units), exactly as IBKR reported NSE options:
multiplier 1, min_size = size_increment = lot size (NIFTY: 65), so the
engine's lot_size, plugin lot math and strike x multiplier collateral are
unchanged.
"""

import csv
import io
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .conids import (
    DERIVATIVE_EXCHANGE, EQUITY_EXCHANGES, FNO_EXCHANGES, UNDERLYING_EXCHANGE, engine_symbol_for_index,
    engine_underlying_for_fno_name, fno_name_for_engine, kite_conid, kite_index_for_engine,
)
from .market_calendar import IST, expiry_close

logger = logging.getLogger(__name__)

KEPT_EXCHANGES = EQUITY_EXCHANGES | FNO_EXCHANGES
#: Kite refreshes the master once a day before the open (about 08:30 IST).
MASTER_REFRESH_TIME = time(8, 30)


def clean_decimal(value):
    """A Decimal string without exponent or trailing zeros ('26000', '0.05')."""
    if value in (None, ""):
        return None
    number = Decimal(str(value)).normalize()
    text = format(number, "f")
    return "0" if text in {"-0", ""} else text


@dataclass(slots=True)
class KiteInstrument:
    token: int
    exchange_token: int
    tradingsymbol: str
    name: str
    expiry: date | None
    strike: Decimal
    tick_size: Decimal
    lot_size: int
    instrument_type: str
    segment: str
    exchange: str

    @property
    def conid(self):
        return kite_conid(self.exchange, self.tradingsymbol)

    @property
    def key(self):
        return f"{self.exchange}:{self.tradingsymbol}"

    @property
    def is_index(self):
        return self.segment == "INDICES"

    @property
    def kind(self):
        """EQ, IND, FUT or OPT."""
        if self.is_index:
            return "IND"
        if self.instrument_type in {"CE", "PE"}:
            return "OPT"
        if self.instrument_type == "FUT":
            return "FUT"
        return "EQ"

    @property
    def right(self):
        return {"CE": "C", "PE": "P"}.get(self.instrument_type)

    @property
    def is_derivative(self):
        return self.kind in {"OPT", "FUT"}


def contract_row(inst, *, underlying=None):
    """IBKR-shaped contract row for one master instrument."""
    kind = inst.kind
    row = {
        "conid": inst.conid, "local_symbol": inst.tradingsymbol, "exchange": inst.exchange,
        "primary_exchange": inst.exchange, "currency": "INR", "description": inst.name or inst.tradingsymbol,
        "expiration": None, "strike": None, "right": None, "multiplier": None, "trading_class": "",
        "underlying_conid": None, "min_tick": float(inst.tick_size) if inst.tick_size else None,
        "min_size": None, "size_increment": None, "trading_hours": "", "time_zone": "Asia/Kolkata",
        "kite_instrument_token": inst.token, "kite_tradingsymbol": inst.tradingsymbol,
        "lot_size": inst.lot_size,
    }
    if kind == "IND":
        row.update(symbol=engine_symbol_for_index(inst.exchange, inst.tradingsymbol)
                   or inst.tradingsymbol.replace(" ", ""), asset_class="IND", min_tick=None)
    elif kind == "EQ":
        row.update(symbol=inst.tradingsymbol, asset_class="STK", min_size=1.0, size_increment=1.0)
    else:
        row.update(
            symbol=engine_underlying_for_fno_name(inst.name), asset_class=kind,
            expiration=inst.expiry.strftime("%Y%m%d") if inst.expiry else None,
            multiplier="1", trading_class=inst.name,
            min_size=float(inst.lot_size), size_increment=float(inst.lot_size),
            underlying_conid=underlying.conid if underlying is not None else None,
        )
        if kind == "OPT":
            row.update(strike=clean_decimal(inst.strike), right=inst.right)
    return row


def parse_master_csv(text, exchanges=KEPT_EXCHANGES):
    instruments = []
    for raw in csv.DictReader(io.StringIO(text)):
        exchange = (raw.get("exchange") or "").strip().upper()
        if exchange not in exchanges:
            continue
        try:
            expiry_text = (raw.get("expiry") or "").strip()
            instruments.append(KiteInstrument(
                token=int(raw["instrument_token"]), exchange_token=int(raw.get("exchange_token") or 0),
                tradingsymbol=raw["tradingsymbol"].strip(), name=(raw.get("name") or "").strip().strip('"'),
                expiry=date.fromisoformat(expiry_text) if expiry_text else None,
                strike=Decimal(str(raw.get("strike") or "0")),
                tick_size=Decimal(str(raw.get("tick_size") or "0")),
                lot_size=int(float(raw.get("lot_size") or 1)),
                instrument_type=(raw.get("instrument_type") or "").strip().upper(),
                segment=(raw.get("segment") or "").strip().upper(), exchange=exchange,
            ))
        except (KeyError, ValueError, InvalidOperation):
            continue
    return instruments


def master_date(now=None):
    """The trading date whose master is current: today after 08:30 IST, else yesterday."""
    local = (now or datetime.now(timezone.utc)).astimezone(IST)
    return local.date() if local.time() >= MASTER_REFRESH_TIME else local.date() - timedelta(days=1)


class InstrumentMaster:
    def __init__(self, instruments=(), loaded_for=None):
        self.loaded_for = loaded_for
        self.by_token, self.by_conid, self.by_key = {}, {}, {}
        self.derivatives = {}  # (exchange, name) -> [instruments]
        self.equities = []
        for inst in instruments:
            self.by_token[inst.token] = inst
            self.by_conid[inst.conid] = inst
            self.by_key[inst.key] = inst
            if inst.is_derivative:
                self.derivatives.setdefault((inst.exchange, inst.name), []).append(inst)
            else:
                self.equities.append(inst)

    def __len__(self):
        return len(self.by_token)

    # --- loading ------------------------------------------------------------
    @classmethod
    def load(cls, fetch_csv, cache_dir=None, now=None):
        """Load today's master from the cache directory, downloading once a day via `fetch_csv()`."""
        wanted = master_date(now)
        path = Path(cache_dir) / f"kite-instruments-{wanted.isoformat()}.csv" if cache_dir else None
        text = None
        if path is not None and path.exists():
            text = path.read_text(encoding="utf-8")
        if text is None:
            text = fetch_csv()
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, path)
                for old in path.parent.glob("kite-instruments-*.csv"):
                    if old != path:
                        try:
                            old.unlink()
                        except OSError:
                            pass
        return cls(parse_master_csv(text), loaded_for=wanted)

    def is_stale(self, now=None):
        return self.loaded_for != master_date(now)

    # --- lookups ------------------------------------------------------------
    def get(self, exchange, tradingsymbol):
        return self.by_key.get(f"{str(exchange).upper()}:{tradingsymbol}")

    def by_conid_or_none(self, conid):
        try:
            return self.by_conid.get(int(conid))
        except (TypeError, ValueError):
            return None

    def underlying_of(self, inst):
        """The cash/index instrument a derivative is written on."""
        if not inst.is_derivative:
            return None
        exchange = UNDERLYING_EXCHANGE.get(inst.exchange, "NSE")
        engine = engine_underlying_for_fno_name(inst.name)
        index = kite_index_for_engine(engine)
        if index:
            return self.get(*index)
        return self.get(exchange, inst.name)

    def row(self, inst):
        return contract_row(inst, underlying=self.underlying_of(inst))

    def index(self, symbol):
        alias = kite_index_for_engine(symbol)
        if alias:
            return self.get(*alias)
        for exchange in ("NSE", "BSE"):
            inst = self.get(exchange, symbol)
            if inst is not None and inst.is_index:
                return inst
        return None

    def futures(self, name, exchange="NFO", *, on_or_after=None):
        rows = [inst for inst in self.derivatives.get((exchange, name), []) if inst.kind == "FUT"]
        if on_or_after:
            rows = [inst for inst in rows if inst.expiry and inst.expiry >= on_or_after]
        return sorted(rows, key=lambda inst: inst.expiry or date.max)

    def options(self, name, exchange="NFO", *, expiry=None, on_or_after=None):
        rows = [inst for inst in self.derivatives.get((exchange, name), []) if inst.kind == "OPT"]
        if expiry:
            rows = [inst for inst in rows if inst.expiry == expiry]
        if on_or_after:
            rows = [inst for inst in rows if inst.expiry and inst.expiry >= on_or_after]
        return rows

    def search(self, query, asset_classes=None, limit=12, today=None):
        query = str(query).strip().upper()
        requested = {str(value).upper() for value in (asset_classes or [])}
        today = today or datetime.now(timezone.utc).astimezone(IST).date()
        candidates = []
        if not requested or "IND" in requested:
            index = self.index(query)
            if index is not None:
                candidates.append((0, index))
            for inst in self.equities:
                if inst.is_index and (query in inst.tradingsymbol.replace(" ", "") or inst.tradingsymbol.startswith(query)):
                    candidates.append((3 if inst.tradingsymbol.replace(" ", "") == query else 5, inst))
        if not requested or "STK" in requested:
            for inst in self.equities:
                if inst.is_index or inst.instrument_type != "EQ":
                    continue
                symbol = inst.tradingsymbol
                if symbol == query:
                    candidates.append((0 if inst.exchange == "NSE" else 1, inst))
                elif symbol.startswith(query):
                    candidates.append((2, inst))
                elif query in (inst.name or "").upper():
                    candidates.append((4, inst))
        if "OPT" in requested:
            for (exchange, name), rows in self.derivatives.items():
                for inst in rows:
                    if inst.kind == "OPT" and inst.expiry and inst.expiry >= today and inst.tradingsymbol.startswith(query):
                        candidates.append((6, inst))
        seen, results = set(), []
        for _rank, inst in sorted(candidates, key=lambda item: (item[0], item[1].tradingsymbol, item[1].exchange)):
            if inst.conid in seen:
                continue
            seen.add(inst.conid)
            results.append(self.row(inst))
            if len(results) >= limit:
                break
        return results

    def qualify(self, payload, now=None):
        """Resolve an exact instrument for a contract request, or raise ValueError."""
        if payload.get("conid"):
            inst = self.by_conid_or_none(payload["conid"])
            if inst is None:
                raise ValueError("Unknown or expired contract identifier")
            return inst
        asset = str(payload.get("asset_class") or "STK").upper()
        symbol = str(payload.get("symbol") or "").strip().upper()
        exchange = str(payload.get("exchange") or "").upper()
        if asset == "IND":
            inst = self.index(symbol) or (self.get(exchange or "NSE", payload.get("local_symbol") or "") if payload.get("local_symbol") else None)
            if inst is None:
                raise ValueError(f"Index {symbol} is not in the Kite instrument master")
            return inst
        if asset == "STK":
            for candidate in ([exchange] if exchange in EQUITY_EXCHANGES else []) + ["NSE", "BSE"]:
                inst = self.get(candidate, payload.get("local_symbol") or symbol) or self.get(candidate, symbol)
                if inst is not None and not inst.is_index:
                    return inst
            raise ValueError(f"Stock {symbol} is not in the Kite instrument master")
        if asset == "CONTFUT":
            # IBKR's continuous future: here the front month, the nearest future not yet past its expiry close.
            name = str(payload.get("trading_class") or "").upper() or fno_name_for_engine(symbol)
            fno_exchange = exchange if exchange in FNO_EXCHANGES else DERIVATIVE_EXCHANGE.get(exchange, "NFO")
            now = now or datetime.now(timezone.utc)
            live = [inst for inst in self.futures(name, fno_exchange) if inst.expiry and expiry_close(inst.expiry) > now]
            if not live:
                raise ValueError(f"No unexpired {name} future in the Kite instrument master")
            return live[0]
        if asset in {"OPT", "FUT"}:
            if payload.get("local_symbol"):
                for candidate in ([exchange] if exchange in FNO_EXCHANGES else []) + ["NFO", "BFO"]:
                    inst = self.get(candidate, payload["local_symbol"])
                    if inst is not None and inst.kind == asset:
                        return inst
            name = str(payload.get("trading_class") or "").upper() or fno_name_for_engine(symbol)
            fno_exchange = exchange if exchange in FNO_EXCHANGES else DERIVATIVE_EXCHANGE.get(exchange, "NFO")
            raw_expiry = str(payload.get("expiration") or payload.get("expiry") or "").replace("-", "")[:8]
            if not raw_expiry:
                raise ValueError("expiration is required")
            expiry = datetime.strptime(raw_expiry, "%Y%m%d").date()
            if asset == "FUT":
                matches = [inst for inst in self.futures(name, fno_exchange) if inst.expiry == expiry]
            else:
                right = {"CALL": "C", "PUT": "P"}.get(str(payload.get("right") or "").upper(), str(payload.get("right") or "").upper())
                strike = Decimal(str(payload.get("strike")))
                matches = [inst for inst in self.options(name, fno_exchange, expiry=expiry)
                           if inst.right == right and inst.strike == strike]
            if len(matches) != 1:
                raise ValueError(f"No unique {asset} contract for {name} {raw_expiry} in the Kite instrument master")
            return matches[0]
        raise ValueError(f"Unsupported asset_class {asset}")

    def option_chain(self, underlying, today=None):
        today = today or datetime.now(timezone.utc).astimezone(IST).date()
        if underlying.is_index:
            engine = engine_symbol_for_index(underlying.exchange, underlying.tradingsymbol)
            name = fno_name_for_engine(engine) if engine else ""
        else:
            name = underlying.tradingsymbol
        exchange = DERIVATIVE_EXCHANGE.get(underlying.exchange, "NFO")
        options = self.options(name, exchange, on_or_after=today)
        if not options:
            return []
        return [{
            "exchange": exchange, "trading_class": name, "multiplier": "1",
            "expirations": sorted({inst.expiry.strftime("%Y%m%d") for inst in options}),
            "strikes": [clean_decimal(value) for value in sorted({inst.strike for inst in options})],
        }]
