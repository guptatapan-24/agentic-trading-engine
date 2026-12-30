"""Coordinator agent: the agents' shared desk. It takes no engine action of its own except pausing a strategy when an
incident calls for it (MEDIUM risk, so it waits for a person unless the Coordinator is in AUTO).

What it handles (phase 1):
- Scheduled jobs on trading days: the pre-open check (`pre_open_check`, 08:45), the close check (`close_check`, 15:35)
  and the daily report (`daily_report`, 16:30). Code builds them; no model call.
- Incidents: HIGH or CRITICAL situations from two or more agents on the same strategy within `incident_window_minutes`,
  counted for the strategy's CURRENT trade only (a finding last seen before the trade's first fill belongs to an
  earlier trade), and not while its option entry is still inside its wait (`entry_window.py`). The model reads them
  and decides one combined response (wait, pause a strategy that holds no option trade, or ask for a flatten).
- Reports from other agents: routine ones (done, escalated to a person, data stalled/resumed) are noted by code;
  the rest (failed actions, repeated rejections, a braked agent) go to the model.
- Approvals waiting longer than `approval_waiting_minutes` are listed for a person.
"""
from collections import Counter, defaultdict
from datetime import timedelta

from django.db.models import Count

from apps.agents import bus, clock, conf
from apps.agents.base import BaseAgent, Situation
from apps.agents.entry import entry_wait, trade_started_at

NOTED_TOPICS = {"action_done", "needs_person", "login_required", "manual_order_stuck", "order_rejected",
                "expiry_position_open", "data_stalled", "data_resumed", "day_plan", "close_check", "research_result",
                "backtest_request", "action_rejected"}


def _noted(run):
    return {"noted": True}


def _job_done(job, today):
    from apps.agents.runtime import recall

    return recall("coordinator", f"job:{job}") == today.isoformat()


def _mark_job(job, today):
    from apps.agents.runtime import remember

    remember("coordinator", f"job:{job}", today.isoformat())


def pre_open_checklist(now):
    from apps.agents.models import AgentState
    from apps.broker_gateway.models import BrokerGatewaySession
    from apps.core.operator_alerts import compute_alerts
    from apps.intelligence.models import MorningInsight

    from config import nse_holidays

    sessions = [{"name": s.display_name, "status": s.status, "logged_in": s.has_valid_kite_token()}
                for s in BrokerGatewaySession.objects.filter(broker="ZERODHA", deleted_at__isnull=True)]
    alerts = compute_alerts(now)
    agents = {s.name: {"mode": s.mode, "status": s.status} for s in AgentState.objects.all()}
    checks = {
        "zerodha_logged_in": bool(sessions) and all(s["logged_in"] for s in sessions),
        "no_critical_alerts": not any(a["severity"] == "CRITICAL" for a in alerts),
        "holiday_list_ok": not nse_holidays.warnings(today=clock.today(now)),
        "morning_insight_ready": MorningInsight.objects.filter(day=clock.today(now)).exists(),
        "agents_healthy": all(v["status"] not in {"ERROR", "BRAKED", "STALLED"} for v in agents.values()),
    }
    return {"checks": checks, "sessions": sessions, "alerts": [a["code"] for a in alerts], "agents": agents}


def close_summary(now):
    from apps.agents.models import AgentAction, AgentSituation
    from apps.oms.models import Order

    working = Order.objects.filter(status__in=["QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "UNKNOWN",
                                               "BROKER_BLOCKED"]).count()
    return {"orders_still_working": working,
            "open_situations": AgentSituation.objects.filter(status__in=["OPEN", "WAITING"]).count(),
            "needs_person": AgentSituation.objects.filter(needs_person=True).exclude(status="CLEARED").count(),
            "approvals_waiting": AgentAction.objects.filter(status="PROPOSED").count()}


