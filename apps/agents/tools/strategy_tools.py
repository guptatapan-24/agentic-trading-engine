"""Action tools for the Risk agent and the Strategy Manager (phase 3). Same rules as tools/actions.py: code resolves
and checks the target, the engine's own view does the work, and the guard decides whether it may run."""
from django.utils import timezone

from apps.agents import engine

from . import Tool, obj, register
from .actions import INT, REASON, STR, ActionSpec, StrategyActionSpec, Target, ToolError

FLATTENED = {"FLATTEN_REQUESTED", "EXIT_PENDING", "FLAT", "PAUSED", "DISABLED", "KILLED"}


class FlattenSpec(StrategyActionSpec):
    def __init__(self):
        super().__init__("flatten", refuse_states={"FLATTEN_REQUESTED", "KILLED"})

    def verify(self, action):
        from apps.strategies.models import StrategyInstance

        item = StrategyInstance.objects.filter(pk=action.strategy_instance_id).first()
        state = item.state if item else "MISSING"
        return {"state": state, "as_expected": state in FLATTENED}


class EnableSpec(StrategyActionSpec):
    def __init__(self):
        super().__init__("enable", refuse_states={"KILLED", "FLATTEN_REQUESTED"})

    def resolve(self, args):
        from apps.strategies.models import StrategyInstance

        target = super().resolve(args)
        if StrategyInstance.objects.filter(pk=target.strategy_instance_id, enabled=True).exists():
            raise ToolError("STRATEGY_ALREADY_ENABLED")
        return target

    def verify(self, action):
        from apps.strategies.models import StrategyInstance

        item = StrategyInstance.objects.filter(pk=action.strategy_instance_id).first()
        return {"enabled": bool(item and item.enabled), "state": item.state if item else "MISSING",
                "as_expected": bool(item and item.enabled)}


class KillSwitchSpec(ActionSpec):
    """Switch on the engine's kill switch for a portfolio or one strategy (the Risk page's control): every new order
    there is rejected by pre-trade risk until a person switches it off. Agents only ever switch it ON."""

    SCOPES = {"PORTFOLIO", "STRATEGY_INSTANCE"}

    def resolve(self, args):
        from apps.portfolios.models import TradingPortfolio
        from apps.strategies.models import StrategyInstance

        scope = str(args.get("scope") or "").upper()
        scope_id = str(args.get("scope_id") or "")
        if scope not in self.SCOPES or not scope_id.isdigit():
            raise ToolError("SCOPE_MUST_BE_PORTFOLIO_OR_STRATEGY_INSTANCE")
        if scope == "PORTFOLIO":
            item = TradingPortfolio.objects.filter(pk=scope_id).first()
            if item is None:
                raise ToolError("PORTFOLIO_NOT_FOUND")
            return Target(key=f"kill:{scope}:{scope_id}", label=f"kill switch on portfolio {item.name}",
                          portfolio_id=item.pk, arguments={"scope": scope, "scope_id": scope_id})
        item = StrategyInstance.objects.filter(pk=scope_id).first()
        if item is None:
            raise ToolError("STRATEGY_NOT_FOUND")
        return Target(key=f"kill:{scope}:{scope_id}", label=f"kill switch on strategy {item.name} (#{item.pk})",
                      portfolio_id=item.portfolio_id, strategy_instance_id=item.pk,
                      arguments={"scope": scope, "scope_id": scope_id})

    def execute(self, action):
        from apps.core.views import risk

        body = {**action.arguments, "enabled": True, "reason": f"agent {action.agent}: {action.reason}"[:255]}
        return engine.call_view(risk, "POST", "/api/v1/risk/", agent=action.agent, body=body,
                                idempotency_key=f"agent-{action.idempotency_key}")

    def verify(self, action):
        from apps.risk.models import KillSwitch

        on = KillSwitch.objects.filter(scope=action.arguments["scope"], scope_id=action.arguments["scope_id"],
                                       enabled=True).exists()
        return {"kill_switch_on": on, "as_expected": on}


