"""finflock_options.py: exit gates and structure selection for NIFTY weekly credit spreads.

VENDORED, UNMODIFIED LOGIC from the analyst's module of 16 Nov 2026
(report "NIFTY strategies: exit gates and selector fix", finflock_options 1.0.0).
Only the built-in tests and the demo were moved out: the 26 tests live in
``tests/test_finflock_options.py``. The engine wiring (parameters, quotes,
state persistence, ledger) is in ``option_analytics.gate_runtime``; do not edit
the decision logic here without the analyst, so the code stays identical to
the version his simulation replayed.

Single-file version (Python 3.10+, standard library only).

    ExitGate           Per-bar exit decisions. Exits BEFORE expiry when conditions are favourable
                       (90% captured, 80% on the afternoon before expiry, or a 35-pt giveback from a
                       70%+ peak), stops out at 50% of max loss, otherwise holds to 14:45 on expiry day.
    StructureSelector  Prices BOTH sides on every evaluation and routes to an IRON_CONDOR,
                       PUT_CREDIT_SPREAD, CALL_CREDIT_SPREAD or NO_TRADE (fixes the auto-selector
                       only ever picking one-sided credit spreads).

Thresholds come from a 16,000-week simulation per case (see the 16 Nov 2026 report).
All of them are fields on ExitPolicyConfig / SelectorConfig.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo

# ============================================================================================
# CALENDAR_NSE
# NSE session and expiry helpers.
#
# Expiry dates should come from the contract (IBKR lastTradeDateOrContractMonth),
# not from "every Tuesday": when a Tuesday is a holiday the weekly expiry moves to
# the previous trading day (e.g. 10 Nov 2026 -> Mon 9 Nov; 24 Nov 2026 -> Mon 23 Nov).
# ============================================================================================
IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)

# Verified trading holidays used in the Nov 2026 analysis. Load the full year from
# the NSE holiday circular at start-up and pass it to NseCalendar(holidays=...).
DEFAULT_HOLIDAYS_2026: Set[date] = {
    date(2026, 11, 10),  # Diwali-Balipratipada
    date(2026, 11, 24),  # Guru Nanak Jayanti
}


class NseCalendar:
    def __init__(self, holidays: Optional[Iterable[date]] = None):
        self.holidays: Set[date] = set(holidays) if holidays is not None else set(DEFAULT_HOLIDAYS_2026)

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def previous_trading_day(self, d: date) -> date:
        p = d - timedelta(days=1)
        while not self.is_trading_day(p):
            p -= timedelta(days=1)
        return p

    def next_trading_day(self, d: date) -> date:
        n = d + timedelta(days=1)
        while not self.is_trading_day(n):
            n += timedelta(days=1)
        return n

    def in_session(self, ts: datetime) -> bool:
        ts = ts.astimezone(IST)
        return self.is_trading_day(ts.date()) and SESSION_OPEN <= ts.time() <= SESSION_CLOSE

    def weekly_expiry(self, nominal_tuesday: date) -> date:
        """Holiday-adjusted weekly expiry for a nominal Tuesday."""
        d = nominal_tuesday
        while not self.is_trading_day(d):
            d -= timedelta(days=1)
        return d

    def trading_days_to_expiry(self, ts: datetime, expiry: date) -> float:
        """Trading days left until 15:30 on expiry, counting today's remaining session as a fraction."""
        ts = ts.astimezone(IST)
        session_min = (datetime.combine(ts.date(), SESSION_CLOSE) - datetime.combine(ts.date(), SESSION_OPEN)).seconds / 60
        days = 0.0
        if self.is_trading_day(ts.date()) and ts.date() <= expiry:
            close_today = datetime.combine(ts.date(), SESSION_CLOSE, IST)
            start = max(ts, datetime.combine(ts.date(), SESSION_OPEN, IST))
            days += max(0.0, (close_today - start).total_seconds() / 60 / session_min)
        d = ts.date() + timedelta(days=1)
        while d <= expiry:
            if self.is_trading_day(d):
                days += 1.0
            d += timedelta(days=1)
        return days

    def is_expiry_eve(self, ts: datetime, expiry: date) -> bool:
        return ts.astimezone(IST).date() == self.previous_trading_day(expiry)

    def is_expiry_day(self, ts: datetime, expiry: date) -> bool:
        return ts.astimezone(IST).date() == expiry


# ============================================================================================
# PRICING
# Small, dependency-free Black-Scholes helpers (forward = spot, r = 0).
# ============================================================================================
def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def year_fraction(ts: datetime, expiry: date) -> float:
    """Calendar time from ts to 15:30 IST on expiry, in years (floor 1 minute)."""
    end = datetime.combine(expiry, SESSION_CLOSE, IST)
    secs = (end - ts.astimezone(IST)).total_seconds()
    return max(secs, 60.0) / (365.0 * 24 * 3600)


def prob_finish_below(spot: float, strike: float, iv: float, t: float) -> float:
    """Risk-neutral probability the index settles below `strike` at expiry."""
    if iv <= 0 or t <= 0:
        return 1.0 if spot < strike else 0.0
    sd = iv * math.sqrt(t)
    d2 = (math.log(spot / strike) - 0.5 * sd * sd) / sd
    return norm_cdf(-d2)


