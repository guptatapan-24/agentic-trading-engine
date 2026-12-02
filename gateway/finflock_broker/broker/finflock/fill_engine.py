"""Pure fill-engine helpers (no database): ticks, depth walking, trade-through checks."""

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

BPS = Decimal("0.0001")


def round_to_tick(price, tick, mode="nearest"):
    price, tick = Decimal(str(price)), Decimal(str(tick or "0.05"))
    if tick <= 0:
        return price
    rounding = {"up": ROUND_CEILING, "down": ROUND_FLOOR}.get(mode, ROUND_HALF_UP)
    return ((price / tick).to_integral_value(rounding=rounding) * tick).quantize(tick)


def on_tick(price, tick):
    if tick is None or Decimal(str(tick)) <= 0:
        return True
    return (Decimal(str(price)) % Decimal(str(tick))) == 0


def floor_to_lot(quantity, lot):
    lot = Decimal(int(lot or 1))
    return (Decimal(quantity) / lot).to_integral_value(rounding=ROUND_FLOOR) * lot


def slipped(price, side, bps, tick):
    """A price made worse by `bps` basis points, rounded away from the trader to the tick."""
    factor = Decimal(1) + Decimal(str(bps)) * BPS if side == "BUY" else Decimal(1) - Decimal(str(bps)) * BPS
    return round_to_tick(Decimal(price) * factor, tick, "up" if side == "BUY" else "down")


def within_cap(price, side, cap):
    if cap is None:
        return True
    return price <= cap if side == "BUY" else price >= cap


def walk_depth(levels, side, quantity, *, cap=None, lot=1):
    """Take liquidity level by level (best first) up to `quantity`, never through `cap`.

    Returns ([(price, qty)], remaining). Each level's take is floored to the lot.
    """
    remaining, fills = Decimal(quantity), []
    for price, available in levels:
        if remaining <= 0:
            break
        if not within_cap(price, side, cap):
            break
        take = floor_to_lot(min(remaining, Decimal(available)), lot)
        if take <= 0:
            continue
        fills.append((Decimal(price), take))
        remaining -= take
    return fills, remaining


def trade_through_quantity(quote, side, limit, tick):
    """Displayed quantity that trades THROUGH a resting limit (a touch does not fill).

    Buy at L: asks at <= L - tick, else the last trade if LTP < L.
    Sell at L: bids at >= L + tick, else the last trade if LTP > L.
    Returns (quantity, reason) with reason 'depth', 'last_trade' or None.
    """
    tick = Decimal(str(tick or "0.05"))
    if side == "BUY":
        through = [(p, q) for p, q in quote.asks if p <= limit - tick]
    else:
        through = [(p, q) for p, q in quote.bids if p >= limit + tick]
    if through:
        return Decimal(sum(q for _p, q in through)), "depth"
    ltp = quote.last_price
    if ltp is not None and ((side == "BUY" and ltp < limit) or (side == "SELL" and ltp > limit)):
        return Decimal(quote.last_quantity or 0), "last_trade"
    return Decimal(0), None
