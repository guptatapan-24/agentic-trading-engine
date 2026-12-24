"""The Trader's order tools (phase 4). Every order goes through the platform's manual-order view, so it gets the same
validation, idempotency, pre-trade risk checks, kill switches and paper/live routing as an order a person places, and
is recorded with origin AGENT (source "AGENT:trader") instead of MANUAL.

The model only chooses WHAT to trade and why. Code decides everything else:
- quantity: from AGENTS_TRADER_THRESHOLDS.max_order_notional and the price (whole shares or whole contracts);
- price: a limit at the touch (ask for a buy, bid for a sell) from a fresh quote, on the tick grid;
- where: the Trader's own book only on paper portfolios listed in AGENTS_TRADER_PORTFOLIO_IDS; never an instrument a
  strategy holds there; no short selling; at most `max_open_positions` positions.
`close_position` closes a position no strategy owns (a stray leg found by reconciliation, an unmanaged position) and
is HIGH risk, so a person approves it unless configured otherwise.
"""
from decimal import ROUND_DOWN, Decimal

from django.utils import timezone

from apps.agents import conf, engine

from . import Tool, obj, register
from .actions import INT, REASON, STR, ActionSpec, Target, ToolError

OPEN_INTENT_STATES = {"QUEUED", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "UNKNOWN", "BROKER_BLOCKED",
                      "CANCEL_PENDING"}


def _instrument(args):
    from apps.instruments.models import Instrument

    query = Instrument.objects.select_related("market_state")
    if args.get("instrument_id"):
        item = query.filter(pk=args["instrument_id"]).first()
    else:
        item = query.filter(symbol__iexact=str(args.get("symbol") or "")).order_by("pk").first()
    if item is None:
        raise ToolError("INSTRUMENT_NOT_FOUND")
    if not item.active or not item.tradable:
        raise ToolError("INSTRUMENT_NOT_TRADABLE")
    return item


def touch_price(instrument, side):
    """Limit price at the touch from a fresh, usable quote, on the tick grid. Raises ToolError without one."""
    from apps.oms.option_pricing import round_to_tick

    state = getattr(instrument, "market_state", None)
    if state is None or not state.is_usable(timezone.now()):
        raise ToolError("NO_FRESH_QUOTE")
    price = (state.quote_ask if side == "BUY" else state.quote_bid) or state.reference_price
    if not price or price <= 0:
        raise ToolError("NO_PRICE")
    tick = Decimal(str(getattr(instrument, "min_tick", None) or "0.05"))
    return Decimal(round_to_tick(price, tick, side)).quantize(tick.normalize())


def _whole(quantity, instrument):
    lot = Decimal(str(getattr(instrument, "lot_size", None) or 1)) if instrument.asset_class == "OPT" else Decimal(1)
    lots = (quantity / lot).to_integral_value(rounding=ROUND_DOWN)
    return lots * lot


def _strategy_holds(portfolio_id, instrument_id):
    from apps.strategies.models import StrategyAttributedPosition

    return StrategyAttributedPosition.objects.filter(portfolio_id=portfolio_id, instrument_id=instrument_id) \
        .exclude(quantity=0).exists()


def _position(portfolio_id, instrument_id):
    from apps.portfolios.models import PortfolioPosition

    row = PortfolioPosition.objects.filter(portfolio_id=portfolio_id, instrument_id=instrument_id).first()
    return Decimal(str(row.quantity)) if row else Decimal(0)


def _working_order(portfolio_id, instrument_id):
    from apps.oms.models import Order

    return Order.objects.filter(intent__portfolio_id=portfolio_id, intent__instrument_id=instrument_id,
                                status__in=OPEN_INTENT_STATES).exists()


def _paper(portfolio):
    from apps.execution.modes import execution_mode_for_portfolio

    try:
        return str(execution_mode_for_portfolio(portfolio, require_session=False)) == "PAPER"
    except Exception:
        return False