def prob_finish_above(spot: float, strike: float, iv: float, t: float) -> float:
    return 1.0 - prob_finish_below(spot, strike, iv, t)


def bs_price(spot: float, strike: float, iv: float, t: float, right: str) -> float:
    if iv <= 0 or t <= 0:
        return max(0.0, spot - strike) if right == "C" else max(0.0, strike - spot)
    sd = iv * math.sqrt(t)
    d1 = (math.log(spot / strike) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    if right == "C":
        return spot * norm_cdf(d1) - strike * norm_cdf(d2)
    return strike * norm_cdf(-d2) - spot * norm_cdf(-d1)


def expected_move(spot: float, iv: float, t: float) -> float:
    """One standard deviation of the index to expiry, in points."""
    return spot * iv * math.sqrt(max(t, 0.0))


# ============================================================================================
# MODELS
# Plain data types shared by the exit gates and the structure selector.
#
# Prices are option premiums in index points (₹ per unit). Quantities are in units
# (1 NIFTY lot = 65 units at the time of writing). Timestamps must be timezone-aware
# IST datetimes for the *close* of the 5-minute bar being evaluated.
# ============================================================================================
class Right(str, Enum):
    CALL = "C"
    PUT = "P"


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class Structure(str, Enum):
    PUT_CREDIT_SPREAD = "PUT_CREDIT_SPREAD"
    CALL_CREDIT_SPREAD = "CALL_CREDIT_SPREAD"
    IRON_CONDOR = "IRON_CONDOR"
    NO_TRADE = "NO_TRADE"


class ExitAction(str, Enum):
    EXIT = "EXIT"      # send closing orders now
    HOLD = "HOLD"      # keep the position, nothing to do
    DEFER = "DEFER"    # cannot decide safely this bar (stale data); re-check next bar


class ExitReason(str, Enum):
    # unfavourable
    HARD_STOP_LOSS = "HARD_STOP_LOSS"
    STALE_QUOTES_EMERGENCY_EXIT = "STALE_QUOTES_EMERGENCY_EXIT"
    # favourable (exit before expiry day because conditions are good)
    PROFIT_LOCK = "FAVOURABLE_PROFIT_LOCK"
    EXPIRY_EVE_PROFIT_LOCK = "FAVOURABLE_EXPIRY_EVE_LOCK"
    PROFIT_GIVEBACK = "FAVOURABLE_GIVEBACK_GUARD"
    # scheduled
    EXPIRY_TIME_EXIT = "EXPIRY_DAY_TIME_EXIT"
    # no action
    HOLD = "HOLD"
    OUTSIDE_SESSION = "OUTSIDE_SESSION"
    CLOSING_PRINT_IGNORED = "CLOSING_PRINT_IGNORED"
    STALE_QUOTES_DEFERRED = "STALE_QUOTES_DEFERRED"
    FROZEN_FEED_DEFERRED = "FROZEN_FEED_DEFERRED"


@dataclass(frozen=True)
class Leg:
    symbol: str
    strike: float
    right: Right
    side: Side
    qty: int                 # units, positive
    entry_price: float       # fill price, points

    @property
    def sign(self) -> int:
        """+1 for long, -1 for short (cash-flow convention: short = credit)."""
        return 1 if self.side == Side.LONG else -1


@dataclass(frozen=True)
class LegQuote:
    bid: float
    ask: float
    ts: datetime

    @property
    def mid(self) -> float:
        return 0.5 * (self.bid + self.ask)

    def is_valid(self) -> bool:
        return self.bid >= 0 and self.ask > 0 and self.ask >= self.bid


@dataclass(frozen=True)
class Position:
    position_id: str
    structure: Structure
    legs: Tuple[Leg, ...]
    expiry: date
    entry_time: datetime

    @property
    def units(self) -> int:
        return self.legs[0].qty

    @property
    def entry_credit(self) -> float:
        """Net credit received per unit, in points (positive for credit structures)."""
        return sum(-leg.sign * leg.entry_price for leg in self.legs)

    @property
    def width(self) -> float:
        """Widest vertical in the structure, in points (an IC can only lose on one side at expiry)."""
        widths = []
        for right in (Right.PUT, Right.CALL):
            strikes = [l.strike for l in self.legs if l.right == right]
            if len(strikes) == 2:
                widths.append(abs(strikes[0] - strikes[1]))
        if not widths:
            raise ValueError("position has no complete vertical")
        return max(widths)

    @property
    def max_loss(self) -> float:
        return self.width - self.entry_credit

    def short_strikes(self) -> Dict[Right, float]:
        return {l.right: l.strike for l in self.legs if l.side == Side.SHORT}


@dataclass(frozen=True)
class MarketSnapshot:
    ts: datetime                         # bar close time, IST, tz-aware
    spot: float
    quotes: Dict[str, LegQuote]          # by leg symbol
    atr14: Optional[float] = None        # Wilder ATR(14) of the index, points


@dataclass
class PositionState:
    """Per-position memory the engine must persist between bars (e.g. JSON column)."""
    peak_capture: float = 0.0
    bars_evaluated: int = 0
    stale_bars: int = 0
    recent_spots: List[Tuple[str, float]] = field(default_factory=list)  # (iso ts, spot)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "PositionState":
        if not d:
            return cls()
        s = cls()
        s.peak_capture = float(d.get("peak_capture", 0.0))
        s.bars_evaluated = int(d.get("bars_evaluated", 0))
        s.stale_bars = int(d.get("stale_bars", 0))
        s.recent_spots = [tuple(x) for x in d.get("recent_spots", [])]
        return s


@dataclass(frozen=True)
class CloseOrder:
    symbol: str
    action: str           # "BUY" to close a short, "SELL" to close a long
    qty: int
    limit_price: float


@dataclass(frozen=True)
class ExitDecision:
    action: ExitAction
    reason: ExitReason
    detail: str
    orders: Tuple[CloseOrder, ...] = ()
    abandoned_legs: Tuple[str, ...] = ()   # left to expire worthless
    alert: bool = False
    metrics: Dict[str, float] = field(default_factory=dict)

    @property
    def is_exit(self) -> bool:
        return self.action == ExitAction.EXIT

    def ledger_text(self) -> str:
        """One-line text in the style of the strategy ledger 'Why' column."""
        return f"{self.reason.value}: {self.detail}"


@dataclass(frozen=True)
class LegSpec:
    strike: float
    right: Right
    side: Side


@dataclass(frozen=True)
class StructureChoice:
    structure: Structure
    expiry: Optional[date]
    legs: Tuple[LegSpec, ...]
    est_credit: float                    # points per unit, from chain mids
    max_loss: float                      # points per unit
    breach_prob_put: Optional[float]     # P(finish below short put) at expiry
    breach_prob_call: Optional[float]    # P(finish above short call) at expiry
    reasons: Tuple[str, ...]             # audit trail, one line per gate

    def ledger_text(self) -> str:
        return f"{self.structure.value}: " + "; ".join(self.reasons)


# ============================================================================================
# CONFIG
# Tunable thresholds. Defaults come from the 16 Nov 2026 simulation study
# (20,000 simulated weeks per case; see the accompanying report, section 4).
#
# Capture = share of the entry credit already earned:
#     capture = (entry_credit - cost_to_close_mid) / entry_credit
#     1.0 = full credit kept, 0.0 = break-even before fees, negative = losing.
# ============================================================================================
@dataclass(frozen=True)
class ExitPolicyConfig:
    # ---- unfavourable: hard stop -------------------------------------------------
    stop_loss_fraction_of_max_loss: Optional[float] = 0.50
    """Close everything when (cost_to_close - credit) >= this x (width - credit)."""

    # ---- favourable: exit before expiry day when conditions are good ---------------
    profit_lock_capture: Optional[float] = 0.90
    """Close once this share of the credit is captured. Only before expiry day:
    on expiry day near-worthless legs are cheaper to let expire than to buy back."""

    expiry_eve_lock_capture: Optional[float] = 0.80
    """On the trading day before expiry, from `expiry_eve_window_start`, close if
    capture >= this. Avoids carrying overnight-gap and expiry-day gamma risk once
    most of the premium is banked."""
    expiry_eve_window_start: time = time(14, 30)

    giveback_arm_capture: Optional[float] = 0.70
    """Arm the giveback guard once peak capture reaches this level..."""
    giveback_drop: float = 0.35
    """...then close if capture falls this far below its peak (e.g. 0.75 -> 0.40)."""

    min_locked_profit_per_lot: float = 250.0
    """Skip a favourable exit if the locked-in profit after closing costs would be
    below this many rupees per lot (fees would eat it)."""

    min_bars_before_favourable: int = 0

    # ---- scheduled ---------------------------------------------------------------
    expiry_day_exit_time: time = time(14, 45)
    """Hard time exit on expiry day. Clear of the 15:15-15:30 frozen-price window."""

    abandon_max_premium: float = 1.0
    """At the time exit, a vertical whose short leg is below this premium (points)..."""
    abandon_min_otm_points: float = 100.0
    """...and at least this far out of the money is left to expire (both legs)."""

    # ---- data-quality guards ------------------------------------------------------
    closing_print_time: time = time(15, 30)
    """Never act on bars at/after this time (the closing print jumps)."""
    max_quote_age_seconds: float = 60.0
    frozen_feed_window_start: time = time(15, 0)
    frozen_feed_bars: int = 3
    """In the last 30 minutes, this many identical consecutive spot prints = frozen feed."""
    stale_alert_after_bars: int = 2
    emergency_breach_atr: float = 0.5
    """If quotes are stale but spot is beyond a short strike by >= this x ATR(14), exit anyway."""

    # ---- execution ----------------------------------------------------------------
    exit_limit_offset_points: float = 0.5
    """Limit = mid +/- this (worse side) for normal exits."""
    protective_limit_offset_points: float = 3.0
    """Wider offset for stops and emergency exits so they fill."""
    lot_units: int = 65
    fee_per_fill: float = 36.0

    @classmethod
    def favourable_early_exit(cls) -> "ExitPolicyConfig":
        """Default: exit before expiry when favourable, otherwise hold to the expiry-day time exit."""
        return cls()

    @classmethod
    def max_expected_value(cls) -> "ExitPolicyConfig":
        """Stop + expiry-day time exit only. Highest simulated expected profit, fewer early exits."""
        return cls(profit_lock_capture=None, expiry_eve_lock_capture=None, giveback_arm_capture=None)

    @classmethod
    def current_behaviour(cls) -> "ExitPolicyConfig":
        """What the engine does today: hold to expiry, no stop. For comparison only."""
        return cls(stop_loss_fraction_of_max_loss=None, profit_lock_capture=None,
                   expiry_eve_lock_capture=None, giveback_arm_capture=None)

    @classmethod
    def from_dict(cls, d: dict) -> "ExitPolicyConfig":
        names = {f.name for f in fields(cls)}
        clean = {}
        for k, v in d.items():
            if k not in names:
                raise KeyError(f"unknown ExitPolicyConfig field: {k}")
            if k.endswith(("_time", "_start")) and isinstance(v, str):
                h, m = v.split(":")
                v = time(int(h), int(m))
            clean[k] = v
        return replace(cls(), **clean)


@dataclass(frozen=True)
class SelectorConfig:
    # ---- entry gates ----------------------------------------------------------------
    rps_min: float = 35.0
    iv_rv_min: float = 1.25
    """Enter only when ATM IV / 10-day realised vol >= this (the volatility premium you sell)."""
    iv_score_min_if_no_rv: float = 30.0
    """Fallback gate while realised-vol history is warming up."""
    max_spot_offset_half_widths: float = 1.0
    """No new range trade if spot is outside the ATR band (|spot - prior close| > 1 half-width)."""
    band_k_atr: float = 0.75
    """Band = prior completed daily close +/- k x Wilder ATR(14) (matches the engine)."""
    no_entry_before: time = time(9, 30)
    no_entry_after: time = time(15, 0)

    # ---- expiry choice ----------------------------------------------------------------
    min_trading_days_to_expiry: float = 2.0
    max_trading_days_to_expiry: float = 7.0

    # ---- strikes ------------------------------------------------------------------------
    strike_step: float = 50.0
    wing_width: float = 200.0
    short_strike_min_sigma: float = 0.6
    """Short strikes at least this many expected-move SDs from spot (and outside band/OI wall)."""
    max_breach_prob: float = 0.30
    """Per side: risk-neutral P(settle beyond short strike) must be <= this."""
    max_extra_steps: int = 6
    """How many strike steps further OTM to search if the first strike fails the breach cap."""

    # ---- routing ------------------------------------------------------------------------
    adx_range_max: float = 20.0
    """ADX at or below this = range regime -> iron condor when both sides pass."""
    bias_threshold: float = 0.25
    """|directional_bias| above this picks a side in trending markets."""
    allow_iron_condor: bool = True

    # ---- quality ------------------------------------------------------------------------
    min_credit_to_width_per_side: float = 0.15
    min_net_credit_per_lot: float = 1000.0
    """Rupees per lot after round-trip fees."""
    max_leg_spread_points: float = 3.0
    lot_units: int = 65
    fee_per_fill: float = 36.0


# ============================================================================================
# EXIT_GATES
# Exit gates for defined-risk credit structures (credit spreads and iron condors).
#
# Call `ExitGate.evaluate(position, snapshot, state)` once per completed 5-minute bar
# while a position is open. It returns an `ExitDecision` and mutates `state`
# (persist `state.to_dict()` with the position).
#
# Decision order on every bar:
#   1. Session / closing-print guards   -> HOLD (never act on the 15:30 print)
#   2. Data quality (stale quotes, frozen feed) -> DEFER, or an emergency/time exit
#   3. Expiry-day time exit (14:45)      -> EXIT, letting worthless far-OTM verticals expire
#   4. Hard stop (50% of max loss)       -> EXIT
#   5. Favourable exits before expiry    -> EXIT  (profit lock, expiry-eve lock, giveback guard)
#   6. Otherwise                         -> HOLD until expiry day
# ============================================================================================
TICK = 0.05


def _round_tick(x: float) -> float:
    return round(round(x / TICK) * TICK, 2)


class ExitGate:
    def __init__(self, config: Optional[ExitPolicyConfig] = None, calendar: Optional[NseCalendar] = None):
        self.cfg = config or ExitPolicyConfig.favourable_early_exit()
        self.cal = calendar or NseCalendar()

    # ------------------------------------------------------------------ public
    def evaluate(self, position: Position, snap: MarketSnapshot, state: PositionState) -> ExitDecision:
        cfg = self.cfg
        ts = snap.ts.astimezone(IST)
        now_t = ts.time()

        # 1. session guards ------------------------------------------------------
        if not self.cal.is_trading_day(ts.date()) or now_t < time(9, 15) or now_t > cfg.closing_print_time:
            return ExitDecision(ExitAction.HOLD, ExitReason.OUTSIDE_SESSION, "outside trading session")
        if now_t >= cfg.closing_print_time:
            return ExitDecision(ExitAction.HOLD, ExitReason.CLOSING_PRINT_IGNORED,
                                "15:30 closing print is not used for exits")

        state.bars_evaluated += 1
        self._remember_spot(state, ts, snap.spot)
        time_exit_due = ts.date() > position.expiry or (
            ts.date() == position.expiry and now_t >= cfg.expiry_day_exit_time)

        # 2. data quality ------------------------------------------------------------
        stale_legs = self._stale_legs(position, snap)
        frozen = self._feed_frozen(state, now_t)
        if stale_legs or frozen:
            state.stale_bars += 1
            why = (f"stale/missing quotes for {', '.join(stale_legs)}" if stale_legs
                   else f"spot unchanged for {cfg.frozen_feed_bars} bars (frozen feed)")
            breach = self._breach_beyond_short(position, snap)
            if time_exit_due:
                return self._exit(position, snap, ExitReason.EXPIRY_TIME_EXIT,
                                  f"time exit with {why}; protective limits", protective=True, alert=True,
                                  allow_abandon=False, metrics={})
            if breach is not None and snap.atr14 and breach >= cfg.emergency_breach_atr * snap.atr14:
                return self._exit(position, snap, ExitReason.STALE_QUOTES_EMERGENCY_EXIT,
                                  f"{why}; spot {breach:.0f} pts beyond a short strike", protective=True,
                                  alert=True, allow_abandon=False, metrics={})
            reason = ExitReason.STALE_QUOTES_DEFERRED if stale_legs else ExitReason.FROZEN_FEED_DEFERRED
            return ExitDecision(ExitAction.DEFER, reason, why,
                                alert=state.stale_bars >= cfg.stale_alert_after_bars)
        state.stale_bars = 0

        # metrics on fresh quotes ---------------------------------------------------------
        credit = position.entry_credit
        cost_mid = self._cost_to_close(position, snap, "mid")
        cost_exec = self._cost_to_close(position, snap, "exec")
        capture = (credit - cost_mid) / credit if credit > 0 else 0.0
        state.peak_capture = max(state.peak_capture, capture)
        lots = position.units / cfg.lot_units
        closing_cost_rs = len(position.legs) * (cfg.fee_per_fill + cfg.exit_limit_offset_points * position.units)
        locked_rs = (credit - cost_mid) * position.units - closing_cost_rs
        m = {
            "capture": round(capture, 4), "peak_capture": round(state.peak_capture, 4),
            "cost_to_close_mid": round(cost_mid, 2), "cost_to_close_exec": round(cost_exec, 2),
            "entry_credit": round(credit, 2), "max_loss": round(position.max_loss, 2),
            "pnl_points_mid": round(credit - cost_mid, 2),
            "locked_profit_after_close_rs": round(locked_rs, 2),
            "trading_days_to_expiry": round(self.cal.trading_days_to_expiry(ts, position.expiry), 3),
        }

        # 3. expiry-day time exit --------------------------------------------------------------
        if time_exit_due:
            return self._exit(position, snap, ExitReason.EXPIRY_TIME_EXIT,
                              f"expiry-day exit at {cfg.expiry_day_exit_time:%H:%M}", protective=False,
                              alert=False, allow_abandon=True, metrics=m)

        # 4. hard stop ----------------------------------------------------------------------------
        if cfg.stop_loss_fraction_of_max_loss is not None:
            loss_pts = cost_mid - credit
            limit = cfg.stop_loss_fraction_of_max_loss * position.max_loss
            if loss_pts >= limit:
                return self._exit(position, snap, ExitReason.HARD_STOP_LOSS,
                                  f"loss {loss_pts:.2f} pts >= {limit:.2f} "
                                  f"({cfg.stop_loss_fraction_of_max_loss:.0%} of max loss {position.max_loss:.2f})",
                                  protective=True, alert=True, allow_abandon=False, metrics=m)

        # 5. favourable exits ----------------------------------------------------------------------
        #    Profit locks run only before expiry day (on expiry day near-worthless legs are cheaper to
        #    let expire at the time exit). The giveback guard runs until the time exit.
        if state.bars_evaluated > cfg.min_bars_before_favourable:
            big_enough = locked_rs >= cfg.min_locked_profit_per_lot * lots
            before_expiry_day = ts.date() < position.expiry
            if (before_expiry_day and cfg.profit_lock_capture is not None
                    and capture >= cfg.profit_lock_capture and big_enough):
                return self._exit(position, snap, ExitReason.PROFIT_LOCK,
                                  f"captured {capture:.0%} of credit (>= {cfg.profit_lock_capture:.0%})",
                                  protective=False, alert=False, allow_abandon=False, metrics=m)
            if (before_expiry_day and cfg.expiry_eve_lock_capture is not None
                    and self.cal.is_expiry_eve(ts, position.expiry)
                    and now_t >= cfg.expiry_eve_window_start and capture >= cfg.expiry_eve_lock_capture
                    and big_enough):
                return self._exit(position, snap, ExitReason.EXPIRY_EVE_PROFIT_LOCK,
                                  f"expiry eve, captured {capture:.0%} (>= {cfg.expiry_eve_lock_capture:.0%})",
                                  protective=False, alert=False, allow_abandon=False, metrics=m)
            if (cfg.giveback_arm_capture is not None and state.peak_capture >= cfg.giveback_arm_capture
                    and capture <= state.peak_capture - cfg.giveback_drop):
                return self._exit(position, snap, ExitReason.PROFIT_GIVEBACK,
                                  f"capture fell from peak {state.peak_capture:.0%} to {capture:.0%}",
                                  protective=False, alert=False, allow_abandon=False, metrics=m)

        # 6. hold ------------------------------------------------------------------------------------
        return ExitDecision(ExitAction.HOLD, ExitReason.HOLD,
                            f"capture {capture:.0%}, loss limit {self._stop_level(position):.2f}, "
                            f"holding to {position.expiry} {cfg.expiry_day_exit_time:%H:%M}", metrics=m)

    # ------------------------------------------------------------------ helpers
    def _stop_level(self, position: Position) -> float:
        f = self.cfg.stop_loss_fraction_of_max_loss
        return position.entry_credit + (f * position.max_loss if f is not None else position.max_loss)

    def stop_cost_to_close(self, position: Position) -> Optional[float]:
        """Cost-to-close (points) at which the hard stop fires. Useful for resting broker-side stops."""
        f = self.cfg.stop_loss_fraction_of_max_loss
        return None if f is None else round(position.entry_credit + f * position.max_loss, 2)

    def _stale_legs(self, position: Position, snap: MarketSnapshot) -> List[str]:
        out = []
        for leg in position.legs:
            q = snap.quotes.get(leg.symbol)
            if q is None or not q.is_valid():
                out.append(leg.symbol); continue
            age = (snap.ts - q.ts).total_seconds()
            if age > self.cfg.max_quote_age_seconds:
                out.append(leg.symbol)
        return out

    def _remember_spot(self, state: PositionState, ts: datetime, spot: float) -> None:
        state.recent_spots.append((ts.isoformat(), float(spot)))
        state.recent_spots = state.recent_spots[-max(6, self.cfg.frozen_feed_bars):]

    def _feed_frozen(self, state: PositionState, now_t: time) -> bool:
        n = self.cfg.frozen_feed_bars
        if now_t < self.cfg.frozen_feed_window_start or len(state.recent_spots) < n:
            return False
        last = [s for _, s in state.recent_spots[-n:]]
        return all(abs(x - last[0]) < 1e-9 for x in last)

    @staticmethod
    def _cost_to_close(position: Position, snap: MarketSnapshot, how: str) -> float:
        total = 0.0
        for leg in position.legs:
            q = snap.quotes[leg.symbol]
            if how == "mid":
                px = q.mid
            else:  # executable: buy shorts at ask, sell longs at bid
                px = q.ask if leg.side == Side.SHORT else q.bid
            total += px if leg.side == Side.SHORT else -px
        return total

    @staticmethod
    def _breach_beyond_short(position: Position, snap: MarketSnapshot) -> Optional[float]:
        shorts = position.short_strikes()
        worst = None
        if Right.PUT in shorts:
            worst = max(worst or 0.0, shorts[Right.PUT] - snap.spot)
        if Right.CALL in shorts:
            worst = max(worst or 0.0, snap.spot - shorts[Right.CALL])
        return worst

    def _verticals(self, position: Position) -> List[Tuple[Leg, Leg]]:
        pairs = []
        for right in (Right.PUT, Right.CALL):
            legs = [l for l in position.legs if l.right == right]
            short = [l for l in legs if l.side == Side.SHORT]
            long_ = [l for l in legs if l.side == Side.LONG]
            if short and long_:
                pairs.append((short[0], long_[0]))
        return pairs

    def _exit(self, position: Position, snap: MarketSnapshot, reason: ExitReason, detail: str, *,
              protective: bool, alert: bool, allow_abandon: bool, metrics: Dict[str, float]) -> ExitDecision:
        cfg = self.cfg
        off = cfg.protective_limit_offset_points if protective else cfg.exit_limit_offset_points
        abandon: List[str] = []
        if allow_abandon:
            for short, long_ in self._verticals(position):
                q = snap.quotes.get(short.symbol)
                otm = (snap.spot - short.strike) if short.right == Right.PUT else (short.strike - snap.spot)
                if q is not None and q.mid < cfg.abandon_max_premium and otm >= cfg.abandon_min_otm_points:
                    abandon += [short.symbol, long_.symbol]
        orders: List[CloseOrder] = []
        for leg in sorted(position.legs, key=lambda l: 0 if l.side == Side.SHORT else 1):  # buy back shorts first
            if leg.symbol in abandon:
                continue
            q = snap.quotes.get(leg.symbol)
            ref = q.mid if (q is not None and q.is_valid()) else leg.entry_price
            if leg.side == Side.SHORT:
                orders.append(CloseOrder(leg.symbol, "BUY", leg.qty, _round_tick(ref + off)))
            else:
                orders.append(CloseOrder(leg.symbol, "SELL", leg.qty, _round_tick(max(TICK, ref - off))))
        return ExitDecision(ExitAction.EXIT, reason, detail, tuple(orders), tuple(abandon), alert, metrics)


# ============================================================================================
# SELECTOR
# Structure selector for the RPS Options Auto Selector.
#
# Fixes the "only call or put credit spreads" limitation: both sides are always priced
# and checked (breach probability for the put AND call side), and the router picks
#   * IRON_CONDOR        when both sides pass and the market is ranging (ADX low / no bias),
#   * PUT_CREDIT_SPREAD  when only the put side passes, or the trend is up,
#   * CALL_CREDIT_SPREAD when only the call side passes, or the trend is down,
#   * NO_TRADE           otherwise, with the failing gate named in `reasons`.
#
# It also rejects entries the 6-16 Nov ledgers show going wrong: a stale ATR band,
# spot already outside the band, too little time to expiry (a 1-day spread on 16 Nov),
# and no volatility premium.
# ============================================================================================
Chain = Dict[date, Dict[Tuple[float, str], LegQuote]]


@dataclass(frozen=True)
class SelectorInputs:
    ts: datetime
    spot: float
    prior_close: float
    prior_close_date: date
    atr14: float
    adx: float
    directional_bias: float            # -1 (bearish) .. +1 (bullish), e.g. from DI+/DI- or EMA slope
    rps_score: float
    iv_atm: float                      # decimal, e.g. 0.16
    available_expiries: Sequence[date]
    chain: Chain
    oi_put_wall: Optional[float] = None
    oi_call_wall: Optional[float] = None
    realised_vol_10d: Optional[float] = None
    iv_score: Optional[float] = None
    has_open_position: bool = False


@dataclass(frozen=True)
class _Side:
    ok: bool
    short: Optional[float]
    long: Optional[float]
    credit: float
    breach_prob: Optional[float]
    note: str


class StructureSelector:
    def __init__(self, config: Optional[SelectorConfig] = None, calendar: Optional[NseCalendar] = None):
        self.cfg = config or SelectorConfig()
        self.cal = calendar or NseCalendar()

    # ------------------------------------------------------------------ public
    def select(self, x: SelectorInputs) -> StructureChoice:
        cfg = self.cfg
        reasons: List[str] = []
        ts = x.ts.astimezone(IST)

        def no_trade(why: str, expiry: Optional[date] = None, pp=None, pc=None) -> StructureChoice:
            return StructureChoice(Structure.NO_TRADE, expiry, (), 0.0, 0.0, pp, pc, tuple(reasons + [why]))

        if x.has_open_position:
            return no_trade("position already open")
        if not (cfg.no_entry_before <= ts.time() <= cfg.no_entry_after):
            return no_trade(f"outside entry window {cfg.no_entry_before:%H:%M}-{cfg.no_entry_after:%H:%M}")
        if x.rps_score < cfg.rps_min:
            return no_trade(f"RPS {x.rps_score:.2f} < {cfg.rps_min:.2f}")
        reasons.append(f"RPS {x.rps_score:.2f} >= {cfg.rps_min:.2f}")

        # volatility premium --------------------------------------------------------
        if x.realised_vol_10d:
            ratio = x.iv_atm / x.realised_vol_10d
            if ratio < cfg.iv_rv_min:
                return no_trade(f"IV/RV {ratio:.2f} < {cfg.iv_rv_min:.2f} (no volatility premium)")
            reasons.append(f"IV/RV {ratio:.2f} >= {cfg.iv_rv_min:.2f}")
        else:
            if x.iv_score is None or x.iv_score < cfg.iv_score_min_if_no_rv:
                return no_trade(f"no realised vol and IV score {x.iv_score} < {cfg.iv_score_min_if_no_rv}")
            reasons.append(f"IV score {x.iv_score:.2f} (realised vol warming up)")

        # band freshness and position --------------------------------------------------
        expected_prior = self.cal.previous_trading_day(ts.date())
        if x.prior_close_date != expected_prior:
            return no_trade(f"stale band: prior close dated {x.prior_close_date}, expected {expected_prior}")
        half = cfg.band_k_atr * x.atr14
        band_lo, band_hi = x.prior_close - half, x.prior_close + half
        offset = abs(x.spot - x.prior_close) / half
        if offset > cfg.max_spot_offset_half_widths:
            return no_trade(f"spot {x.spot:.2f} outside band {band_lo:.2f}-{band_hi:.2f} ({offset:.2f} half-widths)")
        reasons.append(f"band {band_lo:.0f}-{band_hi:.0f}, spot inside ({offset:.2f} half-widths)")

        # expiry -------------------------------------------------------------------------
        expiry = None
        for e in sorted(x.available_expiries):
            tdte = self.cal.trading_days_to_expiry(ts, e)
            if cfg.min_trading_days_to_expiry <= tdte <= cfg.max_trading_days_to_expiry:
                expiry = e
                reasons.append(f"expiry {e} ({tdte:.1f} trading days)")
                break
        if expiry is None:
            return no_trade(f"no expiry with {cfg.min_trading_days_to_expiry}-{cfg.max_trading_days_to_expiry} trading days left")
        if expiry not in x.chain:
            return no_trade(f"no option chain for {expiry}", expiry)

        t = year_fraction(ts, expiry)
        em = expected_move(x.spot, x.iv_atm, t)
        put = self._put_side(x, expiry, t, em, band_lo)
        call = self._call_side(x, expiry, t, em, band_hi)
        reasons.append(f"put side: {put.note}")
        reasons.append(f"call side: {call.note}")
        pp, pc = put.breach_prob, call.breach_prob

        # routing ------------------------------------------------------------------------------
        ranging = x.adx <= cfg.adx_range_max
        weak_bias = abs(x.directional_bias) < cfg.bias_threshold
        if cfg.allow_iron_condor and put.ok and call.ok and (ranging or weak_bias):
            choice = self._build(Structure.IRON_CONDOR, expiry, put, call, pp, pc, reasons +
                                 [f"route: IRON_CONDOR (ADX {x.adx:.1f}, bias {x.directional_bias:+.2f}, both sides pass)"])
        elif put.ok and (x.directional_bias >= 0 or not call.ok) and x.directional_bias > -cfg.bias_threshold:
            choice = self._build(Structure.PUT_CREDIT_SPREAD, expiry, put, None, pp, pc, reasons +
                                 [f"route: PUT_CREDIT_SPREAD (ADX {x.adx:.1f}, bias {x.directional_bias:+.2f})"])
        elif call.ok and x.directional_bias < cfg.bias_threshold:
            choice = self._build(Structure.CALL_CREDIT_SPREAD, expiry, None, call, pp, pc, reasons +
                                 [f"route: CALL_CREDIT_SPREAD (ADX {x.adx:.1f}, bias {x.directional_bias:+.2f})"])
        else:
            return no_trade("no side passes for the current bias", expiry, pp, pc)

        # economics ----------------------------------------------------------------------------
        n_legs = len(choice.legs)
        net_rs = choice.est_credit * cfg.lot_units - 2 * n_legs * cfg.fee_per_fill
        if net_rs < cfg.min_net_credit_per_lot:
            return no_trade(f"{choice.structure.value} net credit ₹{net_rs:.0f}/lot after fees "
                            f"< ₹{cfg.min_net_credit_per_lot:.0f}", expiry, pp, pc)
        return StructureChoice(choice.structure, expiry, choice.legs, choice.est_credit, choice.max_loss,
                               pp, pc, choice.reasons + (f"net credit ₹{net_rs:.0f}/lot after fees",))

    # ------------------------------------------------------------------ sides
    def _quote(self, x: SelectorInputs, expiry: date, strike: float, right: str) -> Optional[LegQuote]:
        return x.chain.get(expiry, {}).get((float(strike), right))

    def _put_side(self, x: SelectorInputs, expiry: date, t: float, em: float, band_lo: float) -> _Side:
        cfg = self.cfg
        anchors = [band_lo, x.spot - cfg.short_strike_min_sigma * em]
        if x.oi_put_wall is not None:
            anchors.append(x.oi_put_wall)
        base = math.floor(min(anchors) / cfg.strike_step) * cfg.strike_step
        return self._search(x, expiry, t, base, -cfg.strike_step, "P")

    def _call_side(self, x: SelectorInputs, expiry: date, t: float, em: float, band_hi: float) -> _Side:
        cfg = self.cfg
        anchors = [band_hi, x.spot + cfg.short_strike_min_sigma * em]
        if x.oi_call_wall is not None:
            anchors.append(x.oi_call_wall)
        base = math.ceil(max(anchors) / cfg.strike_step) * cfg.strike_step
        return self._search(x, expiry, t, base, cfg.strike_step, "C")

    def _search(self, x: SelectorInputs, expiry: date, t: float, base: float, step: float, right: str) -> _Side:
        cfg = self.cfg
        prob = prob_finish_below if right == "P" else prob_finish_above
        last_note = ""
        first_p = None
        for k in range(cfg.max_extra_steps + 1):
            short = base + k * step
            p = prob(x.spot, short, x.iv_atm, t)
            first_p = p if first_p is None else first_p
            if p > cfg.max_breach_prob:
                last_note = f"short {short:.0f} breach {p:.2f} > {cfg.max_breach_prob:.2f}"
                continue
            long_ = short - cfg.wing_width if right == "P" else short + cfg.wing_width
            qs, ql = self._quote(x, expiry, short, right), self._quote(x, expiry, long_, right)
            if qs is None or ql is None or not qs.is_valid() or not ql.is_valid():
                return _Side(False, short, long_, 0.0, p, f"missing quotes for {short:.0f}/{long_:.0f}{right}")
            if (qs.ask - qs.bid) > cfg.max_leg_spread_points or (ql.ask - ql.bid) > cfg.max_leg_spread_points:
                return _Side(False, short, long_, 0.0, p, f"bid-ask too wide on {short:.0f}/{long_:.0f}{right}")
            credit = qs.mid - ql.mid
            if credit < cfg.min_credit_to_width_per_side * cfg.wing_width:
                return _Side(False, short, long_, credit, p,
                             f"credit {credit:.2f} < {cfg.min_credit_to_width_per_side:.0%} of {cfg.wing_width:.0f} wide")
            return _Side(True, short, long_, credit, p,
                         f"short {short:.0f} / long {long_:.0f}{right}, breach {p:.2f}, credit {credit:.2f}")
        return _Side(False, None, None, 0.0, first_p, last_note or "no strike passed")

    def _build(self, structure: Structure, expiry: date, put: Optional[_Side], call: Optional[_Side],
               pp: Optional[float], pc: Optional[float], reasons: List[str]) -> StructureChoice:
        legs: List[LegSpec] = []
        credit = 0.0
        if put is not None:
            legs += [LegSpec(put.long, Right.PUT, Side.LONG), LegSpec(put.short, Right.PUT, Side.SHORT)]
            credit += put.credit
        if call is not None:
            legs += [LegSpec(call.short, Right.CALL, Side.SHORT), LegSpec(call.long, Right.CALL, Side.LONG)]
            credit += call.credit
        max_loss = self.cfg.wing_width - credit
        return StructureChoice(structure, expiry, tuple(legs), round(credit, 2), round(max_loss, 2), pp, pc, tuple(reasons))


__all__ = [
    "NseCalendar", "IST", "ExitPolicyConfig", "SelectorConfig", "ExitGate", "SelectorInputs",
    "StructureSelector", "CloseOrder", "ExitAction", "ExitDecision", "ExitReason", "Leg", "LegQuote",
    "LegSpec", "MarketSnapshot", "Position", "PositionState", "Right", "Side", "Structure", "StructureChoice",
]
__version__ = "1.0.0"
