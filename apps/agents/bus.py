"""Agent-to-agent messages. Sending one stores it and wakes the recipient at once."""
from django.utils import timezone

from . import conf
from .models import AgentMessage

# Who handles what. Agents built in later phases are listed so messages to them are kept for when they arrive.
KNOWN_RECIPIENTS = ("coordinator", "operations", "execution", "risk", "trader", "strategy_manager", "research", "*")


def send(sender, recipient, topic, text="", body=None, priority="NORMAL", correlation_id=""):
    recipient = str(recipient or "").strip().lower()
    if recipient not in KNOWN_RECIPIENTS:
        recipient = "coordinator"
    message = AgentMessage.objects.create(
        sender=sender, recipient=recipient, topic=str(topic)[:48], text=str(text or "")[:500], body=body or {},
        priority="HIGH" if str(priority).upper() == "HIGH" else "NORMAL", correlation_id=str(correlation_id or "")[:190])
    from .supervisor import wake

    names = conf.AGENT_NAMES if recipient == "*" else (recipient,)
    for name in names:
        if name != sender and name in conf.AGENT_NAMES:
            wake(name, f"message from {sender}: {topic}"[:200])
    return message


def inbox(agent, limit=20):
    """Unread direct messages, plus broadcasts newer than the agent's broadcast cursor."""
    from .models import AgentState

    state = AgentState.objects.filter(name=agent).only("memory").first()
    cursor = int((state.memory or {}).get("broadcast_cursor", 0)) if state else 0
    direct = list(AgentMessage.objects.filter(recipient=agent, status=AgentMessage.Status.NEW)
                  .order_by("created_at")[:limit])
    broadcast = list(AgentMessage.objects.filter(recipient="*", pk__gt=cursor).exclude(sender=agent)
                     .order_by("pk")[:limit])
    return sorted(direct + broadcast, key=lambda m: m.pk)[:limit]


def mark_read(agent, messages):
    direct = [m.pk for m in messages if m.recipient != "*"]
    if direct:
        AgentMessage.objects.filter(pk__in=direct, status=AgentMessage.Status.NEW).update(
            status=AgentMessage.Status.READ, read_at=timezone.now())
    broadcasts = [m.pk for m in messages if m.recipient == "*"]
    if broadcasts:
        from .models import AgentState

        state = AgentState.objects.filter(name=agent).first()
        if state is not None:
            memory = dict(state.memory or {})
            memory["broadcast_cursor"] = max(int(memory.get("broadcast_cursor", 0)), max(broadcasts))
            AgentState.objects.filter(pk=state.pk).update(memory=memory)


def as_facts(messages):
    return [{"message_id": m.pk, "from": m.sender, "topic": m.topic, "text": m.text, "priority": m.priority,
             "body": m.body, "sent_at": m.created_at.isoformat()} for m in messages]
