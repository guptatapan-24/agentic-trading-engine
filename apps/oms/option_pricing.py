"""Marketable limit prices for option orders on brokers that refuse MARKET orders on options.

Kite (Zerodha) does not accept a plain MARKET order on options: it requires a market-protection band, and FinFlock
Broker mirrors that. So when an engine order for an option would go out as MKT on a Kite session, it is sent as a
LMT order priced through the touch instead:

    buy  limit = ask x (1 + band), rounded UP to the contract tick
    sell limit = bid x (1 - band), rounded DOWN to the contract tick (never below one tick)

`band` is OPTION_MARKETABLE_LIMIT_BAND_PCT percent (default 2). The bid/ask is the latest gateway quote recorded on
the contract's market state (`InstrumentMarketState.quote_bid/quote_ask`) when it is younger than
OPTION_MARKETABLE_LIMIT_QUOTE_MAX_AGE_SECONDS; otherwise the order's reference price stands in for both sides (the
way Kite's own market protection works from the last price). OPTION_MARKETABLE_LIMIT_ALWAYS applies the rule to every
gateway, IBKR included.

Fast exits (1-minute strategies, `fast_exit_mode`): an order that closes a 1-minute strategy's option position gets
more room, OPTION_FAST_EXIT_BAND_PCT percent (default 5) or OPTION_FAST_EXIT_MIN_POINTS rupees (default 1), whichever is
wider. A marketable limit still fills at the best price on offer; the room only lets it fill after the quote it was
priced from has moved, instead of resting until the rebalance timeout. Every other order is priced exactly as before.
"""

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from django.conf import settings
from django.utils import timezone

from apps.market_data.primary import is_kite_session

D = Decimal


def marketable_limit_band():
    """The protection band as a fraction (2 -> 0.02)."""
    raw = getattr(settings, "OPTION_MARKETABLE_LIMIT_BAND_PCT", 2)
    band = D(str(raw if raw not in (None, "") else 2)) / D(100)
    if not band.is_finite() or band < 0 or band >= 1:
        raise ValueError("OPTION_MARKETABLE_LIMIT_BAND_PCT must be at least 0 and below 100")
    return band


def requires_marketable_limit(portfolio, instrument):
    """Whether an option MKT order for this portfolio must be sent as a protected LMT order."""
    if str(getattr(instrument, "asset_class", "") or "").upper() != "OPT":
        return False
    if bool(getattr(settings, "OPTION_MARKETABLE_LIMIT_ALWAYS", False)):
        return True
    return is_kite_session(getattr(portfolio, "gateway_session", None))


def round_to_tick(price, tick, side):
    """Round a limit price onto the tick grid: buys up, sells down (never below one tick)."""
    tick = D(str(tick or 0))
    if tick <= 0:
        tick = D("0.05")
    rounding = ROUND_CEILING if str(side).upper() == "BUY" else ROUND_FLOOR
    steps = (D(str(price)) / tick).to_integral_value(rounding=rounding)
    return max(steps * tick, tick)


def marketable_limit_price(side, *, tick, band=None, bid=None, ask=None, reference_price=None, min_points=None):
    """The protected limit price, or None when no usable price exists. `min_points` widens the room to at least that
    many rupees from the touch (fast exits only)."""
    band = marketable_limit_band() if band is None else D(str(band))
    points = D(str(min_points)) if min_points not in (None, "") else D(0)
    side = str(side).upper()
    if side == "BUY":
        anchor = ask if ask is not None and D(str(ask)) > 0 else reference_price
        if anchor is None or D(str(anchor)) <= 0:
            return None
        anchor = D(str(anchor))
        return round_to_tick(max(anchor * (D(1) + band), anchor + points), tick, "BUY")
    anchor = bid if bid is not None and D(str(bid)) > 0 else reference_price
    if anchor is None or D(str(anchor)) <= 0:
        return None
    anchor = D(str(anchor))
    return round_to_tick(min(anchor * (D(1) - band), anchor - points), tick, "SELL")


FAST_EXIT_MODES = ("AUTO", "ON", "OFF")
FAST_EXIT_AUTO_TIMEFRAMES = frozenset({"1m"})


