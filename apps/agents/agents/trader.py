"""Trader agent: places the orders people place by hand today, through the manual-order view's checks, recorded with
origin AGENT so the intelligence layer can review them like any trade.

What it handles (phase 4):
- Requests from other agents to close a position no strategy owns (topic `close_position_request`, body with
  portfolio_id and instrument_id): close_position by playbook (HIGH: a person approves unless configured otherwise).
- Its own small book, only on the paper portfolios in AGENTS_TRADER_PORTFOLIO_IDS (empty: no own book):
  * exits by code: a position `stop_loss_pct` below its average cost, or held longer than `max_hold_days`, is sold;
  * once a day between `own_book_from` and `own_book_until`, the model reviews the book with the market type,
    forecasts, ideas, news and lessons, and may buy or sell with a concrete, data-backed reason. Code sets quantity
    and price. A discretionary model trader has no proven edge: it stays paper until its track record says otherwise.
- Other messages: the model.
"""
from datetime import timedelta
from decimal import Decimal

from apps.agents import clock, conf
from apps.agents.base import BaseAgent, Situation


def _held_since(portfolio_id, instrument_id):
    """When the current own-book position was opened: the first agent buy after the last agent sell or close."""
    from apps.agents.models import AgentAction

    rows = AgentAction.objects.filter(agent="trader", target_key=f"position:{portfolio_id}:{instrument_id}",
                                      status__in=["EXECUTED", "VERIFIED"]).order_by("-created_at") \
        .values("created_at", "arguments")
    opened = None
    for row in rows:
        if row["arguments"].get("side") == "BUY":
            opened = row["created_at"]
        else:
            break
    return opened


class TraderAgent(BaseAgent):
    name = "trader"
    title = "Trader agent"
    role = """You place orders that people place by hand today. Code sets quantity and price; you choose what and why.
- Requests from other agents to close a stray position are handled by code.
- Your own book (paper only, small): once a day you review it. Use get_market_day, get_news_and_events, get_quote and
  your memory block. Buy (place_order BUY) only with a concrete reason backed by those numbers, never on a headline
  alone; sell (place_order SELL) when the reason you bought no longer holds. Doing nothing is the usual right answer.
  Never trade an instrument a strategy holds. At most a few positions; code enforces the limits."""

    def has_work(self, now, phase):
        return bool(conf.trader_portfolios())

    def detect(self, ctx):
        portfolios = sorted(conf.trader_portfolios())
        if not portfolios:
            return []
        return self._exits(ctx, portfolios) + self._review(ctx, portfolios)

    def from_messages(self, ctx):
        requests = [m for m in ctx.inbox if m.topic == "close_position_request"
                    and (m.body or {}).get("portfolio_id") and (m.body or {}).get("instrument_id")]
        rest = [m for m in ctx.inbox if m not in requests]
        out = [Situation(key=f"msg:{m.pk}", kind="close_request", severity="HIGH", from_message=True,
                         title=f"{m.sender} asks to close a position: {m.text[:150]}", facts={"request": m.body},
                         portfolio_id=m.body["portfolio_id"],
                         target_key=f"position:{m.body['portfolio_id']}:{m.body['instrument_id']}",
                         playbook=[("close_position", {"portfolio_id": m.body["portfolio_id"],
                                                       "instrument_id": m.body["instrument_id"]},
                                    f"requested by {m.sender}: {m.text}"[:500])]) for m in requests]
        others = type(ctx)(now=ctx.now, phase=ctx.phase, inbox=rest, mode=ctx.mode, run=ctx.run, state=ctx.state)
        return out + super().from_messages(others)

    def _exits(self, ctx, portfolios):
        from apps.portfolios.models import PortfolioPosition

        stop = Decimal(str(conf.threshold(self.name, "stop_loss_pct")))
        max_days = conf.threshold(self.name, "max_hold_days")
        out = []
        rows = PortfolioPosition.objects.select_related("instrument__market_state").filter(
            portfolio_id__in=portfolios, quantity__gt=0)
        for position in rows:
            state = getattr(position.instrument, "market_state", None)
            price = Decimal(str(state.reference_price)) if state and state.reference_price else None
            cost = Decimal(str(position.average_cost or 0))
            reason = None
            if price and cost > 0 and price <= cost * (1 - stop / 100):
                reason = f"price {price} is {float((cost - price) / cost * 100):.1f}% below the average cost {cost} (stop {stop}%)"
            opened = _held_since(position.portfolio_id, position.instrument_id)
            if reason is None and opened and ctx.now - opened > timedelta(days=max_days):
                reason = f"held since {opened:%d %b} (more than {max_days} days)"
            if reason is None:
                continue
            out.append(Situation(
                key=f"exit:{position.portfolio_id}:{position.instrument_id}", kind="own_book_exit", severity="HIGH",
                title=f"Own book: sell {position.instrument.symbol}: {reason}"[:200],
                facts={"symbol": position.instrument.symbol, "reason": reason.split(" (")[0][:60]},
                portfolio_id=position.portfolio_id,
                target_key=f"position:{position.portfolio_id}:{position.instrument_id}",
                playbook=[("place_order", {"portfolio_id": position.portfolio_id,
                                           "symbol": position.instrument.symbol, "side": "SELL"},
                           f"own-book exit rule: {reason}")]))
        return out

    def _review(self, ctx, portfolios):
        if ctx.phase != "SESSION" or not clock.passed_today(conf.threshold(self.name, "own_book_from"), ctx.now) \
                or clock.passed_today(conf.threshold(self.name, "own_book_until"), ctx.now):
            return []
        today = clock.today(ctx.now).isoformat()
        return [Situation(
            key=f"book:{today}", kind="own_book_review", severity="LOW", title=f"Daily review of the own book ({today})",
            facts={"date": today, "portfolio_ids": portfolios,  # positions: get_positions (kept out so facts stay stable)
                   "limits": {"max_order_notional": conf.threshold(self.name, "max_order_notional"),
                              "max_open_positions": conf.threshold(self.name, "max_open_positions")}},
            portfolio_id=portfolios[0], target_key=f"book:{portfolios[0]}")]
