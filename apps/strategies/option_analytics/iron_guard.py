"""iron_guard.py: exit and risk rules for short iron butterflies and iron condors on 1-minute bars.

From the analyst's "Iron Butterfly / Iron Condor on NIFTY50: exit and risk fixes" (22 Dec 2026, built from the 18-21 Dec
ledger of the 1-minute iron butterfly). On 21 Dec spot opened below the band and stayed there all day while the position
held on P&L alone (capture -2% to 7%), into expiry, with no order sent. The rules below close that gap.

Pure and standard library only, like `band_engine.py`: the engine wiring is `gate_runtime.evaluate_exit_with_band`, which
runs the analyst's vendored gate (`finflock_options.ExitGate`) first and only then asks these rules. Nothing here edits
the vendored gate or its state. The rules apply to two-sided structures (a short put and a short call), see
`gate_runtime.iron_guard_applies`.

Rules, checked in this order on every in-session bar; the first that fires decides:

  LOSS_LIMIT        smoothed capture <= -loss_limit_credit (default: a loss equal to the whole credit)
  SPOT_GUARD        spot beyond short put - guard or short call + guard on `confirm_bars` bars in a row, or more than
                    `gap_mult` x guard past a short strike on any one bar (a gap open exits on the first bar)
  PROFIT_TARGET     smoothed capture >= profit_target
  PROFIT_LOCK       once the peak reached `lock_arm`, smoothed capture fell to `lock_keep` x the peak
  PRE_EXPIRY_CARRY  from `carry_from` on the session before expiry, spot more than `carry_frac` x guard past a short

The guard is anchored on the short strikes (not on the band centre): width = min(credit_frac x credit, atr_mult x today's
ATR14). Capture is smoothed with a median of the last `smooth_bars` in-session bars, reset every session; bars ending at or
before `warmup_until` (the opening minute) never feed the median or the peak, because their option marks are the least
reliable of the day. The ATR used is today's (the session band's); when only the entry-time value is known the rules still
run on it and the metrics say so (`guard_atr_source` = "ENTRY", `guard_inputs_stale` = 1), as the analyst asked.

SPOT_GUARD and PRE_EXPIRY_CARRY read spot only, so they act on stale option quotes too (like the band break). The other
three read capture, so they need fresh marks.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date, datetime, time
from statistics import median
from typing import Callable, List, Optional

SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)

LOSS_LIMIT = "LOSS_LIMIT"
SPOT_GUARD = "SPOT_GUARD"
PROFIT_TARGET = "PROFIT_TARGET"
PROFIT_LOCK = "PROFIT_LOCK"
PRE_EXPIRY_CARRY = "PRE_EXPIRY_CARRY"
SPOT_RULES = frozenset({SPOT_GUARD, PRE_EXPIRY_CARRY})        # act on spot alone, also on stale quotes
PROTECTIVE_RULES = frozenset({LOSS_LIMIT, SPOT_GUARD, PRE_EXPIRY_CARRY})


@dataclass(frozen=True)
class GuardConfig:
    """Every threshold. The defaults are the analyst's starting values, to be tuned on our own history.

    Each field can be overridden per strategy with the parameter `iron_guard_<field>` (see `from_parameters`).
    """

    credit_frac: float = 0.75          # guard width: this share of the credit beyond each short strike...
    atr_mult: float = 1.0              # ...or this many ATR14, whichever is tighter
    confirm_bars: int = 2              # consecutive in-session bars beyond the guard before SPOT_GUARD
    gap_mult: float = 1.5              # beyond this many guards past a short strike: exit on the first bar
    profit_target: float = 0.50        # share of the credit captured
    lock_arm: float = 0.25             # the profit lock arms once the peak capture reaches this...
    lock_keep: float = 0.50            # ...then exits when capture falls to this share of the peak
    loss_limit_credit: float = 1.00    # exit when the loss reaches this share of the credit
    smooth_bars: int = 3               # median of the last n captures; damps one-bar bad prints
    warmup_until: time = time(9, 16)   # bars ending at or before this never feed capture or the peak
    carry_from: time = time(15, 10)    # on the session before expiry, from this time...
    carry_frac: float = 0.50           # ...exit if spot is more than this share of the guard past a short strike

    @classmethod
    def from_parameters(cls, parameters) -> "GuardConfig":
        """`iron_guard_<field>` overrides; "HH:MM" for the two times. An unreadable value keeps the default."""
        parameters = parameters or {}
        values = {}
        for item in fields(cls):
            raw = parameters.get(f"iron_guard_{item.name}")
            if raw in (None, ""):
                continue
            try:
                if item.name in {"warmup_until", "carry_from"}:
                    hour, _, minute = str(raw).partition(":")
                    values[item.name] = time(int(hour), int(minute or 0))
                elif item.name in {"confirm_bars", "smooth_bars"}:
                    values[item.name] = max(1, int(raw))
                else:
                    values[item.name] = float(raw)
            except (TypeError, ValueError):
                continue
        return replace(cls(), **values)


@dataclass
class GuardState:
    """What the rules remember between bars. Persisted by the wiring next to the gate's own state."""

    session: Optional[str] = None                          # ISO date of the session the window and streak belong to
    window: List[float] = field(default_factory=list)      # last captures of this session (trusted bars only)
    streak: int = 0                                        # consecutive in-session bars beyond the guard
    peak: Optional[float] = None                           # highest smoothed capture on a trusted bar
    peak_at: Optional[str] = None                          # ISO time of that bar

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> "GuardState":
        if not isinstance(data, dict):
            return cls()
        try:
            peak = data.get("peak")
            return cls(session=data.get("session"), window=[float(x) for x in data.get("window") or []],
                       streak=int(data.get("streak") or 0), peak=None if peak is None else float(peak),
                       peak_at=data.get("peak_at"))
        except (TypeError, ValueError):
            return cls()      # a damaged record never stops an exit check


