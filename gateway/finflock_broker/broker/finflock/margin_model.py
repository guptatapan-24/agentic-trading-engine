"""Zerodha margin model for NSE index options: scenario SPAN + NSE exposure + Zerodha account rules.

Pure-Python port of `docs/margin/Finflock_Zerodha_Margin_Calculator.ipynb` (MarginConfig, ScenarioSpanEngine,
ExposureEngine, entry_paths, plan_capital, BacktestCapitalPlanner). Not ported: the notebook's Kite engine (the broker
already calls Kite), the NSE SPAN-file engine and the plots. Within 3% of Zerodha's calculator on the 14 baskets of
23 Dec 2026 and never more than 0.7% below it (`tests/test_margin_model.py`).

Kept the same in the backtest by a byte-identical copy in `apps/backtest/zerodha_margin/` (with `black76.py`); a parity
test fails if the two drift. Edit this file, then copy it.

Conventions
- `Leg.qty` is in units (lots x lot size): + long, - short.
- Times: an aware datetime is converted to IST; a naive one is read as IST wall-clock time. Contracts expire at 15:30 IST.
- Charges come from the caller as `charges(side, price, quantity, when, exercise=False) -> rupees`, so the gateway's
  charges file stays the only source of rates (`calculator_charges` wraps a `ChargesCalculator`).
- Every rate is a `MarginConfig` field; `MarginConfig.from_env()` reads `FINFLOCK_MARGIN_<FIELD>` overrides.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time
from decimal import Decimal
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from . import black76

IST = ZoneInfo("Asia/Kolkata")
EXPIRY_TIME = time(15, 30)
EXPIRY_DAY_OPEN = time(9, 15)
YEAR_SECONDS = 365.0 * 86400.0
EXPOSURE_NOTIONALS = ("prev_close", "spot", "fixed")

#: charges(side, price, quantity, when, exercise=False) -> total charges in rupees for one fill
Charges = Callable[..., float]


# ------------------------------------------------------------------------------------------------ configuration
@dataclass(frozen=True)
class MarginConfig:
    # NSE Clearing SPAN parameters (index derivatives)
    psr_floor: float = 0.093                      # price scan range floor: 9.3% of the underlying
    psr_floor_long_dated: float = 0.177           # index options with more than 9 months to expiry
    psr_sigma_mult: float = 6.0 * math.sqrt(2.0)  # 6 sigma x sqrt 2 (daily EWMA sigma, lambda 0.995)
    vsr_floor: float = 0.04                       # volatility scan range: max(4 vol points, 25% of annual EWMA vol)
    vsr_frac: float = 0.25
    extreme_mult: float = 2.0                     # scenarios 15 and 16: 2 x PSR ...
    extreme_cover: float = 0.35                   # ... covering 35% of the loss
    lookahead_days: float = 0.0                   # calibrated on Zerodha, 23 Dec 2026 (0 fits best)
    som_rate: float = 0.0                         # no short-option minimum for index derivatives
    calendar_charge_rate: float = 0.0175          # of far-month value per delta spread
    # Exposure (extreme loss margin)
    elm_index: float = 0.02                       # 2% of notional, futures and short options
    elm_deep_otm: float = 0.03                    # short index options more than 10% OTM vs previous close
    deep_otm_threshold: float = 0.10
    elm_long_dated: float = 0.05                  # short index options with more than 9 months to expiry
    elm_expiry_day_short_opt: float = 0.02        # added on short options on their expiry day (SEBI, 20 Nov 2024)
    exposure_notional: str = "prev_close"         # 'prev_close' (NSE rule) | 'spot' | 'fixed'
    exposure_notional_fixed: Optional[float] = None  # used when exposure_notional is 'fixed'
    # Pricing
    rate: float = 0.065                           # risk-free rate for Black-76 discounting
    div_yield: float = 0.012                      # index dividend yield for forwards
    # Zerodha account rules
    cash_ratio: float = 0.50                      # at least 50% of F&O margin in cash or cash equivalents
    collateral_haircut: float = 0.125             # typical haircut on pledged stocks
    # Capital planner
    safety_buffer: float = 0.10
    stress_spot_moves: Tuple[float, ...] = (-0.03, -0.02, -0.01, 0.0, 0.01, 0.02, 0.03)
    stress_iv_shift: float = 0.03                 # +3 vol points on top of the spot stress

    def __post_init__(self):
        if self.exposure_notional not in EXPOSURE_NOTIONALS:
            raise ValueError(f"exposure_notional must be one of {EXPOSURE_NOTIONALS}, not {self.exposure_notional!r}")
        if self.exposure_notional == "fixed" and not self.exposure_notional_fixed:
            raise ValueError("exposure_notional 'fixed' needs exposure_notional_fixed")

    @classmethod
    def from_env(cls, prefix: str = "FINFLOCK_MARGIN_", environ=None, **overrides) -> "MarginConfig":
        environ = os.environ if environ is None else environ
        base = cls()
        values = {}
        for name in base.__dataclass_fields__:
            raw = environ.get(prefix + name.upper())
            if raw is None or not str(raw).strip():
                continue
            current = getattr(base, name)
            if isinstance(current, tuple):
                values[name] = tuple(float(x) for x in str(raw).split(","))
            elif isinstance(current, float) or current is None:
                values[name] = float(raw)
            else:
                values[name] = str(raw).strip()
        values.update(overrides)
        return replace(base, **values)

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), default=str, indent=1)


DEFAULT_CONFIG = MarginConfig()


# ------------------------------------------------------------------------------------------------------- legs
@dataclass(frozen=True)
class Leg:
    """One position leg. qty is in units (lots x lot size): + long, - short."""
    underlying: str
    expiry: date
    kind: str                       # 'CE' | 'PE' | 'FUT'
    strike: float = 0.0
    qty: int = 0
    price: Optional[float] = None   # option premium or futures price (mark)
    iv: Optional[float] = None      # implied vol (decimal); solved from the price when missing
    lot_size: int = 0               # from the instrument; 0 when not known (only used for lots and labels)

    @property
    def is_option(self) -> bool:
        return self.kind in ("CE", "PE")

    @property
    def side(self) -> str:
        return "BUY" if self.qty > 0 else "SELL"

    def lots(self) -> Optional[float]:
        return abs(self.qty) / self.lot_size if self.lot_size else None

    def key(self) -> Tuple:
        return (self.underlying, self.expiry, self.kind, float(self.strike))

    def label(self) -> str:
        contract = "FUT" if self.kind == "FUT" else f"{self.strike:g}{self.kind}"
        size = f"{self.lots():g}L" if self.lot_size else f"{abs(self.qty)}"
        return f"{'+' if self.qty > 0 else '-'}{size} {self.underlying} {self.expiry:%d%b%y} {contract}"


# ---------------------------------------------------------------------------------------------------- pricing
def local_time(moment: datetime) -> datetime:
    """IST wall-clock time, naive. A naive input is taken to be IST already."""
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(IST).replace(tzinfo=None)


def year_frac(now: datetime, expiry: date) -> float:
    """Calendar time to expiry (15:30 IST) in years."""
    seconds = (datetime.combine(expiry, EXPIRY_TIME) - local_time(now)).total_seconds()
    return max(seconds, 0.0) / YEAR_SECONDS


def forward(spot: float, years: float, cfg: MarginConfig = DEFAULT_CONFIG) -> float:
    return spot * math.exp((cfg.rate - cfg.div_yield) * years)


def b76(fwd: float, strike: float, years: float, vol: float, kind: str, rate: float) -> float:
    if kind == "FUT":
        return fwd
    if years <= 1e-9 or vol <= 1e-9:
        return max(0.0, fwd - strike) if kind == "CE" else max(0.0, strike - fwd)
    return black76.black76_price(fwd, strike, years, rate, vol, kind == "CE")


def implied_vol(price: float, fwd: float, strike: float, years: float, kind: str, rate: float) -> float:
    """IV of an option premium. At or below intrinsic (or at expiry) 1%, as in the notebook; unsolvable raises."""
    intrinsic = max(0.0, (fwd - strike) if kind == "CE" else (strike - fwd)) * math.exp(-rate * years)
    if years <= 1e-9 or price <= intrinsic + 1e-6:
        return 0.01
    vol = black76.implied_vol(price, fwd, strike, years, rate, kind == "CE")
    if vol is None:
        raise ValueError(f"No implied vol for {kind} {strike:g} at premium {price} (forward {fwd:.2f}, {years:.5f} y)")
    return vol


def ewma_vol(closes: Sequence[float], lam: float = 0.995) -> Tuple[float, float]:
    """NSE-style EWMA volatility of daily log returns: (daily sigma, annualised sigma)."""
    values = [float(x) for x in closes]
    if len(values) < 2:
        raise ValueError("ewma_vol needs at least two closes")
    returns = [math.log(b / a) for a, b in zip(values, values[1:])]
    var = returns[0] ** 2
    for x in returns[1:]:
        var = lam * var + (1 - lam) * x * x
    sd = math.sqrt(var)
    return sd, sd * math.sqrt(252)


@dataclass(frozen=True)
class MarketSnapshot:
    """What the engines need about the market at one instant."""
    now: datetime
    spot: float                          # underlying level used to price scenarios
    prev_close: float                    # previous official close (exposure notional, deep-OTM test, PSR base)
    psr_points: Optional[float] = None   # PSR in index points, when known (e.g. backed out of the futures SPAN)
    sigma_daily: Optional[float] = None  # EWMA daily sigma (PSR = max(floor, 6 sigma sqrt 2))
    sigma_annual: Optional[float] = None
    futures_price: Dict[date, float] = field(default_factory=dict)  # per-expiry futures marks, optional

    def psr(self, cfg: MarginConfig, long_dated: bool = False) -> float:
        if self.psr_points:
            return self.psr_points
        floor = cfg.psr_floor_long_dated if long_dated else cfg.psr_floor
        return max(floor, cfg.psr_sigma_mult * (self.sigma_daily or 0.0)) * self.prev_close

    def vsr(self, cfg: MarginConfig) -> float:
        return max(cfg.vsr_floor, cfg.vsr_frac * (self.sigma_annual or 0.0))

    def fwd(self, expiry: date, cfg: MarginConfig) -> float:
        if expiry in self.futures_price:
            return self.futures_price[expiry]
        return forward(self.spot, year_frac(self.now, expiry), cfg)

    def today(self) -> date:
        return local_time(self.now).date()


def price_legs(legs: Iterable[Leg], mkt: MarketSnapshot, cfg: MarginConfig = DEFAULT_CONFIG) -> List[Leg]:
    """Fill missing prices from IVs or IVs from prices, so every leg has both."""
    out = []
    for leg in legs:
        years = year_frac(mkt.now, leg.expiry)
        fwd = mkt.fwd(leg.expiry, cfg)
        if leg.kind == "FUT":
            leg = replace(leg, price=leg.price if leg.price is not None else fwd)
        elif leg.price is None and leg.iv is not None:
            leg = replace(leg, price=b76(fwd, leg.strike, years, leg.iv, leg.kind, cfg.rate))
        elif leg.iv is None and leg.price is not None:
            leg = replace(leg, iv=implied_vol(leg.price, fwd, leg.strike, years, leg.kind, cfg.rate))
        elif leg.price is None and leg.iv is None:
            raise ValueError(f"{leg.label()}: need a price or an IV")
        out.append(leg)
    return out


# ------------------------------------------------------------------------------------------------------- SPAN
# NSE SPAN scenario order: 1-14 = price 0, +-1/3, +-2/3, +-3/3 of PSR x vol up/down; 15-16 = +-2 x PSR, 35% cover.
SCENARIOS: List[Tuple[float, int, Optional[float]]] = [
    (0.0, +1, 1.0), (0.0, -1, 1.0),
    (+1 / 3, +1, 1.0), (+1 / 3, -1, 1.0), (-1 / 3, +1, 1.0), (-1 / 3, -1, 1.0),
    (+2 / 3, +1, 1.0), (+2 / 3, -1, 1.0), (-2 / 3, +1, 1.0), (-2 / 3, -1, 1.0),
    (+1.0, +1, 1.0), (+1.0, -1, 1.0), (-1.0, +1, 1.0), (-1.0, -1, 1.0),
    (+2.0, 0, None), (-2.0, 0, None),   # extreme moves: multiplier and cover from the config
]
SCENARIO_LABELS = ["0 / vol+", "0 / vol-", "+1/3 / vol+", "+1/3 / vol-", "-1/3 / vol+", "-1/3 / vol-",
                   "+2/3 / vol+", "+2/3 / vol-", "-2/3 / vol+", "-2/3 / vol-", "+3/3 / vol+", "+3/3 / vol-",
                   "-3/3 / vol+", "-3/3 / vol-", "+2xPSR (35%)", "-2xPSR (35%)"]


@dataclass(frozen=True)
class SpanBreakdown:
    span: float
    scan_risk: float
    worst_scenario: str
    calendar_charge: float
    short_option_min: float
    net_option_value: float          # sum of qty x premium (long +, short -)
    scenario_losses: List[float]
    source: str


def _delta(fwd, strike, years, vol, kind):
    if kind == "FUT":
        return 1.0
    if years <= 1e-9 or vol <= 1e-9:
        return float((fwd > strike) if kind == "CE" else -(fwd < strike))
    return black76.black76_delta(fwd, strike, years, vol, kind == "CE")


def _calendar_charge(delta_by_expiry: Dict[date, float], far_value: Dict[date, float], rate: float) -> float:
    """Delta-based calendar spread charge: pair opposite-signed net deltas, nearest expiries first."""
    left = dict(delta_by_expiry)
    expiries = sorted(left)
    total = 0.0
    for i, near in enumerate(expiries):
        for far in expiries[i + 1:]:
            dn, df = left[near], left[far]
            if dn == 0 or df == 0 or (dn > 0) == (df > 0):
                continue
            n = min(abs(dn), abs(df))
            total += n * rate * far_value[far]
            left[near] -= math.copysign(n, dn)
            left[far] -= math.copysign(n, df)
    return total


def _argmax(values: Sequence[float]) -> int:
    return max(range(len(values)), key=values.__getitem__)


class ScenarioSpanEngine:
    """Rebuilds NSE's 16 SPAN scenarios with Black-76 (no risk arrays needed).

    SPAN = max(0, worst scenario loss + calendar charge - net option value). A short option's SPAN includes its
    premium (as Zerodha shows it); a long option's SPAN is 0.
    """
    name = "scenario-model"

    def __init__(self, cfg: MarginConfig = DEFAULT_CONFIG):
        self.cfg = cfg

    def _losses(self, legs: List[Leg], mkt: MarketSnapshot) -> List[float]:
        cfg = self.cfg
        losses = [0.0] * 16
        vsr = mkt.vsr(cfg)
        for leg in legs:
            years = year_frac(mkt.now, leg.expiry)
            psr = mkt.psr(cfg, years > 0.75)
            years_after = max(years - cfg.lookahead_days / 365.0, 0.0)
            fwd0 = mkt.fwd(leg.expiry, cfg)
            value0 = leg.price if leg.price is not None else b76(fwd0, leg.strike, years, leg.iv, leg.kind, cfg.rate)
            for j, (move, dvol, cover) in enumerate(SCENARIOS):
                if cover is None:
                    move, cover = math.copysign(cfg.extreme_mult, move), cfg.extreme_cover
                fwd1 = fwd0 + move * psr * (fwd0 / mkt.spot)       # move the underlying by move x PSR points
                vol = max((leg.iv or 0.0) + dvol * vsr, 0.005)
                value1 = b76(fwd1, leg.strike, years_after, vol, leg.kind, cfg.rate) if leg.is_option else fwd1
                losses[j] += -leg.qty * (value1 - value0) * cover
        return losses

    def span(self, legs: List[Leg], mkt: MarketSnapshot) -> SpanBreakdown:
        cfg = self.cfg
        legs = [leg for leg in price_legs(legs, mkt, cfg) if leg.qty != 0]
        if not legs:
            return SpanBreakdown(0.0, 0.0, "-", 0.0, 0.0, 0.0, [0.0] * 16, self.name)
        today = mkt.today()
        # SEBI (Feb 2025): no calendar-spread offset for contracts on their expiry day, so margin them separately.
        groups = [[leg for leg in legs if leg.expiry == today], [leg for leg in legs if leg.expiry != today]]
        scan, losses_all, worst = 0.0, [0.0] * 16, "-"
        for group in groups:
            if not group:
                continue
            losses = self._losses(group, mkt)
            j = _argmax(losses)
            if losses[j] > 0:
                scan += losses[j]
            losses_all = [a + b for a, b in zip(losses_all, losses)]
            worst = SCENARIO_LABELS[j]
        deltas, far_value = {}, {}
        for leg in groups[1]:
            years = year_frac(mkt.now, leg.expiry)
            fwd = mkt.fwd(leg.expiry, cfg)
            deltas[leg.expiry] = deltas.get(leg.expiry, 0.0) + leg.qty * _delta(fwd, leg.strike, years, leg.iv or 0.0,
                                                                              leg.kind)
            far_value[leg.expiry] = fwd
        calendar = _calendar_charge(deltas, far_value, cfg.calendar_charge_rate) if len(deltas) > 1 else 0.0
        som = cfg.som_rate * sum(-leg.qty for leg in legs if leg.is_option and leg.qty < 0) * mkt.prev_close
        nov = sum(leg.qty * leg.price for leg in legs if leg.is_option)
        span = max(0.0, max(scan + calendar, som) - nov)
        return SpanBreakdown(span, scan, worst, calendar, som, nov, losses_all, self.name)


# --------------------------------------------------------------------------------------------------- exposure
@dataclass(frozen=True)
class ExposureBreakdown:
    exposure: float
    expiry_day_elm: float
    by_leg: List[Tuple[str, float, float]]   # (label, rate, amount)


class ExposureEngine:
    """NSE extreme-loss (exposure) margin. Short options and futures only; long options pay none."""

    def __init__(self, cfg: MarginConfig = DEFAULT_CONFIG):
        self.cfg = cfg

    def notional_price(self, mkt: MarketSnapshot) -> float:
        cfg = self.cfg
        if cfg.exposure_notional == "fixed":
            return cfg.exposure_notional_fixed
        return mkt.spot if cfg.exposure_notional == "spot" else mkt.prev_close

    def compute(self, legs: List[Leg], mkt: MarketSnapshot) -> ExposureBreakdown:
        cfg, base = self.cfg, self.notional_price(mkt)
        today = mkt.today()
        exposure, expiry_elm, rows = 0.0, 0.0, []
        # Futures: 2% of contract value; matched calendar spreads pay on 1/3 of the far month (not on expiry day).
        futures = sorted([leg for leg in legs if leg.kind == "FUT" and leg.qty != 0], key=lambda leg: leg.expiry)
        longs = sum(leg.qty for leg in futures if leg.qty > 0)
        shorts = -sum(leg.qty for leg in futures if leg.qty < 0)
        multi = len({leg.expiry for leg in futures}) > 1 and not any(leg.expiry == today for leg in futures)
        matched = min(longs, shorts) if multi else 0
        if futures:
            far = futures[-1]
            far_price = far.price or mkt.fwd(far.expiry, cfg)
            spread_amount = cfg.elm_index * far_price * matched / 3.0
            if matched:
                rows.append(("futures calendar spread (1/3 of far month)", cfg.elm_index / 3, spread_amount))
                exposure += spread_amount
            left = {+1: longs - matched, -1: shorts - matched}
            for leg in futures:
                sign = 1 if leg.qty > 0 else -1
                qty = min(abs(leg.qty), left[sign])
                left[sign] -= qty
                if qty <= 0:
                    continue
                amount = cfg.elm_index * (leg.price or mkt.fwd(leg.expiry, cfg)) * qty
                rows.append((leg.label(), cfg.elm_index, amount))
                exposure += amount
        for leg in legs:
            if leg.kind == "FUT" or leg.qty >= 0:
                continue
            years = year_frac(mkt.now, leg.expiry)
            otm = (leg.strike / mkt.prev_close - 1) if leg.kind == "CE" else (1 - leg.strike / mkt.prev_close)
            if years > 0.75:
                rate = cfg.elm_long_dated
            else:
                rate = cfg.elm_deep_otm if otm > cfg.deep_otm_threshold else cfg.elm_index
            amount = rate * base * abs(leg.qty)
            rows.append((leg.label(), rate, amount))
            exposure += amount
            if leg.expiry == today:
                extra = cfg.elm_expiry_day_short_opt * base * abs(leg.qty)
                expiry_elm += extra
                rows.append((leg.label() + " - expiry-day ELM", cfg.elm_expiry_day_short_opt, extra))
        return ExposureBreakdown(exposure, expiry_elm, rows)


# ---------------------------------------------------------------------------------------------------- charges
def calculator_charges(calculator, segment: str = "OPT") -> Charges:
    """Charges function backed by the gateway's `ChargesCalculator` (or its vendored copy). Ignores the date."""
    def charges(side: str, price: float, quantity: int, when: Optional[datetime] = None, exercise: bool = False):
        parts = calculator.compute(segment, side, Decimal(str(price)), Decimal(abs(int(quantity))), exercise=exercise)
        return float(parts["total"])
    return charges


