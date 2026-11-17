"""Plain input records for the selection pipeline. `sources.py` fills them from the engine; the pipeline itself
never touches the database or the gateway, so it is fully testable with hand-built inputs."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional

STRUCTURES = ("IRON_CONDOR", "PUT_CREDIT_SPREAD", "CALL_CREDIT_SPREAD", "IRON_BUTTERFLY")
FAMILY = {"IRON_CONDOR": "IRON_CONDOR", "IRON_BUTTERFLY": "IRON_BUTTERFLY",
          "PUT_CREDIT_SPREAD": "CREDIT_SPREAD", "CALL_CREDIT_SPREAD": "CREDIT_SPREAD"}
SIDES = {"IRON_CONDOR": ("C", "P"), "IRON_BUTTERFLY": ("C", "P"),
         "PUT_CREDIT_SPREAD": ("P",), "CALL_CREDIT_SPREAD": ("C",)}


@dataclass
class EventItem:
    name: str
    event_date: date
    impact: str = ""
    region: str = ""


@dataclass
class ChainQuote:
    expiry: date
    right: str
    strike: float
    bid: Optional[float]
    ask: Optional[float]
    iv: Optional[float]
    delta: Optional[float]
    oi: Optional[int]
    volume: Optional[int]
    quote_age_s: Optional[float]
    conid: Optional[str] = None
    raw: Optional[dict] = None         # the engine's own chain row, used verbatim by engine_view


@dataclass
class OpenPosition:
    structure: str
    expiry: Optional[date]
    short_strikes: list


@dataclass
class InstanceView:
    instance_id: int
    name: str
    definition_key: str
    structures: list
    profile: str
    profile_thresholds: dict           # rps_entry_floor, rps_iv_score_threshold, rps_tqs_threshold (engine presets)
    engine_state: str
    state: str                         # FLAT | PENDING_ENTRY | OPEN | PENDING_EXIT | NOT_EVALUABLE
    execution_mode: str
    enabled: bool
    lots: int
    parameters: dict
    pending_order_ref: Optional[str] = None
    monitoring_age_s: Optional[float] = None
    last_loss_exit_at: Optional[datetime] = None
    open_positions: list = field(default_factory=list)
    # How the engine itself picks entries for this instance, and its own latest decision (read, never recomputed):
    # TWO_SIDED_SELECTOR (analyst's finflock_options selector: intraday Auto / IC / put and call spreads) or
    # RANKED_TEMPLATES (template legs ranked by TQS: daily timeframes and the other definitions).
    engine_path: str = "RANKED_TEMPLATES"
    engine_decision: dict = field(default_factory=dict)


@dataclass
class MarketInputs:
    underlying: str
    instrument_id: Optional[int]
    as_of: datetime                    # aware, market zone
    market_zone: str
    provenance: str                    # LIVE | PAPER | UNAVAILABLE
    spot: Optional[float] = None
    spot_ts: Optional[datetime] = None
    session_open: Optional[float] = None
    session_high: Optional[float] = None
    session_low: Optional[float] = None
    daily_closes: list = field(default_factory=list)     # [(date, close)] completed sessions, ascending
    atr: Optional[float] = None
    atr_asof: Optional[date] = None
    anchor_close: Optional[float] = None
    anchor_date: Optional[date] = None
    atr_multiplier: float = 0.75
    rps: Optional[float] = None
    iv_score: Optional[float] = None
    realised_vol: Optional[float] = None
    iv_change_pct: Optional[float] = None
    atm_iv_by_expiry: dict = field(default_factory=dict)
    events: Optional[list] = None        # None = calendar unavailable (never treated as "no events")
    events_asof: Optional[date] = None
    trading_days: list = field(default_factory=list)     # sorted dates incl. future sessions up to the last expiry
    expiries: list = field(default_factory=list)
    chain: list = field(default_factory=list)            # [ChainQuote]
    strike_step: Optional[float] = None
    lot_size: Optional[int] = None
    nlv: Optional[float] = None
    currency: str = "INR"
    observation: dict = field(default_factory=dict)      # engine RPS observation (rps.build_observation)
    engine_chain_rows: dict = field(default_factory=dict)  # expiry -> raw engine chain rows (for the engine view)
    errors: list = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
