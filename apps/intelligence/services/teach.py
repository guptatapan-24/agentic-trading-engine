"""Teach: anyone can tell the Assistant a house rule, an idea to test, or a background fact. It first shows what it
understood; nothing is saved until the person presses Confirm. Saved items carry the author's name and the date for people
to see; the name never goes into an AI prompt (R8).

Where taught items appear: house rules before a strategy is created, changed or switched on (the advisory) and in the
morning insight; all of them in the knowledge base, so the Assistant finds them (as our own notes, never as proof).
"""
import re

from django.utils import timezone

from apps.intelligence.services.evidence import sanitize_text

RULE_WORDS = re.compile(r"\b(always|never|don'?t|do not|must|mustn'?t|only|avoid|no trading|stop|should not|shouldn'?t|not allowed)\b", re.I)
IDEA_WORDS = re.compile(r"\b(i think|i believe|maybe|might|test whether|try|probably|guess|seems?|my feeling|could be|hypothesis)\b", re.I)
# Things we record for every trade: an idea that names one of them can be checked against trades by the lesson statistics.
MEASURABLE = re.compile(r"\b(rsi|iv|implied volatility|vix|tqs|rps|expiry|event|rbi|fed|budget|news|gap|trend|range|volatile|volatility|"
                        r"profit|loss|stop|lots?|delta|premium|credit|time of day|morning|afternoon|monday|tuesday|wednesday|thursday|friday)\b", re.I)
KIND_WORDS = {"HOUSE_RULE": "House rule", "IDEA": "Idea to test", "FACT": "Background fact"}
MAX_TEXT = 500


def clean(text):
    return re.sub(r"\s+", " ", sanitize_text(text, MAX_TEXT)).strip()


def _strategy(text):
    """The strategy the sentence is about: one of ours by name, or a strategy type by its name. None when unclear."""
    from apps.strategies.models import StrategyDefinition, StrategyInstance

    lower = text.lower()
    for instance in StrategyInstance.objects.select_related("definition").order_by("-enabled", "pk")[:100]:
        if instance.name and instance.name.lower() in lower:
            return {"instance_id": instance.pk, "strategy_key": instance.definition.key, "name": sanitize_text(instance.name, 80)}
    for definition in StrategyDefinition.objects.order_by("pk"):
        names = {definition.name.lower(), definition.key.replace("_", " ").lower()}
        if any(name and name in lower for name in names):
            return {"instance_id": None, "strategy_key": definition.key, "name": definition.name}
    return None


def understand(text):
    """What the system understood, before anything is saved."""
    text = clean(text)
    if len(text) < 8:
        raise ValueError("Write a full sentence, at least a few words")
    kind = "HOUSE_RULE" if RULE_WORDS.search(text) else "IDEA" if IDEA_WORDS.search(text) else "FACT"
    strategy = _strategy(text)
    testable = bool(MEASURABLE.search(text))
    return {"text": text, "kind": kind, "kind_label": KIND_WORDS[kind], "strategy": strategy, "testable": testable,
            "kinds": [{"kind": k, "label": v} for k, v in KIND_WORDS.items()],
            "explain": {"HOUSE_RULE": "It will be shown as a reminder before a strategy is switched on or changed, and in the morning insight.",
                        "IDEA": ("We can check it against past and future trades." if testable else
                                 "It names nothing we record for every trade, so it can be kept as a note but not checked by the numbers."),
                        "FACT": "It will be used as background when the Assistant answers."}[kind]}


def save(text, kind, *, strategy_key="", instance_id=None, author="UNKNOWN"):
    from apps.intelligence.models import OperatorRule

    text = clean(text)
    if len(text) < 8:
        raise ValueError("Write a full sentence, at least a few words")
    if kind not in OperatorRule.KINDS:
        raise ValueError("Choose house rule, idea to test or background fact")
    rule = OperatorRule.objects.create(kind=kind, text=text, strategy_key=sanitize_text(strategy_key, 64), instance_id=instance_id,
                                       author=sanitize_text(author, 150) or "UNKNOWN")
    refresh_cards()
    return rule


def retire(rule, reason=""):
    rule.status, rule.retired_at, rule.retired_reason = "RETIRED", timezone.now(), sanitize_text(reason, 300)
    rule.save(update_fields=["status", "retired_at", "retired_reason", "updated_at"])
    refresh_cards()


def edit(rule, text):
    text = clean(text)
    if len(text) < 8:
        raise ValueError("Write a full sentence, at least a few words")
    rule.text = text
    rule.save(update_fields=["text", "updated_at"])
    refresh_cards()


def refresh_cards():
    """Taught items reach the knowledge base at once. A failure here never undoes the save."""
    import logging

    try:
        from apps.intelligence.knowledge.builder import refresh_shelf

        refresh_shelf("LESSON")
    except Exception:
        logging.getLogger(__name__).exception("teach: knowledge refresh failed")


def payload(rule):
    return {"id": rule.pk, "kind": rule.kind, "kind_label": KIND_WORDS.get(rule.kind, rule.kind), "text": rule.text, "strategy_key": rule.strategy_key,
            "instance_id": rule.instance_id, "author": rule.author, "status": rule.status, "created_at": rule.created_at,
            "updated_at": rule.updated_at, "retired_at": rule.retired_at, "retired_reason": rule.retired_reason}


def house_rules(strategy_key=None, instance_id=None, everything=False):
    """Active house rules that apply: the ones for everything, plus the ones for this strategy type or strategy (all of them
    with `everything`, as the morning insight shows them)."""
    from django.db.models import Q

    from apps.intelligence.models import OperatorRule

    rows = OperatorRule.objects.filter(status="ACTIVE", kind="HOUSE_RULE")
    scope = Q(strategy_key="", instance_id__isnull=True)
    if strategy_key:
        scope |= Q(strategy_key=strategy_key, instance_id__isnull=True)
    if instance_id:
        scope |= Q(instance_id=instance_id)
    return list((rows if everything else rows.filter(scope)).order_by("pk").values_list("text", flat=True)[:10])


def cards():
    """Knowledge cards for the taught items. No author name: cards reach AI prompts."""
    from apps.intelligence.models import OperatorRule

    out = []
    for rule in OperatorRule.objects.filter(status="ACTIVE").order_by("pk"):
        label = KIND_WORDS.get(rule.kind, rule.kind)
        about = rule.strategy_key.replace("_", " ").title() if rule.strategy_key else "everything"
        out.append({"key": f"taught-{rule.pk}", "shelf": "LESSON", "title": f"{label}: {rule.text[:140]}",
                    "aliases": ["house rule", "our rules"] if rule.kind == "HOUSE_RULE" else ["our notes"],
                    "link": "/intelligence/learning", "source": f"Taught by a person on {rule.created_at:%d %b %Y}",
                    "summary": f"{label} (about {about}), our own note, not evidence: {rule.text}",
                    "body": "An idea stays an idea until the trade statistics support it." if rule.kind == "IDEA" else ""})
    return out
