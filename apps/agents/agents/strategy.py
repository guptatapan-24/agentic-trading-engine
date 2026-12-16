"""Strategy agent: decides which strategies should be trading, from what the intelligence layer has learned (edge
monitor, performance with n, lessons, upcoming events), and trades the agent portfolio when one is configured."""
from datetime import timedelta

from apps.agents import conf
from apps.agents.base import BaseAgent, Situation

ZONE_REGION = {"INR": "IN", "USD": "US"}
STOPPED = {"PAUSED", "DISABLED"}
BROKEN = {"ERROR", "BLOCKED"}


class StrategyAgent(BaseAgent):
    name = "strategy"
    title = "Strategy agent"
    role = """You decide which strategies trade. The engine places every strategy order itself; you switch strategies
on and off and, only on a portfolio reserved for agents, you may place your own paper orders.
- Edge decay on a running strategy (the intelligence layer's change-point monitor): check its performance and lessons
  (get_strategy_performance, get_lessons). Pause it only when n is large enough to trust and the decay is clear.
- A paused or disabled strategy whose edge looks good again: you may enable it. Be stricter: enabling starts trading.
- A high-impact scheduled event is near and a strategy holds an open trade: decide whether to pause it before the event
  or leave it; tell the risk agent about the event either way.
- A running strategy in ERROR or BLOCKED: do not enable it again yourself; tell the coordinator.
- Agent portfolio review: look at news, events and lessons; place an order only with a concrete, data-backed reason,
  small size, and never on an instrument a strategy trades. Doing nothing is the normal outcome."""

    def detect(self, ctx):
        out = []
        out.extend(self._edge(ctx))
        out.extend(self._events(ctx))
        out.extend(self._broken(ctx))
        out.extend(self._agent_portfolio_review(ctx))
        return out

    def _edge(self, ctx):
        from apps.intelligence.models import ChangePointState
        from apps.strategies.models import StrategyInstance

        min_n = conf.threshold(self.name, "min_trades_for_edge_decision", 8)
        out = []
        for row in ChangePointState.objects.filter(status__in=["EDGE_DECAY", "EDGE_IMPROVEMENT"], n__gte=min_n):
            instances = StrategyInstance.objects.filter(definition__key=row.strategy_key, execution_mode="PAPER")
            for item in instances.only("pk", "name", "state", "enabled", "portfolio_id"):
                running = item.enabled and item.state not in STOPPED
                if row.status == "EDGE_DECAY" and running:
                    kind, severity = "edge_decay", "HIGH"
                elif row.status == "EDGE_IMPROVEMENT" and not running:
                    kind, severity = "edge_recovered", "MEDIUM"
                else:
                    continue
                out.append(Situation(
                    key=f"{kind}:{item.pk}:{row.metric}:{row.currency}", kind=kind, severity=severity,
                    title=f"{row.status.replace('_', ' ').lower()} on {item.name}",
                    facts={"strategy_instance_id": item.pk, "strategy": item.name, "strategy_key": row.strategy_key,
                           "state": item.state, "enabled": item.enabled,
                           "edge_monitor": {"metric": row.metric, "status": row.status, "n": row.n, "note": row.note,
                                            "change_at": row.change_at.isoformat() if row.change_at else None}},
                    portfolio_id=item.portfolio_id, strategy_instance_id=item.pk))
        return out

    def _events(self, ctx):
        from apps.intelligence.models import ContextItem, TradeEpisode

        hours = conf.threshold(self.name, "event_lookahead_hours", 18)
        events = list(ContextItem.objects.filter(kind__in=["EVENT", "ANNOUNCEMENT"], impact__iexact="high",
                                                 event_time__gte=ctx.now, event_time__lte=ctx.now + timedelta(hours=hours))
                      .order_by("event_time")[:10])
        if not events:
            return []
        out = []
        for episode in TradeEpisode.objects.filter(status="OPEN").only("pk", "instance_id", "instance_name", "currency",
                                                                       "instrument_symbol", "portfolio_id", "asset_family"):
            region = ZONE_REGION.get(episode.currency)
            near = [e for e in events if e.region in {region, "GLOBAL"}]
            if not near:
                continue
            first = near[0]
            out.append(Situation(
                key=f"event:{episode.instance_id}:{first.pk}", kind="event_ahead", severity="MEDIUM",
                title=f"{first.title[:80]} ahead while {episode.instance_name} holds {episode.instrument_symbol}",
                facts={"strategy_instance_id": episode.instance_id, "strategy": episode.instance_name,
                       "symbol": episode.instrument_symbol, "asset_family": episode.asset_family,
                       "events": [{"title": e.title[:150], "event_time": e.event_time.isoformat(), "region": e.region,
                                   "event_type": e.event_type, "impact": e.impact} for e in near[:3]]},
                portfolio_id=episode.portfolio_id, strategy_instance_id=episode.instance_id))
        return out

    def _broken(self, ctx):
        from apps.strategies.models import StrategyInstance

        minutes = conf.threshold(self.name, "broken_minutes", 10)
        out = []
        for item in StrategyInstance.objects.filter(enabled=True, state__in=BROKEN, execution_mode="PAPER",
                                                    updated_at__lte=ctx.now - timedelta(minutes=minutes))[:10]:
            out.append(Situation(
                key=f"broken:{item.pk}:{item.state}", kind="strategy_broken", severity="MEDIUM",
                title=f"{item.name} is {item.state}",
                facts={"strategy_instance_id": item.pk, "strategy": item.name, "state": item.state,
                       "block_reason": (item.block_reason or "")[:300]},
                portfolio_id=item.portfolio_id, strategy_instance_id=item.pk, handler=_tell_coordinator(item)))
        return out

    def _agent_portfolio_review(self, ctx):
        portfolios = sorted(conf.trading_portfolio_ids())
        if not portfolios:
            return []
        minutes = conf.threshold(self.name, "review_every_minutes", 30)
        bucket = int(ctx.now.timestamp() // (minutes * 60))
        return [Situation(
            key=f"review:{pid}:{bucket}", kind="agent_portfolio_review", severity="LOW",
            title=f"Scheduled review of agent portfolio #{pid}",
            facts={"portfolio_id": pid, "note": "look at get_positions, get_news_and_events, get_daily_brief and get_lessons "
                                                 "before deciding; no trade is the normal outcome"},
            portfolio_id=pid) for pid in portfolios]


def _tell_coordinator(item):
    def handle(run):
        from apps.agents import bus

        bus.send("strategy", "coordinator", "strategy_broken",
                 text=f"{item.name} (#{item.pk}) is {item.state}: {(item.block_reason or 'no reason recorded')[:200]}",
                 body={"strategy_instance_id": item.pk, "state": item.state})
        return {"reported_to": "coordinator"}
    return handle
