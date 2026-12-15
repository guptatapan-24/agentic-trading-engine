"""The option chain as it stood at a past minute, in the exact row shape the live gateway client returns.

Mirrors `apps.market_data.ibkr_options.IBKROptionChainClient.chain`: the `option_strike_count` strikes nearest spot, one
row per strike and right with bid, ask, mid price, IV, delta, OI, session volume and lot size, and the chain definition
the ranker reads the contract multiplier from. History has no bid/ask, so they come from the spread model below.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from .data import Contract, SessionData

TICK = Decimal("0.05")


@dataclass(frozen=True)
class SpreadModel:
    """bid/ask = close -/+ half-spread, rounded outwards to the tick; doubled on a thin strike."""

    half_spread: Decimal = Decimal("0.25")
    thin_volume: int = 1000

    def quote(self, close: Decimal, cumulative_volume: int):
        half = self.half_spread * (2 if cumulative_volume < self.thin_volume else 1)
        bid = ((close - half) / TICK).to_integral_value(rounding=ROUND_FLOOR) * TICK
        ask = ((close + half) / TICK).to_integral_value(rounding=ROUND_CEILING) * TICK
        return max(bid, TICK), max(ask, TICK)

    def describe(self):
        return {"half_spread_per_unit": str(self.half_spread), "thin_volume": self.thin_volume,
                "rule": "bid/ask = candle close -/+ half-spread, doubled while session volume is below thin_volume"}


class ReplayChain:
    """`expiries()` / `chain()` / quotes for one session, point in time."""

    provider = "REPLAY"

    def __init__(self, data: SessionData, *, symbol: str, spread: SpreadModel, max_quote_age: timedelta):
        self.data = data
        self.symbol = symbol
        self.spread = spread
        self.max_quote_age = max_quote_age
        self.definition = {"multiplier": "1", "trading_class": symbol, "exchange": "NSE", "replay": True}

    def expiries(self):
        return list(self.data.expiries)

    def spot(self, at: datetime):
        return self.data.spot_at(at)

    def _row(self, contract: Contract, candle, at: datetime):
        bid, ask = self.spread.quote(candle.close, candle.cumulative_volume)
        return {
            "conid": contract.ticker, "symbol": self.symbol, "right": contract.right, "strike": contract.strike,
            "bid": bid, "ask": ask, "close": candle.close, "price": (bid + ask) / 2,
            "iv": candle.iv if candle.iv and candle.iv > 0 else None, "delta": candle.delta,
            "oi": candle.open_interest, "volume": candle.cumulative_volume,
            "lot_size": str(candle.lot_size), "multiplier": "1",
            "expiration": contract.expiry, "chain_definition": self.definition,
            # A usable candle stands for a live quote at the decision time: a live quote is fresh even in a minute
            # with no trade. Staleness is decided by `max_quote_age` instead.
            "observed_at": at.isoformat(),
            "candle_ready_at": candle.ready.isoformat(),
        }

    def chain(self, parameters, expiration, at: datetime):
        spot = self.spot(at)
        if spot is None:
            return None
        contracts = self.data.contracts(expiration)
        strikes = sorted({strike for strike, _ in contracts})
        count = int(parameters.get("option_strike_count", 21))
        window = set(sorted(strikes, key=lambda value: abs(value - spot))[:count])
        rows = []
        for (strike, right), contract in sorted(contracts.items()):
            if strike not in window:
                continue
            candle = contract.latest(at, self.max_quote_age)
            if candle is not None and candle.lot_size > 0:   # no known lot size: the contract cannot be sized
                rows.append(self._row(contract, candle, at))
        if not rows:
            return None
        return {"rows": rows, "spot": spot, "expiration": expiration, "observed_at": at, "provider": self.provider}

    def contract(self, expiration, strike, right):
        if isinstance(expiration, str):
            expiration = date.fromisoformat(expiration[:10])
        return self.data.contract(expiration, strike, right)

    def leg_quote(self, expiration, strike, right, at: datetime):
        """bid/ask for a held leg, as the exit gate reads it; None when the leg has no usable candle."""
        contract = self.contract(expiration, strike, right)
        candle = contract.latest(at, self.max_quote_age) if contract else None
        if candle is None:
            return None
        bid, ask = self.spread.quote(candle.close, candle.cumulative_volume)
        return {"bid": bid, "ask": ask, "observed_at": at, "close": candle.close}
