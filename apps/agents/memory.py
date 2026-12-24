"""The memory block that goes into a prompt.

The model remembers nothing between runs. Before each decision, code reads the rows that matter for this situation
and writes a short block, inside a fixed token budget (AGENTS_MEMORY_TOKENS, about 4,000), in priority order:

1. this agent's past decisions on the same target: one line each, newest first, with the measured outcome; the
   last two or three in full;
2. other agents' recent actions on the same target;
3. messages about the same target or incident;
4. lessons from the intelligence layer that apply to the strategy;
5. knowledge cards (house rules, strategy cards) that match the situation;
6. a one-line summary of anything older that did not fit.

Exact rows and measured outcomes, not a model's rewrite of them: in POC 3 a structured log of what was tried and what
happened stopped repeated mistakes; extracted "memories" (Mem0) did not.
"""
import json
import logging
from collections import Counter

from django.db.models import Q

from . import conf
from .clock import local
from .models import AgentAction, AgentMessage

logger = logging.getLogger(__name__)

FULL_ROWS = 3
LINE_ROWS = 12
OTHERS_ROWS = 5
MESSAGE_ROWS = 5


def _tokens(value):
    return len(json.dumps(value, default=str)) // 4


def _when(value):
    return local(value).strftime("%d %b %H:%M") if value else "-"


def _line(action):
    reason = (action.reason or "").replace("\n", " ")
    reason = reason[:90] + ("..." if len(reason) > 90 else "")
    outcome = action.outcome
    numbers = {k: v for k, v in (action.outcome_detail or {}).items() if k != "relabelled"}
    tail = f" {json.dumps(numbers, default=str)[:120]}" if numbers else ""
    return f"{_when(action.created_at)}  {action.tool} on {action.target_label[:60]} ({reason}) -> {action.status}" \
           f"{(' / ' + action.blocked_reason[:60]) if action.blocked_reason else ''}  [{outcome}]{tail}"


def _full(action):
    return {"at": _when(action.created_at), "tool": action.tool, "target": action.target_label, "reason": action.reason,
            "status": action.status, "blocked_reason": action.blocked_reason, "decided_by": action.decided_by,
            "decision_note": action.decision_note, "engine_result": action.result, "verification": action.verification,
            "outcome": action.outcome, "outcome_detail": action.outcome_detail}


def _same_target(situation):
    query = Q(situation_key=situation.key[:190])
    if situation.target_key:
        query |= Q(target_key=situation.target_key[:190])
    if situation.strategy_instance_id:
        query |= Q(strategy_instance_id=situation.strategy_instance_id)
    return query


def _lessons(situation):
    if not situation.strategy_instance_id:
        return []
    try:
        from apps.intelligence.models import Lesson
        from apps.intelligence.services.learning import applicable_lessons
        from apps.strategies.models import StrategyInstance

        key = (StrategyInstance.objects.filter(pk=situation.strategy_instance_id)
               .values_list("definition__key", flat=True).first())
        if not key:
            return []
        metrics = (situation.facts or {}).get("metrics")
        if isinstance(metrics, dict) and metrics:
            rows = applicable_lessons(key, metrics, limit=5)
        else:
            rows = list(Lesson.objects.filter(strategy_key=key, status__in=["ESTABLISHED", "SUPPORTED"])
                        .order_by("-support_n")[:3])
        return [{"lesson": l.statement, "status": l.status, "support": l.support_n, "contradict": l.contradict_n}
                for l in rows]
    except Exception:
        logger.warning("agents: lessons lookup failed", exc_info=True)
        return []


def _cards(situation):
    try:
        from apps.intelligence.knowledge.search import find

        hits = find(situation.title, limit=3, shelves={"SYSTEM", "STRATEGY"})
        return [{"card": card.title, "summary": card.summary[:400], "as_of": card.as_of.date().isoformat()}
                for card, _score in hits]
    except Exception:
        logger.warning("agents: knowledge search failed", exc_info=True)
        return []


def build(agent, situation, *, exclude_run=None):
    """Returns the memory dict for the prompt. Never raises: a broken lookup leaves that part empty."""
    budget = conf.memory_token_budget()
    mine = AgentAction.objects.filter(_same_target(situation), agent=agent)
    if exclude_run is not None:
        mine = mine.exclude(run=exclude_run)
    mine = list(mine.order_by("-created_at")[:FULL_ROWS + LINE_ROWS + 50])
    others = list(AgentAction.objects.filter(_same_target(situation)).exclude(agent=agent)
                  .order_by("-created_at")[:OTHERS_ROWS])
    corr = [k for k in {situation.target_key, situation.key} if k]
    messages = list(AgentMessage.objects.filter(correlation_id__in=corr).order_by("-created_at")[:MESSAGE_ROWS])

    block = {}
    if mine:
        block["your_last_decisions_in_full"] = [_full(a) for a in mine[:FULL_ROWS]]
        block["your_earlier_decisions"] = [_line(a) for a in mine[FULL_ROWS:FULL_ROWS + LINE_ROWS]]
        older = mine[FULL_ROWS + LINE_ROWS:]
        if older:
            counts = Counter(a.outcome for a in older)
            block["older_summary"] = f"{len(older)} earlier decisions on this target: " + ", ".join(
                f"{n} {label.lower()}" for label, n in counts.most_common())
    else:
        block["your_earlier_decisions"] = ["none: you have not acted on this target before"]
    if others:
        block["other_agents_on_this_target"] = [f"{a.agent}: {_line(a)}" for a in others]
    if messages:
        block["messages_about_this"] = [f"{_when(m.created_at)} {m.sender}->{m.recipient} {m.topic}: {m.text}"
                                        for m in messages]
    # Lower-priority parts are added only while the budget allows.
    for name, loader in (("lessons", _lessons), ("knowledge_cards", _cards)):
        if _tokens(block) >= budget:
            break
        rows = loader(situation)
        if rows:
            block[name] = rows
    while _tokens(block) > budget and block.get("your_earlier_decisions") and len(block["your_earlier_decisions"]) > 1:
        block["your_earlier_decisions"] = block["your_earlier_decisions"][:-1]
    for name in ("knowledge_cards", "lessons", "messages_about_this", "other_agents_on_this_target"):
        if _tokens(block) <= budget:
            break
        block.pop(name, None)
    return block


def history(*, strategy_instance_id=None, target_key=None, agent=None, limit=20):
    """Plain history for the API and, later, the Assistant ("why did Risk flatten #12?")."""
    query = AgentAction.objects.all()
    if strategy_instance_id:
        query = query.filter(strategy_instance_id=strategy_instance_id)
    if target_key:
        query = query.filter(target_key=target_key)
    if agent:
        query = query.filter(agent=agent)
    rows = list(query.order_by("-created_at")[:limit])
    return {"decisions": [{"agent": a.agent, **_full(a)} for a in rows],
            "outcomes": dict(Counter(a.outcome for a in rows))}