@dataclass(frozen=True)
class GuardVerdict:
    code: Optional[str]          # None: nothing fired, hold
    detail: str
    metrics: dict

    @property
    def fired(self) -> bool:
        return self.code is not None

    @property
    def spot_based(self) -> bool:
        return self.code in SPOT_RULES

    @property
    def protective(self) -> bool:
        return self.code in PROTECTIVE_RULES


def guard_points(credit: float, atr: Optional[float], cfg: GuardConfig) -> float:
    """Guard width in index points beyond each short strike."""
    candidates = [cfg.credit_frac * credit] if credit and credit > 0 else []
    if atr is not None and atr > 0:
        candidates.append(cfg.atr_mult * atr)
    return min(candidates) if candidates else 0.0


def _pct(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def evaluate(*, now: datetime, spot: float, capture: Optional[float], short_put: float, short_call: float,
             credit: float, atr: Optional[float], atr_source: str, expiry: date,
             next_trading_day: Callable[[date], date], state: GuardState,
             cfg: Optional[GuardConfig] = None) -> GuardVerdict:
    """One bar. `now` is the bar end in IST, `capture` the gate's capture on fresh marks (None when it had none).

    Mutates `state`. Outside 09:15-15:30 nothing is read or remembered (the wiring never calls it there anyway).
    """
    cfg = cfg or GuardConfig()
    t, day = now.time(), now.date()
    if t < SESSION_OPEN or t >= SESSION_CLOSE:
        return GuardVerdict(None, "outside trading session", {})

    if state.session != day.isoformat():        # a new session: yesterday's marks and streak say nothing about today
        state.session, state.window, state.streak = day.isoformat(), [], 0

    trusted = t > cfg.warmup_until
    if capture is not None and trusted:
        state.window = (state.window + [float(capture)])[-cfg.smooth_bars:]
    smoothed = median(state.window) if state.window else None
    if smoothed is not None and trusted and (state.peak is None or smoothed > state.peak):
        state.peak, state.peak_at = smoothed, now.isoformat()

    width = guard_points(credit, atr, cfg)
    lower, upper = short_put - width, short_call + width
    past_put, past_call = short_put - spot, spot - short_call
    past = max(past_put, past_call, 0.0)
    side = "put" if past_put > 0 else "call" if past_call > 0 else None
    beyond = width > 0 and (spot < lower or spot > upper)
    state.streak = state.streak + 1 if beyond else 0
    armed = state.peak is not None and state.peak >= cfg.lock_arm

    metrics = {
        "guard_lower": round(lower, 2), "guard_upper": round(upper, 2), "guard_points": round(width, 2),
        "guard_atr": None if atr is None else round(float(atr), 2), "guard_atr_source": atr_source,
        "guard_inputs_stale": 0.0 if atr_source == "TODAY" else 1.0,
        "guard_capture_smoothed": None if smoothed is None else round(smoothed, 4),
        "guard_peak": None if state.peak is None else round(state.peak, 4),
        "guard_breach_bars": float(state.streak), "guard_lock_armed": 1.0 if armed else 0.0,
        "guard_past_short_points": round(past, 2),
    }
    metrics = {key: value for key, value in metrics.items() if value is not None}

    def fire(code, detail):
        return GuardVerdict(code, detail, metrics)

    if smoothed is not None and smoothed <= -cfg.loss_limit_credit:
        return fire(LOSS_LIMIT, f"capture {_pct(smoothed)} (median of {len(state.window)} bars) is a loss of at "
                                f"least {_pct(cfg.loss_limit_credit)} of the {credit:.2f}-pt credit")

    deep = width > 0 and past > cfg.gap_mult * width
    if beyond and (state.streak >= cfg.confirm_bars or deep):
        how = (f"more than {cfg.gap_mult:g}x the guard past the short {side}" if deep and state.streak < cfg.confirm_bars
               else f"{state.streak} bars in a row")
        return fire(SPOT_GUARD, f"spot {spot:,.2f} outside the guard {lower:,.2f}-{upper:,.2f} ({how}); "
                                f"{past:,.0f} pts past the short {side}")

    if smoothed is not None and smoothed >= cfg.profit_target:
        return fire(PROFIT_TARGET, f"captured {_pct(smoothed)} of the credit (>= {_pct(cfg.profit_target)})")

    if smoothed is not None and armed and smoothed <= cfg.lock_keep * state.peak:
        return fire(PROFIT_LOCK, f"capture {_pct(smoothed)} fell to {_pct(cfg.lock_keep)} or less of the peak "
                                 f"{_pct(state.peak)} ({(state.peak_at or '')[:16].replace('T', ' ')})")

    if day < expiry and next_trading_day(day) >= expiry and t >= cfg.carry_from and past > cfg.carry_frac * width:
        return fire(PRE_EXPIRY_CARRY, f"expiry next session and spot {spot:,.2f} is {past:,.0f} pts past the short "
                                      f"{side} (limit {cfg.carry_frac * width:,.0f})")

    stale = "" if atr_source == "TODAY" else " [STALE_INPUTS: today's ATR unavailable, entry ATR used]"
    return GuardVerdict(None, f"guard {lower:,.2f}-{upper:,.2f} ({width:,.0f} pts), smoothed capture "
                              f"{_pct(smoothed)}, peak {_pct(state.peak)}, lock {'armed' if armed else 'not armed'}"
                              f"{stale}", metrics)


# =========================================================================================== condor profit lock
# From the analyst's "Nifty iron condor: what went wrong with the exits" (22 Dec 2026) and his `iron_condor_engine.py`
# (`profit_lock`). Trade 3 captured 65% of its credit on 22 Dec, nothing protected it, and it fell through zero to the
# stop. The rule, for iron condors only (short put strike below short call strike), on every timeframe:
#
#   capture  = share of the credit kept if all four legs were closed NOW at tradable prices (shorts bought at the ask,
#              wings sold at the bid), in percent of the credit
#   best     = highest capture seen so far (every bar the gate had fresh quotes for)
#   armed    = best has reached `arm_pct` (50)
#   exit     = armed and capture <= best - `giveback_pct` (20 percentage points)
#
# Bars without fresh quotes (the gate defers) are skipped, as in his engine: stale prices never move `best` or trigger it.
CONDOR_PROFIT_LOCK = "CONDOR_PROFIT_LOCK"
LOCK_EPS = 1e-9


@dataclass(frozen=True)
class CondorLockConfig:
    arm_pct: float = 50.0          # arms once the best capture reaches this share of the credit (percent)
    giveback_pct: float = 20.0     # then exits when capture falls this many percentage points below the best

    @classmethod
    def from_parameters(cls, parameters) -> "CondorLockConfig":
        """`condor_lock_arm_pct` / `condor_lock_giveback_pct` overrides. An unreadable or impossible pair keeps the defaults
        (his engine refuses anything but 0 < giveback <= arm <= 100)."""
        parameters = parameters or {}
        try:
            arm = float(parameters.get("condor_lock_arm_pct") if parameters.get("condor_lock_arm_pct") not in (None, "")
                        else cls.arm_pct)
            giveback = float(parameters.get("condor_lock_giveback_pct")
                             if parameters.get("condor_lock_giveback_pct") not in (None, "") else cls.giveback_pct)
        except (TypeError, ValueError):
            return cls()
        if not 0 < giveback <= arm <= 100:
            return cls()
        return cls(arm, giveback)


@dataclass
class CondorLockState:
    best: Optional[float] = None       # best capture so far, percent of the credit
    best_at: Optional[str] = None      # ISO time of that bar
    armed: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> "CondorLockState":
        if not isinstance(data, dict):
            return cls()
        try:
            best = data.get("best")
            return cls(None if best is None else float(best), data.get("best_at"), bool(data.get("armed")))
        except (TypeError, ValueError):
            return cls()


def condor_profit_lock(*, now: datetime, capture_pct: Optional[float], state: CondorLockState,
                       cfg: Optional[CondorLockConfig] = None) -> GuardVerdict:
    """One bar of the lock. `capture_pct` is the capture at tradable prices in percent, None when the gate had no fresh
    quotes (then nothing moves and nothing fires). Mutates `state`. The same arithmetic as his `profit_lock`."""
    cfg = cfg or CondorLockConfig()
    if capture_pct is None:
        return GuardVerdict(None, "condor profit lock skipped: no fresh prices", {})
    capture = float(capture_pct)
    if state.best is None or capture > state.best:
        state.best, state.best_at = capture, now.isoformat()
    state.armed = state.armed or state.best >= cfg.arm_pct - LOCK_EPS
    floor = state.best - cfg.giveback_pct if state.armed else None
    metrics = {"condor_lock_capture_pct": round(capture, 2), "condor_lock_best_pct": round(state.best, 2),
               "condor_lock_armed": 1.0 if state.armed else 0.0}
    if floor is not None:
        metrics["condor_lock_floor_pct"] = round(floor, 2)
    if floor is not None and capture <= floor + LOCK_EPS:
        when = (state.best_at or "")[:16].replace("T", " ")
        return GuardVerdict(CONDOR_PROFIT_LOCK, f"capture {capture:.0f}% <= floor {floor:.0f}% (best {state.best:.0f}% at "
                                                f"{when} less {cfg.giveback_pct:g} points)", metrics)
    text = (f"condor lock: capture {capture:.0f}%, best {state.best:.0f}%, "
            + (f"floor {floor:.0f}%" if floor is not None else f"not armed (arms at {cfg.arm_pct:g}%)"))
    return GuardVerdict(None, text, metrics)


__all__ = [
    "GuardConfig", "GuardState", "GuardVerdict", "evaluate", "guard_points",
    "LOSS_LIMIT", "SPOT_GUARD", "PROFIT_TARGET", "PROFIT_LOCK", "PRE_EXPIRY_CARRY",
    "CONDOR_PROFIT_LOCK", "CondorLockConfig", "CondorLockState", "condor_profit_lock",
]
