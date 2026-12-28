"""Margin model on live broker data: turns broker legs and quotes into `margin_model` inputs.

Used where Kite's own number is missing or not enough (margin plan phase M4):
* the paper broker's margin when Kite basket margins fail (replaces the old 15 % of notional rule);
* the Kite simulator's basket margins;
* the drift log (model next to every Kite answer) and the capital plan of `margins/basket/`.

Market inputs per underlying: spot = last price; previous close = the underlying quote's close (Kite's previous
session close), else the last daily close before today; daily sigma = EWMA (lambda 0.995) of daily closes, so the
scan range widens in volatile periods. With no daily closes the scan range sits at its 9.3 % floor.
Leg prices are the latest quotes; a leg with no price cannot be margined by the model (ModelUnavailable).
"""

import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from . import market_calendar as cal
from .margin_model import (
    Leg, MarginConfig, MarketSnapshot, ScenarioSpanEngine, ZerodhaMarginCalculator, calculator_charges, ewma_vol,
    plan_capital,
)

logger = logging.getLogger(__name__)
HISTORY_DAYS = 260          # trading days of closes for the EWMA sigma
RETRY_SECONDS = 600         # a failed history fetch is retried after this long


class ModelUnavailable(Exception):
    """The model cannot margin this basket (no price for a leg, no spot for an underlying)."""


def money(value):
    return Decimal(str(round(float(value), 2))).quantize(Decimal("0.01"))


class KiteAnchoredCalculator(ZerodhaMarginCalculator):
    """The model scaled to Kite's level for this basket, so stress cases move from Kite's figure (notebook §12)."""

    def __init__(self, scale, cfg):
        super().__init__(ScenarioSpanEngine(cfg), cfg)
        self.scale = scale

    def margin(self, legs, mkt, standalone=True):
        result = super().margin(legs, mkt, standalone)
        return replace(result, engine="kite-anchored", span=result.span * self.scale,
                       exposure=result.exposure * self.scale, expiry_day_elm=result.expiry_day_elm * self.scale,
                       standalone_total=result.standalone_total * self.scale)


