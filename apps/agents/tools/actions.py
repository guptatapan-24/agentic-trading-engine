"""Action tools. Each one resolves and checks its target in code, then calls the engine endpoint behind the same
button a person would press (see `apps.agents.engine`). The model chooses WHAT to do; code fills in prices, refuses
manual orders and enforces limits. Phase 1 tools: cancel_order, modify_order (re-price), pause_strategy,
push_kite_token. Later phases add hedge, reduce, flatten, place_order (origin AGENT) and the strategy tools."""
from dataclasses import dataclass
from decimal import Decimal

from apps.agents import engine

from . import Tool, obj, register

INT = {"type": "integer"}
STR = {"type": "string"}
REASON = {"type": "string", "description": "one or two sentences: why, citing the facts you used"}
WORKING = {"QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "UNKNOWN"}
MODIFIABLE = {"QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED"}


class ToolError(Exception):
    """The arguments cannot be acted on (unknown target, wrong state). Not a guard block."""


@dataclass
class Target:
    key: str = ""                  # stable id for cooldowns and memory, e.g. "order:ABC123"
    label: str = ""
    portfolio_id: object = None
    strategy_instance_id: object = None
    session_id: object = None      # broker session, for tools that act on a session
    arguments: dict = None         # arguments after code-side normalisation (e.g. a price computed from the quote)


class ActionSpec:
    def resolve(self, args):  # -> Target
        raise NotImplementedError

    def execute(self, action):  # -> engine.EngineCallResult
        raise NotImplementedError

    def verify(self, action):  # -> dict with "as_expected"
        return {}


def _order(order_id):
    from apps.oms.models import Order

    order = (Order.objects.select_related("intent__instrument__market_state", "intent__portfolio")
             .filter(internal_id=str(order_id or "")).first())
    if order is None:
        raise ToolError("ORDER_NOT_FOUND")
    if order.intent.origin == "MANUAL":
        raise ToolError("MANUAL_ORDER_IS_A_PERSONS")
    return order


def _order_label(order):
    intent = order.intent
    return f"{intent.side} {order.quantity.normalize()} {intent.instrument.symbol} ({order.internal_id})"


class CancelOrderSpec(ActionSpec):
    def resolve(self, args):
        from django.utils import timezone

        from apps.agents.entry import order_entry_wait

        order = _order(args.get("order_id"))
        if order.status not in WORKING:
            raise ToolError(f"ORDER_NOT_CANCELLABLE_{order.status}")
        # A cancelled option leg does not get re-sent: the strategy closes the incomplete structure (LEG_MISSING).
        entry = order_entry_wait(order, timezone.now())
        if entry is not None:
            raise ToolError(f"OPTION_ENTRY_STILL_BEING_BUILT_WAIT_{entry.wait_seconds}S")
        return Target(key=f"order:{order.internal_id}", label=_order_label(order),
                      portfolio_id=order.intent.portfolio_id, strategy_instance_id=order.intent.strategy_instance_id,
                      arguments={"order_id": order.internal_id})

    def execute(self, action):
        return engine.cancel_order(action.agent, action.arguments["order_id"], f"agent-{action.idempotency_key}",
                                   reason=action.reason)

    def verify(self, action):
        from apps.oms.models import Order

        order = Order.objects.filter(internal_id=action.arguments["order_id"]).first()
        status = order.status if order else "MISSING"
        return {"order_status": status, "as_expected": status in {"CANCEL_PENDING", "CANCELLED", "FILLED"}}


def limit_history(order):
    """(first_limit, current_limit, steps_done). A modify does not change the stored intent, so the current price is
    the one in this order's last executed agent re-price, and the first price is the order's own limit."""
    from apps.agents.models import AgentAction

    first = Decimal(str(order.intent.limit_price)) if order.intent.limit_price is not None else None
    done = list(AgentAction.objects.filter(tool="modify_order", target_key=f"order:{order.internal_id}",
                                           status__in=["EXECUTED", "VERIFIED"]).order_by("-created_at")
                .values_list("arguments", flat=True))
    current = Decimal(str(done[0]["limit_price"])) if done and done[0].get("limit_price") else first
    return first, current, len(done)


def reprice_limit(order, cap_bps):
    """The next limit price for a working LMT order, computed in code: move to the touch on our side (ask for a buy,
    bid for a sell; the reference price when there is no quote), never more than `cap_bps` past the order's first
    limit, on the instrument's tick grid. Returns (new_price or None, facts)."""
    from apps.oms.option_pricing import round_to_tick

    intent = order.intent
    state = getattr(intent.instrument, "market_state", None)
    side = intent.side.upper()
    first, current, steps = limit_history(order)
    touch = None
    if state is not None:
        touch = (state.quote_ask if side == "BUY" else state.quote_bid) or state.reference_price
    facts = {"side": side, "first_limit": str(first) if first is not None else None,
             "current_limit": str(current) if current is not None else None,
             "touch": str(touch) if touch is not None else None, "cap_bps": cap_bps, "steps_done": steps}
    if current is None or touch is None or first is None or first <= 0:
        return None, facts
    cap = Decimal(cap_bps) / Decimal(10000)
    bound = first * (1 + cap) if side == "BUY" else first * (1 - cap)
    target = min(Decimal(str(touch)), bound) if side == "BUY" else max(Decimal(str(touch)), bound)
    tick = Decimal(str(getattr(intent.instrument, "min_tick", None) or "0.05"))
    price = round_to_tick(target, tick, side)
    if (side == "BUY" and price > bound) or (side == "SELL" and price < bound):  # the grid must not cross the cap
        price = round_to_tick(target, tick, "SELL" if side == "BUY" else "BUY")
    price = Decimal(price).quantize(tick.normalize())
    better = price > current if side == "BUY" else price < current
    facts["new_limit"] = str(price)
    return (price if better else None), facts


class ModifyOrderSpec(ActionSpec):
    """Re-price a working limit order. The model never chooses the price: code moves it toward the touch, inside the
    slippage cap (AGENTS_EXECUTION_THRESHOLDS.max_slippage_bps) and on the tick grid."""

    def resolve(self, args):
        from apps.agents import conf

        order = _order(args.get("order_id"))
        if order.status not in MODIFIABLE:
            raise ToolError(f"ORDER_NOT_MODIFIABLE_{order.status}")
        if order.intent.order_type != "LMT":
            raise ToolError("ONLY_LIMIT_ORDERS_ARE_REPRICED")
        price, facts = reprice_limit(order, conf.threshold("execution", "max_slippage_bps"))
        if price is None:
            raise ToolError("NO_BETTER_PRICE_INSIDE_THE_CAP")
        return Target(key=f"order:{order.internal_id}", label=f"re-price {_order_label(order)} to {price}",
                      portfolio_id=order.intent.portfolio_id, strategy_instance_id=order.intent.strategy_instance_id,
                      arguments={"order_id": order.internal_id, "limit_price": str(price),
                                 "from_price": facts["current_limit"], "first_limit": facts["first_limit"]})

    def execute(self, action):
        return engine.modify_order(action.agent, action.arguments["order_id"],
                                   {"limit_price": action.arguments["limit_price"]}, f"agent-{action.idempotency_key}")

    def verify(self, action):
        from apps.oms.models import Order

        order = Order.objects.filter(internal_id=action.arguments["order_id"]).first()
        status = order.status if order else "MISSING"
        # The modify goes to the broker as a command; accepted means the command was queued.
        return {"order_status": status, "as_expected": status in MODIFIABLE | {"FILLED"}}


class StrategyActionSpec(ActionSpec):
    def __init__(self, engine_action, refuse_states=()):
        self.engine_action = engine_action
        self.refuse_states = set(refuse_states)

    def resolve(self, args):
        from apps.strategies.models import StrategyInstance

        item = StrategyInstance.objects.select_related("instrument").filter(pk=args.get("strategy_instance_id")).first()
        if item is None:
            raise ToolError("STRATEGY_NOT_FOUND")
        if item.state in self.refuse_states:
            raise ToolError(f"STRATEGY_STATE_{item.state}")
        if self.engine_action == "pause":
            from django.utils import timezone

            from apps.agents.entry import entry_wait, holds_open_option_trade

            # A paused strategy is held as it is: no remaining legs, no stop, no exit. Pausing an open option trade
            # or an entry being built leaves an unmanaged position (30 Dec: a lone short call).
            if entry_wait(item.pk, timezone.now()) is not None:
                raise ToolError("OPTION_ENTRY_STILL_BEING_BUILT")
            if holds_open_option_trade(item.pk):
                raise ToolError("PAUSE_WOULD_STOP_THE_EXITS_OF_AN_OPEN_OPTION_TRADE")
        label = f"{self.engine_action} {item.name} (#{item.pk}, {item.instrument.symbol if item.instrument_id else '-'})"
        return Target(key=f"strategy:{item.pk}", label=label, portfolio_id=item.portfolio_id,
                      strategy_instance_id=item.pk, arguments={"strategy_instance_id": item.pk})

    def execute(self, action):
        payload = {"reason": f"agent {action.agent}: {action.reason}"[:400]} if self.engine_action == "flatten" else {}
        return engine.strategy_action(action.agent, action.strategy_instance_id, self.engine_action,
                                      f"agent-{action.idempotency_key}", payload)

    def verify(self, action):
        from apps.strategies.models import StrategyInstance

        item = StrategyInstance.objects.filter(pk=action.strategy_instance_id).first()
        expected = {"pause": {"PAUSED", "DISABLED"}}
        state = item.state if item else "MISSING"
        return {"state": state, "as_expected": state in expected.get(self.engine_action, set())}


class PushKiteTokenSpec(ActionSpec):
    def resolve(self, args):
        from apps.broker_gateway.models import BrokerGatewaySession

        session = BrokerGatewaySession.objects.filter(pk=str(args.get("session_id") or ""),
                                                      deleted_at__isnull=True).first() if args.get("session_id") else None
        if session is None:
            raise ToolError("SESSION_NOT_FOUND")
        if not session.has_valid_kite_token():
            raise ToolError("ZERODHA_LOGIN_REQUIRED")
        return Target(key=f"session:{session.pk}", label=f"re-send Kite token to {session.display_name}",
                      session_id=str(session.pk), arguments={"session_id": str(session.pk)})

    def execute(self, action):
        return engine.push_kite_token(action.arguments["session_id"])

    def verify(self, action):
        return {"as_expected": True, "note": "the broker health monitor reports the session status on its next check"}


for _tool in [
    Tool("cancel_order", "Cancel a working strategy or agent order. Never a person's order. For a stock order the "
         "engine re-plans from the strategy target at the current price. A cancelled option leg is NOT re-sent: the "
         "strategy closes the incomplete structure at its next bar, so the cancel is refused while the entry is "
         "still inside its wait (two bars of the strategy's timeframe).",
         obj({"order_id": STR, "reason": REASON}, ["order_id", "reason"]), "ACTION", CancelOrderSpec(), "LOW",
         ("execution", "operations")),
    Tool("modify_order", "Re-price a working limit order one step toward the market. Code computes the new price "
         "inside the slippage cap; you only choose whether to do it.",
         obj({"order_id": STR, "reason": REASON}, ["order_id", "reason"]), "ACTION", ModifyOrderSpec(), "LOW",
         ("execution",)),
    Tool("pause_strategy", "Pause a strategy instance. It stops trading entirely: no new trades, and also no exits, "
         "stops or remaining entry legs; its open positions are held unmanaged until it is enabled again. Refused "
         "while it holds an open option trade or its option entry is being built: wait, or propose flatten_strategy.",
         obj({"strategy_instance_id": INT, "reason": REASON}, ["strategy_instance_id", "reason"]), "ACTION",
         StrategyActionSpec("pause", refuse_states={"PAUSED", "DISABLED", "KILLED"}), "MEDIUM",
         ("coordinator", "risk", "strategy_manager")),
    Tool("push_kite_token", "Re-send the stored, still valid Kite token to a Zerodha broker session whose child lost "
         "it (for example after the child was recreated). It cannot log in to Zerodha; a person does that.",
         obj({"session_id": STR, "reason": REASON}, ["session_id", "reason"]), "ACTION", PushKiteTokenSpec(), "LOW",
         ("operations",)),
]:
    register(_tool)
