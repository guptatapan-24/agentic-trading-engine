"""The band entry gate: glue between `band_engine.entry_gate` (pure) and the option selector.

Everything here is off until a `band_gate_*` parameter is switched on (`gate_active`). With every switch off no function in
this module is called by the entry path, so decisions and state are the same as before the gate existed.

The gate runs inside `selection.select_strategy` as its `entry_filter`, after a candidate has been scored, because its
checks read the candidate's TQS, POP and net EV. A candidate it refuses is left out of `eligible`; the reasons stay on the
candidate (`band_gate`) and, with the band id and the position in the band, on its evaluation in the ledger.

Times are IST: the engine compares `.date()` and `.time()` directly, so every datetime is converted before it is used.
The cool-down is kept in the strategy's `state_data["band_cooldown"]` as IST ISO strings.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from . import band_engine
from .selection import SelectionConfig, strategy_family

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
STATE_KEY = "band_cooldown"
SWITCHES = (
    "band_gate_hard_scores", "band_gate_cooldown", "band_gate_position", "band_gate_walls", "band_gate_shorts_outside",
)
DEFAULT_FAMILIES = ("IRON_CONDOR",)
# The exits that count as a stop for the cool-down (5.4): the premium stop and the two band breaks.
STOP_REASONS = frozenset({"HARD_STOP_LOSS", "BAND_BREAK_DOWN", "BAND_BREAK_UP"})
POST_STOP_REASON = "POST_STOP_RPS_BELOW"
BAND_STALE = "BAND_STALE"


def _boolean(value) -> bool:
    return value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}


def _number(parameters: dict, key: str, default: float) -> float:
    value = parameters.get(key)
    return default if value in (None, "") else float(value)


def gate_active(parameters: dict[str, Any] | None) -> bool:
    """True when at least one of the five gate switches is on."""
    parameters = parameters or {}
    return any(_boolean(parameters.get(name, False)) for name in SWITCHES)


def gate_families(parameters: dict[str, Any] | None) -> set[str]:
    raw = (parameters or {}).get("band_gate_families", DEFAULT_FAMILIES)
    if isinstance(raw, str):
        raw = [item for item in raw.replace(";", ",").split(",")]
    return {str(item).strip().upper() for item in raw or () if str(item).strip()}


def _applies(parameters: dict[str, Any], strategy: str) -> bool:
    families = gate_families(parameters)
    try:
        family = strategy_family(strategy)
    except ValueError:
        family = None
    return strategy.upper() in families or (family is not None and family in families)


def band_config(parameters: dict[str, Any], family: str, selection_config: SelectionConfig) -> band_engine.BandEngineConfig:
    """The engine's settings, built from the strategy's parameters (never from the FINFLOCK_BAND_* environment).

    The TQS threshold is the profile's `rps_tqs_threshold` and the POP floor is the family's floor from the selector's
    own configuration, so the gate and the selector can never disagree about them.
    """
    parameters = parameters or {}
    config = band_engine.BandEngineConfig(
        k_atr=_number(parameters, "rps_atr_multiplier", 0.75),
        p_min=_number(parameters, "band_p_min", 0.30),
        p_max=_number(parameters, "band_p_max", 0.70),
        wall_slack=_number(parameters, "band_wall_slack", 0.25),
        ev_floor_rs=_number(parameters, "band_ev_floor_rs", 0.0),
        pop_floor=float(selection_config.pop_floors[family]),
        tqs_threshold=_number(parameters, "rps_tqs_threshold", 60.0) or 60.0,
        max_graded_fails=int(_number(parameters, "band_max_graded_fails", 1)),
        reentry_gap_min=int(_number(parameters, "band_reentry_gap_min", 15)),
        cooldown_whole_session=True,
        check_hard_scores=_boolean(parameters.get("band_gate_hard_scores", False)),
        check_cooldown=_boolean(parameters.get("band_gate_cooldown", False)),
        check_position=_boolean(parameters.get("band_gate_position", False)),
        check_walls=_boolean(parameters.get("band_gate_walls", False)),
        check_shorts_outside=_boolean(parameters.get("band_gate_shorts_outside", False)),
    )
    config.validate()
    return config


# ------------------------------------------------------------------------------------------------- cool-down
def _ist(value: datetime) -> datetime:
    return value.astimezone(IST)


def cooldown_to_state(book: band_engine.CooldownBook) -> dict[str, Any]:
    return {
        "stops": {family: _ist(at).isoformat() for family, at in sorted(book.stops.items())},
        "last_eval": {
            family: {"band_id": band_id, "at": _ist(at).isoformat()}
            for family, (band_id, at) in sorted(book.last_eval.items())
        },
    }


def cooldown_from_state(state: dict[str, Any] | None) -> band_engine.CooldownBook:
    """The book stored in state. Anything missing or damaged is read as empty: a bad record never stops a strategy."""
    book = band_engine.CooldownBook()
    stored = (state or {}).get(STATE_KEY)
    if not isinstance(stored, dict):
        return book
    for family, at in (stored.get("stops") or {}).items():
        try:
            book.stops[str(family)] = _ist(datetime.fromisoformat(str(at)))
        except (TypeError, ValueError):
            logger.warning("Ignoring unreadable band cool-down stop %r for %s", at, family)
    for family, item in (stored.get("last_eval") or {}).items():
        try:
            book.last_eval[str(family)] = (str(item["band_id"]), _ist(datetime.fromisoformat(str(item["at"]))))
        except (TypeError, ValueError, KeyError):
            logger.warning("Ignoring unreadable band cool-down evaluation for %s", family)
    return book


def stop_family(strategy: str) -> Optional[str]:
    """The cool-down family of a strategy key, or None for one the selector does not know."""
    try:
        return strategy_family(str(strategy))
    except ValueError:
        return None


def record_stop(state: dict[str, Any] | None, family: str, at: datetime) -> dict[str, Any]:
    """The cool-down record from `state` with a stop for `family` at `at` added, ready to store as `band_cooldown`.

    This only records. It is kept whether or not the entry gate is switched on, so switching the gate on later does not
    start from an empty book.
    """
    book = cooldown_from_state(state)
    book.record_stop(family, _ist(at))
    return cooldown_to_state(book)


# ---------------------------------------------------------------------------------------------- the filter
def credit_points(entry_cashflow: float, units: float, multiplier: float) -> float:
    """The net credit in points per unit: `candidate_profile` stores it in currency for every unit and multiplier."""
    scale = float(units or 0) * float(multiplier or 0)
    return max(0.0, float(entry_cashflow)) / scale if scale > 0 else 0.0


def _engine_candidate(candidate, roles: dict, credit: float, family: str) -> band_engine.Candidate:
    """A side the structure does not have (a put spread has no call side) is placed where it can fail no check."""
    short_put, short_call = roles.get("short_put"), roles.get("short_call")
    long_put, long_call = roles.get("long_put"), roles.get("long_call")
    return band_engine.Candidate(
        short_put=float("-inf") if short_put is None else float(short_put),
        short_call=float("inf") if short_call is None else float(short_call),
        long_put=float("-inf") if long_put is None or short_put is None else float(long_put),
        long_call=float("inf") if long_call is None or short_call is None else float(long_call),
        credit=float(credit), pop=float(candidate.pop), ev_net_rs=float(candidate.net_expected_pnl or 0.0),
        tqs=float(candidate.tqs if candidate.tqs is not None else 0.0), family=family,
    )


def _previous_stop_blocks(book, family, observation, config, parameters, decided: datetime) -> Optional[str]:
    """5.4: the session after a stop needs a higher RPS (`band_post_stop_min_rps`)."""
    from .gate_runtime import nse_calendar

    stop = book.stops.get(family)
    if stop is None or not config.check_cooldown:
        return None
    if stop.date() != nse_calendar().previous_trading_day(decided.date()):
        return None
    floor = _number(parameters, "band_post_stop_min_rps", 55.0)
    rps = (observation or {}).get("rps_base")
    if rps is None or float(rps) < floor:
        shown = "n/a" if rps is None else f"{float(rps):.2f}"
        return f"{POST_STOP_REASON} {shown} < {floor:g}"
    return None


def make_entry_filter(parameters: dict[str, Any], *, selection_config: SelectionConfig, band, cooldown: band_engine.CooldownBook,
                      observation: dict, observed_at: datetime, spot: float, inputs: dict, details: dict
                      ) -> Optional[Callable[[Any], list[str]]]:
    """The `entry_filter` for `select_strategy`, or None when every switch is off.

    `band` is the session's stored band (`SessionBand` or the replay's record) or None. `inputs[id(candidate)]` holds the
    candidate's `roles` (strike by role) and its `credit` in points per unit. `details[id(candidate)]` is filled with the
    gate's verdict for the ledger. A missing, stale or other-session band refuses the candidate with `BAND_STALE`.
    """
    if not gate_active(parameters):
        return None
    decided = _ist(observed_at)
    # The engine compares dates, so every time in the book is read in IST whatever zone it was recorded in.
    cooldown.stops = {family: _ist(at) for family, at in cooldown.stops.items()}
    cooldown.last_eval = {family: (band_id, _ist(at)) for family, (band_id, at) in cooldown.last_eval.items()}
    context = None
    if band is not None:
        from .session_band import to_context

        context = to_context(band)

    def entry_filter(candidate) -> list[str]:
        if not _applies(parameters, candidate.strategy):
            return []
        family = strategy_family(candidate.strategy)
        item = inputs[id(candidate)]
        if context is None or getattr(band, "stale", False) or context.session != decided.date():
            result = {"allowed": False, "hard": [BAND_STALE], "graded": [], "reasons": [BAND_STALE],
                      "band_id": getattr(band, "band_id", None), "position_in_band": None}
            details[id(candidate)] = result
            return list(result["reasons"])
        config = band_config(parameters, family, selection_config)
        store = band_engine.BandStore(config)
        store.put(context)
        gate = band_engine.entry_gate(
            store, decided, float(spot), _engine_candidate(candidate, item["roles"], item["credit"], family), cooldown, config,
        )
        hard = list(gate.hard)
        extra = _previous_stop_blocks(cooldown, family, observation, config, parameters, decided)
        if extra:
            hard.append(extra)
        result = {
            "allowed": not hard, "hard": hard, "graded": list(gate.graded), "reasons": hard + list(gate.graded),
            "band_id": gate.band_id, "position_in_band": gate.position_in_band,
        }
        details[id(candidate)] = result
        return [] if result["allowed"] else list(result["reasons"])

    return entry_filter


def blocked_reason(evaluations: list[dict]) -> str:
    """One line naming the band reasons of every candidate the gate refused, for the ledger's reason text."""
    parts = [
        f"{item['strategy_key']}: {', '.join(item['band_gate']['reasons'])}"
        for item in evaluations if item.get("band_gate") and not item["band_gate"]["allowed"]
    ]
    return "; ".join(parts)


__all__ = [
    "STOP_REASONS", "band_config", "blocked_reason", "cooldown_from_state", "cooldown_to_state", "credit_points",
    "gate_active", "gate_families", "make_entry_filter", "record_stop", "stop_family",
]
