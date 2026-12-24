"""Agent-to-agent messaging tools."""
from apps.agents.bus import KNOWN_RECIPIENTS

from . import Tool, obj, register

register(Tool(
    "send_message",
    "Tell another agent something it should act on or know (it is woken at once). Use 'coordinator' for anything only "
    "a person can fix, and '*' for every agent.",
    obj({"to": {"type": "string", "enum": list(KNOWN_RECIPIENTS)}, "topic": {"type": "string"},
         "text": {"type": "string", "description": "short and factual; cite the numbers you used"},
         "priority": {"type": "string", "enum": ["NORMAL", "HIGH"]}}, ["to", "topic", "text"]),
    "MESSAGE", None))

register(Tool(
    "finish",
    "End your turn: summarise what you decided and why. Call it when nothing more should be done.",
    obj({"summary": {"type": "string"}}, ["summary"]), "MESSAGE", None))
