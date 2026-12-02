"""Zerodha charges per fill (zerodha.md section 6). All rates are settings.

Rates are percentages of turnover (0.1 means 0.1 %). Defaults live in
`charges_default.json`; `FINFLOCK_CHARGES_JSON` (a JSON object, deep-merged)
overrides any of them without a release.

Every component is computed on the unrounded turnover and rounded to paise
(half-up) on its own; GST is 18 % of the unrounded brokerage + exchange + SEBI
charges. Zerodha's contract note rounds some taxes at the contract-note level,
so a single fill can differ from the note by under a rupee.
"""

import copy
import json
import os
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

DEFAULT_RATES_PATH = Path(__file__).with_name("charges_default.json")
SEGMENTS = ("EQ_DELIVERY", "EQ_INTRADAY", "FUT", "OPT")
PAISE = Decimal("0.01")


def _deep_merge(base, override):
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def load_rates(raw_override=None):
    rates = json.loads(DEFAULT_RATES_PATH.read_text(encoding="utf-8"))
    raw = os.getenv("FINFLOCK_CHARGES_JSON", "") if raw_override is None else raw_override
    if str(raw or "").strip():
        override = json.loads(raw)
        if not isinstance(override, dict):
            raise ValueError("FINFLOCK_CHARGES_JSON must be a JSON object")
        _deep_merge(rates, override)
    for segment in SEGMENTS:
        if segment not in rates:
            raise ValueError(f"Charges are missing segment {segment}")
    return rates


def _d(value):
    return Decimal(str(value or 0))


def _round(value):
    return value.quantize(PAISE, rounding=ROUND_HALF_UP)


def charge_segment(kind, product):
    """kind: EQ / FUT / OPT; product: CNC / MIS / NRML."""
    if kind == "OPT":
        return "OPT"
    if kind == "FUT":
        return "FUT"
    return "EQ_DELIVERY" if str(product).upper() == "CNC" else "EQ_INTRADAY"


class ChargesCalculator:
    def __init__(self, rates=None):
        self.rates = copy.deepcopy(rates) if rates is not None else load_rates()

    def compute(self, segment, side, price, quantity, *, brokerage_already_charged=Decimal("0"), exercise=False):
        """Charges for one fill.

        `brokerage_already_charged` is what earlier fills of the same order
        paid, so the ₹20 per executed order (or the ₹20 cap) is applied once
        per order across partial fills. `exercise` marks an option settled at
        expiry: STT on intrinsic value for the buyer, no brokerage, no
        exchange/SEBI/stamp (cash settlement, not a trade).
        """
        if segment not in SEGMENTS:
            raise ValueError(f"Unknown charge segment {segment}")
        side = str(side).upper()
        if side not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL")
        rate = self.rates[segment]
        turnover = _d(price) * _d(quantity)
        pct = Decimal("0.01")
        already = _d(brokerage_already_charged)
        if exercise:
            stt = turnover * _d(rate.get("stt_exercise_pct")) * pct if side == "SELL" else Decimal(0)
            parts = {"brokerage": Decimal(0), "stt": stt, "exchange": Decimal(0), "sebi": Decimal(0),
                     "stamp": Decimal(0)}
        else:
            flat = rate.get("brokerage_flat")
            if flat is not None:
                brokerage = max(Decimal(0), _d(flat) - already) if turnover > 0 else Decimal(0)
            else:
                brokerage = turnover * _d(rate.get("brokerage_pct")) * pct
                cap = rate.get("brokerage_cap")
                if cap not in (None, 0, "0"):
                    brokerage = max(Decimal(0), min(brokerage, _d(cap) - already))
            stt_pct = rate.get("stt_buy_pct") if side == "BUY" else rate.get("stt_sell_pct")
            parts = {
                "brokerage": brokerage,
                "stt": turnover * _d(stt_pct) * pct,
                "exchange": turnover * _d(rate.get("exchange_pct")) * pct,
                "sebi": turnover * _d(self.rates.get("sebi_per_crore")) / Decimal("10000000"),
                "stamp": turnover * _d(rate.get("stamp_buy_pct")) * pct if side == "BUY" else Decimal(0),
            }
        gst = (parts["brokerage"] + parts["exchange"] + parts["sebi"]) * _d(self.rates.get("gst_pct")) * pct
        rounded = {key: _round(value) for key, value in parts.items()}
        rounded["gst"] = _round(gst)
        rounded["total"] = sum(rounded.values(), Decimal(0))
        rounded["turnover"] = _round(turnover)
        rounded["segment"] = segment
        return rounded

    @staticmethod
    def as_strings(charges):
        return {key: (str(value) if isinstance(value, Decimal) else value) for key, value in charges.items()}
