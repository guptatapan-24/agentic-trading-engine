"""Builds the cards of the knowledge base from their sources. No AI: every word and number comes from code or a reviewed
guide. Storing is idempotent: an unchanged card is not written, a card whose source is gone is archived, none is deleted.
"""
import hashlib
import json
from datetime import timedelta

from django.utils import timezone

from apps.intelligence.models import KnowledgeCard, Lesson, MarketDay, MistakeFinding, TradeEpisode
from apps.intelligence.services.evidence import sanitize_text
from apps.intelligence.services.plain import fmt_money, fmt_signed_money

from . import sources, trades

LIVE_LESSONS = ("HYPOTHESIS", "SUPPORTED", "ESTABLISHED")
FEW_TRADES = 20  # the Scorecard's own minimum before a trade measure counts


def estimate_tokens(text):
    return len(text) // 4 + 1


def _hash(card):
    fields = {k: card[k] for k in ("shelf", "title", "aliases", "summary", "body", "link", "source")}
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def store(cards, *, shelf, now=None, gone_reason="Its source no longer exists"):
    """Upsert `cards` as the complete content of `shelf`. Returns {"written", "archived", "actions"}."""
    now, existing = now or timezone.now(), {c.key: c for c in KnowledgeCard.objects.filter(shelf=shelf)}
    written, actions, seen = 0, [], set()
    for card in cards:
        seen.add(card["key"])
        digest, row = _hash(card), existing.get(card["key"])
        if row and row.status == "ACTIVE" and row.content_hash == digest:
            continue
        values = dict(card, as_of=card.get("as_of") or now, content_hash=digest, status="ACTIVE", archived_reason="", archived_at=None,
                      size_tokens=estimate_tokens(card["summary"] + card["body"]))
        KnowledgeCard.objects.update_or_create(key=values.pop("key"), defaults=values)
        written += 1
        if row is None or row.status == "ARCHIVED":
            actions.append({"action": "ADDED" if row is None else "RESTORED", "key": card["key"], "reason": ""})
    for key, row in existing.items():
        if key not in seen and row.status == "ACTIVE" and not row.keep:
            archive(row, gone_reason, now)
            actions.append({"action": "ARCHIVED", "key": key, "reason": gone_reason})
    return {"written": written, "archived": sum(a["action"] == "ARCHIVED" for a in actions), "actions": actions}


def archive(card, reason, now=None):
    KnowledgeCard.objects.filter(pk=card.pk).update(status="ARCHIVED", archived_reason=reason[:300], archived_at=now or timezone.now())