def daily_report(now):
    from apps.agents.models import AgentAction, AgentSituation, AgentTaskRun

    start = clock.at_today("00:00", now)
    actions = AgentAction.objects.filter(created_at__gte=start)
    runs = AgentTaskRun.objects.filter(started_at__gte=start)
    by_agent = defaultdict(lambda: {"runs": 0, "runs_with_work": 0, "llm_calls": 0, "actions": Counter()})
    for row in runs.values("agent", "status", "llm_calls"):
        item = by_agent[row["agent"]]
        item["runs"] += 1
        item["runs_with_work"] += row["status"] != "NO_WORK"
        item["llm_calls"] += row["llm_calls"]
    for row in actions.values("agent", "status").annotate(n=Count("id")):
        by_agent[row["agent"]]["actions"][row["status"]] += row["n"]
    outcomes = dict(Counter(actions.values_list("outcome", flat=True)))
    cost = sum(float(c or 0) for c in runs.values_list("cost_usd", flat=True))
    people = list(AgentSituation.objects.filter(needs_person=True).exclude(status="CLEARED")
                  .values_list("title", flat=True)[:20])
    content = {"date": clock.today(now).isoformat(),
               "agents": {k: {**v, "actions": dict(v["actions"])} for k, v in by_agent.items()},
               "outcomes": outcomes, "llm_cost_usd": round(cost, 4), "still_needs_a_person": people}
    lines = [f"Agents report for {content['date']}."]
    for name, item in sorted(content["agents"].items()):
        acted = sum(item["actions"].values())
        lines.append(f"{name}: {item['runs']} runs ({item['runs_with_work']} with work), {acted} actions "
                     f"{item['actions'] if acted else ''}, {item['llm_calls']} model calls.".replace(" {}", ""))
    lines.append(f"Outcomes so far: {outcomes or 'none yet'}. Model cost: ${content['llm_cost_usd']}.")
    if people:
        lines.append("Still needs a person: " + "; ".join(people[:5]) + ("..." if len(people) > 5 else ""))
    return content, "\n".join(lines)


