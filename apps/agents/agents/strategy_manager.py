"""Strategy Manager: closes the learning loop. The intelligence layer already says what should change (edge decay,
parameter suggestions); this agent turns that into changes through the same paths a person uses.

What it handles (phase 3):
- Edge decay: the edge monitor raised EDGE_DECAY on a strategy type's net returns with at least `edge_min_trades`
  closed trades. Each enabled instance of that type is paused by playbook (MEDIUM: open positions stay and keep their
  exits; no new entries).
- Edge back: a strategy this agent paused whose edge monitor is STABLE or improving again: enabling it is proposed
  (HIGH: a person approves, because enabling starts new trading).
- Parameter suggestions (confidence >= `suggestion_min_confidence`): sent to Research to backtest in-sample and
  out-of-sample. When Research reports PASSED, applying it is proposed (HIGH). The suggestion service itself refuses
  unless the strategy is disabled and flat, and never switches it on.
- Anything else another agent sends it (a pause request from Risk, a question from the Coordinator): the model.
It runs every 5 min in the session and pre-open, less often otherwise.
"""
from apps.agents import bus, conf
from apps.agents.base import BaseAgent, Situation
from apps.agents.entry import holds_open_option_trade

ROUTINE = {"research_result"}


def _send_to_research(suggestion, overrides):
    def handle(run):
        from apps.agents.runtime import remember

        bus.send("strategy_manager", "research", "backtest_request",
                 text=f"Please backtest suggestion #{suggestion.pk} on {suggestion.instance_name}: "
                      f"{suggestion.parameter_key} {suggestion.current_value} -> {suggestion.proposed_value}.",
                 body={"suggestion_id": suggestion.pk, "strategy_instance_id": suggestion.instance_id,
                       "parameter_overrides": overrides}, correlation_id=f"strategy:{suggestion.instance_id}")
        remember("strategy_manager", f"sent:{suggestion.pk}", True)
        return {"sent_to": "research", "suggestion_id": suggestion.pk}
    return handle


def _noted(run):
    return {"noted": True}