def basket_charges(legs: Iterable[Leg], charges: Charges, when: datetime, closing: bool = False) -> float:
    """Charges to open (or close) every leg once at its current premium."""
    total = 0.0
    for leg in legs:
        side = leg.side if not closing else ("SELL" if leg.qty > 0 else "BUY")
        total += charges(side, leg.price or 0.0, abs(leg.qty), when)
    return total


def expiry_pnl_range(legs: List[Leg], spot: float) -> Tuple[float, float, bool]:
    """(max loss, max profit, unbounded?) at expiry, from the entry premiums."""
    legs = [leg for leg in legs if leg.qty]
    credit = -sum(leg.qty * (leg.price or 0.0) for leg in legs if leg.is_option)
    futures_cost = sum(leg.qty * (leg.price or spot) for leg in legs if leg.kind == "FUT")
    upslope = sum(leg.qty for leg in legs if leg.kind in ("CE", "FUT"))
    grid = sorted({0.0, spot * 0.5, spot * 1.5} | {leg.strike for leg in legs if leg.is_option})

    def pnl(level):
        value = 0.0
        for leg in legs:
            if leg.kind == "CE":
                value += leg.qty * max(0.0, level - leg.strike)
            elif leg.kind == "PE":
                value += leg.qty * max(0.0, leg.strike - level)
            else:
                value += leg.qty * level
        return value + credit - futures_cost

    values = [pnl(level) for level in grid]
    unbounded = upslope < 0
    return (-min(values) if not unbounded else float("inf")), (max(values) if upslope <= 0 else float("inf")), unbounded


