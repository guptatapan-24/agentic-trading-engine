"""Tool registry. A tool is READ (returns data, no side effect), ACTION (changes the platform through the engine's
own endpoints, behind the guard in `apps.agents.guard`) or MESSAGE (talk to another agent, or finish the turn)."""
from dataclasses import dataclass, field


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    kind: str                      # READ | ACTION | MESSAGE
    handler: object                # READ: fn(**args) -> dict ; ACTION: an actions.ActionSpec
    risk_level: str = "LOW"        # ACTION only: LOW | MEDIUM | HIGH | CRITICAL
    agents: tuple = field(default_factory=tuple)  # empty = every agent

    def schema(self):
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}


REGISTRY = {}


def register(tool):
    REGISTRY[tool.name] = tool
    return tool


def _load():
    from . import actions, messages, read, read_more, research_tools, strategy_tools, trading  # noqa: F401  (registers)


def tools_for(agent):
    _load()
    return [tool for tool in REGISTRY.values() if not tool.agents or agent in tool.agents]


def get(name):
    _load()
    return REGISTRY.get(name)


def obj(properties=None, required=None):
    return {"type": "object", "properties": properties or {}, "required": required or [], "additionalProperties": False}
