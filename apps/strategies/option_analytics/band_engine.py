"""
finflock band engine — ATR-band entry gate, strike placement and exit gate for credit structures.

Drop-in module for the backend (no Django/DB imports; pure functions + dataclasses).
Wire-up points (see bottom of file, `INTEGRATION`):
  * selection.apply_gates      -> call entry_gate() after the existing hard gates
  * finflock_options.ExitGate  -> call ExitGate.evaluate() each bar instead of the current rule list
  * strategy chart / activity  -> store BandContext.band_id on every decision row and position

All thresholds come from BandEngineConfig. Override per profile from risk_profile_presets.json
or from env vars FINFLOCK_BAND_<FIELD_NAME_UPPER> (e.g. FINFLOCK_BAND_PROFIT_TARGET_CAPTURE=0.7).

Vendored from the reference module band_engine.py 1.0.0 supplied with the report
"Spot inside the ATR band" (docs/band_engine/). Treat it like finflock_options.py: change it
only for the reasons below, and add a line here for every change.

Local changes (versus 1.0.0):
  a. entry_gate: `allowed = not hard`. Graded fails no longer block on their own; they count only
     through TOO_MANY_GRADED_FAILS (more than max_graded_fails).
  b. A late band (BAND_LATE) is graded, so with (a) it no longer blocks the day by itself.
  c. BandEngineConfig has one switch per check: check_hard_scores, check_cooldown, check_position,
     check_walls, check_shorts_outside (all True, which is the 1.0.0 behaviour). A switch that is
     False adds none of that check's reasons. The stale-band check has no switch and always runs.
  d. BandEngineConfig.validate() raises ValueError instead of using assert (assert is removed
     under python -O).

Notes for the glue (not code changes):
  * Do not use from_env() or the FINFLOCK_BAND_* variables in the engine; the glue builds
    BandEngineConfig from strategy parameters.
  * pop_floor and tqs_threshold are only defaults. The glue must always pass the profile's
    rps_tqs_threshold as tqs_threshold, and the family floor from SelectionConfig.pop_floors as
    pop_floor, for the structure being gated.
  * Callers must pass IST datetimes. This module compares .date() and .time() directly.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, time
from typing import Optional

__version__ = "1.0.0"


# --------------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class BandEngineConfig:
    # band (architecture §32.2)
    k_atr: float = 0.75
    strike_step: int = 50
    lot_size: int = 65
    band_ready_by: time = time(9, 15)
    max_anchor_offset_pts: float = 5.0          # band centre vs NSE official close
    # entry gate
    p_min: float = 0.30
    p_max: float = 0.70
    wall_slack: float = 0.25                    # x half-width
    ev_floor_rs: float = 0.0                    # was -1000 for IC/IB/selector
    pop_floor: float = 0.45
    tqs_threshold: float = 28.0
    max_graded_fails: int = 1
    reentry_gap_min: int = 15
    cooldown_whole_session: bool = True
    # one switch per check (False = that check adds no reasons)
    check_hard_scores: bool = True              # EV, POP floor, TQS threshold
    check_cooldown: bool = True                 # cool-down after a stop, band-roll recheck
    check_position: bool = True                 # p_min <= position in band <= p_max
    check_walls: bool = True                    # OI walls near the band edges
    check_shorts_outside: bool = True           # graded: shorts at or beyond the band edges
    # exits — evaluated in this order: data guard, expiry time, band break, hard stop, PROFIT TARGET
    profit_target_capture: float = 0.70         # close when 70% of max profit (entry credit) is captured
    hard_stop_frac: float = 0.50                # loss >= 50% of max loss (backstop)
    exit_bar_minutes: int = 15
    exit_buffer_atr: float = 0.10
    expiry_exit_time: time = time(14, 45)
    # marks
    max_quote_age_s: int = 60
    max_spread_frac: float = 0.25
    # paper fills
    paper_no_quote_slip: float = 0.0025

    @classmethod
    def from_env(cls, prefix: str = "FINFLOCK_BAND_", **overrides) -> "BandEngineConfig":
        vals = {}
        for f in fields(cls):
            raw = os.environ.get(prefix + f.name.upper())
            if raw is None:
                continue
            if f.type in ("time", time):
                h, m = raw.split(":"); vals[f.name] = time(int(h), int(m))
            elif f.type in ("bool", bool):
                vals[f.name] = raw.lower() in ("1", "true", "yes")
            elif f.type in ("int", int):
                vals[f.name] = int(raw)
            else:
                vals[f.name] = float(raw)
        vals.update(overrides)
        cfg = cls(**vals)
        cfg.validate()
        return cfg

    def with_profile(self, profile: dict) -> "BandEngineConfig":
        """Apply a risk_profile_presets.json block, e.g. {"band_engine": {"pop_floor": 0.5}}."""
        cfg = replace(self, **profile.get("band_engine", {}))
        cfg.validate()
        return cfg

    def validate(self):
        if not 0 < self.profit_target_capture <= 1:
            raise ValueError("profit_target_capture must be in (0, 1]")
        if not 0 < self.hard_stop_frac <= 1:
            raise ValueError("hard_stop_frac must be in (0, 1]")
        if not 0 <= self.p_min < self.p_max <= 1:
            raise ValueError("p_min and p_max must satisfy 0 <= p_min < p_max <= 1")


DEFAULT_CONFIG = BandEngineConfig()


# --------------------------------------------------------------------------------------------
# Band
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class BandContext:
    session: date
    prior_close: float              # NSE OFFICIAL close of previous session
    atr14: float                    # Wilder ATR14 on completed daily bars
    k: float = 0.75
    put_wall: Optional[float] = None
    call_wall: Optional[float] = None
    source: str = "nse_official_close"
    computed_at: Optional[datetime] = None

    @property
    def half(self) -> float: return self.k * self.atr14
    @property
    def sup(self) -> float: return self.prior_close - self.half
    @property
    def res(self) -> float: return self.prior_close + self.half
    @property
    def band_id(self) -> str: return f"{self.session:%Y%m%d}:{self.prior_close:.2f}:{self.atr14:.2f}"

    def position(self, spot: float) -> float:
        return (spot - self.sup) / (self.res - self.sup)

    def half_for_hold(self, trading_days: float) -> float:
        return self.half * math.sqrt(max(trading_days, 1.0))

    def describe(self, spot: float) -> str:
        return f"p={self.position(spot):.2f} ({spot - self.sup:.0f} to support, {self.res - spot:.0f} to resistance)"

    def to_dict(self) -> dict:
        return dict(band_id=self.band_id, session=self.session.isoformat(), prior_close=self.prior_close,
                    atr14=self.atr14, k=self.k, sup=self.sup, res=self.res, put_wall=self.put_wall,
                    call_wall=self.call_wall, source=self.source,
                    computed_at=self.computed_at.isoformat() if self.computed_at else None)


def build_band(session: date, official_prior_close: float, atr14: float, put_wall=None, call_wall=None,
               cfg: BandEngineConfig = DEFAULT_CONFIG, now: Optional[datetime] = None) -> BandContext:
    if put_wall is not None and call_wall is not None and put_wall >= call_wall:
        put_wall = call_wall = None            # inverted pair has no interior (§32.2)
    return BandContext(session, official_prior_close, atr14, cfg.k_atr, put_wall, call_wall, computed_at=now)


class BandStore:
    """Single source of truth. Back it with a table keyed by session; entry, exit and chart read from here."""
    def __init__(self, cfg: BandEngineConfig = DEFAULT_CONFIG):
        self.cfg = cfg
        self._by_session: dict[date, BandContext] = {}
        self._by_id: dict[str, BandContext] = {}

    def put(self, band: BandContext) -> str:
        self._by_session[band.session] = band
        self._by_id[band.band_id] = band
        return band.band_id

    def get(self, session: date) -> Optional[BandContext]: return self._by_session.get(session)
    def by_id(self, band_id: str) -> Optional[BandContext]: return self._by_id.get(band_id)

    def freshness(self, today: date) -> tuple[bool, str]:
        b = self.get(today)
        if b is None:
            return False, "BAND_STALE"
        if b.computed_at and b.computed_at.time() > self.cfg.band_ready_by:
            return True, "BAND_LATE"
        return True, "OK"


# --------------------------------------------------------------------------------------------
# Strikes
# --------------------------------------------------------------------------------------------
def _down(x, step): return math.floor(x / step) * step
def _up(x, step): return math.ceil(x / step) * step


def place_strikes(band: BandContext, spot: float, trading_days: float, iv: float, wing: Optional[int] = None,
                  cfg: BandEngineConfig = DEFAULT_CONFIG) -> dict:
    """Shorts at/beyond the horizon-scaled band edge (capped by the implied 1-SD move), never inside the band."""
    step = cfg.strike_step
    em = spot * iv * math.sqrt(trading_days / 252)
    h = min(band.half_for_hold(trading_days), em)
    sp = min(_down(spot - h, step), _down(band.sup, step))
    sc = max(_up(spot + h, step), _up(band.res, step))
    wing = wing or 2 * step
    return dict(long_put=sp - wing, short_put=sp, short_call=sc, long_call=sc + wing, half_used=h, expected_move=em)


def _band_tf(x, a=0.5, b1=0.8, b2=1.5, c=3.5):
    if x <= a or x >= c: return 0.0
    if x < b1: return (x - a) / (b1 - a)
    if x <= b2: return 1.0
    return (c - x) / (c - b2)


def a3_bandfit(short_put: float, short_call: float, expected_move: float) -> float:
    """Replacement for TQS A3_BANDFIT: uses the distance between the SHORTS, not the wing width."""
    return _band_tf(((short_call - short_put) / 2) / expected_move)


# --------------------------------------------------------------------------------------------
# Entry gate
# --------------------------------------------------------------------------------------------
@dataclass
class Candidate:
    short_put: float
    short_call: float
    long_put: float
    long_call: float
    credit: float          # points
    pop: float
    ev_net_rs: float       # after costs
    tqs: float
    family: str = "IRON_CONDOR"


class CooldownBook:
    """Persist in Redis/DB in production: {family: last_stop_ts} and {family: (band_id, ts)}."""
    def __init__(self):
        self.stops: dict[str, datetime] = {}
        self.last_eval: dict[str, tuple[str, datetime]] = {}

    def record_stop(self, family: str, ts: datetime): self.stops[family] = ts

    def blocked(self, family: str, ts: datetime, cfg: BandEngineConfig) -> bool:
        s = self.stops.get(family)
        if s is None:
            return False
        if cfg.cooldown_whole_session:
            return s.date() == ts.date()
        return (ts - s).total_seconds() < cfg.reentry_gap_min * 60

    def band_roll_ok(self, family: str, band_id: str, ts: datetime, cfg: BandEngineConfig) -> bool:
        prev = self.last_eval.get(family)
        self.last_eval[family] = (band_id, ts)
        if prev is None or prev[0] == band_id or prev[1].date() != ts.date():
            return True
        return (ts - prev[1]).total_seconds() >= cfg.reentry_gap_min * 60


@dataclass
class GateResult:
    allowed: bool
    hard: list
    graded: list
    band_id: Optional[str]
    position_in_band: Optional[float]

    @property
    def reasons(self): return self.hard + self.graded


def entry_gate(store: BandStore, now: datetime, spot: float, cand: Candidate, cooldown: CooldownBook,
               cfg: BandEngineConfig = DEFAULT_CONFIG) -> GateResult:
    ok, msg = store.freshness(now.date())
    if not ok:
        return GateResult(False, [msg], [], None, None)
    band = store.get(now.date())
    hard, graded = [], []
    if msg == "BAND_LATE":
        graded.append("BAND_LATE")
    if cfg.check_cooldown:
        if cooldown.blocked(cand.family, now, cfg):
            hard.append("COOLDOWN_AFTER_STOP")
        if not cooldown.band_roll_ok(cand.family, band.band_id, now, cfg):
            hard.append("BAND_ROLLED_RECHECK")
    p = band.position(spot)
    if cfg.check_position and not cfg.p_min <= p <= cfg.p_max:
        hard.append(f"OFF_CENTRE {band.describe(spot)}")
    if cfg.check_walls:
        slack = cfg.wall_slack * band.half
        if band.put_wall is None or band.put_wall < band.sup - slack:
            hard.append("NO_PUT_WALL_AT_SUPPORT")
        if band.call_wall is None or band.call_wall > band.res + slack:
            hard.append("NO_CALL_WALL_AT_RESISTANCE")
    if cfg.check_hard_scores:
        if cand.ev_net_rs <= cfg.ev_floor_rs:
            hard.append(f"EV_NOT_POSITIVE {cand.ev_net_rs:.2f}")
        if cand.pop < cfg.pop_floor:
            hard.append(f"POP_BELOW_FLOOR {cand.pop:.2f}")
        if cand.tqs < cfg.tqs_threshold:
            hard.append(f"TQS_BELOW_THRESHOLD {cand.tqs:.2f}")
    if cfg.check_shorts_outside and (cand.short_put > band.sup or cand.short_call < band.res):
        graded.append("SHORTS_INSIDE_BAND")
    w = max(cand.short_put - cand.long_put, cand.long_call - cand.short_call)
    if w > 0 and cand.credit > 0.5 * w and cand.pop < (w - cand.credit) / w + 0.10:
        graded.append("NEAR_ATM_LOW_POP")
    if len(graded) > cfg.max_graded_fails:
        hard.append("TOO_MANY_GRADED_FAILS")
    return GateResult(not hard, hard, graded, band.band_id, p)


# --------------------------------------------------------------------------------------------
# Marks
# --------------------------------------------------------------------------------------------
@dataclass
class LegQuote:
    name: str
    sign: int              # +1 long, -1 short
    bid: float
    ask: float
    ts: datetime

    @property
    def mid(self): return (self.bid + self.ask) / 2


def cost_to_close_mid(legs: list[LegQuote]) -> float:
    """Points to close: buy back shorts (+mid), sell longs (-mid)."""
    return sum(-l.sign * l.mid for l in legs)


def validate_marks(credit: float, width: float, units: int, cost_mid: float, legs: list[LegQuote], now: datetime,
                   cfg: BandEngineConfig = DEFAULT_CONFIG) -> tuple[bool, list]:
    issues = []
    if not -1e-9 <= cost_mid <= width + 1e-9:
        issues.append(f"COST_OUT_OF_RANGE {cost_mid:.2f}")
    for l in legs:
        if (now - l.ts).total_seconds() > cfg.max_quote_age_s:
            issues.append(f"STALE {l.name}")
        if l.mid > 0 and (l.ask - l.bid) / l.mid > cfg.max_spread_frac:
            issues.append(f"WIDE {l.name}")
    unreal = (credit - cost_mid) * units
    if not -(width - credit) * units - 1 <= unreal <= credit * units + 1:
        issues.append(f"UNREALISED_OUT_OF_BOUNDS {unreal:.0f}")
    return not issues, issues


# --------------------------------------------------------------------------------------------
# Exit gate
# --------------------------------------------------------------------------------------------
@dataclass
class OpenPosition:
    entry_band_id: str
    short_put: float
    short_call: float
    long_put: float
    long_call: float
    credit: float          # entry credit kappa, points
    units: int
    family: str = "IRON_CONDOR"

    @property
    def width(self): return max(self.short_put - self.long_put, self.long_call - self.short_call)
    @property
    def max_loss(self): return self.width - self.credit
    @property
    def max_profit_rs(self): return self.credit * self.units


@dataclass
class ExitDecision:
    action: str            # CLOSE | HOLD | DEFER
    rule: Optional[str]
    detail: dict = field(default_factory=dict)


class ExitGate:
    """
    Rule order (first that fires wins):
      1 DATA_GUARD           marks invalid -> DEFER (unless band already broken)
      2 EXPIRY_DAY_TIME_EXIT expiry day at/after 14:45
      3 BAND_BREAK_DOWN/UP   completed 15-min close beyond entry band edge ± buffer, or beyond a short strike
      4 HARD_STOP_LOSS       loss >= 50% of max loss (backstop)
      5 PROFIT_TARGET_70     capture = (credit - cost_mid) / credit >= 0.70  (70% of total profit reached)
    """
    def __init__(self, store: BandStore, cfg: BandEngineConfig = DEFAULT_CONFIG):
        self.store, self.cfg = store, cfg

    def evaluate(self, pos: OpenPosition, now: datetime, cost_mid: float, marks_ok: bool,
                 bar_close: Optional[float], is_expiry_day: bool) -> ExitDecision:
        cfg = self.cfg
        band = self.store.by_id(pos.entry_band_id)
        capture = (pos.credit - cost_mid) / pos.credit
        loss = cost_mid - pos.credit
        detail = dict(capture=round(capture, 4), loss_pts=round(loss, 2),
                      locked_rs=round((pos.credit - cost_mid) * pos.units, 2), entry_band_id=pos.entry_band_id)

        broke = None
        if band is not None and bar_close is not None:
            buf = cfg.exit_buffer_atr * band.atr14
            lower = max(band.sup - buf, pos.short_put)
            upper = min(band.res + buf, pos.short_call)
            detail.update(lower_trigger=lower, upper_trigger=upper, bar_close=bar_close)
            if bar_close < lower: broke = "BAND_BREAK_DOWN"
            elif bar_close > upper: broke = "BAND_BREAK_UP"

        if not marks_ok and broke is None:
            return ExitDecision("DEFER", "DATA_GUARD", detail)
        if is_expiry_day and now.time() >= cfg.expiry_exit_time:
            return ExitDecision("CLOSE", "EXPIRY_DAY_TIME_EXIT", detail)
        if broke:
            return ExitDecision("CLOSE", broke, detail)
        if loss >= cfg.hard_stop_frac * pos.max_loss:
            return ExitDecision("CLOSE", "HARD_STOP_LOSS", detail)
        if capture >= cfg.profit_target_capture:
            return ExitDecision("CLOSE", f"PROFIT_TARGET_{int(round(cfg.profit_target_capture * 100))}", detail)
        return ExitDecision("HOLD", None, detail)


# --------------------------------------------------------------------------------------------
# Paper fills, audit, chart
# --------------------------------------------------------------------------------------------
def paper_fill_price(side: str, bid: Optional[float], ask: Optional[float], ltp: Optional[float] = None,
                     cfg: BandEngineConfig = DEFAULT_CONFIG) -> float:
    if bid and ask:
        return ask if side == "BUY" else bid
    return ltp * (1 + cfg.paper_no_quote_slip if side == "BUY" else 1 - cfg.paper_no_quote_slip)


def exit_audit(cost_mid: float, fill_debit: float, credit: float, units: int, fees_rs: float) -> dict:
    return dict(mark_loss=round(cost_mid - credit, 2), fill_loss=round(fill_debit - credit, 2),
                fill_vs_mark=round(fill_debit - cost_mid, 2),
                booked_rs=round(-(fill_debit - credit) * units - fees_rs, 2))


def chart_marker(ts: datetime, kind: str, spot: float, rule: str, band_id: str) -> dict:
    return dict(ts=ts.isoformat(), kind=kind, price=spot, label=f"{kind} · {rule} · {band_id}")


INTEGRATION = """
1. Nightly / 09:00 job: band = build_band(today, nse_official_close(yesterday), atr14, put_wall, call_wall, now=now)
   -> persist band.to_dict() in a BandSnapshot table (unique on session); BandStore loads from it.
2. selection.apply_gates: after existing hard gates, r = entry_gate(store, now, spot, cand, cooldown, cfg);
   if not r.allowed: drop candidate, log r.reasons; on entry save r.band_id on the position and activity row.
3. Replace TQS A3_BANDFIT with a3_bandfit(short_put, short_call, expected_move).
4. Strike builder: use place_strikes(...) instead of the fixed ±2/±3 template offsets.
5. finflock_options.ExitGate: each completed 15-min bar call ExitGate(store, cfg).evaluate(...);
   on HARD_STOP_LOSS or BAND_BREAK_* call cooldown.record_stop(family, now).
6. PROFIT_LOCK 0.90 / EXPIRY_EVE / GIVEBACK are replaced by PROFIT_TARGET_70 (profit_target_capture=0.70).
7. Paper broker: paper_fill_price() for option legs; store exit_audit() per exit.
"""