# ----------------------------------------------------------------------------------------------- calculator
@dataclass(frozen=True)
class MarginResult:
    engine: str
    span: float
    exposure: float
    expiry_day_elm: float
    premium_paid: float            # long legs, cash out (collected upfront)
    premium_received: float        # short legs, credited after the fill (same day: only for option buys)
    standalone_total: float        # each leg margined alone (no hedge benefit)
    span_detail: Optional[SpanBreakdown] = None
    exposure_detail: Optional[ExposureBreakdown] = None

    @property
    def blocked(self) -> float:
        """What Kite shows as used margin: SPAN + exposure (+ expiry-day ELM)."""
        return self.span + self.exposure + self.expiry_day_elm

    @property
    def kite_final_total(self) -> float:
        """Kite /margins/basket final.total: SPAN + exposure + net option premium."""
        return self.blocked + self.premium_paid - self.premium_received

    @property
    def hedge_benefit(self) -> float:
        return max(0.0, self.standalone_total - self.blocked)

    @property
    def upfront_cash_hedge_first(self) -> float:
        """Buy the hedges first, then sell: wing premium + full SPAN + exposure must be free before the sell."""
        return self.premium_paid + self.blocked

    def as_dict(self) -> Dict[str, object]:
        return dict(engine=self.engine, span=round(self.span, 2), exposure=round(self.exposure, 2),
                    expiry_day_elm=round(self.expiry_day_elm, 2), blocked=round(self.blocked, 2),
                    premium_paid=round(self.premium_paid, 2), premium_received=round(self.premium_received, 2),
                    kite_final_total=round(self.kite_final_total, 2), standalone_total=round(self.standalone_total, 2),
                    hedge_benefit=round(self.hedge_benefit, 2),
                    upfront_cash_hedge_first=round(self.upfront_cash_hedge_first, 2))


