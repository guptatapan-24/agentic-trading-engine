"""One trade worked out in full, so the Assistant can explain why it made or lost money without doing arithmetic itself (R3).

For every leg: bought or sold, entry price, price now (open trade, from the live monitor) or exit price (closed trade), and
its result in money. For an option structure with one expiry: the credit or debit, the most it can make and lose, the
break-even levels, where the index is now against the strikes, and what the trade would be worth at expiry at a few index
levels. Everything is computed here, from stored rows only; nothing calls a broker.
"""
from decimal import Decimal

from django.utils import timezone

from .facts import fact, number, plain_leg

ZERO = Decimal(0)


def _f(value):
    return None if value is None else float(value)


def _sign(leg):
    return 1 if str(leg.entry_side).upper() == "BUY" else -1


def _kind(leg):
    return {"C": "call", "P": "put"}.get(leg.right or "", "")


def _name(leg):
    kind = _kind(leg)
    return f"{number(leg.strike):g} {kind}" if leg.strike is not None and kind else leg.symbol


def _intrinsic(leg, level):
    strike = float(leg.strike)
    return max(level - strike, 0.0) if leg.right == "C" else max(strike - level, 0.0)


def payoff(legs, level):
    """Result at expiry (before charges) if the index finishes at `level`: every leg settles at its intrinsic value."""
    total = 0.0
    for leg, quantity in legs:
        total += _sign(leg) * quantity * float(leg.multiplier or 1) * (_intrinsic(leg, level) - float(leg.entry_avg_price))
    return total


def shape(legs):
    """The usual name of a four-leg shape, from the legs themselves, or None. Iron butterfly: the sold put and call share
    one strike; iron condor: they are at different strikes; both with a bought put below and a bought call above."""
    if len(legs) != 4:
        return None
    sold = [leg for leg, _ in legs if _sign(leg) < 0]
    bought = [leg for leg, _ in legs if _sign(leg) > 0]
    if len(sold) != 2 or len(bought) != 2 or {l.right for l in sold} != {"C", "P"} or {l.right for l in bought} != {"C", "P"}:
        return None
    sp, sc = (next(l for l in sold if l.right == r) for r in ("P", "C"))
    bp, bc = (next(l for l in bought if l.right == r) for r in ("P", "C"))
    if not (float(bp.strike) < float(sp.strike) <= float(sc.strike) < float(bc.strike)):
        return None
    return "iron butterfly" if float(sp.strike) == float(sc.strike) else "iron condor"


def structure(legs):
    """Credit, most it can make and lose, break-evens and an expiry table, for option legs with strikes and one expiry.
    `legs` is [(leg, open quantity)]. Returns None when the legs do not form such a structure."""
    if not legs or any(leg.strike is None or leg.right not in ("C", "P") for leg, _ in legs):
        return None
    if len({leg.expiration for leg, _ in legs}) != 1:
        return None
    strikes = sorted({float(leg.strike) for leg, _ in legs})
    gap = max([b - a for a, b in zip(strikes, strikes[1:])] or [strikes[0] * 0.02])
    points = [strikes[0] - gap, *strikes, strikes[-1] + gap]
    values = [payoff(legs, p) for p in points]
    # Beyond the outer strikes the result moves in a straight line: it is capped only when that line is flat. (Below the
    # lowest strike the index cannot pass 0, but that is so far away that it counts as not capped.)
    up, down = values[-1] - values[-2], values[0] - values[1]
    most, least = max(values), min(values)
    profit_unlimited = up > 1e-6 or down > 1e-6
    loss_unlimited = up < -1e-6 or down < -1e-6
    breakevens = []
    for (a, va), (b, vb) in zip(zip(points, values), zip(points[1:], values[1:])):
        if va == 0:
            breakevens.append(a)
        elif (va < 0 < vb) or (vb < 0 < va):
            breakevens.append(a + (b - a) * (-va) / (vb - va))
    cash = -sum(_sign(leg) * quantity * float(leg.multiplier or 1) * float(leg.entry_avg_price) for leg, quantity in legs)
    return {"shape": shape(legs) or "other", "credit_received": round(cash, 2) if cash > 0 else None, "debit_paid": round(-cash, 2) if cash < 0 else None,
            "most_it_can_make": "no fixed limit" if profit_unlimited else round(most, 2),
            "most_it_can_lose": "very large (not capped by a bought option)" if loss_unlimited else round(-least, 2) if least < 0 else 0.0,
            "break_even_levels": sorted({round(b, 2) for b in breakevens}), "strikes": strikes,
            "expiry": min(leg.expiration for leg, _ in legs).isoformat() if legs[0][0].expiration else None}


