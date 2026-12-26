"""Entry quality rules for 1-minute option strategies (analyst review of the 23-24 Dec NIFTY condor ledger, 26 Dec 2026).

The 1-minute strategies entered on the first bar that passed, with a quality score the selector only reported, on
structures whose costs were large next to their credit. These rules only refuse a new entry; they never touch an open
position:

* ENTRY_COST_TOO_HIGH: round-trip charges plus the bid-ask spread are more than `entry_max_cost_to_credit` (0.30) of
  the credit at tradable prices, or there is no credit at tradable prices.
* TQS_BELOW_MIN: the candidate's TQS is below `entry_min_tqs` (28) or was not measured.
* ENTRY_PERSIST: every check passed on fewer than `entry_persist_bars` (5) closed bars in a row.
* Strikes: an iron condor's shorts are placed by the session band (`band_strike_mode = BAND`) with an
  `entry_wing_points` (100) wing (`entry_band_strikes`). Other structures keep their template strikes.

`entry_quality_mode`: AUTO (the default) turns them on for 1-minute strategies only; ON / OFF force them. With the rules
off nothing in this module is called. The streak is kept in `state_data["entry_streak"]` as {"count", "last"}. Pure: no
Django, no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

STATE_KEY = "entry_streak"
MODES = ("AUTO", "ON", "OFF")
AUTO_TIMEFRAMES = frozenset({"1m"})
COST = "ENTRY_COST_TOO_HIGH"
TQS = "TQS_BELOW_MIN"
PERSIST = "ENTRY_PERSIST"
BAR_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}

# Zerodha / NSE index option charges (the paper broker's schedule): rupees and fractions of turnover.
BROKERAGE_PER_ORDER = 20.0
EXCHANGE = 0.0003503
SEBI = 0.000001
STT_SELL = 0.0015
STAMP_BUY = 0.00003
GST = 0.18


def mode(parameters: dict[str, Any] | None) -> str:
    raw = str((parameters or {}).get("entry_quality_mode") or "AUTO").strip().upper()
    return raw if raw in MODES else "AUTO"


def applies(parameters: dict[str, Any] | None, timeframe) -> bool:
    chosen = mode(parameters)
    if chosen == "OFF":
        return False
    return chosen == "ON" or str(timeframe) in AUTO_TIMEFRAMES


def _boolean(value) -> bool:
    return value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    max_cost_to_credit: float = 0.30
    min_tqs: float = 28.0
    persist_bars: int = 5
    band_strikes: bool = True
    wing_points: float = 100.0

    @classmethod
    def from_parameters(cls, parameters: dict[str, Any] | None) -> "Config":
        parameters = parameters or {}
        default = cls()

        def number(key, fallback, cast):
            raw = parameters.get(key, fallback)
            try:
                value = cast(fallback if raw in (None, "") else raw)
            except (TypeError, ValueError):
                return fallback
            return value if value >= 0 else fallback

        return cls(
            max_cost_to_credit=number("entry_max_cost_to_credit", default.max_cost_to_credit, float),
            min_tqs=number("entry_min_tqs", default.min_tqs, float),
            persist_bars=number("entry_persist_bars", default.persist_bars, int),
            band_strikes=_boolean(parameters.get("entry_band_strikes", default.band_strikes)),
            wing_points=number("entry_wing_points", default.wing_points, float) or default.wing_points,
        )


# ------------------------------------------------------------------------------------------------------ strikes
def strike_parameters(parameters: dict[str, Any], timeframe, cfg: Config | None = None) -> dict[str, Any]:
    """The parameters strike selection reads: band strikes and a wider wing for a 1-minute condor, else unchanged."""
    if not applies(parameters, timeframe):
        return parameters
    cfg = cfg or Config.from_parameters(parameters)
    if not cfg.band_strikes:
        return parameters
    return {**parameters, "band_strike_mode": "BAND",
            "band_wing_points": parameters.get("band_wing_points") or cfg.wing_points}


# --------------------------------------------------------------------------------------------------------- cost
def _f(value) -> Optional[float]:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def leg_charges(price: float, quantity: float, sell: bool) -> float:
    """Charges of one order: brokerage, exchange, SEBI, GST on those, STT on a sale and stamp duty on a buy."""
    turnover = max(price, 0.0) * quantity
    fees = BROKERAGE_PER_ORDER + turnover * (EXCHANGE + SEBI)
    return fees * (1 + GST) + turnover * (STT_SELL if sell else STAMP_BUY)


def entry_costs(legs: list[dict], lots) -> Optional[dict[str, float]]:
    """Credit at tradable prices (sell at the bid, buy at the ask) and the estimated round-trip cost, in rupees.

    Units are lots x lot size x ratio x contract multiplier (1 on NSE). None when a leg has no bid, ask or lot size: the
    cost cannot be measured.
    """
    credit = cost = 0.0
    lots = float(Decimal(str(lots or 1)))
    for leg in legs:
        bid, ask, lot = _f(leg.get("bid")), _f(leg.get("ask")), _f(leg.get("lot_size"))
        if bid is None or ask is None or lot is None or lot <= 0 or ask < bid:
            return None
        multiplier = _f(leg.get("multiplier")) or _f((leg.get("chain_definition") or {}).get("multiplier")) or 1.0
        quantity = lots * lot * float(leg.get("ratio") or 1) * multiplier
        sell = str(leg.get("side")).upper() == "SELL"
        credit += (bid if sell else -ask) * quantity
        mid = (bid + ask) / 2
        cost += leg_charges(mid, quantity, sell) + leg_charges(mid, quantity, not sell) + (ask - bid) * quantity
    return {"credit_rs": round(credit, 2), "round_trip_cost_rs": round(cost, 2)}


def refusal(profile: dict, legs: list[dict], lots, cfg: Config) -> Optional[dict[str, str]]:
    """None when the candidate passes the cost and TQS checks, else {"status", "reason"}."""
    name = profile.get("strategy_key") or "candidate"
    costs = entry_costs(legs, lots)
    if costs is None:
        return {"status": COST, "reason": f"{name}: the round-trip cost cannot be measured (a leg has no bid/ask)"}
    if costs["credit_rs"] <= 0:
        return {"status": COST, "reason": f"{name}: no credit at tradable prices (Rs {costs['credit_rs']:,.0f})"}
    if cfg.max_cost_to_credit and costs["round_trip_cost_rs"] > cfg.max_cost_to_credit * costs["credit_rs"]:
        share = costs["round_trip_cost_rs"] / costs["credit_rs"]
        return {"status": COST, "reason": (f"{name}: round-trip cost Rs {costs['round_trip_cost_rs']:,.0f} is {share:.0%} "
                                           f"of the Rs {costs['credit_rs']:,.0f} credit (most {cfg.max_cost_to_credit:.0%})")}
    tqs = _f(profile.get("tqs"))
    if cfg.min_tqs and (tqs is None or tqs < cfg.min_tqs):
        shown = "not measured" if tqs is None else f"{tqs:.2f}"
        return {"status": TQS, "reason": f"{name}: TQS {shown} below {cfg.min_tqs:g}"}
    return None


def screen(candidates: list[dict], legs_by_key: dict, lots, cfg: Config):
    """(kept candidates in their order, refusals of the rest)."""
    kept, refused = [], []
    for profile in candidates:
        why = refusal(profile, legs_by_key.get(profile.get("strategy_key"), []), lots, cfg)
        (refused if why else kept).append(why or profile)
    return kept, refused


def refused_context(refused: list[dict]) -> dict[str, str]:
    return {"status": refused[0]["status"], "reason": "; ".join(item["reason"] for item in refused)[:900]}


# ------------------------------------------------------------------------------------------------------- streak
def streak(state: dict[str, Any] | None, now: datetime, cfg: Config, timeframe) -> tuple[dict[str, Any], bool]:
    """This bar's streak of bars on which every check passed, and whether it is long enough to enter.

    Bars in a row means the previous passing bar ended one bar interval before this one; any gap (a refused bar, a
    missing bar) starts again at 1. The same bar evaluated twice counts once.
    """
    stored = (state or {}).get(STATE_KEY)
    stored = stored if isinstance(stored, dict) else {}
    count = 0
    try:
        last = datetime.fromisoformat(str(stored["last"]))
        count = int(stored.get("count") or 0)
    except (KeyError, TypeError, ValueError):
        last = None
    gap = None if last is None else (now - last).total_seconds()
    interval = BAR_MINUTES.get(str(timeframe), 1) * 60
    if gap == 0:
        pass                                        # the same bar again
    elif gap is not None and 0 < gap <= interval * 1.5:
        count += 1
    else:
        count = 1
    book = {"count": count, "last": now.isoformat()}
    return book, count >= max(1, cfg.persist_bars)