class AcknowledgeAlertSpec(ActionSpec):
    """Mark an intelligence live alert as handled (it leaves the 'needs attention' list). Changes no trading state."""

    def resolve(self, args):
        from apps.intelligence.models import LiveAlert

        alert = LiveAlert.objects.select_related("episode").filter(pk=args.get("alert_id")).first()
        if alert is None:
            raise ToolError("ALERT_NOT_FOUND")
        if alert.acknowledged_at:
            raise ToolError("ALERT_ALREADY_ACKNOWLEDGED")
        episode = alert.episode
        return Target(key=f"alert:{alert.pk}", label=f"acknowledge {alert.rule_id} on {episode.instance_name}",
                      portfolio_id=episode.portfolio_id, strategy_instance_id=episode.instance_id,
                      arguments={"alert_id": alert.pk})

    def execute(self, action):
        from apps.intelligence.models import LiveAlert

        updated = LiveAlert.objects.filter(pk=action.arguments["alert_id"], acknowledged_at__isnull=True).update(
            acknowledged_by=f"agent-{action.agent}", acknowledged_at=timezone.now())
        return engine.EngineCallResult(200 if updated else 409, {"ok": bool(updated), "data": {"acknowledged": bool(updated)},
                                                                  "error": None if updated else {"code": "ALREADY_ACKNOWLEDGED"}})

    def verify(self, action):
        return {"as_expected": True}


class ApplySuggestionSpec(ActionSpec):
    """Accept an intelligence parameter suggestion through its own endpoint. The suggestion service applies it only to
    a disabled, flat strategy with no open trade or orders, and never enables anything."""

    def resolve(self, args):
        from apps.intelligence.models import Suggestion

        item = Suggestion.objects.filter(pk=args.get("suggestion_id")).first()
        if item is None:
            raise ToolError("SUGGESTION_NOT_FOUND")
        if item.status not in {"PROPOSED", "ACKNOWLEDGED"}:
            raise ToolError(f"SUGGESTION_{item.status}")
        if item.kind != "PARAMETER":
            raise ToolError("ONLY_PARAMETER_SUGGESTIONS_ARE_APPLIED")
        from apps.strategies.models import StrategyInstance

        portfolio_id = StrategyInstance.objects.filter(pk=item.instance_id).values_list("portfolio_id", flat=True).first()
        return Target(key=f"strategy:{item.instance_id}",
                      label=f"set {item.parameter_key} {item.current_value} -> {item.proposed_value} on {item.instance_name}",
                      portfolio_id=portfolio_id, strategy_instance_id=item.instance_id,
                      arguments={"suggestion_id": item.pk})

    def execute(self, action):
        from apps.intelligence.views_reviews import suggestion_action

        sid = action.arguments["suggestion_id"]
        return engine.call_view(suggestion_action, "POST", f"/api/v1/intelligence/suggestions/{sid}/accept/",
                                agent=action.agent, body={}, idempotency_key=f"agent-{action.idempotency_key}",
                                suggestion_id=sid, action="accept")

    def verify(self, action):
        from apps.intelligence.models import Suggestion

        status = Suggestion.objects.filter(pk=action.arguments["suggestion_id"]).values_list("status", flat=True).first()
        return {"suggestion_status": status, "as_expected": status == "APPLIED"}


for _tool in [
    Tool("flatten_strategy", "Close a strategy's open position now through the strategy's own flatten (the engine "
         "plans and places the exit orders). New trades continue only if the strategy stays enabled.",
         obj({"strategy_instance_id": INT, "reason": REASON}, ["strategy_instance_id", "reason"]), "ACTION",
         FlattenSpec(), "HIGH", ("risk",)),
    Tool("enable_strategy", "Switch a paused or disabled strategy back on through the engine's activation checks.",
         obj({"strategy_instance_id": INT, "reason": REASON}, ["strategy_instance_id", "reason"]), "ACTION",
         EnableSpec(), "HIGH", ("strategy_manager",)),
    Tool("set_kill_switch", "Switch ON the engine kill switch for a portfolio or a strategy: pre-trade risk rejects "
         "every new order there until a person switches it off. Use when losses must stop growing.",
         obj({"scope": {"type": "string", "enum": ["PORTFOLIO", "STRATEGY_INSTANCE"]}, "scope_id": STR,
              "reason": REASON}, ["scope", "scope_id", "reason"]), "ACTION", KillSwitchSpec(), "HIGH", ("risk",)),
    Tool("acknowledge_alert", "Mark a live alert as handled once you decided about it (also when you decided to wait).",
         obj({"alert_id": INT, "reason": REASON}, ["alert_id", "reason"]), "ACTION", AcknowledgeAlertSpec(), "LOW",
         ("risk",)),
    Tool("apply_suggestion", "Apply a parameter suggestion that Research's backtest supported. Works only on a "
         "disabled, flat strategy; it never switches the strategy on.",
         obj({"suggestion_id": INT, "reason": REASON}, ["suggestion_id", "reason"]), "ACTION", ApplySuggestionSpec(),
         "HIGH", ("strategy_manager",)),
]:
    register(_tool)
