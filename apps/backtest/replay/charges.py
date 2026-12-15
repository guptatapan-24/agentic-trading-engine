"""Zerodha charges for a past fill, with the rate that was in force on that day.

The arithmetic is the broker gateway's own calculator (vendored unchanged in `apps.backtest.zerodha_charges`, kept equal
to the gateway file by a parity test). The only thing added here is time: STT on the sell side of options went from 0.10%
to 0.15% of premium on 2026-04-01, so a backtest over two years must charge each trade at its own day's rate.
"""

from __future__ import annotations

import copy
from datetime import date
from decimal import Decimal

from apps.backtest.zerodha_charges.charges import ChargesCalculator, load_rates

# (first day in force, options STT on the sell side in % of premium)
OPTION_STT_SELL_HISTORY = (
    (date(2000, 1, 1), Decimal("0.10")),
    (date(2026, 4, 1), Decimal("0.15")),
)


def option_stt_sell_pct(day: date) -> Decimal:
    rate = OPTION_STT_SELL_HISTORY[0][1]
    for start, value in OPTION_STT_SELL_HISTORY:
        if day >= start:
            rate = value
    return rate


class DatedCharges:
    """One calculator per rate period, so the calculator itself is never edited."""

    def __init__(self, *, cost_multiplier: Decimal = Decimal("1")):
        self.cost_multiplier = Decimal(str(cost_multiplier))
        self._base = load_rates()
        self._by_rate: dict[Decimal, ChargesCalculator] = {}

    def _calculator(self, day: date) -> ChargesCalculator:
        stt = option_stt_sell_pct(day)
        if stt not in self._by_rate:
            rates = copy.deepcopy(self._base)
            rates["OPT"]["stt_sell_pct"] = float(stt)
            self._by_rate[stt] = ChargesCalculator(rates)
        return self._by_rate[stt]

    def option_fill(self, day: date, side: str, price: Decimal, quantity: Decimal, *, exercise=False) -> dict:
        """Charges for one option order filled in full (Rs 20 brokerage once per order)."""
        charges = self._calculator(day).compute("OPT", side, price, abs(quantity), exercise=exercise)
        if self.cost_multiplier != 1:
            charges = {**charges, "total": (charges["total"] * self.cost_multiplier).quantize(Decimal("0.01"))}
        charges["stt_sell_pct"] = str(option_stt_sell_pct(day))
        return charges

    def describe(self) -> dict:
        return {
            "calculator": "gateway finflock_broker ChargesCalculator (vendored copy)",
            "option_stt_sell_pct_history": [[start.isoformat(), str(rate)] for start, rate in OPTION_STT_SELL_HISTORY],
            "cost_multiplier": str(self.cost_multiplier),
            "brokerage": "Rs 20 per executed order, one order per leg",
            "settlement": "a leg held to expiry settles at intrinsic value; a long in-the-money leg pays exercise STT",
        }
