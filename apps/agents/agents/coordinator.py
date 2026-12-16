"""Coordinator agent: the agents' shared desk. It reads every report other agents send, groups findings on the same
strategy into one incident, makes the combined decision, keeps the other agents informed (the daily brief at the
start of the day) and wakes agents that are idle while work waits for them."""
from collections import defaultdict
from datetime import timedelta

from apps.agents import conf
from apps.agents.base import BaseAgent, Situation

ROUTINE_TOPICS = {"action_done"}


class CoordinatorAgent(BaseAgent):
    name = "coordinator"
    title = "Coordinator agent"
    role = """You coordinate the other agents (execution, risk, strategy, rebalance, compliance).
- Several agents found problems on the same strategy: read them, decide one combined response (often pausing the
  strategy, or cancelling its stuck orders), and tell the agents involved what you decided.
- A report from an agent (failed action, broken strategy, stuck manual order, braked agent): decide who should act and
  message them; if only a person can fix it, say so clearly in your summary.
- Never repeat an action another agent already took (get_agent_activity)."""

    def detect(self, ctx):
        out = []
        out.extend(self._incidents(ctx))
        out.extend(self._brief(ctx))
        return out

    def from_messages(self, ctx):
        routine = [m for m in ctx.inbox if m.topic in ROUTINE_TOPICS]
        others = [m for m in ctx.inbox if m.topic not in ROUTINE_TOPICS]
        situations = []
        if routine:
            ids = ",".join(str(m.pk) for m in routine)
            situations.append(Situation(
                key=f"msg:{routine[-1].pk}", kind="routine_reports", severity="LOW",
                title=f"{len(routine)} routine reports", facts={"messages": ids}, from_message=True,
                handler=lambda run, routine=routine: {"noted": len(routine)}))
            # every routine message is consumed by this one situation
            for message in routine[:-1]:
                situations.append(Situation(key=f"msg:{message.pk}", kind="routine_report", severity="LOW",
                                            title="routine", facts={}, from_message=True,
                                            handler=lambda run: {"noted": 1}))
        ctx_rest = type(ctx)(now=ctx.now, inbox=others, mode=ctx.mode, run=ctx.run)
        return situations + super().from_messages(ctx_rest)

    def _incidents(self, ctx):
        from apps.agents.models import AgentSituation

        window = conf.threshold(self.name, "incident_window_minutes", 15)
        rows = AgentSituation.objects.filter(status__in=["OPEN", "WAITING", "HANDLED"], severity__in=["HIGH", "CRITICAL"],
                                             strategy_instance_id__isnull=False,
                                             last_seen__gte=ctx.now - timedelta(minutes=window)).exclude(agent=self.name)
        grouped = defaultdict(list)
        for row in rows:
            grouped[row.strategy_instance_id].append(row)
        out = []
        for instance_id, items in grouped.items():
            agents = sorted({r.agent for r in items})
            if len(agents) < 2:
                continue
            out.append(Situation(
                key=f"incident:{instance_id}:{ctx.now.date()}", kind="incident", severity="HIGH",
                title=f"{len(items)} findings from {', '.join(agents)} on strategy #{instance_id}",
                facts={"strategy_instance_id": instance_id,
                       "findings": [{"agent": r.agent, "kind": r.kind, "severity": r.severity, "title": r.title,
                                     "status": r.status} for r in sorted(items, key=lambda r: r.key)]},
                strategy_instance_id=instance_id, portfolio_id=items[0].portfolio_id))
        return out

    def _brief(self, ctx):
        from apps.intelligence.models import DailyBrief

        out = []
        for brief in DailyBrief.objects.filter(brief_date=ctx.now.date()):
            out.append(Situation(
                key=f"brief:{brief.zone}:{brief.brief_date}", kind="daily_brief", severity="LOW",
                title=f"Daily brief for {brief.zone}", facts={"zone": brief.zone, "hash": brief.content_hash[:12]},
                handler=_share_brief(brief)))
        return out


def _share_brief(brief):
    def handle(run):
        from apps.agents import bus

        content = brief.content or {}
        events = content.get("events") or content.get("scheduled_events") or []
        bus.send("coordinator", "*", "daily_brief", text=f"Daily brief for {brief.zone} {brief.brief_date} is ready "
                 f"({len(events)} scheduled events). Use get_daily_brief for details.",
                 body={"zone": brief.zone, "date": brief.brief_date.isoformat()})
        return {"shared": brief.zone}
    return handle