def fast_exit_strategy(parameters, timeframe):
    """AUTO (the default): on for 1-minute strategies only. ON / OFF force it."""
    mode = str((parameters or {}).get("fast_exit_mode") or "AUTO").strip().upper()
    mode = mode if mode in FAST_EXIT_MODES else "AUTO"
    return mode == "ON" or (mode == "AUTO" and str(timeframe) in FAST_EXIT_AUTO_TIMEFRAMES)


def closes_position(current, target):
    """Whether moving from `current` to `target` only reduces the position (an exit or part of one)."""
    current, target = D(str(current or 0)), D(str(target or 0))
    return current != 0 and current * target >= 0 and abs(target) < abs(current)


def fast_exit_order(strategy_instance_ids, current, target):
    """Whether a planned order is a fast exit: it only reduces the position, and every strategy behind it is fast-exit.
    An order shared with any other strategy (a 5-minute one, say) keeps the normal pricing and timeout."""
    ids = {int(item) for item in strategy_instance_ids or ()}
    if not ids or not closes_position(current, target):
        return False
    from apps.strategies.models import StrategyInstance

    rows = list(StrategyInstance.objects.filter(pk__in=ids).values_list("parameters", "timeframe"))
    return len(rows) == len(ids) and all(fast_exit_strategy(parameters, timeframe) for parameters, timeframe in rows)


def fast_exit_band():
    raw = getattr(settings, "OPTION_FAST_EXIT_BAND_PCT", 5)
    band = D(str(raw if raw not in (None, "") else 5)) / D(100)
    if not band.is_finite() or band < 0 or band >= 1:
        raise ValueError("OPTION_FAST_EXIT_BAND_PCT must be at least 0 and below 100")
    return max(band, marketable_limit_band())


def fast_exit_min_points():
    raw = getattr(settings, "OPTION_FAST_EXIT_MIN_POINTS", 1)
    points = D(str(raw if raw not in (None, "") else 1))
    return points if points.is_finite() and points >= 0 else D(1)


def latest_quote(instrument, *, at=None):
    """The latest recorded gateway (bid, ask) for an instrument, or (None, None) when absent or too old."""
    from apps.market_streams.models import InstrumentMarketState

    state = InstrumentMarketState.objects.filter(instrument=instrument).only(
        "quote_bid", "quote_ask", "quote_observed_at",
    ).first()
    if state is None or state.quote_observed_at is None or state.quote_ask is None or state.quote_bid is None:
        return None, None
    max_age = float(getattr(settings, "OPTION_MARKETABLE_LIMIT_QUOTE_MAX_AGE_SECONDS", 120))
    age = ((at or timezone.now()) - state.quote_observed_at).total_seconds()
    if age < 0 or age > max_age:
        return None, None
    return D(state.quote_bid), D(state.quote_ask)


def protected_option_order(portfolio, instrument, side, order_type, limit_price, reference_price, *, fast_exit=False):
    """Apply the option market-protection rule to one planned order.

    Returns `(order_type, limit_price, evidence)`; `evidence` is None when the order is left unchanged. Only an
    option MKT order on a Kite session (or with OPTION_MARKETABLE_LIMIT_ALWAYS) is converted. When no price at all is
    available the order is left as MKT, and the broker's own protection decides. `fast_exit` (see `fast_exit_order`)
    prices it with the wider fast-exit room.
    """
    if str(order_type or "").upper() != "MKT" or not requires_marketable_limit(portfolio, instrument):
        return order_type, limit_price, None
    bid, ask = latest_quote(instrument)
    band = fast_exit_band() if fast_exit else marketable_limit_band()
    min_points = fast_exit_min_points() if fast_exit else None
    price = marketable_limit_price(
        side, tick=getattr(instrument, "min_tick", None), band=band, bid=bid, ask=ask, reference_price=reference_price,
        min_points=min_points,
    )
    if price is None:
        return order_type, limit_price, None
    touch = ask if str(side).upper() == "BUY" else bid
    evidence = {
        "rule": "OPTION_MARKETABLE_LIMIT",
        "band_pct": str(band * 100),
        "basis": "BID_ASK" if touch is not None and touch > 0 else "REFERENCE_PRICE",
        "bid": None if bid is None else str(bid),
        "ask": None if ask is None else str(ask),
        "reference_price": None if reference_price is None else str(reference_price),
        "tick": str(getattr(instrument, "min_tick", "")),
        "limit_price": str(price),
        **({"fast_exit": True, "min_points": str(min_points)} if fast_exit else {}),
    }
    return "LMT", price, evidence
