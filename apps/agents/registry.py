"""Every agent of the design (conf.AGENT_NAMES lists the same names)."""
from .agents.coordinator import CoordinatorAgent
from .agents.execution import ExecutionAgent
from .agents.operations import OperationsAgent
from .agents.research import ResearchAgent
from .agents.risk import RiskAgent
from .agents.strategy_manager import StrategyManagerAgent
from .agents.trader import TraderAgent

AGENTS = {cls.name: cls() for cls in (CoordinatorAgent, OperationsAgent, ExecutionAgent, RiskAgent,
                                      StrategyManagerAgent, TraderAgent, ResearchAgent)}


def get_agent(name):
    try:
        return AGENTS[name]
    except KeyError:
        raise ValueError(f"Unknown agent '{name}'") from None