class StrategyManagerAgent(BaseAgent):
    name = "strategy_manager"
    title = "Strategy Manager"
    role = """You run the set of strategies. Edge decay, edge return and backtested suggestions are handled by code;
you are asked about messages from other agents (a pause request from Risk, a question from the Coordinator) and
anything unusual. Read get_strategy_performance before deciding. Pausing (pause_strategy) stops new entries and keeps
open positions; enabling (enable_strategy) and applying a suggestion (apply_suggestion) start new trading, so they
always go to a person: propose them only with a clear, data-backed reason (n, the edge monitor, the backtest)."""

    def detect(self, ctx):
        return self._edge_decay() + self._edge_back() + self._suggestions()

    def from_messages(self, ctx):
        routine = [m for m in ctx.inbox if m.topic in ROUTINE]
        rest = [m for m in ctx.inbox if m.topic not in ROUTINE]
        out = [self._research_result(m) for m in routine]
        others = type(ctx)(now=ctx.now, phase=ctx.phase, inbox=rest, mode=ctx.mode, run=ctx.run, state=ctx.state)
        return out + super().from_messages(others)

    # ---- edge monitor --------------------------------------------------------------------------------------------
    def _decayed(self):
        from apps.intelligence.models import ChangePointState

        return list(ChangePointState.objects.filter(status="EDGE_DECAY", metric="RETURN",
                                                    n__gte=conf.threshold(self.name, "edge_min_trades")))

    def _edge_decay(self):
        from apps.strategies.models import StrategyInstance

        out = []
        for cp in self._decayed():
            instances = StrategyInstance.objects.filter(definition__key=cp.strategy_key, enabled=True) \
                .exclude(state__in=["PAUSED", "DISABLED", "KILLED"])
            for item in instances:
                if holds_open_option_trade(item.pk):
                    continue  # pausing would stop the open trade's exits; looked at again once it is flat
                since = cp.change_at.date().isoformat() if cp.change_at else "unknown"
                why = (f"edge monitor: EDGE_DECAY on {cp.strategy_key} net returns, n={cp.n}, CUSUM {cp.statistic:.1f} "
                       f"vs threshold {cp.threshold:.1f}, change since about {since}") if cp.statistic is not None \
                    and cp.threshold is not None else f"edge monitor: EDGE_DECAY on {cp.strategy_key}, n={cp.n}"
                out.append(Situation(
                    key=f"decay:{item.pk}:{since}", kind="edge_decay", severity="HIGH",
                    title=f"Edge decay on {item.name} ({cp.strategy_key}, n={cp.n})",
                    facts={"strategy_key": cp.strategy_key, "n": cp.n, "since": since},
                    portfolio_id=item.portfolio_id, strategy_instance_id=item.pk, target_key=f"strategy:{item.pk}",
                    playbook=[("pause_strategy", {"strategy_instance_id": item.pk}, why)]))
        return out

    def _edge_back(self):
        from apps.agents.models import AgentAction
        from apps.intelligence.models import ChangePointState
        from apps.strategies.models import StrategyInstance

        paused = {}
        for row in AgentAction.objects.filter(agent=self.name, tool__in=["pause_strategy", "enable_strategy"],
                                              status__in=["EXECUTED", "VERIFIED"]).order_by("created_at") \
                .values("strategy_instance_id", "tool"):
            paused[row["strategy_instance_id"]] = row["tool"] == "pause_strategy"
        ids = [iid for iid, is_paused in paused.items() if is_paused]
        out = []
        for item in StrategyInstance.objects.select_related("definition").filter(pk__in=ids, enabled=False):
            cp = ChangePointState.objects.filter(strategy_key=item.definition.key, metric="RETURN").first()
            if cp is None or cp.status not in {"STABLE", "EDGE_IMPROVEMENT"}:
                continue
            out.append(Situation(
                key=f"back:{item.pk}:{cp.status}", kind="edge_back", severity="MEDIUM",
                title=f"Edge monitor is {cp.status} again for {item.name}, which I paused",
                facts={"strategy_key": item.definition.key, "status": cp.status, "n": cp.n},
                portfolio_id=item.portfolio_id, strategy_instance_id=item.pk, target_key=f"strategy:{item.pk}",
                playbook=[("enable_strategy", {"strategy_instance_id": item.pk},
                           f"paused by me for edge decay; the edge monitor is now {cp.status} (n={cp.n})")]))
        return out

    # ---- suggestions ---------------------------------------------------------------------------------------------
    def _suggestions(self):
        from apps.agents.runtime import recall
        from apps.intelligence.models import Suggestion

        floor = conf.threshold(self.name, "suggestion_min_confidence")
        out = []
        for item in Suggestion.objects.filter(status="PROPOSED", kind="PARAMETER", confidence__gte=floor) \
                .exclude(parameter_key="").order_by("-created_at")[:10]:
            if recall(self.name, f"sent:{item.pk}"):
                continue
            out.append(Situation(
                key=f"sugg:{item.pk}", kind="suggestion_to_test", severity="LOW",
                title=f"Suggestion #{item.pk} for {item.instance_name}: {item.parameter_key} "
                      f"{item.current_value} -> {item.proposed_value}"[:200],
                facts={"suggestion_id": item.pk}, strategy_instance_id=item.instance_id,
                target_key=f"strategy:{item.instance_id}",
                handler=_send_to_research(item, {item.parameter_key: item.proposed_value})))
        return out

    def _research_result(self, message):
        body = message.body or {}
        sid, verdict = body.get("suggestion_id"), body.get("verdict")
        base = dict(key=f"msg:{message.pk}", kind="research_result", from_message=True,
                    title=f"Research: suggestion #{sid} {verdict}", facts={"result": body},
                    strategy_instance_id=body.get("strategy_instance_id"),
                    target_key=f"strategy:{body.get('strategy_instance_id')}")
        if verdict == "PASSED" and sid:
            return Situation(**base, severity="MEDIUM", playbook=[(
                "apply_suggestion", {"suggestion_id": sid},
                f"Research backtest passed in-sample and out-of-sample: {message.text}"[:600])])
        return Situation(**base, severity="LOW", handler=_noted)
