"""Tool registry. A tool is either READ (returns data, no side effect) or ACTION (changes the platform through the
engine's own endpoints, behind the guardrails in `apps.agents.guard`)."""
from dataclasses import dataclass, field


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    kind: str                      # READ | ACTION | MESSAGE
    handler: object                # READ: fn(**args) -> dict ; ACTION: see actions.ActionSpec
    risk_level: str = "LOW"        # ACTION only: LOW | MEDIUM | HIGH | CRITICAL
    agents: tuple = field(default_factory=tuple)  # empty = every agent

    def schema(self):
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}


REGISTRY = {}


def register(tool):
    REGISTRY[tool.name] = tool
    return tool


def tools_for(agent):
    from . import actions, messages, read  # noqa: F401  (import registers the tools)

    return [tool for tool in REGISTRY.values() if not tool.agents or agent in tool.agents]


def get(name):
    from . import actions, messages, read  # noqa: F401

    return REGISTRY.get(name)


def obj(properties=None, required=None):
    return {"type": "object", "properties": properties or {}, "required": required or [], "additionalProperties": False}
