"""Drift log of the margin model against Kite (margin plan M4): store, prune and summarise by week.

Every Kite basket-margin answer the paper broker gets is stored next to the model's figure for the same basket.
The weekly summary shows how far the model sits from Kite; the model reading more than 1 % below Kite is an alert
(it would let the paper funds check pass orders Zerodha refuses). Each short option order's exposure, divided by
its NSE rate and quantity, is the price Kite used as the exposure base: compared with the previous close and the
spot it settles margin plan D1."""

import statistics
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from . import market_calendar as cal
from .margin_model import DEFAULT_CONFIG, year_frac

ALERT_PCT = Decimal("-1")
RETENTION_DAYS = 90


def _dec(value):
    return None if value is None else Decimal(str(value))


def exposure_bases(kite_orders, legs, markets, now, cfg=DEFAULT_CONFIG):
    """[{tradingsymbol, base, rate, prev_close, spot, expiry_day?}] for short option orders Kite reported."""
    by_symbol = {row.get("tradingsymbol"): row for row in kite_orders or []}
    by_underlying = {item.get("underlying"): item for item in markets or []}
    today = cal.to_ist(now).date()
    out = []
    for contract, inst, qty, _price in legs:
        row = by_symbol.get(inst.tradingsymbol)
        if row is None or qty >= 0 or inst.instrument_type not in {"CE", "PE"}:
            continue
        market = by_underlying.get(contract.get("trading_class") or contract.get("symbol") or "")
        exposure = float(row.get("exposure") or 0)
        if market is None or exposure <= 0:
            continue
        prev_close, strike = float(market["prev_close"]), float(inst.strike)
        otm = (strike / prev_close - 1) if inst.instrument_type == "CE" else (1 - strike / prev_close)
        if year_frac(now, inst.expiry) > 0.75:
            rate = cfg.elm_long_dated
        else:
            rate = cfg.elm_deep_otm if otm > cfg.deep_otm_threshold else cfg.elm_index
        item = {"tradingsymbol": inst.tradingsymbol, "base": round(exposure / (rate * abs(float(qty))), 2),
                "rate": rate, "prev_close": prev_close, "spot": float(market["spot"])}
        if inst.expiry == today:
            item["expiry_day"] = True  # Kite may carry the extra 2 % ELM here: left out of the D1 ratios
        out.append(item)
    return out


def record(context, legs, kite_parts, kite_data, model, now):
    """Store one sample. legs: [(contract, inst, signed qty, price)] as given to the model."""
    from gateway_service.models import MarginDriftSample

    _prune(now)
    kite_total, model_total = Decimal(kite_parts["total"]), Decimal(model["total"])
    gap = model_total - kite_total
    gap_pct = (gap / kite_total * 100).quantize(Decimal("0.0001")) if kite_total > 0 else None
    prices = model.get("prices") or [None] * len(legs)
    kite_orders = [{key: row.get(key) for key in ("tradingsymbol", "span", "exposure", "option_premium",
                                                   "additional", "total")} for row in kite_data.get("orders") or []]
    return MarginDriftSample.objects.create(
        created_at=now, context=context,
        legs=[{"tradingsymbol": inst.tradingsymbol, "quantity": format(Decimal(qty).normalize(), "f"),
               "price": None if price is None else format(Decimal(str(price)).normalize(), "f")}
              for (_contract, inst, qty, _p), price in zip(legs, prices)],
        market=model.get("market") or [],
        kite_span=_dec(kite_parts.get("span")), kite_exposure=_dec(kite_parts.get("exposure")),
        kite_additional=_dec(kite_parts.get("additional")), kite_total=kite_total,
        model_span=_dec(model.get("span")), model_exposure=_dec(model.get("exposure")),
        model_additional=_dec(model.get("additional")), model_total=model_total, gap=gap, gap_pct=gap_pct,
        exposure_bases=exposure_bases(kite_orders, legs, model.get("market"), now), kite_orders=kite_orders)


def _prune(now):
    """One indexed delete per sample; samples come at most once per Kite call (30 s cache per basket)."""
    from gateway_service.models import MarginDriftSample

    MarginDriftSample.objects.filter(created_at__lt=now - timedelta(days=RETENTION_DAYS)).delete()


def _week_start(moment):
    local = cal.to_ist(moment).date()
    return local - timedelta(days=local.weekday())


def drift_summary(weeks=8, now=None):
    """Per IST week (Monday first), oldest first: samples and the model's gap to Kite in % of Kite."""
    from gateway_service.models import MarginDriftSample

    now = now or datetime.now(timezone.utc)
    first = _week_start(now) - timedelta(weeks=weeks - 1)
    since = datetime.combine(first, datetime.min.time(), tzinfo=cal.IST)
    grouped = {}
    for created_at, gap_pct, bases in MarginDriftSample.objects.filter(created_at__gte=since).order_by(
            "created_at").values_list("created_at", "gap_pct", "exposure_bases"):
        grouped.setdefault(_week_start(created_at), []).append((gap_pct, bases or []))
    rows = []
    for week in sorted(grouped):
        items = grouped[week]
        gaps = [float(gap) for gap, _bases in items if gap is not None]
        bases = [base for _gap, group in items for base in group if not base.get("expiry_day")]
        ratio = (lambda key: round(statistics.median(b["base"] / b[key] for b in bases), 4) if bases else None)
        below = sum(1 for gap in gaps if gap < float(ALERT_PCT))
        rows.append({"week": week.isoformat(), "samples": len(items),
                     "mean_gap_pct": round(statistics.fmean(gaps), 4) if gaps else None,
                     "median_gap_pct": round(statistics.median(gaps), 4) if gaps else None,
                     "min_gap_pct": round(min(gaps), 4) if gaps else None,
                     "max_gap_pct": round(max(gaps), 4) if gaps else None,
                     "below_minus_1pct": below, "alert": below > 0, "short_orders": len(bases),
                     "exposure_base_vs_prev_close": ratio("prev_close"), "exposure_base_vs_spot": ratio("spot")})
    latest = rows[-1] if rows and rows[-1]["week"] == _week_start(now).isoformat() else None
    return {"weeks": rows, "alert": bool(latest and latest["alert"]), "alert_threshold_pct": float(ALERT_PCT),
            "generated_at": now.isoformat()}
