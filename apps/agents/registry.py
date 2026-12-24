"""The agents that exist in this phase of the rollout (conf.AGENT_NAMES lists the same names)."""
from .agents.coordinator import CoordinatorAgent
from .agents.execution import ExecutionAgent
from .agents.operations import OperationsAgent

AGENTS = {cls.name: cls() for cls in (CoordinatorAgent, OperationsAgent, ExecutionAgent)}


def get_agent(name):
    try:
        return AGENTS[name]
    except KeyError:
        raise ValueError(f"Unknown agent '{name}'") from None