# ---- strategy cards -------------------------------------------------------------------------------------------------
def _count(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def _track_record(rows):
    out = []
    for r in rows:
        where = f"{r['mode'].title()}, {r['currency']}"
        if r["trades"]:
            text = (f"{where}: {_count(r['trades'], 'finished trade')}, {r['wins']} won ({r['win_rate_pct']:.0f}%). "
                    f"Net result {fmt_signed_money(r['net'], r['currency'])} after {fmt_money(r['charges'], r['currency'])} charges. "
                    f"Average {fmt_signed_money(r['average'], r['currency'])}, best {fmt_signed_money(r['best'], r['currency'])}, "
                    f"worst {fmt_signed_money(r['worst'], r['currency'])}.")
            if r["trades"] < FEW_TRADES:
                text += " Too few trades to judge the strategy."
        else:
            text = f"{where}: no finished trade with a reliable record."
        if r["left_out"]:
            text += f" Left out because of record problems: {_count(r['left_out'], 'trade')}."
        if r["estimated"]:
            text += f" {_count(r['estimated'], 'result')} estimated at expiry."
        out.append(text)
    return out


def _by_market(episodes, problems):
    from apps.intelligence.services.market_day import PLAIN

    types, groups = trades.market_types(episodes), {}
    for e in episodes:
        if e.pk in types and not trades.is_serious(problems.get(e.pk)):
            wins, n = groups.get((e.execution_mode, types[e.pk]), (0, 0))
            groups[(e.execution_mode, types[e.pk])] = (wins + (e.net_pnl > 0), n + 1)
    return [f"{PLAIN[kind]} ({mode.lower()}): {wins} of {n} won" for (mode, kind), (wins, n) in
            sorted(groups.items(), key=lambda item: -item[1][1])]


def _backtest(strategy_key):
    from apps.backtest.models import BacktestRun

    run = (BacktestRun.objects.filter(strategy_key=strategy_key, status=BacktestRun.DONE, kind=BacktestRun.KIND_MANUAL).order_by("-pk")
           .only("instance_name", "date_from", "date_to", "summary").first())
    s = run.summary if run else None
    if not s or not s.get("trades"):
        return None
    text = (f"Latest backtest, {run.date_from:%d %b %Y} to {run.date_to:%d %b %Y}: {_count(s['trades'], 'trade')}, "
            f"{s['win_rate']:.0f}% won, net {fmt_signed_money(s['net_pnl'])} after {fmt_money(s['charges'])} charges, "
            f"largest fall {fmt_money(s['max_drawdown'])}. Backtest results are not real trades.")
    return text


def _scorecard(instance_ids):
    from apps.scorecard.models import ScResult

    out = []
    for instance_id in sorted(instance_ids):
        result = (ScResult.objects.filter(instance_key=f"legacy:{instance_id}", run__status__in=["COMPLETED", "SUPERSEDED"])
                  .select_related("run").order_by("-run__as_of", "-run__started_at").first())
        cagr = (result.measures or {}).get("cagr") if result else None
        if cagr:
            value = f"{cagr['value'] * 100:+.1f}%" if cagr.get("value") is not None and not str(cagr.get("status", "")).startswith("Insufficient") else "not shown"
            out.append(f"{sanitize_text(result.name, 80)} ({result.mode.lower()}), {result.run.as_of:%d %b %Y}: yearly return {value} ({cagr.get('status')})")
    return out


def _setting_line(instance):
    p, parts = instance.parameters or {}, []
    for name, label in (("lots", "lots"), ("rps_entry_floor", "entry score floor"), ("rps_iv_score_threshold", "IV score limit"),
                        ("rps_tqs_threshold", "quality limit"), ("entry_min_dte", "min days to expiry"), ("entry_max_dte", "max days to expiry"),
                        ("fast_window", "fast average"), ("slow_window", "slow average")):
        if p.get(name) is not None:
            parts.append(f"{label} {sanitize_text(p[name], 20)}")
    # On/off and the current state are live facts: they are looked up when asked, never written on a card.
    return (f"{sanitize_text(instance.name, 80)} (number {instance.pk}): {instance.execution_mode.lower()}, {sanitize_text(instance.timeframe, 12)} bars"
            + (". Settings: " + ", ".join(parts) if parts else ""))


def strategy_cards():
    from apps.strategies.models import StrategyDefinition, StrategyInstance

    names = {d["key"]: d for d in StrategyDefinition.objects.values("key", "name", "description")}
    instances = {}
    for instance in StrategyInstance.objects.select_related("definition").order_by("pk"):
        instances.setdefault(instance.definition.key, []).append(instance)
    keys = set(instances) | set(TradeEpisode.objects.order_by().values_list("strategy_key", flat=True).distinct())
    cards = []
    for key in sorted(keys):
        name = names.get(key, {}).get("name") or key.replace("_", " ").title()
        episodes = trades.search(strategy_key=key)
        problems = trades.problems_of(episodes)
        record = _track_record(trades.totals(episodes, problems))
        mine = instances.get(key, [])
        summary = (f"{name}: {'1 strategy' if len(mine) == 1 else str(len(mine)) + ' strategies'} set up. "
                   + (" ".join(record) if record else "No finished trades yet."))
        parts = [sanitize_text(names.get(key, {}).get("description", ""), 300)]
        if mine:
            parts.append("Strategies of this type:\n" + "\n".join("- " + _setting_line(i) for i in mine[:10]))
        market = _by_market(episodes, problems)
        if market:
            parts.append("By market type on entry:\n" + "\n".join("- " + line for line in market))
        backtest = _backtest(key)
        if backtest:
            parts.append(backtest)
        scores = _scorecard({i.pk for i in mine})
        if scores:
            parts.append("Scorecard:\n" + "\n".join("- " + line for line in scores[:10]))
        reasons = {}
        for e in episodes:
            reason = (e.exit_subtype or e.exit_reason or "UNKNOWN").replace("_", " ").lower()
            reasons[reason] = reasons.get(reason, 0) + 1
        if reasons:
            parts.append("How trades ended: " + ", ".join(f"{k} {n}" for k, n in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:6]) + ".")
        mistakes = {}
        for rule, episode_id in (MistakeFinding.objects.filter(review__strategy_key=key, source="RULE", review__episode__isnull=False)
                                 .exclude(rule_id="").values_list("rule_id", "review__episode_id").distinct()):
            mistakes[rule] = mistakes.get(rule, 0) + 1
        if mistakes:
            parts.append("Most frequent review findings: " + ", ".join(
                f"{rule.replace('_', ' ').lower()} ({_count(n, 'trade')})" for rule, n in sorted(mistakes.items(), key=lambda kv: (-kv[1], kv[0]))[:5]) + ".")
        cards.append({"key": f"strategy-{key.lower()}", "shelf": "STRATEGY", "title": f"{name}: our results", "source": "Trades and settings",
                      "aliases": [name, key.replace("_", " ").lower(), *[sanitize_text(i.name, 80) for i in mine[:10]]],
                      "summary": summary, "body": "\n\n".join(p for p in parts if p),
                      "link": f"/strategies/{mine[0].pk}" if len(mine) == 1 else "/strategies"})
    return cards


