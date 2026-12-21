"""Ideas of the day: today's market type against the strategies we have. At most two, always with evidence, and "nothing to
change today" is a valid answer. Plain rules, no AI. Nothing is created, changed or started here.
"""
from datetime import timedelta
from urllib.parse import urlencode

from django.utils import timezone

from apps.intelligence.services.market_day import IST, PLAIN, UNDERLYING, is_underlying

from .fit import DOES_NOT_SUIT, SUITS, table

MAX_IDEAS = 2
REPEAT_AFTER_DAYS = 7
MIN_TRADES_FOR_SETTING = 8


def title_of(key):
    return {"RPS_OPTIONS_AUTO_SELECTOR": "Automatic Selector"}.get(key, key.replace("_", " ").title())


def _fit_text(row, market):
    return (f"In our replays, {row['trades']} trades were opened in this kind of market ({market.lower()}) over {row['weeks']} different weeks. "
            f"{row['win_rate'] * 100:.0f}% won. The average result was {row['average_return'] * 100:+.1f}% of the amount at risk, after charges.")


def create_link(setup):
    """The Create Strategy page, filled in with one replayed setup. A person still checks it and presses Create."""
    fields = {"definition": setup.strategy_key, "timeframe": setup.timeframe, "underlying": setup.symbol}
    if setup.risk_profile != "DEFAULT":
        fields["risk_profile"] = setup.risk_profile
    return "/strategies/new?" + urlencode(fields)


def _decay(running):
    from apps.intelligence.models import ChangePointState

    keys = {i.definition.key for i in running}
    for row in ChangePointState.objects.filter(status="EDGE_DECAY", strategy_key__in=keys).order_by("strategy_key", "metric"):
        since = f" since about {row.change_at:%d %b %Y}" if row.change_at else ""
        yield dict(kind="DECAY", strategy_key=row.strategy_key, title=f"Check {title_of(row.strategy_key)}: its results got worse",
                   why=f"Its finished trades{since} are clearly worse than its first {row.reference_n} trades.",
                   risk="It can still be a run of bad luck. Look at the trades before you change anything.",
                   evidence={"trades": row.n, "source": "Finished trades"}, link="/intelligence/learning")


def _review(running, market_type, fits):
    for instance in running:
        row = fits.get((instance.definition.key, instance.timeframe, market_type))
        if row and row["verdict"] == DOES_NOT_SUIT and is_underlying(instance.instrument.symbol):
            yield dict(kind="REVIEW", strategy_key=instance.definition.key, instance_id=instance.pk,
                       title=f"Review {instance.name[:100]} before the open", why=_fit_text(row, PLAIN[market_type]),
                       risk="Past replays do not decide this week. Pausing also means missing a good trade.",
                       evidence={**row, "market_type": market_type, "timeframe": instance.timeframe, "source": "Replays"},
                       link=f"/strategies/{instance.pk}")


def _create(running, market_type, fits):
    from apps.intelligence.models import StudySetup

    keys, offered = {i.definition.key for i in running}, set()
    good = [(cell, row) for cell, row in fits.items() if cell[2] == market_type and row["verdict"] == SUITS and cell[0] not in keys]
    for (key, timeframe, _), row in sorted(good, key=lambda item: -item[1]["cautious_return"]):
        if key in offered:
            continue
        setups = StudySetup.objects.filter(active=True, strategy_key=key, timeframe=timeframe).order_by("pk")
        setup = setups.filter(risk_profile="NEUTRAL").first() or setups.first()
        if setup is None:
            continue
        offered.add(key)
        yield dict(kind="CREATE", strategy_key=key, title=f"Consider a {title_of(key)} on {UNDERLYING} ({timeframe})", why=_fit_text(row, PLAIN[market_type]),
                   risk="These are replays, not real trades. Start on paper, with one lot.",
                   evidence={**row, "market_type": market_type, "timeframe": timeframe, "source": "Replays", "setup_id": setup.pk},
                   link=create_link(setup))


def _settings(running):
    from apps.intelligence.knowledge import trades
    from apps.intelligence.models import Suggestion

    rows = Suggestion.objects.filter(status="PROPOSED", kind="PARAMETER", is_hypothesis=False, instance_id__in=[i.pk for i in running])
    for suggestion in rows.select_related("review").order_by("-pk")[:5]:
        count = len(trades.search(instance_id=suggestion.instance_id))
        if count >= MIN_TRADES_FOR_SETTING:
            episode = suggestion.review.episode_id
            yield dict(kind="SETTING", strategy_key=suggestion.strategy_key, instance_id=suggestion.instance_id,
                       title=f"A setting of {suggestion.instance_name[:100]} looks wrong", why=suggestion.rationale[:600],
                       risk=suggestion.risk_of_change[:400] or "A change that helped past trades may not help the next ones.",
                       evidence={"trades": count, "suggestion_id": suggestion.pk, "source": "Trade reviews"},
                       link=f"/intelligence/episodes/{episode}/report" if episode else "/intelligence/learning")