class ZerodhaMarginCalculator:
    """Scenario SPAN + NSE exposure + Zerodha account rules."""

    def __init__(self, span_engine: Optional[ScenarioSpanEngine] = None, cfg: MarginConfig = DEFAULT_CONFIG):
        self.cfg = cfg
        self.span_engine = span_engine or ScenarioSpanEngine(cfg)
        self.exposure_engine = ExposureEngine(cfg)

    def _core(self, legs: List[Leg], mkt: MarketSnapshot) -> Tuple[SpanBreakdown, ExposureBreakdown]:
        legs = price_legs(legs, mkt, self.cfg)
        return self.span_engine.span(legs, mkt), self.exposure_engine.compute(legs, mkt)

    def margin(self, legs: List[Leg], mkt: MarketSnapshot, standalone: bool = True) -> MarginResult:
        legs = price_legs(legs, mkt, self.cfg)
        span, exposure = self._core(legs, mkt)
        paid = sum(leg.qty * leg.price for leg in legs if leg.is_option and leg.qty > 0)
        received = -sum(leg.qty * leg.price for leg in legs if leg.is_option and leg.qty < 0)
        alone = 0.0
        if standalone:
            for leg in legs:
                s1, e1 = self._core([leg], mkt)
                alone += s1.span + e1.exposure + e1.expiry_day_elm
        return MarginResult(self.span_engine.name, span.span, exposure.exposure, exposure.expiry_day_elm, paid,
                            received, alone, span, exposure)

    def entry_paths(self, legs: List[Leg], mkt: MarketSnapshot) -> Dict[str, float]:
        """Cash needed at the worst moment of entering the basket, per order sequence."""
        full = self.margin(legs, mkt, standalone=False)
        shorts = [leg for leg in legs if leg.qty < 0]
        shorts_only = self.margin(shorts, mkt, standalone=False) if shorts else full
        hedge_first = full.premium_paid + full.blocked
        short_first = max(shorts_only.blocked, full.blocked + max(0.0, full.premium_paid - full.premium_received))
        # exiting the hedges before the shorts leaves the shorts naked for a moment
        return dict(hedge_first=hedge_first, short_first=short_first, exit_longs_first_peak=shorts_only.blocked)


