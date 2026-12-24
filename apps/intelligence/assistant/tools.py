"""The Assistant's lookups. Every one is read-only, returns small labelled facts with a time, and takes only checked
arguments: an argument that is not valid is dropped, never passed on. Nothing here can place, change or stop anything.

The AI chooses lookups by name; code runs them. A lookup that fails becomes "missing" in the answer, never an error.
"""
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from django.utils import timezone

from apps.intelligence.services.evidence import sanitize_text

from . import facts

MODES = {"paper": "PAPER", "live": "LIVE"}
RESULTS = {"win": "WIN", "loss": "LOSS"}
MAX_DAYS_BACK = 800


@dataclass
class Tool:
    name: str
    status: str            # shown while it runs: "Checking your positions"
    about: str             # one line for the planner
    args: dict = field(default_factory=dict)  # name -> what it means
    deep: bool = False     # the answer needs analysis: use the stronger model
    card: str = ""         # how the chat window draws it


# ---- argument checks ----------------------------------------------------------------------------------------------------
def _instance(value):
    from apps.strategies.models import StrategyInstance

    try:
        pk = int(value)
    except (TypeError, ValueError):
        return None
    return StrategyInstance.objects.select_related("definition", "instrument", "portfolio__account").filter(pk=pk).first()


def _day(value, now):
    """An IST calendar date from "2026-12-17", "today" or "yesterday"; None when missing, unreadable or out of range."""
    text = str(value or "").strip().lower()
    today = facts.today(now)
    if text in ("today", ""):
        return today if text else None
    if text == "yesterday":
        return today - timedelta(days=1)
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        return None
    return day if today - timedelta(days=MAX_DAYS_BACK) <= day <= today + timedelta(days=30) else None


def _int(value, low, high, default):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _key(value):
    text = re.sub(r"[^A-Z0-9_]", "", str(value or "").upper())
    return text[:64] or None


# ---- the lookups --------------------------------------------------------------------------------------------------------
def _strategies(args, now):
    instance = _instance(args.get("strategy"))
    return [facts.strategies(now, instance.pk if instance else None)]


def _positions(args, now):
    instance = _instance(args.get("strategy"))
    return [facts.positions(now, instance.pk if instance else None)]


def _trades(args, now):
    instance = _instance(args.get("strategy"))
    filters = {"instance_id": instance.pk if instance else None, "strategy_key": None if instance else _key(args.get("strategy_type")),
               "mode": MODES.get(str(args.get("mode") or "").lower()), "result": RESULTS.get(str(args.get("result") or "").lower()),
               "closed_from": _day(args.get("from"), now), "closed_to": _day(args.get("to"), now)}
    out = facts.results(_int(args.get("limit"), 1, 20, 10), **{k: v for k, v in filters.items() if v})
    out["data"]["filters"] = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in filters.items() if v}
    return [out]


def _trade(args, now):
    from apps.intelligence.knowledge import trades

    from .facts import fact

    try:
        found = trades.full(int(args.get("trade")))
    except (TypeError, ValueError):
        found = None
    if found is None:
        return []
    keep = {k: v for k, v in found.items() if k not in ("story",)}
    story = found.get("story") or {}
    keep["story"] = {k: story.get(k) for k in ("verdict", "headline", "reasons", "what_happened", "outcome") if story.get(k)}
    return [fact(f"Trade {found.get('trade', args.get('trade'))}", keep, source="Trade record and review",
                 link=f"/intelligence/episodes/{int(args.get('trade'))}/report", as_of=now)]


def _breakdown(args, now):
    """One trade in numbers, or every open trade of a strategy (its newest finished trade when none is open)."""
    from apps.intelligence.models import TradeEpisode

    from . import breakdown

    rows = TradeEpisode.objects.prefetch_related("legs")
    try:
        trade = int(args.get("trade")) if args.get("trade") not in (None, "") else None
    except (TypeError, ValueError):
        trade = None
    if trade:
        picked = list(rows.filter(pk=trade)[:1])
    else:
        instance = _instance(args.get("strategy"))
        if instance is None:
            return []
        picked = list(rows.filter(instance_id=instance.pk, status="OPEN").order_by("-opened_at")[:3]) or \
            list(rows.filter(instance_id=instance.pk).exclude(status="OPEN").order_by("-closed_at")[:1])
    return [breakdown.of_episode(episode, now) for episode in picked]


def _orders(args, now):
    return [facts.orders(_day(args.get("day"), now), now)]


def _why_no_trade(args, now):
    from apps.intelligence.services import why_no_trade

    day, instance = _day(args.get("day"), now), _instance(args.get("strategy"))
    return [why_no_trade.explain(instance, day, now)] if instance else why_no_trade.for_day(day, now)


def _market(args, now):
    return [facts.market(now)]


