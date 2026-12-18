"""Data-quality checks on stored trades. Read-only: a check reports a problem, it never changes or deletes a trade.

The knowledge base uses the same codes to decide what must not be presented as clean evidence.
"""
from decimal import Decimal

MONEY_TOLERANCE = Decimal("0.01")
SERIOUS = "SERIOUS"  # do not use the trade's numbers as evidence
NOTICE = "NOTICE"    # usable, but say so

CHECKS = {
    "NO_LEGS": (SERIOUS, "The trade has no legs"),
    "NO_CLOSE_TIME": (SERIOUS, "The trade is finished but has no closing time"),
    "NET_MISMATCH": (SERIOUS, "Net result is not gross result minus charges"),
    "LEGS_NOT_FLAT": (SERIOUS, "Closed, but bought and sold quantities differ"),
    "SETTLEMENT_UNKNOWN": (SERIOUS, "It expired, but the settlement price was never recorded, so the result is incomplete"),
    "MIXED_CURRENCY": (SERIOUS, "Its fills are in more than one currency"),
    "PAST_EXPIRY_STILL_OPEN": (SERIOUS, "Still open although every leg has expired"),
    "DUPLICATE_FIRST_FILL": (SERIOUS, "Another trade of the same strategy starts with the same fill"),
    "ZERO_CHARGES": (NOTICE, "No charges were recorded"),
    "NO_METRICS": (NOTICE, "Trade measurements were never calculated"),
    "NO_FROZEN_EVIDENCE": (NOTICE, "No frozen evidence was stored at the close"),
    "ESTIMATED_RESULT": (NOTICE, "The result was estimated at expiry, not taken from fills"),
}


def check_episode(episode, *, today, duplicate_keys=frozenset()):
    """Return the problem codes of one episode, in the order of CHECKS."""
    legs = list(episode.legs.all())
    finished = episode.status in ("CLOSED", "EXPIRED")
    found = set()
    if not legs:
        found.add("NO_LEGS")
    if finished and episode.closed_at is None:
        found.add("NO_CLOSE_TIME")
    if abs(episode.gross_pnl - episode.commissions - episode.net_pnl) > MONEY_TOLERANCE:
        found.add("NET_MISMATCH")
    if episode.status == "CLOSED" and any(leg.entry_quantity != leg.exit_quantity for leg in legs):
        found.add("LEGS_NOT_FLAT")
    flags = episode.data_quality_flags or []
    if "EXPIRY_SETTLEMENT_UNKNOWN" in flags:
        found.add("SETTLEMENT_UNKNOWN")
    if "MIXED_CURRENCY" in flags:
        found.add("MIXED_CURRENCY")
    if episode.status == "OPEN" and legs and all(leg.expiration and leg.expiration < today for leg in legs):
        found.add("PAST_EXPIRY_STILL_OPEN")
    if (episode.instance_id, episode.first_fill_execution_id) in duplicate_keys:
        found.add("DUPLICATE_FIRST_FILL")
    if finished:
        if episode.commissions == 0:
            found.add("ZERO_CHARGES")
        if getattr(episode, "metrics_row", None) is None:
            found.add("NO_METRICS")
        if getattr(episode, "evidence_snapshot", None) is None:
            found.add("NO_FROZEN_EVIDENCE")
        if episode.pnl_basis != "FILLS":
            found.add("ESTIMATED_RESULT")
    return [code for code in CHECKS if code in found]


def duplicate_first_fills():
    from django.db.models import Count

    from apps.intelligence.models import TradeEpisode

    return frozenset(
        TradeEpisode.objects.values("instance_id", "first_fill_execution_id").annotate(n=Count("id"))
        .filter(n__gt=1).values_list("instance_id", "first_fill_execution_id"))


def audit_episodes(today):
    """Check every stored trade. Money is never summed here, so currencies cannot be mixed (R5)."""
    from apps.intelligence.models import TradeEpisode

    duplicates = duplicate_first_fills()
    rows = (TradeEpisode.objects.select_related("metrics_row", "evidence_snapshot").defer("evidence_snapshot__pack", "metrics_row__metrics")
            .prefetch_related("legs").order_by("pk"))
    by_status, by_mode, flags, problems, checked, clean, serious = {}, {}, {}, {}, 0, 0, 0
    for episode in rows.iterator(chunk_size=500):
        checked += 1
        by_status[episode.status] = by_status.get(episode.status, 0) + 1
        mode = f"{episode.execution_mode} {episode.currency}"
        by_mode[mode] = by_mode.get(mode, 0) + 1
        for flag in episode.data_quality_flags or []:
            flags[flag] = flags.get(flag, 0) + 1
        codes = check_episode(episode, today=today, duplicate_keys=duplicates)
        clean += not codes
        serious += any(CHECKS[code][0] == SERIOUS for code in codes)
        for code in codes:
            problems.setdefault(code, []).append(episode.pk)
    return {
        "checked": checked, "clean": clean, "with_serious_problem": serious,
        "by_status": by_status, "by_mode_and_currency": by_mode, "stored_flags": flags,
        "problems": [{"code": code, "severity": CHECKS[code][0], "meaning": CHECKS[code][1],
                      "count": len(problems[code]), "episode_ids": problems[code][:50]}
                     for code in CHECKS if code in problems],
    }
