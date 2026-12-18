"""Every trade at three levels: totals over all matching trades, one line per trade, and the full story of one.

Code searches and adds up ALL trades in the database, so the thousandth trade is as easy to find as the first. Modes
(paper / live) and currencies are always reported apart (R5). Trades with a serious record problem stay findable but are
left out of the totals, and the number left out is always stated.
"""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from apps.intelligence.models import TradeEpisode, TradeReview

from .quality import CHECKS, SERIOUS, check_episode, duplicate_first_fills

FINISHED = ("CLOSED", "EXPIRED")
MAX_LINES = 50


def _base():
    return (TradeEpisode.objects.select_related("metrics_row", "evidence_snapshot")
            .defer("evidence_snapshot__pack", "metrics_row__metrics").prefetch_related("legs"))


def search(*, strategy_key=None, instance_id=None, instrument=None, mode=None, currency=None, status="FINISHED",
           result=None, exit_reason=None, market_type=None, opened_from=None, closed_from=None, closed_to=None):
    """All matching trades, newest first. Dates are inclusive IST calendar dates."""
    from apps.intelligence.services.market_day import IST

    rows = _base()
    if status == "FINISHED":
        rows = rows.filter(status__in=FINISHED)
    elif status:
        rows = rows.filter(status=status)
    for name, value in (("strategy_key", strategy_key), ("instance_id", instance_id), ("execution_mode", mode),
                        ("currency", currency), ("instrument_symbol", instrument), ("exit_reason", exit_reason)):
        if value:
            rows = rows.filter(**{name: value})
    if result == "WIN":
        rows = rows.filter(net_pnl__gt=0)
    elif result == "LOSS":
        rows = rows.filter(net_pnl__lte=0)

    def start(day):
        from datetime import datetime, time

        return datetime.combine(day, time(0), tzinfo=IST)

    if opened_from:
        rows = rows.filter(opened_at__gte=start(opened_from))
    if closed_from:
        rows = rows.filter(closed_at__gte=start(closed_from))
    if closed_to:
        rows = rows.filter(closed_at__lt=start(closed_to + timedelta(days=1)))
    found = list(rows.order_by("-closed_at", "-opened_at", "-pk"))
    if market_type:
        types = market_types(found)
        found = [e for e in found if types.get(e.pk) == market_type]
    return found


def market_types(episodes):
    """{episode id: market type known when it was opened}. Only NIFTY days are labelled, so only INR trades get one."""
    from bisect import bisect_left

    from apps.intelligence.models import MarketDay
    from apps.intelligence.services.market_day import IST, UNDERLYING

    days = list(MarketDay.objects.filter(underlying=UNDERLYING).order_by("day").values_list("day", "market_type"))
    dates, out = [d for d, _ in days], {}
    for episode in episodes:
        opened = episode.opened_at.astimezone(IST).date()
        i = bisect_left(dates, opened) - 1  # the last day strictly before the entry: what was known then
        if episode.currency == "INR" and i >= 0 and opened - dates[i] <= timedelta(days=7):
            out[episode.pk] = days[i][1]
    return out


def problems_of(episodes):
    """{episode id: [problem codes]}; an episode without problems is left out."""
    today, duplicates = timezone.localdate(), duplicate_first_fills()
    found = {e.pk: check_episode(e, today=today, duplicate_keys=duplicates) for e in episodes}
    return {pk: codes for pk, codes in found.items() if codes}


def is_serious(codes):
    return any(CHECKS[code][0] == SERIOUS for code in codes or ())


def totals(episodes, problems=None):
    """One row per (mode, currency). Money is never added across either."""
    problems = problems_of(episodes) if problems is None else problems
    groups = {}
    for episode in episodes:
        row = groups.setdefault((episode.execution_mode, episode.currency), {"good": [], "left_out": 0, "estimated": 0})
        if is_serious(problems.get(episode.pk)):
            row["left_out"] += 1
            continue
        row["good"].append(episode)
        row["estimated"] += "ESTIMATED_RESULT" in problems.get(episode.pk, ())
    out = []
    for (mode, currency), row in sorted(groups.items()):
        nets = [e.net_pnl for e in row["good"]]
        wins = [n for n in nets if n > 0]
        out.append({
            "mode": mode, "currency": currency, "trades": len(nets), "wins": len(wins),
            "win_rate_pct": round(len(wins) / len(nets) * 100, 1) if nets else None,
            "net": sum(nets, Decimal(0)), "charges": sum((e.commissions for e in row["good"]), Decimal(0)),
            "average": sum(nets, Decimal(0)) / len(nets) if nets else None,
            "best": max(nets) if nets else None, "worst": min(nets) if nets else None,
            "left_out": row["left_out"], "estimated": row["estimated"],
        })
    return out


def _latest_reviews(episodes):
    out = {}
    for review in (TradeReview.objects.filter(scope="TRADE", episode_id__in=[e.pk for e in episodes]).order_by("created_at")
                   .only("episode_id", "explain", "process_grade", "is_fallback")):
        out[review.episode_id] = review
    return out


def lines(episodes, limit=MAX_LINES, problems=None):
    """Level 2: one short record per trade, for the first `limit` trades."""
    from apps.intelligence.services.explain import verdict_label

    shown = episodes[:max(0, min(limit, MAX_LINES))]
    problems = problems_of(shown) if problems is None else problems
    types, reviews, out = market_types(shown), _latest_reviews(shown), []
    for e in shown:
        review = reviews.get(e.pk)
        verdict = ((review.explain or {}).get("verdict") if review else None)
        out.append({
            "trade": e.pk, "strategy": e.strategy_key, "instrument": e.instrument_symbol, "mode": e.execution_mode,
            "status": e.status, "opened": e.opened_at, "closed": e.closed_at, "net": e.net_pnl, "currency": e.currency,
            "charges": e.commissions, "exit": e.exit_subtype or e.exit_reason, "market_type": types.get(e.pk),
            "verdict": verdict_label(verdict) if verdict else None, "grade": (review.process_grade or None) if review else None,
            "problems": problems.get(e.pk, []), "link": f"/intelligence/episodes/{e.pk}/report",
        })
    return out


def full(episode_id):
    """Level 3: the complete stored story of one trade, or None."""
    from apps.intelligence.services.plain import lesson_plain
    from apps.intelligence.services.story import build_story
    from apps.intelligence.models import Lesson

    episode = _base().filter(pk=episode_id).first()
    if episode is None:
        return None
    review = TradeReview.objects.filter(scope="TRADE", episode=episode).order_by("-is_fallback", "created_at").last()
    lessons = Lesson.objects.filter(Q(evidence__episode=episode)).distinct()[:5]
    return {**lines([episode])[0], "story": build_story(episode),
            "legs": [{"symbol": leg.symbol, "side": leg.entry_side, "right": leg.right, "strike": leg.strike,
                      "expiry": leg.expiration, "quantity": leg.entry_quantity, "entry": leg.entry_avg_price,
                      "exit": leg.exit_avg_price, "result": leg.realized_pnl} for leg in episode.legs.all()],
            "review": None if review is None else {"summary": review.summary, "explain": review.explain, "written_by_ai": not review.is_fallback},
            "lessons": [lesson_plain(lesson)["plain_title"] for lesson in lessons]}
