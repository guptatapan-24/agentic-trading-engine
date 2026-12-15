"""The nightly replay: replay each option strategy's day on the stored candles and compare it with what live did.

Runs after the nightly ingestion has marked the day COMPLETE. For every option strategy that evaluated bars that day it
replays the same bar times with the same starting state and checks, bar by bar while both sides are flat:
- the entry decision (refused by which gate, or entered),
- the RPS score, within a tolerance (the replay's chain is built from candles, live's from quotes),
- the structure and strikes chosen on an entry.
It also re-prices every live fill's charges with the Zerodha schedule and compares them with the commission booked.
Exit decisions are listed as "not compared": the replay's exit path needs a position opened at a replayed price.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.utils.dateparse import parse_datetime

from apps.execution.models import Fill
from apps.market_data.remote_features import remote_symbol
from apps.strategies.models import StrategyInstance, StrategyRun

from .models import NightlyReplayCheck
from .replay.charges import DatedCharges
from .replay.data import IST, TimescaleReader, lot_size_for
from .replay.runner import ReplayConfig, replay
from .services import is_option_strategy

LOG = logging.getLogger("backtest")
HOLD_STATUSES = {"HOLDING", "SOFT_EXIT", "LOCKED_POSITION", "EXIT_GATE_EXIT"}
ENTRY_STATUSES = {"READY", "WAITING_FOR_OPTION_QUOTES"}


def _bar_time(run):
    bar = (run.context_snapshot or {}).get("bar") or {}
    stamp = parse_datetime(str(bar.get("window_end") or ""))
    return stamp.astimezone(IST) if stamp else None


def live_runs(instance, session: date):
    start = datetime.combine(session, time(0, 0), tzinfo=IST)
    runs = StrategyRun.objects.filter(
        strategy_instance=instance, started_at__gte=start, started_at__lt=start + timedelta(days=1, hours=8),
    ).only("id", "context_snapshot", "configuration_snapshot", "started_at").order_by("started_at")
    rows = []
    for run in runs:
        at = _bar_time(run)
        if at is not None and at.date() == session:
            rows.append((at, run))
    rows.sort(key=lambda item: item[0])
    return rows


def _live_outcome(run):
    snapshot = run.context_snapshot or {}
    context = (snapshot.get("bar") or {}).get("option_context") or {}
    status = str(context.get("status") or "UNKNOWN")
    return {
        "status": "ENTER" if status in ENTRY_STATUSES else status,
        "holding": status in HOLD_STATUSES or bool((snapshot.get("strategy_state_data") or {}).get("exit_requested")),
        "entry_score": context.get("entry_score"),
        "structure": context.get("selected_strategy"),
        "legs": sorted((str(leg.get("right")), str(Decimal(str(leg.get("strike")))), str(leg.get("expiration"))[:10])
                       for leg in context.get("legs") or []),
    }


def _replay_legs(decision):
    return sorted((leg["right"], str(Decimal(leg["strike"])), leg["expiration"]) for leg in decision.get("legs") or [])


def compare_entries(live_rows, decisions, *, tolerance: Decimal):
    checks, mismatches = [], []
    replay_by_time = {item["at"]: item for item in decisions}
    for at, run in live_rows:
        live = _live_outcome(run)
        mine = replay_by_time.get(at.isoformat())
        if mine is None:
            continue
        if live["holding"] or mine["status"] in {"HOLD", "EXIT", "EXIT_PENDING", "ENTRY_PENDING"}:
            checks.append({"at": at.isoformat(), "check": "EXIT_PATH", "result": "NOT_COMPARED"})
            continue
        row = {"at": at.isoformat(), "check": "ENTRY_DECISION", "live": live["status"], "replay": mine["status"]}
        if live["status"] != mine["status"]:
            row["result"] = "MISMATCH"
            mismatches.append({**row, "live_reason": "", "replay_reason": mine.get("reason")})
            checks.append(row)
            if "ENTER" in {live["status"], mine["status"]}:
                # One side opened a position and the other did not: later bars can no longer be compared.
                mismatches.append({"at": at.isoformat(), "check": "DIVERGED",
                                   "detail": "Positions differ from here; later bars not compared"})
                break
            continue
        row["result"] = "MATCH"
        if live["entry_score"] not in (None, "") and mine.get("entry_score") not in (None, ""):
            gap = abs(Decimal(str(live["entry_score"])) - Decimal(str(mine["entry_score"])))
            row["score_gap"] = str(gap.quantize(Decimal("0.01")))
            if gap > tolerance:
                row["result"] = "MISMATCH"
                mismatches.append({"at": at.isoformat(), "check": "RPS_SCORE", "live": live["entry_score"],
                                   "replay": mine["entry_score"], "gap": row["score_gap"]})
        if live["status"] == "ENTER":
            same = live["structure"] == mine.get("structure") and live["legs"] == _replay_legs(mine)
            if not same:
                row["result"] = "MISMATCH"
                mismatches.append({"at": at.isoformat(), "check": "STRUCTURE", "live": [live["structure"], live["legs"]],
                                   "replay": [mine.get("structure"), _replay_legs(mine)]})
        checks.append(row)
    return checks, mismatches


def compare_charges(instance, session: date, *, tolerance=Decimal("1.00")):
    """Each live option fill's booked commission against the Zerodha schedule for the same fill."""
    start = datetime.combine(session, time(0, 0), tzinfo=IST)
    fills = Fill.objects.filter(
        order__intent__attributions__strategy_instance=instance,
        executed_at__gte=start, executed_at__lt=start + timedelta(days=1),
    ).select_related("order__intent").distinct()
    charges = DatedCharges()
    checks, mismatches = [], []
    for fill in fills:
        expected = charges.option_fill(session, fill.order.intent.side, fill.price, fill.quantity)["total"]
        gap = abs(Decimal(fill.commission) - expected)
        row = {"check": "CHARGES", "fill": fill.execution_id, "booked": str(fill.commission),
               "schedule": str(expected), "result": "MATCH" if gap <= tolerance else "MISMATCH"}
        checks.append(row)
        if row["result"] == "MISMATCH":
            mismatches.append(row)
    return checks, mismatches