# --------------------------------------------------------------------------------- capital plan for one basket
@dataclass(frozen=True)
class CapitalPlan:
    strategy: str
    lots: Optional[float]
    margin: MarginResult
    entry_hedge_first: float
    entry_short_first: float
    expiry_day_addon: float
    stress_peak: float
    stress_worst_case: str
    charges_round_trip: float
    max_loss: float
    max_profit: float
    required_deposit: float
    recommended_deposit: float
    min_cash: float
    pledged_collateral_mv: float

    def as_dict(self) -> Dict[str, object]:
        out = {key: (round(value, 2) if isinstance(value, float) and math.isfinite(value) else value)
               for key, value in asdict(self).items() if key != "margin"}
        out["margin"] = self.margin.as_dict()
        return out


def _reprice(legs: List[Leg], mkt: MarketSnapshot, d_spot: float, d_iv: float,
             cfg: MarginConfig) -> Tuple[List[Leg], MarketSnapshot]:
    moved = replace(mkt, spot=mkt.spot * (1 + d_spot), futures_price={})
    out = []
    for leg in legs:
        if leg.kind == "FUT":
            out.append(replace(leg, price=moved.fwd(leg.expiry, cfg)))
            continue
        iv = (leg.iv or 0.0) + d_iv
        years = year_frac(mkt.now, leg.expiry)
        out.append(replace(leg, iv=iv, price=b76(moved.fwd(leg.expiry, cfg), leg.strike, years, iv, leg.kind,
                                                 cfg.rate)))
    return out, moved