def _market_range(args, now):
    from apps.intelligence.prediction import forecasts

    from .facts import fact

    horizon = _int(args.get("days"), 1, 20, forecasts.DAILY_HORIZON)
    horizon = min(forecasts.HORIZONS, key=lambda h: abs(h - horizon))
    out = {**forecasts.for_market(horizon), "track_record": forecasts.track_record(target="MARKET")}
    return [fact(f"NIFTY over the next {horizon} trading days", out, source="Our market history: past moves, not a prediction",
                 link="/intelligence/insights", as_of=now)]


def _forecast(args, now):
    from apps.intelligence.prediction import forecasts

    from .facts import fact

    horizon = _int(args.get("days"), 1, 20, forecasts.DAILY_HORIZON)
    horizon = min(forecasts.HORIZONS, key=lambda h: abs(h - horizon))
    instance = _instance(args.get("strategy"))
    if instance is not None:
        picked = [instance]
    else:
        from apps.strategies.models import StrategyInstance

        picked = list(StrategyInstance.objects.select_related("definition", "instrument").filter(enabled=True).order_by("pk")[:6])
    out = []
    for item in picked:
        data = forecasts.for_instance(item, horizon)
        data["track_record"] = forecasts.track_record(instance_id=item.pk)
        out.append(fact(f"{item.name}: next {horizon} trading days", data,
                        source="Replays of the past and our real trades, after charges", link=f"/strategies/{item.pk}", as_of=now))
    return out


def _fit(args, now):
    from apps.intelligence.services.market_day import PLAIN
    from apps.intelligence.services.morning import fits

    from .facts import fact

    key = _key(args.get("strategy_type"))
    market = facts.market(now)["data"]
    rows = [{"strategy_type": k, "timeframe": tf, "market": PLAIN.get(m, m), "verdict": v["verdict"].replace("_", " ").lower(),
             "trades": v["trades"], "weeks": v["weeks"], "win_rate": facts.number(v.get("win_rate"), 3)}
            for (k, tf, m), v in sorted(fits().items()) if not key or k == key]
    today_type = market.get("type_code")
    sure = [r for r in rows if r["verdict"] != "not sure"]
    return [fact("Which strategy suits which market", {
        "market_now": market.get("type"), "groups_with_replays": len(rows), "groups_with_a_clear_answer": len(sure), "clear": sure[:20],
        "for_market_now": [r for r in rows if r["market"] == PLAIN.get(today_type, today_type)][:12],
        "note": ("Based on replays of the past, grouped by strategy type, timeframe and kind of market. A group needs at least 15 "
                 "replayed trades over 8 different weeks and a result that is not luck before it says suits or does not suit; "
                 "'not sure' means the evidence is not strong enough yet. Say it in these plain words, never 'cells'.")},
        source="Nightly replays", link="/intelligence/insights", as_of=now)]


def _ideas(args, now):
    from apps.intelligence.models import StrategyIdea

    from .facts import fact

    rows = StrategyIdea.objects.order_by("-day", "pk")[:6]
    return [fact("Ideas", {"ideas": [{"id": i.pk, "day": i.day.isoformat(), "kind": i.kind.lower(), "title": i.title, "why": i.why, "risk": i.risk,
                                      "status": i.status.lower(), "link": i.link} for i in rows]},
                 source="Strategy ideas", link="/intelligence/insights", as_of=now)]


def _performance(args, now):
    instance = _instance(args.get("strategy"))
    return [facts.performance(str(args.get("mode") or "").lower() if str(args.get("mode") or "").lower() in MODES else None,
                              instance.pk if instance else None)]


def _backtests(args, now):
    instance = _instance(args.get("strategy"))
    return [facts.backtests(instance.pk if instance else None, None if instance else _key(args.get("strategy_type")))]


def _backtest(args, now):
    try:
        found = facts.backtest(int(args.get("run")))
    except (TypeError, ValueError):
        found = None
    return [found] if found else []


def _prepare_backtest(args, now):
    """A link that opens the strategy's Backtest tab with the dates filled in. The person presses Run; nothing starts here."""
    from .facts import fact

    instance = _instance(args.get("strategy"))
    if instance is None:
        return []
    start, end = _day(args.get("from"), now), _day(args.get("to"), now) or facts.today(now)
    if start is None or start >= end:
        start = end - timedelta(days=90)
    link = f"/strategies/{instance.pk}?tab=backtest&from={start.isoformat()}&to={end.isoformat()}"
    return [fact("Backtest ready to run", {"strategy": instance.name, "strategy_id": instance.pk, "from": start.isoformat(),
                                           "to": end.isoformat(), "link": link,
                                           "note": "Opens the Backtest tab with these dates. Press Run there; days without stored prices are skipped."},
                 source="Backtest tab", link=link, as_of=now)]