# ---- market memory --------------------------------------------------------------------------------------------------
def market_cards():
    """One card for now and one per month. The days themselves stay in intel_market_day, in full."""
    from apps.intelligence.services.market_day import PLAIN, UNDERLYING, describe

    days = list(MarketDay.objects.filter(underlying=UNDERLYING).order_by("day"))
    if not days:
        return []
    last, n, cards, months = days[-1], days[-1].numbers, [], {}
    labels = (("return_20_days_pct", "Move over 20 days", "%"), ("trend_strength_adx", "Trend strength (above 25 is strong)", ""),
              ("actual_volatility_pct", "Actual volatility", "%"), ("implied_volatility_pct", "Implied volatility", "%"),
              ("iv_rank", "IV rank", ""), ("iv_percentile", "IV percentile", ""), ("expected_move_one_day_pct", "Expected move in one day", "%"))
    cards.append({"key": "market-now", "shelf": "MARKET", "title": "The market now", "link": "", "source": "Nightly market history",
                  "aliases": ["market today", "nifty today", "current market", "market condition", "how is the market", "market picture"],
                  "summary": describe(last) + " This is the last completed day, not a live price.",
                  "body": "\n".join([f"- {label}: {n[k]}{unit}" for k, label, unit in labels if k in n]
                                    + [f"- Events that day: {'; '.join(last.events)}"] * bool(last.events)
                                    + ["- Last ten days: " + ", ".join(f"{d.day:%d %b} {PLAIN[d.market_type].lower()}" for d in days[-10:])]),
                  "as_of": last.built_at})
    for day in days:
        months.setdefault((day.day.year, day.day.month), []).append(day)
    previous = None
    for (year, month), rows in months.items():
        first = previous.close if previous else rows[0].open
        kinds = {}
        for row in rows:
            kinds[row.market_type] = kinds.get(row.market_type, 0) + 1
        label = f"{rows[0].day:%B %Y}"
        worst, best = (f(rows, key=lambda r: r.change_pct or 0) for f in (min, max))
        cards.append({"key": f"market-{year}-{month:02d}", "shelf": "MARKET", "title": f"The market in {label}", "link": "",
                      "source": "Nightly market history", "aliases": [label, f"nifty in {label}", f"{rows[0].day:%b %Y}"],
                      "summary": (f"In {label} NIFTY moved {(rows[-1].close / first - 1) * 100:+.1f}%, from {first:,.0f} to {rows[-1].close:,.0f}, "
                                  f"over {len(rows)} trading days. Most days were: {PLAIN[max(kinds, key=kinds.get)].lower()}."),
                      "body": ("Days by type: " + ", ".join(f"{PLAIN[k].lower()} {v}" for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]))
                               + f".\nBest day {best.day:%d %b} ({best.change_pct or 0:+.2f}%), worst day {worst.day:%d %b} ({worst.change_pct or 0:+.2f}%)."),
                      "as_of": max(r.built_at for r in rows)})
        previous = rows[-1]
    return cards


# ---- lessons --------------------------------------------------------------------------------------------------------
def lesson_cards():
    from apps.intelligence.services.plain import lesson_plain

    cards = []
    for lesson in Lesson.objects.filter(status__in=LIVE_LESSONS).order_by("pk"):
        plain = lesson_plain(lesson)
        strategy = lesson.strategy_key.replace("_", " ").title()
        cards.append({"key": f"lesson-{lesson.pk}", "shelf": "LESSON", "title": sanitize_text(plain["plain_title"], 160),
                      "aliases": [f"{strategy} lesson"], "link": "/intelligence/learning", "source": f"Learning system, {strategy}",
                      "summary": sanitize_text(f"{plain['confidence_label']}. {plain['plain_title']} {plain['plain_summary']}", 600),
                      "body": f"About: {strategy}. Status: {lesson.status.lower()}."})
    return cards


def _taught_cards():
    from apps.intelligence.services.teach import cards

    return cards()


SHELVES = {
    "SYSTEM": (lambda: sources.system_cards() + sources.glossary_cards(), "It is no longer part of the guide"),
    "PAGE": (sources.page_cards, "The page is no longer in the guide"),
    "STRATEGY": (strategy_cards, "The strategy was removed and has no trades"),
    "MARKET": (market_cards, "No market history for it"),
    "LESSON": (lambda: lesson_cards() + _taught_cards(), "The lesson was refuted or retired"),
}


def refresh_shelf(shelf, now=None):
    build, reason = SHELVES[shelf]
    return store(build(), shelf=shelf, now=now, gone_reason=reason)


def strategies_changed_since(moment):
    """Cheap check before rebuilding the strategy cards: a trade finished or someone changed a strategy's settings."""
    from apps.strategies.models import StrategyVersion

    moment -= timedelta(minutes=1)
    return (TradeEpisode.objects.exclude(status="OPEN").filter(updated_at__gt=moment).exists()
            or StrategyVersion.objects.filter(created_at__gt=moment).exists())