def _zone(level, strikes):
    """Where the index is against the strikes, in words."""
    below, above = [s for s in strikes if s <= level], [s for s in strikes if s > level]
    if not below:
        return f"below the lowest strike ({strikes[0]:g})"
    if not above:
        return f"above the highest strike ({strikes[-1]:g})"
    return f"between the {below[-1]:g} and {above[0]:g} strikes"


def expiry_table(legs, strikes, spot):
    """The result at expiry at the index now, at every strike, and one step beyond the outer strikes."""
    gap = max([b - a for a, b in zip(strikes, strikes[1:])] or [strikes[0] * 0.02])
    levels = sorted({strikes[0] - gap, *strikes, strikes[-1] + gap, *([round(spot, 2)] if spot else [])})
    return [{"index_at_expiry": round(level, 2), "result_before_charges": round(payoff(legs, level), 2),
             "is_index_now": bool(spot) and abs(level - round(spot, 2)) < 0.01} for level in levels]


def latest_snapshot(episode):
    from apps.intelligence.models import EpisodeLiveSnapshot

    return EpisodeLiveSnapshot.objects.filter(episode=episode).order_by("-observed_at").first()


def of_episode(episode, now=None):
    """The full breakdown of one trade, open or closed, as a fact for the Assistant."""
    now = now or timezone.now()
    legs = list(episode.legs.all())
    snap = latest_snapshot(episode) if episode.status == "OPEN" else None
    marks = (snap.marks or {}) if snap else {}
    spot = _f((snap.distances or {}).get("underlying")) if snap else None
    rows, legs_total, open_legs = [], 0.0, []
    for leg in legs:
        quantity = float(leg.entry_quantity - leg.exit_quantity)
        multiplier = float(leg.multiplier or 1)
        entry = float(leg.entry_avg_price)
        row = {"leg": _name(leg), "action": "Bought" if _sign(leg) > 0 else "Sold", "quantity": number(leg.entry_quantity),
               "entry_price": number(entry), "plain": plain_leg(leg)}
        result = 0.0
        if leg.exit_quantity:
            exit_price = float(leg.exit_avg_price)
            row["exit_price"] = number(exit_price)
            result += _sign(leg) * float(leg.exit_quantity) * multiplier * (exit_price - entry)
        if quantity:
            open_legs.append((leg, quantity))
            price = (marks.get(leg.symbol) or {}).get("price")
            if price is not None:
                row["price_now"] = number(price)
                result += _sign(leg) * quantity * multiplier * (float(price) - entry)
            else:
                row["price_now"] = None
        row["result"] = number(result)
        legs_total += result
        rows.append(row)
    charges = float(episode.commissions or 0)
    priced = all(row.get("price_now") is not None for row in rows if "price_now" in row)
    data = {"trade": episode.pk, "strategy": episode.instance_name, "instrument": episode.instrument_symbol, "status": episode.status.lower(),
            "mode": episode.execution_mode.lower(), "currency": episode.currency, "opened": episode.opened_at.isoformat(),
            "closed": episode.closed_at.isoformat() if episode.closed_at else None, "legs": rows,
            "legs_total": number(legs_total) if priced else None, "charges": number(charges),
            "result_after_charges": number(legs_total - charges) if priced else None}
    if episode.status == "OPEN":
        data.update(prices_as_of=snap.observed_at.isoformat() if snap else None,
                    prices=(snap.quote_freshness.lower() if snap else "unavailable"),
                    index_now=number(spot), monitor_result=number(snap.mark_pnl) if snap else None)
    else:
        data["exit_reason"] = (episode.exit_reason or "").replace("_", " ").lower() or None
        data["recorded_result"] = number(episode.net_pnl)
    shape = structure(open_legs or [(leg, float(leg.entry_quantity)) for leg in legs])
    if shape:
        data["structure"] = shape
        if spot:
            data["index_zone"] = _zone(spot, shape["strikes"])
            data["if_index_stays_here_until_expiry"] = number(payoff(open_legs, spot)) if open_legs else None
        data["expiry_table"] = expiry_table(open_legs or [(leg, float(leg.entry_quantity)) for leg in legs], shape["strikes"], spot)
    return fact(f"{episode.instance_name}: the trade in numbers", data, source="Trade record and live monitor",
                link=f"/intelligence/episodes/{episode.pk}/report", as_of=snap.observed_at if snap else now)