def check_instance(instance, session: date, reader: TimescaleReader) -> NightlyReplayCheck:
    identity = {"instance_name": instance.name, "strategy_key": instance.definition.key}
    rows = live_runs(instance, session)
    if not rows:
        return _store(instance, session, NightlyReplayCheck.NO_LIVE_DATA, identity, detail="No live evaluations that day")
    symbol = remote_symbol(instance.instrument)
    if not lot_size_for(symbol, session):
        return _store(instance, session, NightlyReplayCheck.SKIPPED, identity, detail=f"No lot size for {symbol}")
    first = rows[0][1]
    parameters = (first.configuration_snapshot or {}).get("parameters") or instance.parameters
    timeframe = (first.configuration_snapshot or {}).get("timeframe") or instance.timeframe
    prior = (first.context_snapshot or {}).get("strategy_state_data") or {}
    config = ReplayConfig(symbol=symbol, definition_key=instance.definition.key,
                          parameters=parameters, timeframe=timeframe,
                          capital=Decimal(str(getattr(instance.portfolio.account, "net_liquidation", 0) or 0)))
    times = [at for at, _ in rows]
    strategy, _ = replay(config, reader, [session], times_for=lambda _session: times,
                         seed_entered_expiries=prior.get("entered_expiries") or [], keep_decisions=True)
    tolerance = Decimal(str(getattr(settings, "BACKTEST_NIGHTLY_SCORE_TOLERANCE", "1.0")))
    checks, mismatches = compare_entries(rows, strategy.decisions, tolerance=tolerance)
    charge_checks, charge_mismatches = compare_charges(instance, session)
    checks += charge_checks
    mismatches += charge_mismatches
    counts = {
        "live_bars": len(rows), "replayed_bars": len(strategy.decisions),
        "compared": sum(1 for row in checks if row.get("result") in {"MATCH", "MISMATCH"}),
        "matched": sum(1 for row in checks if row.get("result") == "MATCH"),
        "not_compared": sum(1 for row in checks if row.get("result") == "NOT_COMPARED"),
        "fills_checked": len(charge_checks),
        "warnings": strategy.warnings,
    }
    status = NightlyReplayCheck.MISMATCH if mismatches else NightlyReplayCheck.PASS
    return _store(instance, session, status, identity, checks=checks, mismatches=mismatches, counts=counts)


def _store(instance, session, status, identity, *, checks=(), mismatches=(), counts=None, detail=""):
    check, _ = NightlyReplayCheck.objects.update_or_create(
        instance_id=instance.pk, session_date=session,
        defaults={**identity, "status": status, "checks": list(checks), "mismatches": list(mismatches),
                  "counts": counts or {}, "detail": detail},
    )
    return check


def instances_for(session: date):
    start = datetime.combine(session, time(0, 0), tzinfo=IST)
    ids = StrategyRun.objects.filter(
        started_at__gte=start, started_at__lt=start + timedelta(days=1, hours=8), strategy_instance__isnull=False,
    ).values_list("strategy_instance_id", flat=True).distinct()
    instances = StrategyInstance.objects.filter(pk__in=list(ids)).select_related(
        "definition", "instrument", "portfolio__account",
    )
    return [instance for instance in instances if is_option_strategy(instance)]


def run_for_session(session: date, reader: TimescaleReader | None = None):
    reader = reader or TimescaleReader()
    results = {}
    for instance in instances_for(session):
        try:
            results[instance.pk] = check_instance(instance, session, reader).status
        except Exception as exc:  # noqa: BLE001 - one strategy's failure must not stop the others
            LOG.exception("nightly replay failed for instance %s on %s", instance.pk, session)
            _store(instance, session, NightlyReplayCheck.FAILED,
                   {"instance_name": instance.name, "strategy_key": instance.definition.key},
                   detail=f"{type(exc).__name__}: {exc}"[:2000])
            results[instance.pk] = NightlyReplayCheck.FAILED
    return results
