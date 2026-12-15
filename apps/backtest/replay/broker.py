"""A simulated broker for the replay: market orders filled at the next minute's executable price.

Rules (each one written to the run's `assumptions`):
- An order decided at time t fills on the first candle of that contract that becomes usable after t, within `max_wait`.
  A buy pays the modelled ask, a sell receives the modelled bid (`SpreadModel`).
- Nothing fills after the 15:30 close. No candle inside `max_wait` means no fill. Entries are all-or-nothing; an exit leg that cannot fill is tried again on
  the next bar, and a leg still open after its expiry session settles at intrinsic value.
- Every fill is charged with the Zerodha schedule in force that day (`DatedCharges`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from .chain import ReplayChain
from .data import IST, SESSION_CLOSE
from .charges import DatedCharges

ZERO = Decimal("0")


@dataclass
class ReplayFill:
    leg: str
    side: str
    quantity: Decimal
    price: Decimal
    at: datetime
    charges: dict
    settlement: bool = False

    def as_dict(self):
        return {
            "leg": self.leg, "side": self.side, "quantity": str(self.quantity), "price": str(self.price),
            "at": self.at.isoformat(), "settlement": self.settlement,
            "charges": {key: str(value) for key, value in self.charges.items()},
        }


class ReplayBroker:
    def __init__(self, charges: DatedCharges, *, max_wait: timedelta):
        self.charges = charges
        self.max_wait = max_wait

    def fill(self, chain: ReplayChain, leg: dict, side: str, quantity: Decimal, after: datetime):
        """Fill one leg after `after`, or None when the contract has no candle in time."""
        contract = chain.contract(leg["expiration"], leg["strike"], leg["right"])
        candle = contract.next_after(after, self.max_wait) if contract else None
        if candle is None or candle.ready.astimezone(IST).time() > SESSION_CLOSE:
            return None   # the market is closed: nothing fills after 15:30
        bid, ask = chain.spread.quote(candle.close, candle.cumulative_volume)
        price = ask if side == "BUY" else bid
        charges = self.charges.option_fill(candle.ready.date(), side, price, quantity)
        return ReplayFill(leg=leg["key"], side=side, quantity=abs(quantity), price=price, at=candle.ready,
                          charges=charges)

    def settle(self, leg: dict, quantity: Decimal, spot: Decimal, day: date, at: datetime):
        """Close a leg at expiry at intrinsic value against the last spot of the expiry session."""
        strike = Decimal(str(leg["strike"]))
        intrinsic = max(spot - strike, ZERO) if leg["right"] == "C" else max(strike - spot, ZERO)
        long = quantity > 0
        side = "SELL" if long else "BUY"
        # Exercise STT falls on the holder of an in-the-money long; a short or a worthless leg pays nothing.
        charges = self.charges.option_fill(day, side, intrinsic, quantity, exercise=True) if long and intrinsic > 0 \
            else {"total": ZERO, "stt": ZERO, "brokerage": ZERO, "exchange": ZERO, "sebi": ZERO, "stamp": ZERO,
                  "gst": ZERO, "turnover": ZERO}
        return ReplayFill(leg=leg["key"], side=side, quantity=abs(quantity), price=intrinsic, at=at,
                          charges=charges, settlement=True)
