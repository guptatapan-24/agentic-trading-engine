"""Execution agent: gets orders filled well, in market hours only.

What it handles (phase 1):
- A strategy or rebalance LIMIT order unfilled for `reprice_after_seconds`: re-price it one step toward the touch
  (modify_order; code computes the price inside `max_slippage_bps` from the first limit, on the tick grid). After
  `max_reprice_steps` it cancels the order (cancel_order) so the engine re-plans from the strategy target. Playbook:
  no model call.
- A person's order still working after `manual_order_stuck_seconds`: never touched; reported to the Coordinator.
- Rejections: each one is reported with the broker's reason; `rejects_to_escalate` rejections for one strategy within
  `reject_window_minutes` go to the Coordinator as HIGH (it may pause the strategy).
- From `expiry_warning_at` on an expiry day: option positions expiring today that are still open are reported (the
  Risk agent, phase 2, will close them).

It runs every 20 s in the session, and only while there is something to look at (has_work).
"""
from datetime import timedelta

from apps.agents import bus, clock, conf
from apps.agents.base import BaseAgent, Situation
from apps.agents.entry import order_entry_wait

REPRICE_STATUSES = {"SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED"}
WORKING = {"QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "UNKNOWN"}
AGENT_ORIGINS = {"STRATEGY", "REBALANCE", "AGENT"}  # orders an agent may work; MANUAL and BROKER_IMPORT are people's or the broker's


def _f(value):
    return None if value is None else float(value)


def _report(topic, text, body, *, priority="NORMAL", correlation_id=""):
    def handle(run):
        bus.send("execution", "coordinator", topic, text=text, body=body, priority=priority,
                 correlation_id=correlation_id)
        return {"reported_to": "coordinator", "topic": topic}
    return handle


def _last_reason(order):
    row = order.status_history.order_by("-occurred_at").values("reason_code", "reason", "broker_status").first() or {}
    return {k: v for k, v in row.items() if v}


class ExecutionAgent(BaseAgent):
    name = "execution"
    title = "Execution agent"
    role = """You make sure orders get filled well. Re-pricing and timeouts are handled by code before you are asked.
You are asked only about unusual cases. Never cancel or change a person's (MANUAL) order: report it to the
coordinator. If an order keeps failing, tell the coordinator and stop; do not retry it yourself."""

    def has_work(self, now, phase):
        if phase != "SESSION":
            return False
        from apps.oms.models import Order

        window = conf.threshold(self.name, "reject_window_minutes")
        if Order.objects.filter(status__in=WORKING).exists():
            return True
        if Order.objects.filter(status="REJECTED", updated_at__gte=now - timedelta(minutes=window)).exists():
            return True
        return clock.passed_today(conf.threshold(self.name, "expiry_warning_at"), now)

    def detect(self, ctx):
        if ctx.phase != "SESSION":
            return []
        return self._working(ctx) + self._rejections(ctx) + self._expiring(ctx)

    # ---- working orders ----------------------------------------------------------------------------------------
    def _working(self, ctx):
        from apps.oms.models import Order

        from apps.agents.tools.actions import reprice_limit

        now = ctx.now
        after = conf.threshold(self.name, "reprice_after_seconds")
        max_steps = conf.threshold(self.name, "max_reprice_steps")
        cap = conf.threshold(self.name, "max_slippage_bps")
        manual_after = conf.threshold(self.name, "manual_order_stuck_seconds")
        out = []
        orders = (Order.objects.select_related("intent__instrument__market_state")
                  .filter(status__in=WORKING, created_at__lte=now - timedelta(seconds=min(after, manual_after)))
                  .order_by("created_at")[:30])
        for order in orders:
            intent = order.intent
            age = int((now - order.created_at).total_seconds())
            base = {"order_id": order.internal_id, "status": order.status, "side": intent.side,
                    "symbol": intent.instrument.symbol, "quantity": _f(order.quantity),
                    "filled_quantity": _f(order.filled_quantity), "order_type": intent.order_type,
                    "origin": intent.origin, "strategy_instance_id": intent.strategy_instance_id}
            common = dict(portfolio_id=intent.portfolio_id, strategy_instance_id=intent.strategy_instance_id,
                          target_key=f"order:{order.internal_id}")
            if intent.origin == "MANUAL":
                if age >= manual_after:
                    out.append(Situation(
                        key=f"manual_stuck:{order.internal_id}", kind="manual_order_stuck", severity="MEDIUM",
                        title=f"A person's {intent.side} {intent.instrument.symbol} order is still {order.status}",
                        facts={"order": base}, needs_person=True, **common,
                        handler=_report("manual_order_stuck",
                                        f"A person's {intent.side} {order.quantity.normalize()} {intent.instrument.symbol} "
                                        f"order ({order.internal_id}) is still {order.status} after {age // 60} min. "
                                        f"Agents never touch manual orders.", {"order_id": order.internal_id},
                                        correlation_id=f"order:{order.internal_id}")))
                continue
            if intent.origin not in AGENT_ORIGINS or age < after:
                continue
            if intent.order_type != "LMT" or order.status not in REPRICE_STATUSES:
                continue
            price, pricing = reprice_limit(order, cap)
            steps = pricing["steps_done"]
            # One decision per re-price interval: the bucket changes every `after` seconds.
            facts = {"order": base, "pricing": pricing, "bucket": age // after, "max_steps": max_steps}
            title = f"{intent.side} {order.quantity.normalize()} {intent.instrument.symbol} limit unfilled for {age} s"
            state = getattr(intent.instrument, "market_state", None)
            fresh = bool(state and state.is_usable(now))
            if not fresh:
                out.append(Situation(key=f"reprice:{order.internal_id}", kind="reprice_waiting_quote", severity="MEDIUM",
                                     title=title + " (no fresh quote)", facts={**facts, "quote_fresh": False},
                                     use_ai=False, **common))
            elif steps < max_steps and price is not None:
                out.append(Situation(
                    key=f"reprice:{order.internal_id}", kind="reprice", severity="MEDIUM", title=title, facts=facts,
                    playbook=[("modify_order", {"order_id": order.internal_id},
                               f"unfilled for {age} s; step {steps + 1} of {max_steps}: limit {pricing['current_limit']} "
                               f"-> {pricing['new_limit']} (touch {pricing['touch']}, cap {cap} bps from "
                               f"{pricing['first_limit']})")], **common))
            elif (steps >= max_steps or (price is None and steps > 0)) and (entry := order_entry_wait(order, now)):
                # An option leg of an entry still inside its wait: a cancel would not re-send it, the strategy would
                # close the half-built structure instead (29 Dec, 10:33). Keep the order working and wait.
                waiting = {"wait_seconds": entry.wait_seconds, "legs_filled": entry.legs_filled,
                           "legs_expected": entry.legs_expected}
                out.append(Situation(
                    key=f"reprice:{order.internal_id}", kind="reprice_exhausted_entry_wait", severity="LOW",
                    title=title + f" (cap reached; option entry still being built, waiting up to {entry.wait_seconds} s)",
                    facts={**facts, "entry": entry.facts(now)}, decision_facts={"order": order.internal_id,
                                                                               "steps": steps, "entry": waiting},
                    use_ai=False, **common))
            elif steps >= max_steps or (price is None and steps > 0):
                out.append(Situation(
                    key=f"reprice:{order.internal_id}", kind="reprice_exhausted", severity="MEDIUM", title=title,
                    facts=facts, playbook=[("cancel_order", {"order_id": order.internal_id},
                                            f"still unfilled after {steps} re-price steps (cap {cap} bps); cancelling "
                                            f"so the engine re-plans from the strategy target")], **common))
            else:
                out.append(Situation(key=f"reprice:{order.internal_id}", kind="reprice_at_touch", severity="LOW",
                                     title=title + " (already at the touch)", facts=facts, use_ai=False, **common))
        return out

    # ---- rejections --------------------------------------------------------------------------------------------
    def _rejections(self, ctx):
        from apps.oms.models import Order

        window = conf.threshold(self.name, "reject_window_minutes")
        threshold = conf.threshold(self.name, "rejects_to_escalate")
        rows = list(Order.objects.select_related("intent__instrument")
                    .filter(status="REJECTED", updated_at__gte=ctx.now - timedelta(minutes=window))
                    .order_by("-updated_at")[:30])
        out, by_strategy = [], {}
        for order in rows:
            intent = order.intent
            reason = _last_reason(order)
            if intent.strategy_instance_id:
                by_strategy.setdefault(intent.strategy_instance_id, []).append(order.internal_id)
            out.append(Situation(
                key=f"rejected:{order.internal_id}", kind="order_rejected", severity="MEDIUM",
                title=f"{intent.side} {intent.instrument.symbol} rejected: {reason.get('reason_code') or reason.get('reason', '')}"[:300],
                facts={"order_id": order.internal_id, "symbol": intent.instrument.symbol, "origin": intent.origin,
                       "strategy_instance_id": intent.strategy_instance_id, "reason": reason},
                portfolio_id=intent.portfolio_id, strategy_instance_id=intent.strategy_instance_id,
                target_key=f"order:{order.internal_id}",
                handler=_report("order_rejected", f"{intent.side} {order.quantity.normalize()} {intent.instrument.symbol} "
                                f"({order.internal_id}, {intent.origin}) was rejected: {reason}"[:500],
                                {"order_id": order.internal_id, "reason": reason},
                                correlation_id=f"strategy:{intent.strategy_instance_id}" if intent.strategy_instance_id
                                else f"order:{order.internal_id}")))
        for instance_id, ids in by_strategy.items():
            if len(ids) < threshold:
                continue
            out.append(Situation(
                key=f"rejects:{instance_id}:{clock.today(ctx.now)}", kind="repeated_rejects", severity="HIGH",
                title=f"{len(ids)} rejected orders for strategy #{instance_id} in {window} min",
                facts={"strategy_instance_id": instance_id, "rejected_orders": sorted(ids)[:10], "window_minutes": window},
                strategy_instance_id=instance_id, target_key=f"strategy:{instance_id}",
                handler=_report("repeated_rejects", f"Strategy #{instance_id} had {len(ids)} rejected orders in {window} "
                                f"min. Consider pausing it until the cause is fixed.",
                                {"strategy_instance_id": instance_id, "orders": sorted(ids)[:10]}, priority="HIGH",
                                correlation_id=f"strategy:{instance_id}")))
        return out

    # ---- expiry day --------------------------------------------------------------------------------------------
    def _expiring(self, ctx):
        if not clock.passed_today(conf.threshold(self.name, "expiry_warning_at"), ctx.now):
            return []
        from apps.portfolios.models import PortfolioPosition

        today = clock.today(ctx.now)
        rows = (PortfolioPosition.objects.select_related("instrument__option_contract")
                .filter(instrument__asset_class="OPT", instrument__option_contract__expiration=today)
                .exclude(quantity=0)[:50])
        out = []
        for position in rows:
            symbol = position.instrument.symbol
            out.append(Situation(
                key=f"expiry:{position.portfolio_id}:{position.instrument_id}:{today}", kind="expiry_position_open",
                severity="HIGH", title=f"{symbol} expires today and is still open ({position.quantity.normalize()})",
                facts={"symbol": symbol, "quantity": _f(position.quantity), "portfolio_id": position.portfolio_id,
                       "expiry": today.isoformat()},
                portfolio_id=position.portfolio_id, needs_person=True, target_key=f"position:{position.pk}",
                handler=_report("expiry_position_open", f"{symbol} expires today and portfolio #{position.portfolio_id} "
                                f"still holds {position.quantity.normalize()}. It must be closed before 15:30.",
                                {"portfolio_id": position.portfolio_id, "symbol": symbol}, priority="HIGH",
                                correlation_id=f"position:{position.pk}")))
        return out
