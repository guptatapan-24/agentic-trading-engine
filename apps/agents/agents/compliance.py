"""Compliance agent: the second pair of eyes. It reviews HIGH risk actions other agents want to take in AUTO mode
(rules in code, not the model), watches the agents' own track record and applies a brake when an agent keeps
failing, and flags strategies trading without a risk policy."""
from datetime import timedelta

from django.utils import timezone

from apps.agents import conf
from apps.agents.base import BaseAgent, Situation


class ComplianceAgent(BaseAgent):
    name = "compliance"
    title = "Compliance agent"
    role = """You check that the platform and the agents follow the rules.
- A running paper strategy with no risk policy: decide whether to pause it until a policy is set, or tell the
  coordinator so a person sets one. Prefer telling the coordinator unless the strategy is losing.
Action reviews and the agent brake are handled by fixed rules, not by you."""

    def detect(self, ctx):
        out = []
        out.extend(self._no_policy(ctx))
        out.extend(self._brake(ctx))
        return out

    def from_messages(self, ctx):
        situations = []
        rest = []
        for message in ctx.inbox:
            if message.topic == "review_request" and (message.body or {}).get("action_id"):
                situations.append(Situation(
                    key=f"msg:{message.pk}", kind="review_request", severity="HIGH",
                    title=f"Review action #{message.body['action_id']} from {message.sender}",
                    facts={"action_id": message.body["action_id"], "from": message.sender},
                    from_message=True, handler=_review(message.body["action_id"])))
            else:
                rest.append(message)
        ctx_rest = type(ctx)(now=ctx.now, inbox=rest, mode=ctx.mode, run=ctx.run)
        return situations + super().from_messages(ctx_rest)

    def _no_policy(self, ctx):
        from apps.strategies.models import StrategyInstance

        out = []
        for item in StrategyInstance.objects.filter(enabled=True, risk_policy__isnull=True, execution_mode="PAPER")[:20]:
            out.append(Situation(
                key=f"nopolicy:{item.pk}", kind="no_risk_policy", severity="MEDIUM",
                title=f"{item.name} trades without a risk policy",
                facts={"strategy_instance_id": item.pk, "strategy": item.name, "state": item.state},
                portfolio_id=item.portfolio_id, strategy_instance_id=item.pk))
        return out

    def _brake(self, ctx):
        from apps.agents.models import AgentAction

        limit = conf.threshold(self.name, "failures_before_brake", 3)
        since = ctx.now - timedelta(hours=1)
        out = []
        for agent in conf.AGENT_NAMES:
            failed = AgentAction.objects.filter(agent=agent, status="FAILED", executed_at__gte=since).count()
            if failed >= limit:
                out.append(Situation(
                    key=f"brake:{agent}:{ctx.now.date()}", kind="agent_brake", severity="HIGH",
                    title=f"{agent} had {failed} failed actions in the last hour",
                    facts={"agent": agent, "failed_last_hour": failed, "limit": limit},
                    handler=_brake(agent, failed)))
        return out


def review_action(action_id):
    """Rules for HIGH risk actions in AUTO mode. Returns (approve, note)."""
    from apps.agents.models import AgentAction, AgentSituation

    action = AgentAction.objects.filter(pk=action_id).first()
    if action is None:
        return None, "missing"
    if len((action.reason or "").strip()) < conf.threshold("compliance", "min_reason_chars", 20):
        return False, "the agent gave no usable reason"
    hour = timezone.now() - timedelta(hours=1)
    high_done = AgentAction.objects.filter(risk_level="HIGH", status__in=["EXECUTED", "VERIFIED"], executed_at__gte=hour).count()
    if high_done >= conf.threshold("compliance", "max_high_actions_per_hour", 5):
        return False, f"{high_done} high risk actions already ran in the last hour"
    if action.strategy_instance_id and AgentAction.objects.filter(
            strategy_instance_id=action.strategy_instance_id, status__in=["REVIEW", "APPROVED", "EXECUTING"]).exclude(
            pk=action.pk).exists():
        return False, "another action on the same strategy is still pending"
    if action.tool == "enable_strategy" and AgentSituation.objects.filter(
            strategy_instance_id=action.strategy_instance_id, kind__in=["edge_decay", "max_loss_breach", "no_risk_policy"],
            status__in=["OPEN", "WAITING", "HANDLED"]).exclude(status="CLEARED").exists():
        return False, "the strategy has an open risk or policy finding"
    if action.tool == "place_order":
        orders_today = AgentAction.objects.filter(tool="place_order", status__in=["EXECUTED", "VERIFIED"],
                                                  executed_at__gte=timezone.now().replace(hour=0, minute=0, second=0)).count()
        if orders_today >= conf.threshold("compliance", "max_agent_orders_per_day", 10):
            return False, "the agents' daily order allowance is used up"
    return True, "passed compliance rules"


def _review(action_id):
    def handle(run):
        from apps.agents.actions import DecisionError, decide

        approve, note = review_action(action_id)
        if approve is None:
            return {"action_id": action_id, "decision": "MISSING"}
        try:
            action = decide(action_id, approve, by="compliance", note=note)
            return {"action_id": action_id, "decision": "APPROVED" if approve else "REJECTED", "note": note,
                    "status": action.status}
        except DecisionError as exc:
            return {"action_id": action_id, "decision": "SKIPPED", "note": str(exc)}
    return handle


def _brake(agent, failed):
    def handle(run):
        from apps.agents import bus
        from apps.agents.models import AgentState

        changed = AgentState.objects.filter(name=agent, mode="AUTO").update(mode="PROPOSE")
        if changed:
            bus.send("compliance", "coordinator", "agent_braked", priority="HIGH",
                     text=f"{agent} switched from AUTO to PROPOSE after {failed} failed actions in an hour; "
                          f"a person must switch it back.", body={"agent": agent})
        return {"agent": agent, "switched_to_propose": bool(changed)}
    return handle
