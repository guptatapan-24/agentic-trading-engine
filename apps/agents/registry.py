"""The six agents. Dropped as redundant with the intelligence layer: a separate Market agent (the layer's live
monitor, outside-context feed and daily brief already watch prices and news; agents read them through tools) and a
separate Incidents agent (folded into the Coordinator, which now also decides)."""
from .agents.compliance import ComplianceAgent
from .agents.coordinator import CoordinatorAgent
from .agents.execution import ExecutionAgent
from .agents.rebalance import RebalanceAgent
from .agents.risk import RiskAgent
from .agents.strategy import StrategyAgent

AGENTS = {cls.name: cls() for cls in (ExecutionAgent, RiskAgent, StrategyAgent, RebalanceAgent, ComplianceAgent,
                                       CoordinatorAgent)}


def get_agent(name):
    try:
        return AGENTS[name]
    except KeyError:
        raise ValueError(f"Unknown agent '{name}'") from None
