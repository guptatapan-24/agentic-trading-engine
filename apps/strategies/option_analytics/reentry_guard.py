"""The re-entry guard: a wait after an exit, and a cap on new entries per session.

On 23-24 Dec 2026 the 1-minute iron butterfly opened 7 structures in about a session and a half: each exit was followed
by a new entry a few minutes later, and the 60 fills cost Rs 1,712 against a gross result of -Rs 78. This guard stops
that churn. It never touches a position that is open; it only refuses a new entry:

* REENTRY_WAIT: the last exit of this session was less than `reentry_wait_minutes` ago (default 60). An exit on an
  earlier session never blocks.
* DAILY_ENTRY_CAP: `max_entries_per_day` new entries were already made this session (default 1).
* NO_ENTRY_AFTER_LOSS: a trade closed at a loss earlier this session (`reentry_block_after_loss`, default on). The exit
  counts as a loss when the position was worth less than its credit at tradable prices on the exit bar (mid prices
  when there were no tradable quotes); with neither it is not counted.

`reentry_guard_mode`: AUTO (the default) turns it on for 1-minute strategies only, so 5-minute and slower strategies
decide exactly as before and their state is not written to. ON / OFF force it.

The book is kept in the strategy's `state_data["reentry_guard"]` as {"date", "entries", "last_exit_at", "loss_day"} with IST ISO
times. Pure: no Django, no I/O. A missing or damaged book is read as empty, so a bad record never stops a strategy for
good.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
STATE_KEY = "reentry_guard"
MODES = ("AUTO", "ON", "OFF")
AUTO_TIMEFRAMES = frozenset({"1m"})
WAIT = "REENTRY_WAIT"
CAP = "DAILY_ENTRY_CAP"
LOSS = "NO_ENTRY_AFTER_LOSS"


def mode(parameters: dict[str, Any] | None) -> str:
    raw = str((parameters or {}).get("reentry_guard_mode") or "AUTO").strip().upper()
    return raw if raw in MODES else "AUTO"


def applies(parameters: dict[str, Any] | None, timeframe) -> bool:
    chosen = mode(parameters)
    if chosen == "OFF":
        return False
    return chosen == "ON" or str(timeframe) in AUTO_TIMEFRAMES


@dataclass(frozen=True)
class GuardConfig:
    wait_minutes: float = 60.0
    max_entries: int = 1
    block_after_loss: bool = True

    @classmethod
    def from_parameters(cls, parameters: dict[str, Any] | None) -> "GuardConfig":
        parameters = parameters or {}
        default = cls()

        def number(key, fallback, cast):
            try:
                value = cast(parameters.get(key, fallback))
            except (TypeError, ValueError):
                return fallback
            return value if value >= 0 else fallback

        raw = parameters.get("reentry_block_after_loss", default.block_after_loss)
        block = raw if isinstance(raw, bool) else str(raw).strip().lower() in {"1", "true", "yes", "on"}
        return cls(wait_minutes=number("reentry_wait_minutes", default.wait_minutes, float),
                   max_entries=number("max_entries_per_day", default.max_entries, int),
                   block_after_loss=block)


def _ist(value: datetime) -> datetime:
    return value.astimezone(IST)


def _book(state: dict[str, Any] | None, at: datetime) -> dict[str, Any]:
    """Today's book (IST session of `at`); a book from an earlier session keeps only its last exit."""
    stored = (state or {}).get(STATE_KEY)
    stored = stored if isinstance(stored, dict) else {}
    today = _ist(at).date().isoformat()
    entries = stored.get("entries") if stored.get("date") == today else 0
    try:
        entries = max(0, int(entries or 0))
    except (TypeError, ValueError):
        entries = 0
    book = {"date": today, "entries": entries}
    if stored.get("last_exit_at"):
        book["last_exit_at"] = str(stored["last_exit_at"])
    if stored.get("loss_day") == today:
        book["loss_day"] = today
    return book


def record_entry(state: dict[str, Any] | None, at: datetime) -> dict[str, Any]:
    """The book with one more entry this session, ready to store under STATE_KEY."""
    book = _book(state, at)
    book["entries"] += 1
    return book


def record_exit(state: dict[str, Any] | None, at: datetime, *, loss: bool = False) -> dict[str, Any]:
    """The book with this exit as the last one (and this session marked when it was a loss), ready to store."""
    book = _book(state, at)
    book["last_exit_at"] = _ist(at).isoformat()
    if loss:
        book["loss_day"] = book["date"]
    return book


def exit_was_loss(metrics: dict[str, Any] | None) -> bool:
    """Whether the exit bar marked the position below its credit: tradable prices first, mid prices otherwise."""
    metrics = metrics or {}
    try:
        credit = metrics.get("entry_credit")
        cost = metrics.get("cost_to_close_exec")
        if credit is not None and cost is not None:
            return float(credit) - float(cost) < 0
        mid = metrics.get("pnl_points_mid")
        return mid is not None and float(mid) < 0
    except (TypeError, ValueError):
        return False


def _last_exit(book: dict[str, Any]) -> Optional[datetime]:
    try:
        return _ist(datetime.fromisoformat(str(book["last_exit_at"])))
    except (KeyError, TypeError, ValueError):
        return None


def check(state: dict[str, Any] | None, now: datetime, cfg: GuardConfig) -> Optional[dict[str, str]]:
    """None when a new entry may be made at `now`, else {"status", "reason"} for the refusal."""
    book = _book(state, now)
    if cfg.block_after_loss and book.get("loss_day") == book["date"]:
        return {"status": LOSS, "reason": "No more entries today: a trade closed at a loss earlier this session"}
    if cfg.max_entries and book["entries"] >= cfg.max_entries:
        return {"status": CAP,
                "reason": f"No more entries today: {book['entries']} of {cfg.max_entries} allowed were made"}
    last = _last_exit(book)
    local = _ist(now)
    if cfg.wait_minutes and last is not None and last.date() == local.date():
        waited = (local - last).total_seconds() / 60.0
        if 0 <= waited < cfg.wait_minutes:
            ready = last.timestamp() + cfg.wait_minutes * 60
            return {"status": WAIT,
                    "reason": (f"Waiting after the last exit at {last:%H:%M}: no new entry before "
                               f"{datetime.fromtimestamp(ready, IST):%H:%M} ({cfg.wait_minutes:g} min)")}
    return None
