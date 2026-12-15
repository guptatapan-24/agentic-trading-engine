"""What the strategy really did (live or paper) over a backtest's dates, paired with the backtest's trades.

Live structures are read from the engine's own records: each `OptionSelectionSnapshot` is one entry decision (time,
structure, strikes, RPS score), and its money is the strategy-attributed fills of its legs from that entry until the
next entry: sells add premium, buys pay it, commission is subtracted. A structure whose legs are not all flat again is
reported as open. Nothing here writes to an engine table.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal

from apps.execution.models import Fill
from apps.strategies.models import OptionSelectionSnapshot

from .replay.data import IST

ZERO = Decimal("0")
MATCH_WINDOW = timedelta(minutes=30)


def _money(value):
    return str(Decimal(value).quantize(Decimal("0.01")))


def live_structures(instance_id: int, date_from, date_to):
    start = datetime.combine(date_from, time(0, 0), tzinfo=IST)
    end = datetime.combine(date_to + timedelta(days=1), time(0, 0), tzinfo=IST)
    snapshots = list(OptionSelectionSnapshot.objects.filter(
        strategy_instance_id=instance_id, observed_at__gte=start, observed_at__lt=end,
    ).select_related("strategy_version").order_by("observed_at"))
    if not snapshots:
        return []
    fills = list(Fill.objects.filter(
        order__intent__attributions__strategy_instance_id=instance_id,
        executed_at__gte=snapshots[0].observed_at, executed_at__lt=end + timedelta(days=7),
    ).select_related("order__intent").distinct().order_by("executed_at"))
    structures = []
    for index, snapshot in enumerate(snapshots):
        until = snapshots[index + 1].observed_at if index + 1 < len(snapshots) else None
        legs = list(snapshot.selected_legs or [])
        ids = {int(leg["instrument_id"]) for leg in legs if leg.get("instrument_id") is not None}
        mine = [fill for fill in fills if fill.order.intent.instrument_id in ids
                and fill.executed_at >= snapshot.observed_at and (until is None or fill.executed_at < until)]
        cash, commission, position = ZERO, ZERO, defaultdict(lambda: ZERO)
        for fill in mine:
            sign = Decimal(1) if fill.order.intent.side.upper() == "SELL" else Decimal(-1)
            quantity = Decimal(fill.quantity)
            cash += sign * Decimal(fill.price) * quantity
            commission += Decimal(fill.commission or 0)
            position[fill.order.intent.instrument_id] += -sign * quantity
        filled = bool(mine)
        closed = filled and all(value == 0 for value in position.values())
        structures.append({
            "decided_at": snapshot.observed_at.astimezone(IST).isoformat(),
            "structure": snapshot.selected_strategy,
            "version": getattr(snapshot.strategy_version, "version", None),
            "entry_score": str(snapshot.entry_score),
            "expiry": snapshot.expiration.isoformat() if snapshot.expiration else None,
            "legs": sorted(f"{leg.get('side', '')} {leg.get('strike')} {leg.get('right')}" for leg in legs),
            "filled": filled,
            "status": "CLOSED" if closed else ("OPEN" if filled else "NOT_FILLED"),
            "gross_pnl": _money(cash) if closed else None,
            "charges": _money(commission),
            "net_pnl": _money(cash - commission) if closed else None,
            "opened_at": mine[0].executed_at.astimezone(IST).isoformat() if filled else None,
            "closed_at": mine[-1].executed_at.astimezone(IST).isoformat() if closed else None,
        })
    return structures


def _backtest_legs(trade):
    return sorted(f"{leg.get('side', '')} {float(leg.get('strike')):g} {leg.get('right')}" for leg in trade.legs)


def _live_legs(structure):
    out = []
    for text in structure["legs"]:
        side, strike, right = (text.split(" ") + ["", "", ""])[:3]
        try:
            strike = f"{float(strike):g}"
        except ValueError:
            pass
        out.append(f"{side} {strike} {right}")
    return sorted(out)


def compare(run):
    """Pair each live entry with the backtest entry nearest in time on the same day (within 30 minutes)."""
    live = live_structures(run.instance_id, run.date_from, run.date_to)
    trades = list(run.trades.all())
    unused = {trade.sequence: trade for trade in trades}
    pairs = []
    for structure in live:
        decided = datetime.fromisoformat(structure["decided_at"])
        candidates = [trade for trade in unused.values()
                      if abs(datetime.fromisoformat(str(trade.entry.get("decided_at") or trade.opened_at.isoformat()))
                             - decided) <= MATCH_WINDOW]
        match = min(candidates, key=lambda trade: abs(
            datetime.fromisoformat(str(trade.entry.get("decided_at") or trade.opened_at.isoformat())) - decided),
            default=None)
        if match is not None:
            unused.pop(match.sequence)
        pairs.append({
            "live": structure,
            "backtest": None if match is None else {
                "sequence": match.sequence, "structure": match.structure,
                "decided_at": match.entry.get("decided_at"), "legs": _backtest_legs(match),
                "net_pnl": str(match.net_pnl), "exit_reason": match.exit_reason,
            },
            "same_structure": match is not None and match.structure == structure["structure"],
            "same_strikes": match is not None and _backtest_legs(match) == _live_legs(structure),
        })
    for trade in unused.values():
        pairs.append({"live": None, "backtest": {
            "sequence": trade.sequence, "structure": trade.structure, "decided_at": trade.entry.get("decided_at"),
            "legs": _backtest_legs(trade), "net_pnl": str(trade.net_pnl), "exit_reason": trade.exit_reason,
        }, "same_structure": False, "same_strikes": False})
    pairs.sort(key=lambda pair: (pair["live"] or {}).get("decided_at") or (pair["backtest"] or {}).get("decided_at") or "")
    closed = [item for item in live if item["status"] == "CLOSED"]
    matched = [pair for pair in pairs if pair["live"] and pair["backtest"]]
    return {
        "date_from": run.date_from, "date_to": run.date_to,
        "live_entries": len(live), "live_closed": len(closed),
        "live_net_pnl": _money(sum((Decimal(item["net_pnl"]) for item in closed), ZERO)),
        "live_charges": _money(sum((Decimal(item["charges"]) for item in live), ZERO)),
        "live_versions": sorted({item["version"] for item in live if item["version"] is not None}),
        "backtest_entries": len(trades),
        "backtest_net_pnl": _money(sum((trade.net_pnl for trade in trades), ZERO)),
        "matched_entries": len(matched),
        "same_strikes": sum(1 for pair in matched if pair["same_strikes"]),
        "backtest_version": run.version_number,
        "pairs": pairs,
    }