def candidates(now=None):
    """All ideas that hold today, most important first."""
    from apps.intelligence.models import MarketDay
    from apps.strategies.models import StrategyInstance

    day = (now or timezone.now()).astimezone(IST).date()
    running = list(StrategyInstance.objects.filter(enabled=True).select_related("definition", "instrument").order_by("pk"))
    out = list(_decay(running))
    latest = MarketDay.objects.filter(underlying=UNDERLYING, day__lt=day, day__gte=day - timedelta(days=7)).order_by("-day").first()
    if latest is not None:
        fits = table()
        out += [*_review(running, latest.market_type, fits), *_create(running, latest.market_type, fits)]
    return out + list(_settings(running))


def make_daily(now=None):
    """Store today's ideas, at most two. The same idea is not repeated within a week."""
    from apps.intelligence.models import StrategyIdea

    from .forecasts import is_trading_day

    now = now or timezone.now()
    day = now.astimezone(IST).date()
    if not is_trading_day(day):
        return {"skipped": "not a trading day"}
    room, made = MAX_IDEAS - StrategyIdea.objects.filter(day=day).count(), 0
    for idea in candidates(now) if room > 0 else []:
        if made >= room:
            break
        if StrategyIdea.objects.filter(kind=idea["kind"], strategy_key=idea["strategy_key"], instance_id=idea.get("instance_id"),
                                       day__gt=day - timedelta(days=REPEAT_AFTER_DAYS)).exists():
            continue
        StrategyIdea.objects.create(key=f"{day}:{idea['kind']}:{idea['strategy_key']}:{idea.get('instance_id') or 0}", day=day, **idea)
        made += 1
    return {"made": made}


# ---- scoreboard: would the idea have worked? ----------------------------------------------------------------------------
SCORE_AFTER_DAYS = 28


def _setup_of(idea):
    from apps.intelligence.models import StudySetup
    from apps.strategies.models import StrategyInstance

    from .forecasts import setup_for

    if idea.evidence.get("setup_id"):
        return StudySetup.objects.filter(pk=idea.evidence["setup_id"]).first()
    instance = StrategyInstance.objects.select_related("definition", "instrument").filter(pk=idea.instance_id).first() if idea.instance_id else None
    return setup_for(instance)[0] if instance else None


def score_due(now=None):
    """Four weeks after an idea, look at what the replays of that strategy type did in those weeks. A CREATE idea worked if
    they made money; a REVIEW idea (it does not suit this market) was right if they did not. Other kinds are not scored by
    code. Results are per unit after charges; the replays are not real trades and the idea says so."""
    from apps.intelligence.models import StrategyIdea

    today = (now or timezone.now()).astimezone(IST).date()
    scored = 0
    for idea in StrategyIdea.objects.filter(kind__in=("CREATE", "REVIEW"), day__lte=today - timedelta(days=SCORE_AFTER_DAYS), outcome={}).order_by("pk")[:50]:
        setup = _setup_of(idea)
        if setup is None:
            outcome = {"checked_on": today.isoformat(), "worked": None, "why": "No replays of this strategy type"}
        else:
            rows = list(setup.trades.filter(opened_day__gt=idea.day, opened_day__lte=idea.day + timedelta(days=SCORE_AFTER_DAYS)).values_list("net_pnl", "units"))
            net = sum(float(n) / u for n, u in rows if u)
            worked = None if not rows else (net > 0 if idea.kind == "CREATE" else net <= 0)
            outcome = {"checked_on": today.isoformat(), "replayed_trades": len(rows), "net_per_unit": round(net, 2), "worked": worked,
                       "why": "No replayed trade in those four weeks" if not rows else
                       ("The replays made money in those four weeks" if net > 0 else "The replays did not make money in those four weeks")}
        StrategyIdea.objects.filter(pk=idea.pk).update(outcome=outcome)
        scored += 1
    return {"scored": scored}


def scoreboard():
    """How many ideas there were, what people did with them, and how many would have worked."""
    from collections import Counter

    from apps.intelligence.models import StrategyIdea

    rows = list(StrategyIdea.objects.values("kind", "status", "outcome"))
    scored = [r for r in rows if r["outcome"] and r["outcome"].get("worked") is not None]
    return {"ideas": len(rows), "followed": sum(r["status"] == "FOLLOWED" for r in rows), "dismissed": sum(r["status"] == "DISMISSED" for r in rows),
            "scored": len(scored), "worked": sum(bool(r["outcome"]["worked"]) for r in scored),
            "by_kind": dict(Counter(r["kind"] for r in rows)), "waiting": sum(not r["outcome"] for r in rows if r["kind"] in ("CREATE", "REVIEW")),
            "after_days": SCORE_AFTER_DAYS}
