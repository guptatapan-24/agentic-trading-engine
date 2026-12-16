"""Execution agent: keeps orders moving. The intelligence layer reviews trades after the fact and watches open
positions, but it does not track working orders, so this agent reads live order state from the engine."""
from datetime import timedelta

from apps.agents import conf
from apps.agents.base import BaseAgent, Situation

WORKING = {"QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "UNKNOWN"}


def _f(value):
    return None if value is None else float(value)


def _report_manual(order):
    def handle(run):
        from apps.agents import bus

        bus.send("execution", "coordinator", "manual_order_stuck",
                 text=f"A person's {order.intent.side} order for {order.intent.instrument.symbol} ({order.internal_id}) "
                      f"is still {order.status}. Agents never cancel manual orders.",
                 body={"order_id": order.internal_id})
        return {"reported_to": "coordinator"}
    return handle


class ExecutionAgent(BaseAgent):
    name = "execution"
    title = "Execution agent"
    role = """You keep orders flowing. You see stuck, blocked and rejected orders.
- A strategy order that is stuck: cancel it (cancel_order). The engine then re-plans from the strategy target at the
  current price, which is how a stuck order is re-priced. Check the quote first (get_quote); if the price is stale or
  missing, do not cancel: tell the coordinator instead.
- An order the broker blocked or rejected: do not retry it yourself. If the same strategy keeps getting rejects,
  tell the risk agent (it may pause the strategy) and the coordinator.
- A manual order a person placed: never cancel it; only report it to the coordinator."""

    def detect(self, ctx):
        from apps.oms.models import Order

        stuck_after = conf.threshold(self.name, "stuck_order_seconds", 300)
        reject_window = conf.threshold(self.name, "reject_window_minutes", 30)
        reject_count = conf.threshold(self.name, "rejects_to_escalate", 3)
        now = ctx.now
        out = []
        working = (Order.objects.select_related("intent__instrument__market_state")
                   .filter(status__in=WORKING, created_at__lte=now - timedelta(seconds=stuck_after))
                   .order_by("created_at")[:20])
        for order in working:
            intent = order.intent
            state = getattr(intent.instrument, "market_state", None)
            age = int((now - order.created_at).total_seconds())
            manual = intent.origin == "MANUAL"
            out.append(Situation(
                key=f"stuck:{order.internal_id}", kind="stuck_order", severity="MEDIUM" if age < 3 * stuck_after else "HIGH",
                title=f"{intent.side} {order.quantity.normalize()} {intent.instrument.symbol} working for {age // 60} min",
                facts={"order": {"order_id": order.internal_id, "status": order.status, "side": intent.side,
                                 "symbol": intent.instrument.symbol, "quantity": _f(order.quantity),
                                 "filled_quantity": _f(order.filled_quantity), "order_type": intent.order_type,
                                 "limit_price": _f(intent.limit_price), "origin": intent.origin,
                                 "strategy_instance_id": intent.strategy_instance_id,
                                 "age_minutes": age // 60},  # whole minutes so the facts do not change every run
                       "quote": {"price": _f(state.reference_price) if state else None,
                                 "fresh": bool(state and state.is_execution_usable(now))},
                       "stuck_after_seconds": stuck_after},
                portfolio_id=intent.portfolio_id, strategy_instance_id=intent.strategy_instance_id,
                handler=_report_manual(order) if manual else None,
            ))
        blocked = (Order.objects.select_related("intent__instrument").filter(status="BROKER_BLOCKED",
                   updated_at__gte=now - timedelta(minutes=reject_window)).order_by("-updated_at")[:10])
        for order in blocked:
            out.append(Situation(
                key=f"blocked:{order.internal_id}", kind="broker_blocked", severity="HIGH",
                title=f"Broker blocked {order.intent.side} {order.intent.instrument.symbol}",
                facts={"order_id": order.internal_id, "symbol": order.intent.instrument.symbol, "origin": order.intent.origin,
                       "strategy_instance_id": order.intent.strategy_instance_id},
                portfolio_id=order.intent.portfolio_id, strategy_instance_id=order.intent.strategy_instance_id))
        rejected = {}
        for order in (Order.objects.select_related("intent").filter(status="REJECTED",
                      updated_at__gte=now - timedelta(minutes=reject_window), intent__strategy_instance__isnull=False)):
            rejected.setdefault(order.intent.strategy_instance_id, []).append(order.internal_id)
        for instance_id, ids in rejected.items():
            if len(ids) >= reject_count:
                out.append(Situation(
                    key=f"rejects:{instance_id}", kind="repeated_rejects", severity="HIGH",
                    title=f"{len(ids)} rejected orders for strategy #{instance_id} in {reject_window} min",
                    facts={"strategy_instance_id": instance_id, "rejected_orders": ids[:10], "window_minutes": reject_window},
                    strategy_instance_id=instance_id))
        return out