class CoordinatorAgent(BaseAgent):
    name = "coordinator"
    title = "Coordinator agent"
    role = """You coordinate the other agents: operations, execution, risk, strategy_manager, trader and research.
- Several agents found serious problems on the same strategy: read them (get_agent_activity, get_strategy) and decide
  one combined response. Pausing the strategy (pause_strategy) is the only engine action you have, and it stops the
  strategy completely: its exits, stops and remaining entry legs too, leaving any position unmanaged. It is refused
  while the strategy holds an open option trade. For an open trade that should be closed, ask the risk agent to
  propose flatten_strategy (a person approves it). Pause only a strategy with no open trade, when new trades would
  make the problem worse. Otherwise decide to wait.
- An option entry fills leg by leg (hedge legs first, then short legs) and can take two bars of the strategy's
  timeframe. One filled leg during that time is normal, not an uncovered position.
- A report from an agent (a failed action, repeated rejections, a braked agent): decide who should act and message
  them. If only a person can fix it, say so clearly in your summary; it is listed for people on the agents page.
- Never repeat an action another agent already took; check get_agent_activity first."""

    def detect(self, ctx):
        return self._jobs(ctx) + self._incidents(ctx) + self._approvals(ctx)

    def from_messages(self, ctx):
        noted = [m for m in ctx.inbox if m.topic in NOTED_TOPICS]
        rest = [m for m in ctx.inbox if m.topic not in NOTED_TOPICS]
        situations = [Situation(key=f"msg:{m.pk}", kind=f"report:{m.topic}"[:48], severity="LOW",
                                title=f"{m.sender}: {m.text[:200]}", facts={"topic": m.topic}, from_message=True,
                                handler=_noted, target_key=m.correlation_id) for m in noted]
        others = type(ctx)(now=ctx.now, phase=ctx.phase, inbox=rest, mode=ctx.mode, run=ctx.run, state=ctx.state)
        return situations + super().from_messages(others)

    # ---- scheduled jobs ----------------------------------------------------------------------------------------
    def _jobs(self, ctx):
        today = clock.today(ctx.now)
        out = []
        if clock.passed_today(conf.threshold(self.name, "pre_open_check"), ctx.now) and not _job_done("pre_open", today):
            out.append(Situation(key=f"job:pre_open:{today}", kind="pre_open_check", severity="MEDIUM",
                                 title="Pre-open check", facts={"date": today.isoformat()},
                                 handler=self._run_pre_open(today, ctx.now)))
        if clock.passed_today(conf.threshold(self.name, "close_check"), ctx.now) and not _job_done("close", today):
            out.append(Situation(key=f"job:close:{today}", kind="close_check", severity="MEDIUM", title="Close check",
                                 facts={"date": today.isoformat()}, handler=self._run_close(today, ctx.now)))
        if clock.passed_today(conf.threshold(self.name, "daily_report"), ctx.now) and not _job_done("report", today):
            out.append(Situation(key=f"job:report:{today}", kind="daily_report", severity="LOW", title="Daily report",
                                 facts={"date": today.isoformat()}, handler=self._run_report(today, ctx.now)))
        return out

    def _run_pre_open(self, today, now):
        def handle(run):
            data = pre_open_checklist(now)
            failed = [name for name, ok in data["checks"].items() if not ok]
            text = ("Pre-open check: all clear." if not failed else
                    "Pre-open check: needs attention: " + ", ".join(failed) + ".")
            bus.send("coordinator", "*", "day_plan", text=text, body=data)
            _mark_job("pre_open", today)
            return {"failed_checks": failed}
        return handle

    def _run_close(self, today, now):
        def handle(run):
            data = close_summary(now)
            bus.send("coordinator", "*", "close_check", text=f"Close check: {data}"[:500], body=data)
            _mark_job("close", today)
            return data
        return handle

    def _run_report(self, today, now):
        def handle(run):
            from apps.agents.models import AgentDailyReport

            content, text = daily_report(now)
            AgentDailyReport.objects.update_or_create(report_date=today, defaults={"content": content, "text": text})
            _mark_job("report", today)
            return {"report_date": today.isoformat()}
        return handle

    # ---- incidents and approvals -------------------------------------------------------------------------------
    def _incidents(self, ctx):
        from apps.agents.models import AgentSituation

        window = conf.threshold(self.name, "incident_window_minutes")
        rows = (AgentSituation.objects.filter(severity__in=["HIGH", "CRITICAL"], strategy_instance_id__isnull=False,
                                              last_seen__gte=ctx.now - timedelta(minutes=window))
                .exclude(status="CLEARED").exclude(agent=self.name))
        grouped = defaultdict(list)
        for row in rows:
            grouped[row.strategy_instance_id].append(row)
        out = []
        for instance_id, items in grouped.items():
            if entry_wait(instance_id, ctx.now) is not None:
                continue  # an option entry being built: one leg filled is normal for up to two bars
            started = trade_started_at(instance_id)
            if started is not None:
                items = [r for r in items if r.last_seen >= started]  # 30 Dec: trade 41's alerts paused trade 43
            agents = sorted({r.agent for r in items})
            if len(agents) < 2:
                continue
            since = started.isoformat() if started is not None else None
            findings = [{"agent": r.agent, "kind": r.kind, "severity": r.severity, "title": r.title}
                        for r in sorted(items, key=lambda r: r.key)]
            out.append(Situation(
                key=f"incident:{instance_id}:{clock.today(ctx.now)}", kind="incident", severity="HIGH",
                title=f"{len(items)} findings from {', '.join(agents)} on strategy #{instance_id}",
                facts={"strategy_instance_id": instance_id, "current_trade_since": since, "findings": findings},
                # Looked at again when the set of findings changes, not when a finding's title (a live number) does.
                decision_facts={"findings": sorted({(f["agent"], f["kind"], f["severity"]) for f in findings}),
                                 "current_trade_since": since},
                strategy_instance_id=instance_id, portfolio_id=items[0].portfolio_id,
                target_key=f"strategy:{instance_id}"))
        return out

    def _approvals(self, ctx):
        from apps.agents.models import AgentAction

        minutes = conf.threshold(self.name, "approval_waiting_minutes")
        rows = list(AgentAction.objects.filter(status="PROPOSED", created_at__lte=ctx.now - timedelta(minutes=minutes))
                    .values_list("pk", "agent", "tool", "target_label")[:20])
        if not rows:
            return []
        return [Situation(key="approvals_waiting", kind="approvals_waiting", severity="MEDIUM",
                          title=f"{len(rows)} agent action(s) waiting for approval for over {minutes} min",
                          facts={"actions": [{"id": pk, "agent": a, "tool": t, "target": label}
                                             for pk, a, t, label in rows]},
                          needs_person=True, use_ai=False)]