class PlaceOrderSpec(ActionSpec):
    """An order for the Trader's own paper book."""

    def resolve(self, args):
        from apps.portfolios.models import PortfolioPosition, TradingPortfolio

        side = str(args.get("side") or "").upper()
        if side not in {"BUY", "SELL"}:
            raise ToolError("SIDE_MUST_BE_BUY_OR_SELL")
        try:
            portfolio_id = int(args.get("portfolio_id"))
        except (TypeError, ValueError):
            raise ToolError("PORTFOLIO_REQUIRED") from None
        if portfolio_id not in conf.trader_portfolios():
            raise ToolError("NOT_A_TRADER_PORTFOLIO")
        portfolio = TradingPortfolio.objects.select_related("gateway_session").filter(pk=portfolio_id).first()
        if portfolio is None:
            raise ToolError("PORTFOLIO_NOT_FOUND")
        if not _paper(portfolio):
            raise ToolError("OWN_BOOK_IS_PAPER_ONLY")
        instrument = _instrument(args)
        if instrument.asset_class not in {"STK", "ETF"}:
            raise ToolError("OWN_BOOK_TRADES_STOCKS_ONLY")
        if _strategy_holds(portfolio_id, instrument.pk):
            raise ToolError("A_STRATEGY_HOLDS_THIS_INSTRUMENT")
        if _working_order(portfolio_id, instrument.pk):
            raise ToolError("ORDER_ALREADY_WORKING")
        held = _position(portfolio_id, instrument.pk)
        price = touch_price(instrument, side)
        cap = Decimal(str(conf.threshold("trader", "max_order_notional")))
        if side == "BUY":
            if held < 0:
                raise ToolError("SHORT_POSITIONS_ARE_NOT_ALLOWED")
            open_positions = PortfolioPosition.objects.filter(portfolio_id=portfolio_id).exclude(quantity=0) \
                .exclude(instrument_id=instrument.pk).count()
            if not held and open_positions >= conf.threshold("trader", "max_open_positions"):
                raise ToolError("MAX_OPEN_POSITIONS")
            quantity = _whole(cap / price, instrument)
        else:
            if held <= 0:
                raise ToolError("NOTHING_TO_SELL_NO_SHORTING")
            quantity = held  # a sell always closes the whole own-book position
        if quantity <= 0:
            raise ToolError("ORDER_TOO_SMALL_FOR_THE_NOTIONAL_CAP")
        arguments = {"portfolio_id": portfolio_id, "instrument_id": instrument.pk, "symbol": instrument.symbol,
                     "side": side, "quantity": str(quantity), "limit_price": str(price)}
        return Target(key=f"position:{portfolio_id}:{instrument.pk}",
                      label=f"{side} {quantity.normalize():f} {instrument.symbol} @ {price} (own book)",
                      portfolio_id=portfolio_id, arguments=arguments)

    def execute(self, action):
        return place(action)

    def verify(self, action):
        return verify_intent(action)


class ClosePositionSpec(ActionSpec):
    """Close a position that no strategy owns."""

    def resolve(self, args):
        from apps.portfolios.models import TradingPortfolio

        portfolio = TradingPortfolio.objects.filter(pk=args.get("portfolio_id")).first()
        if portfolio is None:
            raise ToolError("PORTFOLIO_NOT_FOUND")
        instrument = _instrument(args)
        if _strategy_holds(portfolio.pk, instrument.pk):
            raise ToolError("A_STRATEGY_OWNS_THIS_POSITION_USE_ITS_FLATTEN")
        if _working_order(portfolio.pk, instrument.pk):
            raise ToolError("ORDER_ALREADY_WORKING")
        held = _position(portfolio.pk, instrument.pk)
        if held == 0:
            raise ToolError("NO_POSITION")
        side = "SELL" if held > 0 else "BUY"
        price = touch_price(instrument, side)
        quantity = abs(held)
        arguments = {"portfolio_id": portfolio.pk, "instrument_id": instrument.pk, "symbol": instrument.symbol,
                     "side": side, "quantity": str(quantity), "limit_price": str(price)}
        return Target(key=f"position:{portfolio.pk}:{instrument.pk}",
                      label=f"close {held.normalize():f} {instrument.symbol} in {portfolio.name}: {side} @ {price}",
                      portfolio_id=portfolio.pk, arguments=arguments)

    def execute(self, action):
        return place(action)

    def verify(self, action):
        return verify_intent(action)


def place(action):
    from apps.core.views import orders

    a = action.arguments
    body = {"portfolio_id": a["portfolio_id"], "instrument_id": a["instrument_id"], "side": a["side"],
            "quantity": a["quantity"], "order_type": "LMT", "limit_price": a["limit_price"], "time_in_force": "DAY"}
    return engine.call_view(orders, "POST", "/api/v1/orders/", agent=action.agent, body=body,
                            idempotency_key=f"agent-{action.idempotency_key}")


def verify_intent(action):
    from apps.oms.models import OrderIntent

    data = (action.result or {}).get("data") or {}
    intent_id = data.get("intent_id") or data.get("id")
    intent = OrderIntent.objects.filter(pk=intent_id).first() if intent_id else None
    if intent is None:
        return {"as_expected": False, "note": "no order intent in the engine's answer"}
    return {"intent_id": intent.pk, "origin": intent.origin, "operation_status": intent.operation_status,
            "as_expected": intent.origin == "AGENT" and intent.operation_status not in {"FAILED", "REJECTED"}}


for _tool in [
    Tool("place_order", "Buy or sell a stock in your own paper book. Code sets the quantity (notional cap) and a limit "
         "price at the touch; you choose the stock, the side and the reason. A sell closes your whole position.",
         obj({"portfolio_id": INT, "symbol": STR, "side": {"type": "string", "enum": ["BUY", "SELL"]},
              "reason": REASON}, ["portfolio_id", "symbol", "side", "reason"]), "ACTION", PlaceOrderSpec(), "MEDIUM",
         ("trader",)),
    Tool("close_position", "Close a position that no strategy owns (a stray leg or an unmanaged position). Code sets "
         "the side, quantity and a limit price at the touch.",
         obj({"portfolio_id": INT, "instrument_id": INT, "reason": REASON}, ["portfolio_id", "instrument_id", "reason"]),
         "ACTION", ClosePositionSpec(), "HIGH", ("trader",)),
]:
    register(_tool)