def _events(args, now):
    return [facts.events(now, _day(args.get("day"), now))]


def _events_ahead(args, now):
    return [facts.week_events(now, _int(args.get("days"), 1, 14, 7))]


def _learning(args, now):
    from apps.intelligence.prediction.learning import overview

    from .facts import fact

    data = overview()
    keep = {k: data[k] for k in ("unlocked", "conditions", "method", "track_record", "market_record", "exams", "replays")}
    return [fact("The learning engine", keep, source="Learning engine", link="/intelligence/insights", as_of=now)]


def _agents(args, now):
    """What each agent is doing: mode, last run, brake, what waits for a person. Read-only, like every lookup here."""
    from apps.agents.models import AgentAction, AgentSituation, AgentState
    from apps.agents.registry import AGENTS

    from .facts import fact

    states = {s.name: s for s in AgentState.objects.all()}
    name = str(args.get("agent") or "").lower()
    rows = []
    for key, agent in AGENTS.items():
        if name and key != name:
            continue
        state = states.get(key)
        rows.append({"agent": key, "title": agent.title, "mode": state.mode if state else "OFF",
                     "last_run": state.last_run_at.isoformat() if state and state.last_run_at else None,
                     "status": state.status if state else "IDLE", "last_error": state.last_error[:200] if state else "",
                     "brake": bool(state and state.status == "BRAKED"),
                     "waiting_for_approval": AgentAction.objects.filter(agent=key, status="PROPOSED").count(),
                     "open_problems": AgentSituation.objects.filter(agent=key, status="OPEN").count()})
    recent = [{"agent": a.agent, "tool": a.tool, "status": a.status, "target": a.target_label, "reason": a.reason[:200],
               "outcome": a.outcome, "at": a.created_at.isoformat()}
              for a in AgentAction.objects.filter(**({"agent": name} if name else {})).order_by("-created_at")[:8]]
    return [fact("Agents", {"agents": rows, "recent_actions": recent}, source="Agents", link="/agents", as_of=now)]


def _agent_approvals(args, now):
    from apps.agents.models import AgentAction

    from .facts import fact

    rows = [{"id": a.pk, "agent": a.agent, "tool": a.tool, "risk": a.risk_level, "target": a.target_label,
             "reason": a.reason[:300], "proposed_at": a.created_at.isoformat(),
             "expires_at": a.expires_at.isoformat() if a.expires_at else None}
            for a in AgentAction.objects.filter(status="PROPOSED").order_by("created_at")[:10]]
    return [fact("Agent actions waiting for you", {"pending": rows, "note": "Approve or reject on each card or on the Agents page; "
                                                   "the Assistant itself never approves anything."},
                 source="Agents", link="/agents", as_of=now)]


