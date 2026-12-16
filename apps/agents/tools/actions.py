"""Action tools. Each one resolves and checks its target in code, then calls the engine endpoint behind the same
button a person would press (see `apps.agents.engine`). The model chooses WHAT to do; code fills in prices,
refuses LIVE portfolios and enforces limits."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from apps.agents import engine

from . import Tool, obj, register

INT = {"type": "integer"}
STR = {"type": "string"}
REASON = {"type": "string", "description": "one or two sentences: why, citing the facts you used"}


class ToolError(Exception):
    """The arguments cannot be acted on (unknown target, wrong state). Not a guardrail block."""


@dataclass
class Target:
    portfolio_id: object = None
    strategy_instance_id: object = None
    label: str = ""
    instrument_id: object = None
    notional: object = None
    currency: str = ""
    arguments: dict = None  # arguments after code-side normalisation (e.g. a price filled in from the quote)


class ActionSpec:
    def resolve(self, args):  # -> Target
        raise NotImplementedError

    def execute(self, action):  # -> engine.EngineCallResult
        raise NotImplementedError

    def verify(self, action):  # -> dict
        return {}


def _instance(instance_id):
    from apps.strategies.models import StrategyInstance

    item = StrategyInstance.objects.select_related("instrument", "portfolio").filter(pk=instance_id).first()
    if item is None:
        raise ToolError("STRATEGY_NOT_FOUND")
    return item


class StrategyActionSpec(ActionSpec):
    def __init__(self, engine_action, refuse_states=(), require_enabled=None):
        self.engine_action = engine_action
        self.refuse_states = set(refuse_states)
        self.require_enabled = require_enabled

    def resolve(self, args):
        item = _instance(args.get("strategy_instance_id"))
        if item.state in self.refuse_states:
            raise ToolError(f"STRATEGY_STATE_{item.state}")
        if self.require_enabled is not None and item.enabled != self.require_enabled:
            raise ToolError("STRATEGY_ALREADY_ENABLED" if item.enabled else "STRATEGY_NOT_ENABLED")
        label = f"{item.name} (#{item.pk}, {item.instrument.symbol if item.instrument_id else '-'})"
        return Target(portfolio_id=item.portfolio_id, strategy_instance_id=item.pk, label=label,
                      instrument_id=item.instrument_id, arguments={"strategy_instance_id": item.pk})

    def execute(self, action):
        payload = {"reason": f"agent {action.agent}: {action.reason}"[:400]} if self.engine_action == "flatten" else {}
        return engine.strategy_action(action.strategy_instance_id, self.engine_action, f"agent-{action.idempotency_key}", payload)

    def verify(self, action):
        item = _instance(action.strategy_instance_id)
        expected = {"pause": {"PAUSED", "DISABLED"}, "flatten": {"FLATTEN_REQUESTED", "FLAT", "PAUSED", "DISABLED"},
                    "enable": {"ACTIVATING", "SUBSCRIBING", "WARMING_UP", "READY_WAITING_FOR_LIVE_BAR", "FLAT", "LONG", "SHORT"}}
        return {"state": item.state, "enabled": item.enabled, "as_expected": item.state in expected[self.engine_action]}


class CancelOrderSpec(ActionSpec):
    def resolve(self, args):
        from apps.oms.models import Order
        from apps.risk.services import ACTIVE_ORDER_STATUSES

        order = Order.objects.select_related("intent__instrument").filter(internal_id=str(args.get("order_id") or "")).first()
        if order is None:
            raise ToolError("ORDER_NOT_FOUND")
        if order.status not in ACTIVE_ORDER_STATUSES or order.status == "CANCEL_PENDING":
            raise ToolError(f"ORDER_NOT_CANCELLABLE_{order.status}")
        label = f"{order.intent.side} {order.quantity.normalize()} {order.intent.instrument.symbol} ({order.internal_id})"
        return Target(portfolio_id=order.intent.portfolio_id, strategy_instance_id=order.intent.strategy_instance_id,
                      label=label, instrument_id=order.intent.instrument_id, arguments={"order_id": order.internal_id})

    def execute(self, action):
        return engine.cancel_order(action.arguments["order_id"], f"agent-{action.idempotency_key}")

    def verify(self, action):
        from apps.oms.models import Order

        order = Order.objects.filter(internal_id=action.arguments["order_id"]).first()
        status = order.status if order else "MISSING"
        return {"order_status": status, "as_expected": status in {"CANCEL_PENDING", "CANCELLED", "FILLED"}}


class PlaceOrderSpec(ActionSpec):
    """A paper order on a portfolio that is reserved for agents (AGENTS_TRADING_PORTFOLIO_IDS). Strategies own the
    instruments they target: an agent order on such an instrument would be traded back by the next target pass."""

    def resolve(self, args):
        from apps.instruments.models import Instrument
        from apps.portfolios.models import TradingPortfolio

        portfolio = TradingPortfolio.objects.filter(pk=args.get("portfolio_id")).first()
        if portfolio is None:
            raise ToolError("PORTFOLIO_NOT_FOUND")
        instrument = Instrument.objects.select_related("market_state").filter(
            symbol__iexact=str(args.get("symbol") or ""), active=True, tradable=True).first()
        if instrument is None:
            raise ToolError("INSTRUMENT_NOT_FOUND")
        side = str(args.get("side") or "").upper()
        if side not in {"BUY", "SELL"}:
            raise ToolError("SIDE_MUST_BE_BUY_OR_SELL")
        try:
            quantity = Decimal(str(args.get("quantity")))
        except (InvalidOperation, TypeError):
            raise ToolError("QUANTITY_INVALID") from None
        if quantity <= 0 or quantity != quantity.to_integral_value():
            raise ToolError("QUANTITY_MUST_BE_A_POSITIVE_WHOLE_NUMBER")
        order_type = str(args.get("order_type") or "MKT").upper()
        if order_type not in {"MKT", "LMT"}:
            raise ToolError("ORDER_TYPE_MUST_BE_MKT_OR_LMT")
        state = getattr(instrument, "market_state", None)
        price = state.reference_price if state and state.reference_price else None
        if price is None:
            raise ToolError("NO_PRICE_FOR_INSTRUMENT")
        payload = {"portfolio_id": portfolio.pk, "instrument_id": instrument.pk, "side": side,
                   "quantity": str(quantity), "order_type": order_type, "time_in_force": "DAY"}
        if order_type == "LMT":
            # Code, not the model, sets the price: the latest quote on our side of the book, else the reference price.
            quote = (state.quote_ask if side == "BUY" else state.quote_bid) or price
            payload["limit_price"] = str(quote)
        multiplier = Decimal(instrument.multiplier or 1)
        return Target(portfolio_id=portfolio.pk, label=f"{side} {quantity} {instrument.symbol} on portfolio #{portfolio.pk}",
                      instrument_id=instrument.pk, notional=(quantity * price * multiplier), currency=instrument.currency,
                      arguments=payload)

    def execute(self, action):
        return engine.place_order(action.arguments, f"agent-{action.idempotency_key}")

    def verify(self, action):
        data = (action.result or {}).get("data") or {}
        return {"intent": data.get("id") or data.get("intent_id"), "as_expected": bool(data)}


class RebalanceSpec(ActionSpec):
    def resolve(self, args):
        from apps.portfolios.models import TradingPortfolio

        portfolio = TradingPortfolio.objects.filter(pk=args.get("portfolio_id")).first()
        if portfolio is None:
            raise ToolError("PORTFOLIO_NOT_FOUND")
        return Target(portfolio_id=portfolio.pk, label=f"rebalance portfolio #{portfolio.pk}",
                      arguments={"portfolio_id": portfolio.pk})

    def execute(self, action):
        return engine.rebalance(action.portfolio_id, f"agent-{action.idempotency_key}", preview=False)

    def verify(self, action):
        data = (action.result or {}).get("data") or {}
        return {"rebalance_run": data.get("id"), "run_status": data.get("status"), "as_expected": bool(data.get("id"))}


class AcknowledgeAlertSpec(ActionSpec):
    """Marks an intelligence live alert as handled by an agent. Touches no engine table."""

    def resolve(self, args):
        from apps.intelligence.models import LiveAlert

        alert = LiveAlert.objects.select_related("episode").filter(pk=args.get("alert_id")).first()
        if alert is None:
            raise ToolError("ALERT_NOT_FOUND")
        return Target(portfolio_id=alert.episode.portfolio_id, strategy_instance_id=alert.episode.instance_id,
                      label=f"alert {alert.rule_id} on {alert.episode.instrument_symbol}", arguments={"alert_id": alert.pk})

    def execute(self, action):
        from apps.intelligence.models import LiveAlert

        updated = LiveAlert.objects.filter(pk=action.arguments["alert_id"], acknowledged_at__isnull=True).update(
            acknowledged_by=f"agent:{action.agent}"[:150], acknowledged_at=timezone.now())
        return engine.EngineCallResult(200, {"ok": True, "data": {"acknowledged": bool(updated)}})


STRATEGY_ARGS = obj({"strategy_instance_id": INT, "reason": REASON}, ["strategy_instance_id", "reason"])

for _tool in [
    Tool("cancel_order", "Cancel a working order. For a strategy order the engine re-plans from the strategy target at the "
         "current price, so cancelling a stuck order is how an agent re-prices it.",
         obj({"order_id": STR, "reason": REASON}, ["order_id", "reason"]), "ACTION", CancelOrderSpec(), "LOW",
         ("execution", "risk", "coordinator")),
    Tool("pause_strategy", "Pause a strategy instance: it stops taking new trades; open positions stay.",
         STRATEGY_ARGS, "ACTION", StrategyActionSpec("pause", refuse_states={"PAUSED", "DISABLED", "KILLED"}), "MEDIUM",
         ("risk", "strategy", "compliance", "coordinator")),
    Tool("flatten_strategy", "Close every position of a strategy instance at market (paper).",
         STRATEGY_ARGS, "ACTION", StrategyActionSpec("flatten", refuse_states={"FLAT", "DISABLED", "FLATTEN_REQUESTED"}), "HIGH",
         ("risk",)),
    Tool("enable_strategy", "Enable (activate) a disabled or paused strategy instance so it trades again.",
         STRATEGY_ARGS, "ACTION", StrategyActionSpec("enable", require_enabled=False), "HIGH", ("strategy",)),
    Tool("rebalance_portfolio", "Run the engine's rebalancer on a portfolio: it trades positions back to the strategies' "
         "targets. The engine decides the quantities.",
         obj({"portfolio_id": INT, "reason": REASON}, ["portfolio_id", "reason"]), "ACTION", RebalanceSpec(), "HIGH",
         ("rebalance",)),
    Tool("place_order", "Place a paper order on an agent trading portfolio. Code sets the limit price from the latest quote "
         "and refuses instruments a strategy on that portfolio trades.",
         obj({"portfolio_id": INT, "symbol": STR, "side": {"type": "string", "enum": ["BUY", "SELL"]},
              "quantity": INT, "order_type": {"type": "string", "enum": ["MKT", "LMT"]}, "reason": REASON},
             ["portfolio_id", "symbol", "side", "quantity", "reason"]), "ACTION", PlaceOrderSpec(), "HIGH", ("strategy",)),
    Tool("acknowledge_alert", "Mark an intelligence live alert as handled.",
         obj({"alert_id": INT, "reason": REASON}, ["alert_id", "reason"]), "ACTION", AcknowledgeAlertSpec(), "LOW",
         ("risk", "execution", "coordinator")),
]:
    register(_tool)
