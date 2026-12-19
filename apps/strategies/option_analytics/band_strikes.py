"""Band-anchored iron condor strikes (ATR band plan, phase 5): the glue between a chain and `band_engine.place_strikes`.

`band_strike_mode` is `TEMPLATE` (today: shorts two strikes from ATM) or `BAND` (shorts at or beyond the horizon-scaled
band, capped by the implied one-sigma move). The engine gives target strikes; this module picks the real contracts for
them. A target with no eligible contract moves *outward* (lower for puts, higher for calls), never inward, because an
inward move would put a short inside the band the placement exists to stay outside of. Nothing here reads the database.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Optional, Sequence

from . import band_engine

TEMPLATE, BAND = "TEMPLATE", "BAND"
MODES = (TEMPLATE, BAND)


def strike_mode(parameters: dict[str, Any] | None) -> str:
    """`band_strike_mode` of a strategy. A missing value is `TEMPLATE`; anything else but `BAND` is refused."""
    value = (parameters or {}).get("band_strike_mode")
    if value in (None, ""):
        return TEMPLATE
    value = str(value).strip().upper()
    if value not in MODES:
        raise ValueError(f"band_strike_mode must be one of {', '.join(MODES)}, not {value!r}")
    return value


def band_strikes_on(parameters: dict[str, Any] | None) -> bool:
    return strike_mode(parameters) == BAND


def wing_points(parameters: dict[str, Any] | None) -> Optional[float]:
    """`band_wing_points`, or None for "the template's wing"."""
    value = (parameters or {}).get("band_wing_points")
    if value in (None, ""):
        return None
    value = float(value)
    if value <= 0:
        raise ValueError(f"band_wing_points must be above zero, not {value!r}")
    return value


def grid_step(rows: Sequence[dict]) -> Optional[float]:
    """The contract grid: the smallest gap between two strikes of the ladder."""
    strikes = sorted({float(row["strike"]) for row in rows})
    gaps = [later - earlier for earlier, later in zip(strikes, strikes[1:])]
    return min(gaps) if gaps else None


def atm_iv(put: Optional[dict], call: Optional[dict]) -> Optional[float]:
    """The mean implied volatility of the ATM put and call, or None if either one is missing or not positive."""
    values = [None if row is None else row.get("iv") for row in (put, call)]
    if any(value is None or float(value) <= 0 for value in values):
        return None
    return sum(float(value) for value in values) / 2


def _outward(rows: Sequence[dict], limit: float, *, down: bool) -> Optional[dict]:
    """The contract nearest the target on its outer side: the highest strike at or below it, or the lowest at or above."""
    if down:
        found = [row for row in rows if float(row["strike"]) <= limit]
        return max(found, key=lambda row: float(row["strike"])) if found else None
    found = [row for row in rows if float(row["strike"]) >= limit]
    return min(found, key=lambda row: float(row["strike"])) if found else None


def place_condor(puts: Sequence[dict], calls: Sequence[dict], *, band: band_engine.BandContext, spot: float,
                 trading_days: float, iv: float, wing: float, step: float) -> Optional[dict[str, dict]]:
    """The four contracts of a band condor, by role, or None when any side has no eligible contract outward.

    `puts` and `calls` hold only eligible quotes. The shorts go first; each long is a wing beyond the short that was
    actually found, so a short that had to move out brings its wing with it.
    """
    config = replace(band_engine.DEFAULT_CONFIG, strike_step=step)
    targets = band_engine.place_strikes(band, float(spot), float(trading_days), float(iv), wing=wing, cfg=config)
    short_put = _outward(puts, targets["short_put"], down=True)
    short_call = _outward(calls, targets["short_call"], down=False)
    if short_put is None or short_call is None:
        return None
    long_put = _outward(puts, min(targets["long_put"], float(short_put["strike"]) - wing), down=True)
    long_call = _outward(calls, max(targets["long_call"], float(short_call["strike"]) + wing), down=False)
    if long_put is None or long_call is None:
        return None
    return {"long_put": long_put, "short_put": short_put, "short_call": short_call, "long_call": long_call}


def eligible_rows(rows: Sequence[dict], right: str, eligible: Callable[[dict], bool]) -> list[dict]:
    return [row for row in rows if row["right"] == right and eligible(row)]