def plan_capital(name: str, legs: List[Leg], mkt: MarketSnapshot, calc: Optional[ZerodhaMarginCalculator] = None,
                 hold_to_expiry_day: bool = True, cfg: Optional[MarginConfig] = None, *,
                 charges: Charges) -> CapitalPlan:
    """How much to keep in the Zerodha account to run this basket without a margin shortfall.

    Account identity: cash = deposit - premium paid + premium received (credited, settles T+1) - charges
    At entry (hedge first): deposit >= premium paid + SPAN + exposure + opening charges (credit arrives after the sell)
    While held:             deposit >= stress peak + expiry-day add-on + premium paid - premium received
                                       + round-trip charges   (SPAN carries the MTM through the net option value)
    Expiry-day add-on:      2% ELM x notional per short option unit, when held into expiry day (SEBI, 20 Nov 2024)
    Recommended deposit = max(entry, while held) x (1 + safety buffer).
    """
    cfg = cfg or (calc.cfg if calc else DEFAULT_CONFIG)
    calc = calc or ZerodhaMarginCalculator(cfg=cfg)
    legs = price_legs(legs, mkt, cfg)
    margin = calc.margin(legs, mkt)
    paths = calc.entry_paths(legs, mkt)
    short_units = sum(-leg.qty for leg in legs if leg.is_option and leg.qty < 0)
    addon = (cfg.elm_expiry_day_short_opt * calc.exposure_engine.notional_price(mkt) * short_units
             if hold_to_expiry_day else 0.0)
    # Stress: re-margin after adverse spot / IV moves, anchored to the chosen engine's level.
    model = ZerodhaMarginCalculator(ScenarioSpanEngine(cfg), cfg)
    base_model = model.margin(legs, mkt, standalone=False).blocked
    scale = margin.blocked / base_model if base_model > 0 else 1.0
    worst, label = margin.blocked, "unchanged"
    for d_spot in cfg.stress_spot_moves:
        for d_iv in (0.0, cfg.stress_iv_shift):
            moved_legs, moved_mkt = _reprice(legs, mkt, d_spot, d_iv, cfg)
            blocked = model.margin(moved_legs, moved_mkt, standalone=False).blocked * scale
            if blocked > worst:
                worst, label = blocked, f"spot {d_spot:+.0%}, IV {d_iv * 100:+.0f} pts"
    opening = basket_charges(legs, charges, mkt.now)
    round_trip = opening + basket_charges(legs, charges, mkt.now, closing=True)
    hold_need = worst + addon + margin.premium_paid - margin.premium_received + round_trip
    entry_need = paths["hedge_first"] + opening
    required = max(entry_need, hold_need)
    peak_margin = worst + addon
    min_cash = margin.premium_paid + cfg.cash_ratio * peak_margin + round_trip
    pledged = (1 - cfg.cash_ratio) * peak_margin / (1 - cfg.collateral_haircut)
    max_loss, max_profit, _ = expiry_pnl_range(legs, mkt.spot)
    return CapitalPlan(name, legs[0].lots() if legs else 0, margin, paths["hedge_first"], paths["short_first"], addon,
                       worst, label, round_trip, max_loss, max_profit, required, required * (1 + cfg.safety_buffer),
                       min_cash, pledged)


