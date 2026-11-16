"""Rank only the survivors, per instance (instances are never ranked against each other).

Board key (plan s7/s8): net EV / max loss, then POP, then lower breach. Rank 1 = SELECTED.
REJECTED and AWAITING candidates are never ranked, whatever their scores.
The engine's own order (selection_score among candidates the engine would accept) is reported as engine_rank.
"""
from __future__ import annotations

from collections import defaultdict

from .candidates import candidate_status


def _key(c):
    mt = c.metrics
    return (mt.get("net_ev_to_max_loss") if mt.get("net_ev_to_max_loss") is not None else float("-inf"),
            mt.get("pop") or 0.0, -(mt.get("breach_max_side") if mt.get("breach_max_side") is not None else 1.0))


def _fmt(c, label):
    return f"{label} {c.metrics.get('net_ev_to_max_loss'):.4f}" if c.metrics.get("net_ev_to_max_loss") is not None else label


def rank(candidates, run_mode) -> dict:
    by_instance = defaultdict(list)
    for c in candidates:
        c.decision = candidate_status(c)
        by_instance[c.instance_id].append(c)
    ranking = {}
    for instance_id, items in by_instance.items():
        eligible = sorted((c for c in items if c.decision == "ELIGIBLE"), key=_key, reverse=True)
        for position, c in enumerate(eligible, start=1):
            c.rank = position
            if position == 1:
                c.decision = "SELECTED"
                c.reason = _fmt(c, "Highest net EV / max loss among eligible candidates for this instance:")
            else:
                top = eligible[0]
                c.reason = (f"Eligible but ranks #{position}: net EV / max loss "
                            f"{c.metrics.get('net_ev_to_max_loss'):.4f} vs {top.metrics.get('net_ev_to_max_loss'):.4f} "
                            f"for #1 (tie-breaks: POP, then lower breach)")
        engine_ok = sorted((c for c in items if c.engine.get("engine_would_accept")),
                           key=lambda c: c.engine.get("selection_score") or float("-inf"), reverse=True)
        for position, c in enumerate(engine_ok, start=1):
            c.engine_rank = position
        for c in items:
            if c.decision in ("REJECTED", "AWAITING"):
                allc = list(c.structure_checks) + list(c.checks)
                if c.decision == "REJECTED":
                    failed = [x for x in allc if x.blocks]
                    c.reason = "Rejected: " + "; ".join(f"{x.label} ({x.observed} vs {x.comparator} {x.threshold})"
                                                        for x in failed[:3])
                else:
                    waiting = [x for x in allc if x.awaits]
                    c.reason = "Awaiting confirmation: " + "; ".join(x.label for x in waiting[:3])
            c.display_state = "SHADOW" if (c.decision in ("SELECTED", "ELIGIBLE") and run_mode == "SHADOW") else c.decision
        ranking[str(instance_id)] = [c.candidate_id for c in eligible]
    return ranking
