"""Agent-to-agent messages. Sending one stores it and wakes the recipient at once."""
from django.utils import timezone

from . import conf
from .models import AgentMessage


def send(sender, recipient, topic, text="", body=None, priority="NORMAL", correlation_id=""):
    names = conf.AGENT_NAMES if recipient == "*" else (recipient,)
    message = AgentMessage.objects.create(sender=sender, recipient=recipient, topic=str(topic)[:48],
                                          text=str(text or "")[:500], body=body or {},
                                          priority="HIGH" if str(priority).upper() == "HIGH" else "NORMAL",
                                          correlation_id=str(correlation_id or "")[:190])
    from .supervisor import wake

    for name in names:
        if name != sender and name in conf.AGENT_NAMES:
            wake(name, f"message from {sender}: {topic}"[:200])
    return message


def inbox(agent, limit=20):
    return list(AgentMessage.objects.filter(recipient__in=[agent, "*"], status=AgentMessage.Status.NEW)
                .exclude(sender=agent).order_by("created_at")[:limit])


def mark_read(messages):
    ids = [m.pk for m in messages if m.recipient != "*"]
    if ids:
        AgentMessage.objects.filter(pk__in=ids, status=AgentMessage.Status.NEW).update(
            status=AgentMessage.Status.READ, read_at=timezone.now())


def as_facts(messages):
    return [{"message_id": m.pk, "from": m.sender, "topic": m.topic, "text": m.text, "priority": m.priority,
             "body": m.body, "sent_at": m.created_at.isoformat()} for m in messages]