class ModelMargin:
    def __init__(self, market, charges, *, holidays=frozenset(), clock=None, config=None):
        self.market, self.charges, self.holidays = market, charges, holidays
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.config = config or MarginConfig.from_env()
        self.calc = ZerodhaMarginCalculator(cfg=self.config)
        self._closes = {}  # (underlying conid, IST date) -> (closes or None, fetched at)

    # ------------------------------------------------------------------ inputs
    def _closes_before(self, underlying_conid, contract, today):
        key = (underlying_conid, today)
        cached = self._closes.get(key)
        now = self.clock()
        if cached is not None and (cached[0] is not None or (now - cached[1]).total_seconds() < RETRY_SECONDS):
            return cached[0]
        closes = None
        fetch = getattr(self.market, "underlying_daily_closes", None)
        if fetch is not None:
            try:
                rows = fetch(contract, today - timedelta(days=1), HISTORY_DAYS) or []
                closes = [float(value) for value in rows if value] or None
            except Exception as exc:  # noqa: BLE001 -- the model still runs at the scan floor
                logger.info("finflock margin model: no daily closes for %s: %s", underlying_conid, type(exc).__name__)
        if len(self._closes) > 64:
            self._closes.clear()
        self._closes[key] = (closes, now)
        return closes

    def snapshot(self, contract):
        """(MarketSnapshot, inputs dict) for a derivative's underlying, now."""
        now = self.clock()
        today = cal.to_ist(now).date()
        conid = int(contract.get("underlying_conid") or 0)
        spot = self.market.underlying_price(contract)
        if not spot:
            raise ModelUnavailable(f"no price for the underlying of {contract.get('local_symbol')}")
        spot = float(spot)
        closes = self._closes_before(conid, contract, today)
        underlying = self.market.resolve(conid) if conid else None
        quote = self.market.cached_quote(underlying.token) if underlying is not None else None
        if quote is not None and quote.close:
            prev_close, source = float(quote.close), "quote"
        elif closes:
            prev_close, source = closes[-1], "daily_close"
        else:
            prev_close, source = spot, "spot"
        sigma_daily = sigma_annual = None
        if closes and len(closes) >= 2:
            sigma_daily, sigma_annual = ewma_vol(closes)
        mkt = MarketSnapshot(now=now, spot=spot, prev_close=prev_close, sigma_daily=sigma_daily,
                             sigma_annual=sigma_annual)
        inputs = {"underlying": contract.get("trading_class") or contract.get("symbol") or "", "spot": spot,
                  "prev_close": prev_close, "prev_close_source": source,
                  "sigma_daily": round(sigma_daily, 6) if sigma_daily is not None else None,
                  "psr_points": round(mkt.psr(self.config), 2), "closes": len(closes or [])}
        return mkt, inputs

    def _price(self, inst, price):
        if price:
            return float(price)
        quote = self.market.cached_quote(inst.token)
        if quote is None or not quote.last_price:
            try:
                quote = self.market.quote(inst)
            except Exception:  # noqa: BLE001
                quote = None
        if quote is None or not quote.last_price:
            raise ModelUnavailable(f"no price for {inst.tradingsymbol}")
        return float(quote.last_price)

    def groups(self, legs, prices=None):
        """legs [(contract, inst, signed qty, price or None)] -> [(contract, [Leg])] per underlying.
        `prices`, when given, receives the price used for each leg, in input order."""
        grouped = {}
        for contract, inst, qty, price in legs:
            if not qty:
                if prices is not None:
                    prices.append(None)
                continue
            if inst is None or inst.instrument_type not in {"CE", "PE", "FUT"} or inst.expiry is None:
                raise ModelUnavailable(f"the model margins index options and futures only: {contract.get('local_symbol')}")
            leg = Leg(underlying=inst.name, expiry=inst.expiry, kind=inst.instrument_type, strike=float(inst.strike or 0),
                      qty=int(qty), price=self._price(inst, price), lot_size=int(inst.lot_size or 0))
            if prices is not None:
                prices.append(leg.price)
            key = int(contract.get("underlying_conid") or 0)
            grouped.setdefault(key, (contract, []))[1].append(leg)
        return list(grouped.values())

    # -------------------------------------------------------------- answers
    def basket(self, legs):
        """Margin of these legs on their own, summed over underlyings (no offset across underlyings)."""
        totals = dict.fromkeys(("span", "exposure", "additional", "premium_paid", "premium_received"), 0.0)
        markets, prices = [], []
        for contract, group in self.groups(legs, prices):
            mkt, inputs = self.snapshot(contract)
            try:
                result = self.calc.margin(group, mkt, standalone=False)
            except ValueError as exc:
                raise ModelUnavailable(str(exc)) from None
            totals["span"] += result.span
            totals["exposure"] += result.exposure
            totals["additional"] += result.expiry_day_elm
            totals["premium_paid"] += result.premium_paid
            totals["premium_received"] += result.premium_received
            markets.append(inputs)
        out = {name: money(value) for name, value in totals.items()}
        out["total"] = out["span"] + out["exposure"] + out["additional"]
        out["source"] = "model"
        out["market"] = markets
        out["prices"] = prices
        return out

    def plan(self, legs, *, kite_blocked=None):
        """Capital plan of these legs (notebook `plan_capital`), anchored to Kite's figure when there is one.

        Held into expiry day unless every short option already expires today (its expiry-day ELM is then already in
        the margin). Mixed expiries count the add-on on every short unit: the safe side."""
        charges = calculator_charges(self.charges, "OPT")
        groups = [(contract, group, *self.snapshot(contract)) for contract, group in self.groups(legs)]
        model_blocked = 0.0
        for _contract, group, mkt, _inputs in groups:
            try:
                model_blocked += self.calc.margin(group, mkt, standalone=False).blocked
            except ValueError as exc:
                raise ModelUnavailable(str(exc)) from None
        scale = float(kite_blocked) / model_blocked if kite_blocked and model_blocked > 0 else 1.0
        calc = KiteAnchoredCalculator(scale, self.config) if scale != 1.0 else self.calc
        names = ("margin_now", "margin_expiry_day", "expiry_day_addon", "stress_peak", "entry_cash_hedge_first",
                 "entry_cash_short_first", "charges_round_trip", "required_deposit", "recommended_deposit")
        totals = dict.fromkeys(names, 0.0)
        worst = []
        for _contract, group, mkt, _inputs in groups:
            today = mkt.today()
            shorts = [leg for leg in group if leg.is_option and leg.qty < 0]
            hold = not shorts or any(leg.expiry != today for leg in shorts)
            plan = plan_capital(group[0].underlying, group, mkt, calc=calc, hold_to_expiry_day=hold, cfg=self.config,
                                charges=charges)
            totals["margin_now"] += plan.margin.blocked
            totals["expiry_day_addon"] += plan.expiry_day_addon
            totals["margin_expiry_day"] += plan.margin.blocked + plan.expiry_day_addon
            totals["stress_peak"] += plan.stress_peak
            totals["entry_cash_hedge_first"] += plan.entry_hedge_first
            totals["entry_cash_short_first"] += plan.entry_short_first
            totals["charges_round_trip"] += plan.charges_round_trip
            totals["required_deposit"] += plan.required_deposit
            totals["recommended_deposit"] += plan.recommended_deposit
            worst.append(plan.stress_worst_case)
        out = {name: money(value) for name, value in totals.items()}
        out.update(anchor="kite" if scale != 1.0 else "model", scale=round(scale, 6), stress_worst_case=worst,
                   safety_buffer=self.config.safety_buffer, market=[inputs for *_rest, inputs in groups])
        return out