def max_lots_for_capital(capital: float, per_lot_plan: CapitalPlan) -> int:
    """Margins scale linearly with lots for a fixed structure (checked on Zerodha: 2 lots = 2 x 1 lot)."""
    return int(capital // per_lot_plan.recommended_deposit)


# ---------------------------------------------------------------------------------- backtest replay planner
@dataclass(frozen=True)
class StrategyCapital:
    strategy: str
    required_deposit: float            # smallest deposit that never goes short of margin (exact replay)
    recommended_deposit: float         # required x (1 + safety buffer)
    peak_blocked: float
    peak_at: Optional[datetime]
    peak_reason: str
    net_pnl: float
    charges: float
    trades: int
    timeline: List[Dict[str, object]]

    def summary(self) -> Dict[str, object]:
        return {"strategy": self.strategy, "required_deposit": round(self.required_deposit, 2),
                "recommended_deposit": round(self.recommended_deposit, 2),
                "peak_blocked": round(self.peak_blocked, 2),
                "peak_at": self.peak_at.isoformat() if self.peak_at else None, "peak_reason": self.peak_reason,
                "net_pnl": round(self.net_pnl, 2), "charges": round(self.charges, 2), "baskets": self.trades,
                "return_on_recommended_deposit": (self.net_pnl / self.recommended_deposit
                                                  if self.recommended_deposit else None)}


ORDER_FIELDS = ("ts", "strategy", "underlying", "expiry", "kind", "strike", "qty", "price")


def _order(raw) -> dict:
    get = raw.get if isinstance(raw, dict) else (lambda name, default=None: getattr(raw, name, default))
    order = {name: get(name) for name in ORDER_FIELDS}
    missing = [name for name, value in order.items() if value is None]
    if missing:
        raise ValueError(f"order is missing {missing}")
    if order["kind"] not in ("CE", "PE"):
        raise ValueError(f"only option orders are replayed (futures cash flows are not modelled): {order['kind']}")
    expiry = order["expiry"]
    order.update(ts=local_time(order["ts"]), expiry=expiry.date() if isinstance(expiry, datetime) else expiry,
                 strike=float(order["strike"]), qty=int(order["qty"]), price=float(order["price"]),
                 lot_size=int(get("lot_size", 0) or 0))
    return order


class BacktestCapitalPlanner:
    """Replays a strategy's orders through Zerodha's funding rules and finds the deposit it really needs.

    orders: iterable of dicts (or objects) with ts, strategy, underlying, expiry, kind (CE/PE), strike,
            qty (signed units, + buy), price; optional lot_size.
    market(ts) -> MarketSnapshot ; price(ts, leg) -> mark of an open leg. ts is passed as naive IST.
    Rules applied at every event:
      BUY  : deposit + cash_after  >= blocked_after       (premium paid upfront)
      SELL : deposit + cash_before >= blocked_after       (credit arrives after the fill)
      09:15 on expiry days and 15:30 every day: deposit + cash >= blocked (with expiry-day ELM, MTM via NOV)
      Expiry: cash-settled at intrinsic; exercise STT on long ITM options.
    """

    def __init__(self, calc: ZerodhaMarginCalculator, market, price, trading_days: Sequence[date], *,
                 charges: Charges, cfg: Optional[MarginConfig] = None):
        self.calc, self.market, self.price, self.charges = calc, market, price, charges
        self.days = sorted(trading_days)
        self.cfg = cfg or calc.cfg

    def _blocked(self, book: Dict[Tuple, Leg], ts: datetime) -> float:
        legs = [replace(leg, price=self.price(ts, leg), iv=None) for leg in book.values() if leg.qty]
        if not legs:
            return 0.0
        return self.calc.margin(legs, self.market(ts), standalone=False).blocked

    def run(self, orders) -> Dict[str, StrategyCapital]:
        ordered = sorted((_order(o) for o in orders), key=lambda o: o["ts"])
        by_strategy: Dict[str, List[dict]] = {}
        for order in ordered:
            by_strategy.setdefault(order["strategy"], []).append(order)
        return {name: self._run_one(name, items) for name, items in by_strategy.items()}

    def _run_one(self, strategy: str, orders: List[dict]) -> StrategyCapital:
        book: Dict[Tuple, Leg] = {}
        state = dict(cash=0.0, charges=0.0, need_max=0.0, peak_blocked=0.0, peak_at=None, reason="")
        rows: List[Dict[str, object]] = []
        first, last = orders[0]["ts"].date(), orders[-1]["ts"].date()
        expiries = {o["expiry"] for o in orders}
        last = max([last, *expiries])
        baskets: Dict[datetime, List[dict]] = {}
        for order in orders:
            baskets.setdefault(order["ts"], []).append(order)
        events = [(ts, 1, group) for ts, group in baskets.items()]
        for day in self.days:
            if first <= day <= last:
                if day in expiries:
                    events.append((datetime.combine(day, EXPIRY_DAY_OPEN), 0, None))
                events.append((datetime.combine(day, EXPIRY_TIME), 2, None))
        events.sort(key=lambda e: (e[0], e[1]))

        def note(ts, kind, blocked, need):
            rows.append(dict(ts=ts, event=kind, blocked=blocked, cash=state["cash"], deposit_needed=need,
                             open_legs=sum(1 for leg in book.values() if leg.qty)))
            state["peak_blocked"] = max(state["peak_blocked"], blocked)
            if need > state["need_max"]:
                state.update(need_max=need, peak_at=ts, reason=kind)

        for ts, kind, group in events:
            if kind == 1:   # a basket of orders: buys (hedges, short cover) first, then sells
                for order in sorted(group, key=lambda o: 1 if o["qty"] < 0 else 0):
                    leg = Leg(order["underlying"], order["expiry"], order["kind"], order["strike"], order["qty"],
                              lot_size=order["lot_size"])
                    previous = book.get(leg.key())
                    new_qty = (previous.qty if previous else 0) + leg.qty
                    cash_before = state["cash"]
                    side = leg.side
                    fee = self.charges(side, order["price"], abs(leg.qty), ts)
                    state["charges"] += fee
                    state["cash"] += -leg.qty * order["price"] - fee
                    if new_qty == 0:
                        book.pop(leg.key(), None)
                    else:
                        book[leg.key()] = replace(leg, qty=new_qty)
                    blocked = self._blocked(book, ts)
                    need = blocked - (state["cash"] if side == "BUY" else cash_before)
                    note(ts, f"{side} {leg.label()}", blocked, need)
                continue
            day = ts.date()
            if kind == 2:   # 15:30: settle what expires today, then the end-of-day margin
                for key, leg in list(book.items()):
                    if leg.expiry == day:
                        spot = self.market(ts).spot
                        intrinsic = max(0.0, spot - leg.strike) if leg.kind == "CE" else max(0.0, leg.strike - spot)
                        state["cash"] += leg.qty * intrinsic
                        if leg.qty > 0 and intrinsic > 0:
                            stt = self.charges("SELL", intrinsic, leg.qty, ts, exercise=True)
                            state["cash"] -= stt
                            state["charges"] += stt
                        book.pop(key)
            if not book:
                note(ts, "EOD flat", 0.0, -state["cash"])
                continue
            blocked = self._blocked(book, ts)
            note(ts, "expiry-day open (ELM +2%)" if kind == 0 else "EOD re-margin", blocked, blocked - state["cash"])
        required = max(0.0, state["need_max"])
        return StrategyCapital(strategy, required, required * (1 + self.cfg.safety_buffer), state["peak_blocked"],
                               state["peak_at"], state["reason"], state["cash"], state["charges"], len(baskets), rows)
