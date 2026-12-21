"""Builds the engine inside the terminal and runs its cycles (replaces the reference Scheduler and HTTP server).

Celery (queue `strategy_engine`, one worker process, see supervisord.conf) runs:
  * `cycle`    every 5 minutes: evaluate -> reconcile -> manage exits (credit exits once per bar) -> enter;
  * `monitor`  every 60 seconds: reconcile -> manage exits (debit / futures rules, resend of decided exits).
Outside the trading session a scheduled cycle runs at most once an hour (board stays current, gateway load stays low);
those evaluations never count toward regime confirmation (Q5).
numpy / pandas are imported only here and in the worker (the web process imports them on first API use only).
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from django.conf import settings

LOG = logging.getLogger("strategy_engine")
_ENGINE = None
_LOCK = threading.RLock()


def _profiles():
    path = Path(settings.BASE_DIR) / "apps" / "strategies" / "risk_profile_presets.json"
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("profiles") or None
    except (OSError, ValueError):
        LOG.warning("risk_profile_presets.json unreadable; using the registry's documented profiles")
        return None


def build_engine(gateway=None, scores=None, events=None, store=None):
    from apps.strategies.option_analytics.gate_runtime import nse_calendar

    from .broker_adapter import TerminalGateway
    from .core.engine import Engine
    from .core.exit_gate import ExistingExitGate
    from .events_adapter import TerminalEventCalendar
    from .scores_adapter import InProcessScores
    from .store import DjangoStore

    store = store or DjangoStore()
    built = Engine(store, gateway or TerminalGateway(store), scores or InProcessScores(), events or TerminalEventCalendar(),
                   desk_settings_path=getattr(settings, "STRATEGY_ENGINE_DESK_SETTINGS", "") or None,
                   profiles=_profiles(),
                   exit_gate=ExistingExitGate(nse_calendar, delayed_max_age=getattr(settings, "OPTION_QUOTE_DELAYED_MAX_AGE_SECONDS", None)))
    _apply_terminal_holidays(built.registry)
    return built


def _apply_terminal_holidays(registry):
    """O6: the board engine uses the terminal's one NSE holiday list (config.nse_holidays), not a copy in registry.json."""
    from config import nse_holidays
    registry["market"]["known_exchange_holidays"] = {
        "value": [d.isoformat() for d in sorted(nse_holidays.configured())],
        "status": "TERMINAL_SETTING", "source": "NSE_TRADING_HOLIDAYS"}


def engine():
    global _ENGINE
    with _LOCK:
        if _ENGINE is None:
            _ENGINE = build_engine()
        return _ENGINE


def reset_engine():
    global _ENGINE
    with _LOCK:
        _ENGINE = None


DISCONNECTED_KEY = "engine:disconnected"


def _held_positions(e):
    return e.store.positions(statuses=("OPEN", "PENDING_ENTRY", "PENDING_EXIT"))


def _flag_disconnect(e, connected):
    """O3: while the broker is not connected the engine cannot exit or reconcile. Say so (RED) if it holds anything."""
    if connected:
        e.store.clear_alert(DISCONNECTED_KEY)
        return
    held = _held_positions(e)
    if held:
        e.store.raise_alert(DISCONNECTED_KEY, "RED",
                            f"Broker not connected: {len(held)} open or pending position(s) are not being managed")
    else:
        e.store.clear_alert(DISCONNECTED_KEY)


def _ctx(e, run, ms, bar=False):
    from .core.calendar import now_ist
    from .core.strategies import EvalContext
    cfg = e.config()
    ctx = EvalContext(cfg, ms, run.get("regime") or {"confirmed": "UNCERTAIN"}, e.store, e.scores, run.get("budget_nlv"),
                      e.open_positions(), run.get("run_id") or "MONITOR")
    ctx.bar_end = now_ist() if bar else None
    ctx.exit_gate = e.exit_gate
    return ctx


def run_cycle(trigger="scheduled") -> dict:
    """Evaluate, reconcile, manage, enter (reference Scheduler.run_cycle)."""
    from .core.calendar import now_ist
    e = engine()
    with _LOCK:
        cfg = e.config()
        run = e.evaluate(trigger)
        ms = e.last_ms
        rec, man, ent = [], [], []
        _flag_disconnect(e, ms.connected)
        if ms.connected:
            # The existing exit gate decides credit exits once per scheduled 5-minute bar, as in the live engine.
            ctx = _ctx(e, run, ms, bar=(trigger == "scheduled"))
            rec = e.execution.reconcile(cfg)
            man = e.execution.manage(ctx)
            ent = e.execution.enter(run, ms, cfg)
        e.store.set_setting("scheduler_last_cycle", now_ist().isoformat(timespec="seconds"))
        e.store.set_setting("scheduler_last_error", None)
        return {"run_id": run["run_id"], "reconciled": rec, "exits": man, "entries": ent}


def run_monitor() -> dict:
    from .core.calendar import now_ist
    e = engine()
    with _LOCK:
        if not e.store.positions(statuses=("OPEN", "PENDING_ENTRY", "PENDING_EXIT")) and \
                not e.store.orders(statuses=("SUBMITTED", "PARTIAL", "UNCERTAIN", "CANCEL_REQUESTED"), limit=1):
            e.store.set_setting("scheduler_last_monitor", now_ist().isoformat(timespec="seconds"))
            return {"idle": True}
        if e.last_ms is not None and not e.last_ms.connected:
            _flag_disconnect(e, False)
        if e.last_ms is None or not e.last_ms.connected:
            return {"skipped": "No connected evaluation in this worker yet"}
        cfg = e.config()
        rec = e.execution.reconcile(cfg)
        man = e.execution.manage(_ctx(e, e.last_run or {}, e.last_ms, bar=False))
        e.store.set_setting("scheduler_last_monitor", now_ist().isoformat(timespec="seconds"))
        return {"reconciled": rec, "exits": man}


def scheduled_cycle_due() -> tuple:
    """In session: every beat (5 min). Outside: once an hour."""
    from datetime import datetime

    from .core.calendar import SessionCalendar, now_ist
    from .store import DjangoStore
    store = DjangoStore()
    if not store.get_setting("scheduler_on", True):
        return False, "Scheduler switched off"
    now = now_ist()
    from config import nse_holidays
    hol = nse_holidays.configured()
    if SessionCalendar(hol).is_open(now):
        return True, "in session"
    last = store.get_setting("scheduler_last_cycle")
    if last and (now - datetime.fromisoformat(last)).total_seconds() < 3600:
        return False, "Outside the session: hourly"
    return True, "outside the session (hourly)"


def flatten(actor="UNKNOWN") -> dict:
    e = engine()
    with _LOCK:
        e.store.set_setting("kill_switch", True, actor)
        e.store.log_decision(None, None, None, "CONTROL", "FLATTEN", "Emergency flatten: kill switch ON, cancel all, close all", actor=actor)
        if e.last_ms is None:
            e.evaluate("flatten")
        ctx = _ctx(e, e.last_run or {}, e.last_ms, bar=False)
        cancelled = e.execution.cancel_all()
        return {"cancelled": cancelled, "exits": e.execution.manage(ctx, force_rule="EMERGENCY_FLATTEN")}