TOOLS = {t.name: t for t in (
    Tool("broker", "Checking the broker connection", "Is Zerodha or IBKR connected; is today's Zerodha login done", card="status"),
    Tool("system", "Checking the system", "Can the system trade now; which parts have a problem", card="status"),
    Tool("data_status", "Checking the option data", "Did last night's option data arrive", card="status"),
    Tool("strategies", "Looking at your strategies", "Our strategies: on or off, state, problems, settings", {"strategy": "strategy id (optional)"},
         card="strategies"),
    Tool("positions", "Checking open trades", "Open trades now: result, risk used, days to expiry, legs", {"strategy": "strategy id (optional)"},
         card="positions"),
    Tool("trades", "Searching finished trades", "Finished trades: totals over all that match and the newest ones",
         {"strategy": "strategy id", "strategy_type": "strategy type key", "mode": "paper or live", "result": "win or loss",
          "from": "closed on or after, YYYY-MM-DD", "to": "closed on or before, YYYY-MM-DD", "limit": "1-20"}, card="trades"),
    Tool("trade_breakdown", "Working out the trade in numbers",
         "A trade worked out in full: each leg bought or sold, entry price, price now or exit price, result per leg, charges, "
         "result after charges, credit, most it can make and lose, break-evens, where the index is against the strikes, and "
         "the result at expiry at several index levels. Use it for why a trade or strategy made or lost money and what to expect.",
         {"trade": "trade number (optional)", "strategy": "strategy id: its open trades, or its newest finished one"}, card="breakdown"),
    Tool("trade", "Reading the trade", "One trade in full: legs, story, review, lessons", {"trade": "trade number"}, deep=True, card="trade"),
    Tool("orders", "Checking orders", "Orders of one day by status, with reasons for refusals", {"day": "YYYY-MM-DD, today or yesterday"},
         card="orders"),
    Tool("why_no_trade", "Following each step", "Why a strategy did or did not trade on a day, step by step",
         {"strategy": "strategy id (optional: all that are on)", "day": "YYYY-MM-DD, today or yesterday"}, card="path"),
    Tool("market", "Reading the market", "The last market day: type, volatility, change against the day before", card="market"),
    Tool("market_range", "Working out the market range", "Where NIFTY may be after some trading days, from its own past moves",
         {"days": "1, 5, 10 or 20"}, deep=True, card="range"),
    Tool("forecast", "Working out the range", "What a strategy may make over the next trading days, as a range after charges",
         {"strategy": "strategy id (optional: all that are on)", "days": "1, 5, 10 or 20"}, deep=True, card="range"),
    Tool("strategy_fit", "Comparing strategy types", "Which strategy type did well in which kind of market",
         {"strategy_type": "strategy type key (optional)"}, deep=True, card="fit"),
    Tool("ideas", "Looking at today's ideas", "The newest strategy ideas with why and risks", card="ideas"),
    Tool("performance", "Reading the scorecard", "Performance figures and the comparison with NIFTY",
         {"strategy": "strategy id (optional)", "mode": "paper or live (optional)"}, deep=True, card="performance"),
    Tool("backtests", "Looking for saved backtests", "Saved backtests with their results",
         {"strategy": "strategy id", "strategy_type": "strategy type key"}, card="backtests"),
    Tool("backtest", "Reading the backtest", "One backtest in detail, to explain its result", {"run": "backtest run number"},
         deep=True, card="backtest"),
    Tool("prepare_backtest", "Preparing the Backtest tab", "A link to the strategy's Backtest tab with dates filled in; the person presses Run",
         {"strategy": "strategy id", "from": "YYYY-MM-DD", "to": "YYYY-MM-DD"}, card="prepare"),
    Tool("events", "Checking the news and events", "Events, headlines and announcements of one day", {"day": "YYYY-MM-DD (optional)"},
         card="events"),
    Tool("events_ahead", "Checking the calendar", "Important events of the coming days", {"days": "1-14"}, card="events"),
    Tool("changes", "Looking at what changed", "What changed since the last trading day: trades, settings, switches, market, ideas, lessons, broker",
         card="changes"),
    Tool("learning", "Checking the learning engine", "Progress of the learning engine, its exams and our forecast record", card="learning"),
    Tool("agents", "Checking the agents", "The automation agents (coordinator, operations, execution, risk, strategy_manager, trader, "
         "research): mode, last run, brake, what each did lately and what waits for approval", {"agent": "agent name (optional)"},
         card="agents"),
    Tool("agent_approvals", "Looking for agent actions to approve", "Actions the agents proposed that wait for a person to approve or reject",
         card="approvals"),
)}

RUNNERS = {
    "broker": lambda a, now: [facts.broker(now)], "system": lambda a, now: [facts.system(now)],
    "data_status": lambda a, now: [facts.data_status(now)], "strategies": _strategies, "positions": _positions, "trades": _trades,
    "trade": _trade, "trade_breakdown": _breakdown, "orders": _orders, "why_no_trade": _why_no_trade, "market": _market, "market_range": _market_range,
    "forecast": _forecast, "strategy_fit": _fit, "ideas": _ideas, "performance": _performance, "backtests": _backtests,
    "backtest": _backtest, "prepare_backtest": _prepare_backtest, "events": _events, "events_ahead": _events_ahead, "learning": _learning,
    "changes": lambda a, now: [facts.changes(now)], "agents": _agents, "agent_approvals": _agent_approvals,
}
PREDICTION_TOOLS = {"market_range", "forecast", "strategy_fit", "ideas", "learning"}


def available():
    """The lookups that may run now: forecasts only when they are switched on."""
    from apps.intelligence import conf

    return {k: t for k, t in TOOLS.items() if k not in PREDICTION_TOOLS or conf.predictions_enabled()}


def clean_args(name, args):
    """Only the arguments this lookup knows, as short plain values."""
    known = TOOLS[name].args
    return {k: sanitize_text(v, 40) for k, v in (args or {}).items() if k in known and isinstance(v, (str, int, float)) and not isinstance(v, bool)}


def run(name, args, now=None):
    """(facts, problem or None). Never raises."""
    import logging

    now = now or timezone.now()
    if name not in available():
        return [], "not available"
    try:
        return [f for f in RUNNERS[name](clean_args(name, args), now) if f], None
    except Exception:  # one failing lookup must not stop the answer (R2)
        logging.getLogger(__name__).exception("assistant lookup %s failed", name)
        return [], "could not be read"


def catalogue():
    """The list the planner sees: name, what it gives, its arguments."""
    return "\n".join(f"- {t.name}: {t.about}" + (f" Arguments: {', '.join(f'{k} ({v})' for k, v in t.args.items())}." if t.args else "")
                     for t in available().values())
