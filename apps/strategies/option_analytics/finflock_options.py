"""finflock_options.py: exit gates for NIFTY weekly credit spreads.

VENDORED, UNMODIFIED EXIT LOGIC from the analyst's module of 16 Nov 2026
(report "NIFTY strategies: exit gates and selector fix", finflock_options 1.0.0).
Only the built-in tests and the demo were moved out: the 26 tests live in
``tests/test_finflock_options.py``. The engine wiring (parameters, quotes,
state persistence, ledger) is in ``option_analytics.gate_runtime``; do not edit
the decision logic here without the analyst, so the code stays identical to
the version his simulation replayed.

17 Nov 2026: the analyst confirmed he sent only the exit gates. The
StructureSelector / SelectorConfig section and its tests were removed; entry
is decided by the engine's own ranked-template path, as before 16 Nov.

Single-file version (Python 3.10+, standard library only).

    ExitGate           Per-bar exit decisions. Exits BEFORE expiry when conditions are favourable
                       (90% captured, 80% on the afternoon before expiry, or a 35-pt giveback from a
                       70%+ peak), stops out at 50% of max loss, otherwise holds to 14:45 on expiry day.

Thresholds come from a 16,000-week simulation per case (see the 16 Nov 2026 report).
All of them are fields on ExitPolicyConfig.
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


__all__ = [
    "NseCalendar", "IST", "ExitPolicyConfig", "ExitGate", "CloseOrder", "ExitAction", "ExitDecision", "ExitReason", "Leg", "LegQuote",
    "LegSpec", "MarketSnapshot", "Position", "PositionState", "Right", "Side", "Structure", "StructureChoice",
]
__version__ = "1.0.0"
