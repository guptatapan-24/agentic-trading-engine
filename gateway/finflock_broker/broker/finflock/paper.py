"""FinFlock PAPER executor: virtual INR account, fill engine, Zerodha charges and margin.

Rules (zerodha.md section 6, assumptions in README "Simulation assumptions"):
* Orders become eligible `latency_ms` after acceptance.
* Market orders walk the live 5-level depth. F&O remainders are cancelled
  (IOC-like market protection); equity remainders fill at the last level plus
  slippage; with no depth the whole order fills at LTP +/- slippage.
* Option MARKET orders become LIMIT orders with a protection band.
* Marketable limit orders fill like market orders capped at the limit; a
  resting limit fills only when the market trades THROUGH it, at the limit
  price, capped by the displayed opposite quantity of that update.
* SL-M triggers into a market order and SL into a limit order when LTP crosses.
* Margin is blocked at entry and released on fill or cancel; F&O margin comes
  from Kite basket margins (spread benefit); when Kite fails, from the margin
  model (`model_margin.py`), and only when the model cannot price a leg, from
  the old 15 % of notional rule.

All state lives in the database; every mutation runs in one transaction with
the account row locked, so a restart resumes the same account.
"""

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.db import transaction

from gateway_service.models import LedgerEntry, PaperAccount, PaperFill, PaperOrder, PaperPosition

from . import market_calendar as cal
from .charges import ChargesCalculator, charge_segment
from .executor import (
    CANCELLED, FILLED, INACTIVE, PRE_SUBMITTED, SUBMITTED, WORKING_STATUSES, Executor, ExecutorError, OrderRequest,
)
from .fill_engine import floor_to_lot, on_tick, round_to_tick, slipped, trade_through_quantity, walk_depth
from . import margin_drift
from .model_margin import ModelMargin

logger = logging.getLogger(__name__)
ZERO = Decimal(0)
DEFAULT_FREEZE_QUANTITIES = {"NIFTY": 1800, "BANKNIFTY": 900, "FINNIFTY": 1800, "MIDCPNIFTY": 2800,
                             "NIFTYNXT50": 600, "SENSEX": 1000, "BANKEX": 900}


def _d(value, default="0"):
    if value in (None, ""):
        return Decimal(default)
    return Decimal(str(value))


def _s(value):
    if value is None:
        return None
    text = format(Decimal(value).normalize(), "f")
    return "0" if text in {"-0", ""} else text


def _env_decimal(name, default):
    return Decimal(str(os.getenv(name, default)).strip() or default)


@dataclass
class PaperConfig:
    initial_capital: Decimal = Decimal("1000000")
    latency_ms: int = 250
    stale_quote_seconds: float = 10.0
    fallback_slippage_bps: Decimal = Decimal("5")
    mis_leverage: Decimal = Decimal("5")
    equity_product: str = "CNC"
    option_protection_pct: Decimal = Decimal("5")
    fno_stop_buffer_pct: Decimal = Decimal("5")
    fallback_short_margin_pct: Decimal = Decimal("15")
    freeze_quantities: dict = field(default_factory=lambda: dict(DEFAULT_FREEZE_QUANTITIES))
    holidays: frozenset = frozenset()
    history_days: int = 30
    margin_refresh_seconds: int = 60

    @classmethod
    def from_env(cls):
        product = os.getenv("FINFLOCK_EQUITY_PRODUCT", "CNC").strip().upper() or "CNC"
        if product not in {"CNC", "MIS"}:
            raise ValueError("FINFLOCK_EQUITY_PRODUCT must be CNC or MIS")
        freeze = dict(DEFAULT_FREEZE_QUANTITIES)
        raw = os.getenv("FINFLOCK_FREEZE_QUANTITIES_JSON", "").strip()
        if raw:
            freeze.update({str(k).upper(): int(v) for k, v in json.loads(raw).items()})
        return cls(
            initial_capital=_env_decimal("FINFLOCK_INITIAL_CAPITAL", "1000000"),
            latency_ms=int(os.getenv("FINFLOCK_LATENCY_MS", "250")),
            stale_quote_seconds=float(os.getenv("FINFLOCK_STALE_QUOTE_SECONDS", "10")),
            fallback_slippage_bps=_env_decimal("FINFLOCK_FALLBACK_SLIPPAGE_BPS", "5"),
            mis_leverage=_env_decimal("FINFLOCK_MIS_LEVERAGE", "5"),
            equity_product=product,
            option_protection_pct=_env_decimal("FINFLOCK_OPTION_PROTECTION_PCT", "5"),
            fno_stop_buffer_pct=_env_decimal("FINFLOCK_FNO_STOP_BUFFER_PCT", "5"),
            fallback_short_margin_pct=_env_decimal("FINFLOCK_FALLBACK_SHORT_MARGIN_PCT", "15"),
            freeze_quantities=freeze,
            holidays=cal.configured_holidays(),
            history_days=int(os.getenv("FINFLOCK_EXECUTION_HISTORY_DAYS", "30")),
        )


class Rejection(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _kind(contract):
    asset = str(contract.get("asset_class") or "").upper()
    return {"OPT": "OPT", "FUT": "FUT", "STK": "EQ"}.get(asset, asset)


class PaperExecutor(Executor):
    def __init__(self, account_id, user_id, market, *, config=None, charges=None, clock=None):
        self.account_id, self.user_id = account_id, user_id
        self.market = market
        self.config = config or PaperConfig.from_env()
        self.charges = charges or ChargesCalculator()
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.events = []
        self._filled = False
        self._margin_dirty = True
        self._last_margin_refresh = None
        self._last_volume = {}
        self._margin_cache = {}
        self.model = ModelMargin(market, self.charges, holidays=self.config.holidays, clock=self.clock)
        self.killed = False
        self.ensure_account()

    # ------------------------------------------------------------------ account
    def ensure_account(self):
        with transaction.atomic():
            account, created = PaperAccount.objects.get_or_create(
                account_id=self.account_id,
                defaults={"user_id": self.user_id, "initial_capital": self.config.initial_capital,
                          "cash": self.config.initial_capital,
                          "day_start_net_liquidation": self.config.initial_capital})
            if created:
                self._ledger(account, "DEPOSIT", self.config.initial_capital, "initial", "Initial paper capital")
        return account

    def _account(self, lock=True):
        query = PaperAccount.objects.select_for_update() if lock else PaperAccount.objects
        return query.get(account_id=self.account_id)

    def _ledger(self, account, kind, amount, reference="", description=""):
        LedgerEntry.objects.create(account=account, kind=kind, amount=amount, balance_after=account.cash,
                                   reference=str(reference)[:96], description=str(description)[:255],
                                   created_at=self.clock())

    def _working(self, account):
        return PaperOrder.objects.filter(account=account, status__in=WORKING_STATUSES)

    def blocked_total(self, account):
        return sum((order.blocked_amount for order in self._working(account)), ZERO)

    def mtm_loss(self, account, *, bought_back=None):
        """Unrealised loss on positions whose loss is not already out of cash: futures, short options and
        intraday stock. Zerodha blocks it from the available margin; a gain is not credited. A long option
        or delivery stock already paid for itself, so its loss is not taken a second time.
        `bought_back` ({position pk: quantity}) values short positions as if that quantity were closed."""
        pnl = ZERO
        for position in PaperPosition.objects.filter(account=account).exclude(quantity=0):
            if position.kind == "FUT" or (position.kind == "OPT" and position.quantity < 0) \
                    or (position.kind == "EQ" and position.product == "MIS"):
                quantity = position.quantity + (bought_back or {}).get(position.pk, ZERO)
                pnl += (self._mark(position) - position.average_price) * quantity
        return max(ZERO, -pnl)

    def _loss_bought_back(self, account, inst, product, quantity, exclude_pk=None):
        """Running loss on the part of a short option this buy closes. It is already held back from the
        available funds, and it is also part of the buy-back premium: the funds check takes it once.
        Quantity other working buys already close earns nothing a second time."""
        position = PaperPosition.objects.filter(account=account, conid=inst.conid, product=product).first()
        if position is None or position.quantity >= 0:
            return ZERO
        pending = sum((o.quantity - o.filled_quantity for o in self._working(account).filter(
            conid=inst.conid, product=product, side="BUY").exclude(pk=exclude_pk)), ZERO)
        closing = min(quantity, max(ZERO, -position.quantity - pending))
        if closing <= 0:
            return ZERO
        return max(ZERO, self.mtm_loss(account) - self.mtm_loss(account, bought_back={position.pk: closing}))

    def available_funds(self, account):
        return account.cash - account.position_margin - self.blocked_total(account) - self.mtm_loss(account)

    # ----------------------------------------------------------------- helpers
    def product_for(self, kind):
        return "NRML" if kind in {"OPT", "FUT"} else self.config.equity_product

    def _now_open(self, now):
        return cal.is_market_open(now, self.config.holidays)

    def _mark(self, position):
        quote = self.market.cached_quote(position.token) if position.token else None
        if quote is not None and quote.last_price:
            return quote.last_price
        return position.last_price or position.average_price

    def _contract(self, order_or_position):
        return dict(order_or_position.contract or {})

    def _lot(self, contract):
        if _kind(contract) in {"OPT", "FUT"}:
            return int(contract.get("lot_size") or contract.get("size_increment") or 1)
        return 1

    # ---------------------------------------------------------------- margin
    def _risk_margin(self, exposures):
        """F&O risk margin (SPAN + exposure + additional) for {conid: (contract, instrument, signed qty)}."""
        parts = self._risk_margin_parts(exposures)
        return parts["total"], parts["source"]

    def _risk_margin_parts(self, exposures):
        """{source, total, span, exposure, additional} for the basket. Parts are None when the source has none."""
        legs = [(conid, contract, inst, qty) for conid, (contract, inst, qty) in sorted(exposures.items()) if qty]
        if not legs:
            return {"source": "none", "total": ZERO, "span": ZERO, "exposure": ZERO, "additional": ZERO}
        key = tuple((conid, str(qty)) for conid, _c, _i, qty in legs)
        cached = self._margin_cache.get(key)
        if cached and (self.clock() - cached[1]).total_seconds() < 30:
            return dict(cached[0])
        try:
            if any(inst is None for _conid, _c, inst, _q in legs):
                raise RuntimeError("expired contract in basket")
            data = self.market.basket_margin([(inst, "BUY" if qty > 0 else "SELL", abs(qty), None)
                                              for _conid, _c, inst, qty in legs])
            final = (data or {}).get("final") or {}
            parts = {name: _d(final.get(name)) for name in ("span", "exposure", "additional")}
            parts.update(source="kite", total=sum(parts.values(), ZERO))
            self._record_drift("margin", self._model_legs(legs), parts, data or {})
        except Exception as exc:  # noqa: BLE001 -- documented fallback
            logger.info("finflock basket margin unavailable, using the margin model: %s", type(exc).__name__)
            parts = self._model_parts(legs)
        self._margin_cache[key] = (parts, self.clock())
        if len(self._margin_cache) > 256:
            self._margin_cache.clear()
        return dict(parts)

    def _model_legs(self, legs):
        """Model legs for [(conid, contract, inst, qty)]: priced from the quote book, else the position's stored mark."""
        marks = {}
        for position in PaperPosition.objects.filter(account__account_id=self.account_id,
                                                     conid__in=[conid for conid, *_rest in legs]).exclude(quantity=0):
            if position.last_price:
                marks[position.conid] = position.last_price
        model_legs = []
        for conid, contract, inst, qty in legs:
            quote = self.market.cached_quote(inst.token) if inst is not None else None
            price = None if quote is not None and quote.last_price else marks.get(conid)
            model_legs.append((contract, inst, qty, price))
        return model_legs

    def _record_drift(self, context, model_legs, kite_parts, kite_data, model=None):
        """Drift log: Kite's answer next to the model's for the same basket. Never fails the caller."""
        try:
            model = model if model is not None else self.model.basket(model_legs)
            sample = margin_drift.record(context, model_legs, kite_parts, kite_data, model, self.clock())
            if sample.gap_pct is not None and sample.gap_pct < margin_drift.ALERT_PCT:
                logger.warning("finflock margin model %.2f%% below Kite (model %s, Kite %s, legs %s)",
                               sample.gap_pct, sample.model_total, sample.kite_total,
                               [leg["tradingsymbol"] for leg in sample.legs])
        except Exception as exc:  # noqa: BLE001
            logger.info("finflock margin drift not recorded: %s", exc)

    def _model_parts(self, legs):
        """Margin model when Kite fails (margin plan D4). The old 15 % rule stays only for a basket the model
        cannot price (no quote and no stored mark for a leg, no underlying price, an expired contract)."""
        model_legs = self._model_legs(legs)
        try:
            result = self.model.basket(model_legs)
            return {"source": "model", "total": result["total"], "span": result["span"],
                    "exposure": result["exposure"], "additional": result["additional"]}
        except Exception as exc:  # noqa: BLE001 -- the gate never fails open
            logger.info("finflock margin model unavailable, using the 15%% rule: %s", exc)
            return {"source": "fallback", "total": self._fallback_margin(legs),
                    "span": None, "exposure": None, "additional": None}

    def _fallback_margin(self, legs):
        pct = self.config.fallback_short_margin_pct / Decimal(100)
        total = ZERO
        # A short option covered by a long of the same underlying, expiry and right (a spread or condor wing)
        # can lose at most the strike gap, so it is margined at that gap if that is less than the naked margin.
        longs = {}
        for _conid, contract, inst, qty in legs:
            if _kind(contract) == "OPT" and qty > 0:
                longs.setdefault(self._option_group(contract), []).append([_d(contract.get("strike")), qty])
        for _conid, contract, inst, qty in sorted(legs, key=lambda leg: _d(leg[1].get("strike"))):
            kind = _kind(contract)
            if kind == "OPT" and qty < 0:
                reference = self.market.underlying_price(contract) or _d(contract.get("strike"))
                naked = pct * reference
                strike, call = _d(contract.get("strike")), contract.get("right") == "C"
                remaining = abs(qty)
                for cover in sorted(longs.get(self._option_group(contract), []),
                                    key=lambda c: max(ZERO, c[0] - strike if call else strike - c[0])):
                    if remaining <= 0:
                        break
                    used = min(remaining, cover[1])
                    if used <= 0:
                        continue
                    width = max(ZERO, cover[0] - strike if call else strike - cover[0])
                    total += min(naked, width) * used
                    cover[1] -= used
                    remaining -= used
                total += naked * remaining
            elif kind == "FUT":
                quote = self.market.cached_quote(int(contract.get("kite_instrument_token") or 0))
                price = quote.last_price if quote and quote.last_price else self.market.underlying_price(contract)
                total += pct * _d(price) * abs(qty)
        return total

    @staticmethod
    def _option_group(contract):
        return (contract.get("underlying_conid"), contract.get("expiration"), contract.get("right"))

    def _fno_exposures(self, account, *, include_working=True, extra=None, exclude_pk=None):
        exposures = {}
        for position in PaperPosition.objects.filter(account=account, kind__in=["OPT", "FUT"]).exclude(quantity=0):
            contract = self._contract(position)
            inst = self.market.resolve(position.conid)
            current = exposures.get(position.conid, (contract, inst, ZERO))
            exposures[position.conid] = (contract, inst, current[2] + position.quantity)
        if include_working:
            for order in self._working(account).filter(product="NRML").exclude(pk=exclude_pk):
                remaining = order.quantity - order.filled_quantity
                signed = remaining if order.side == "BUY" else -remaining
                contract = self._contract(order)
                inst = self.market.resolve(order.conid)
                current = exposures.get(order.conid, (contract, inst, ZERO))
                exposures[order.conid] = (contract, inst, current[2] + signed)
        for conid, contract, inst, signed in extra or []:
            current = exposures.get(conid, (contract, inst, ZERO))
            exposures[conid] = (contract, inst, current[2] + signed)
        return exposures

    def _mis_margin(self, account):
        total = ZERO
        for position in PaperPosition.objects.filter(account=account, kind="EQ", product="MIS").exclude(quantity=0):
            total += abs(position.quantity) * position.average_price / self.config.mis_leverage
        return total

    def refresh_position_margin(self, force=False):
        now = self.clock()
        due = (self._last_margin_refresh is None
               or (now - self._last_margin_refresh).total_seconds() >= self.config.margin_refresh_seconds)
        if not (force or self._margin_dirty or due):
            return
        account = self._account(lock=False)
        parts = self._risk_margin_parts(self._fno_exposures(account, include_working=False))
        mis = self._mis_margin(account)
        value = parts["total"] + mis
        money = (lambda amount: None if amount is None else f"{amount:.2f}")
        breakdown = {"source": parts["source"], "span": money(parts["span"]), "exposure": money(parts["exposure"]),
                     "additional": money(parts["additional"]), "mis": money(mis), "total": money(value),
                     "at": now.isoformat()}
        PaperAccount.objects.filter(pk=account.pk).update(position_margin=value, margin_source=parts["source"],
                                                          margin_breakdown=breakdown)
        self._margin_dirty = False
        self._last_margin_refresh = now

    # -------------------------------------------------------------- valuation
    def valuation(self, account):
        """(net_liquidation, unrealised_pnl, rows)."""
        nlv, unrealised = account.cash, ZERO
        for position in PaperPosition.objects.filter(account=account).exclude(quantity=0):
            mark = self._mark(position)
            pnl = (mark - position.average_price) * position.quantity
            unrealised += pnl
            if position.kind == "FUT" or (position.kind == "EQ" and position.product == "MIS"):
                nlv += pnl
            else:
                nlv += mark * position.quantity
        return nlv, unrealised

    # ----------------------------------------------------------- order rows
    def order_row(self, order):
        contract = self._contract(order)
        remaining = max(ZERO, order.quantity - order.filled_quantity) if order.status in WORKING_STATUSES else ZERO
        return {
            **contract, "account": order.account.account_id, "internal_id": order.internal_id,
            "broker_order_id": order.broker_order_id, "permanent_id": order.broker_order_id,
            "side": order.side, "quantity": _s(order.quantity), "order_type": order.order_type,
            "limit_price": _s(order.limit_price), "stop_price": _s(order.stop_price),
            "time_in_force": order.time_in_force, "status": order.status,
            "filled_quantity": _s(order.filled_quantity), "remaining_quantity": _s(remaining),
            "average_fill_price": _s(order.average_fill_price), "broker_status": order.status,
            "error_code": order.error_code, "error_message": order.error_message, "why_held": "",
            "warning_text": order.error_message if order.status in WORKING_STATUSES else "",
            "advanced_reject": None, "trade_log": list(order.trade_log or []),
            "occurred_at": order.updated_at.isoformat(), "operator_requested": order.operator_requested,
            "product": order.product, "kite_order_type": order.kite_order_type, "origin": order.origin,
        }

    def _emit(self, order):
        row = self.order_row(order)
        identity = json.dumps([order.internal_id, order.broker_order_id, order.status, row["filled_quantity"],
                               order.error_code, order.error_message, row["occurred_at"]], separators=(",", ":"))
        keys = ("conid", "symbol", "local_symbol", "asset_class", "exchange", "primary_exchange", "currency",
                "expiration", "strike", "right", "multiplier", "trading_class", "description")
        payload = {
            **{key: row.get(key) for key in keys},
            "source_event_id": hashlib.sha256(identity.encode()).hexdigest(),
            "internal_id": order.internal_id, "account": row["account"],
            "broker_order_id": order.broker_order_id, "permanent_id": order.broker_order_id,
            "broker_status": order.status, "error_code": order.error_code, "error_message": order.error_message,
            "why_held": "", "warning_text": row["warning_text"], "advanced_reject": None,
            "trade_log": row["trade_log"], "occurred_at": row["occurred_at"],
            "operator_requested": order.operator_requested,
            "filled_quantity": row["filled_quantity"], "remaining_quantity": row["remaining_quantity"],
        }
        # Published only once the transaction commits: a rollback leaves no event behind.
        transaction.on_commit(lambda: self.events.append(payload))

    def _mark_filled(self):
        self._filled = True

    def _log(self, order, status, message=""):
        entry = {"time": self.clock().isoformat(), "status": status, "message": message[:300], "error_code": order.error_code}
        order.trade_log = [*(order.trade_log or [])[-49:], entry]

    def _set_status(self, order, status, *, code="", message=""):
        order.status = status
        if code or status in {INACTIVE, CANCELLED}:
            order.error_code = code or order.error_code
            order.error_message = (message or order.error_message)[:500]
        order.updated_at = self.clock()
        self._log(order, status, message)

    def _new_order_number(self, account):
        number = account.next_order_number
        account.next_order_number = number + 1
        account.save(update_fields=["next_order_number", "updated_at"])
        return str(100_000_000_000 + number)

    # ------------------------------------------------------------- validation
    def _validate(self, req, now, triggered=False):
        """Returns pricing for an acceptable order or raises Rejection (Zerodha-style reasons)."""
        inst, contract = req.instrument, req.contract
        kind = inst.kind
        side = req.side
        if kind == "IND":
            raise Rejection("FFP_NOT_TRADABLE", "Indices are not tradable; trade the futures or options")
        if req.time_in_force != "DAY":
            raise Rejection("FFP_TIF_UNSUPPORTED", "Only DAY orders are supported (GTC is not)")
        if not self._now_open(now):
            raise Rejection("FFP_MARKET_CLOSED", "Markets are closed (NSE trades 09:15-15:30 IST on trading days)")
        if self.product_for(kind) == "MIS" and cal.to_ist(now).time() >= cal.MIS_SQUARE_OFF:
            raise Rejection("FFP_MIS_CUTOFF", "New MIS orders are not accepted after the 15:20 square-off")
        quantity = req.quantity
        if quantity <= 0 or quantity != quantity.to_integral_value():
            raise Rejection("FFP_QUANTITY", "Quantity must be a positive whole number of units")
        lot = self._lot(contract) if kind in {"OPT", "FUT"} else 1
        if kind in {"OPT", "FUT"} and quantity % lot:
            raise Rejection("FFP_LOT_SIZE", f"Quantity {quantity} is not a multiple of the lot size {lot}")
        freeze = self.config.freeze_quantities.get(str(contract.get("trading_class") or "").upper())
        if kind in {"OPT", "FUT"} and freeze and quantity > freeze:
            raise Rejection("FFP_FREEZE_QUANTITY", f"Quantity {quantity} exceeds the freeze quantity {freeze}")
        quote = self.market.quote(inst, max_age_seconds=self.config.stale_quote_seconds)
        if quote is None or quote.last_price is None:
            raise Rejection("FFP_STALE_QUOTE", f"No market data newer than {self.config.stale_quote_seconds:g}s")
        tick = inst.tick_size or Decimal("0.05")
        for label, value in (("limit price", req.limit_price), ("trigger price", req.stop_price)):
            if value is not None and not on_tick(value, tick):
                raise Rejection("FFP_TICK_SIZE", f"The {label} {value} is not a multiple of the tick size {tick}")
        lower, upper = quote.lower_circuit, quote.upper_circuit

        def in_band(value):
            return value is None or ((lower is None or value >= lower) and (upper is None or value <= upper))

        def clamp(value):
            if value is None:
                return None
            if upper is not None and value > upper:
                value = upper
            if lower is not None and value < lower:
                value = lower
            return value

        limit, stop, ioc = req.limit_price, req.stop_price, False
        order_type = req.order_type
        if order_type == "MKT":
            if kind == "OPT":
                reference = quote.last_price or (quote.best_ask if side == "BUY" else quote.best_bid)
                if not reference:
                    raise Rejection("FFP_NO_PROTECTION_BAND", "MARKET option order without a reference price for its protection band")
                band = self.config.option_protection_pct / Decimal(100)
                raw = reference * (Decimal(1) + band if side == "BUY" else Decimal(1) - band)
                limit = clamp(round_to_tick(raw, tick, "up" if side == "BUY" else "down"))
                if limit is None or limit <= 0:
                    raise Rejection("FFP_NO_PROTECTION_BAND", "MARKET option order has no valid protection band")
                kite_type, ioc = "LIMIT", True
            else:
                kite_type, ioc = "MARKET", kind == "FUT"
        elif order_type == "LMT":
            kite_type = "LIMIT"
        elif order_type in {"STP", "STP_LMT"}:
            ltp = quote.last_price
            if triggered:
                pass  # already triggered: the trigger no longer has to be on the far side of the last price
            elif side == "BUY" and stop <= ltp:
                raise Rejection("FFP_TRIGGER_CROSSED", "Trigger price for a buy stop must be above the last traded price")
            elif side == "SELL" and stop >= ltp:
                raise Rejection("FFP_TRIGGER_CROSSED", "Trigger price for a sell stop must be below the last traded price")
            if order_type == "STP" and kind in {"OPT", "FUT"}:
                buffer = self.config.fno_stop_buffer_pct / Decimal(100)
                raw = stop * (Decimal(1) + buffer if side == "BUY" else Decimal(1) - buffer)
                limit = clamp(round_to_tick(raw, tick, "up" if side == "BUY" else "down"))
                kite_type = "SL"
            elif order_type == "STP":
                kite_type = "SL-M"
            else:
                kite_type = "SL"
                if (side == "BUY" and limit < stop) or (side == "SELL" and limit > stop):
                    raise Rejection("FFP_INVALID_SL_PRICE", "Stop-limit price must be on the far side of the trigger")
        else:
            raise ExecutorError(f"Unsupported order_type {order_type}")
        if not in_band(req.limit_price) or not in_band(req.stop_price):
            raise Rejection("FFP_CIRCUIT_LIMIT", f"Price outside the circuit band {lower}-{upper}")
        # Reference price for funds: the limit, the trigger, or the touch plus slippage.
        if limit is not None:
            reference = limit
        elif stop is not None:
            reference = stop
        else:
            touch = (quote.best_ask if side == "BUY" else quote.best_bid) or quote.last_price
            reference = slipped(touch, side, self.config.fallback_slippage_bps, tick)
        return {"kite_type": kite_type, "limit": limit, "stop": stop, "ioc": ioc, "reference": reference,
                "quote": quote, "lot": lot}

    def _requirement(self, account, req, pricing, exclude_pk=None):
        """(funds to block, whether the order adds risk): cash outlay + incremental margin + estimated charges.
        An order that only reduces risk is checked without the unrealised-loss block, so exits are never
        refused because of the very loss they close."""
        inst, contract, side, quantity = req.instrument, req.contract, req.side, req.quantity
        kind, reference = inst.kind, pricing["reference"]
        product = self.product_for(kind)
        cash_needed = margin = already_held = ZERO
        if kind == "EQ":
            position = PaperPosition.objects.filter(account=account, conid=inst.conid, product=product).first()
            held = position.quantity if position else ZERO
            if product == "CNC":
                if side == "BUY":
                    cash_needed = reference * quantity
                else:
                    pending = sum((o.quantity - o.filled_quantity for o in self._working(account).filter(
                        conid=inst.conid, product="CNC", side="SELL").exclude(pk=exclude_pk)), ZERO)
                    if quantity > held - pending:
                        raise Rejection("FFP_NO_HOLDINGS", "CNC sell exceeds the holdings available to sell")
            else:
                reduces = (held < 0 and side == "BUY") or (held > 0 and side == "SELL")
                closing = min(quantity, abs(held)) if reduces else ZERO
                margin = (quantity - closing) * reference / self.config.mis_leverage
        else:
            signed = quantity if side == "BUY" else -quantity
            before, _ = self._risk_margin(self._fno_exposures(account, exclude_pk=exclude_pk))
            after, _ = self._risk_margin(self._fno_exposures(account, exclude_pk=exclude_pk,
                                                             extra=[(inst.conid, contract, inst, signed)]))
            margin = max(ZERO, after - before)
            if kind == "OPT" and side == "BUY":
                cash_needed = reference * quantity
                already_held = min(cash_needed, self._loss_bought_back(account, inst, product, quantity, exclude_pk))
        segment = charge_segment(kind, product)
        estimate = self.charges.compute(segment, side, reference, quantity)["total"]
        return cash_needed - already_held + margin + estimate, (cash_needed + margin) > 0

    # ------------------------------------------------------------------ place
    @staticmethod
    def _same_request(existing, req):
        return (existing.conid == req.instrument.conid and existing.side == req.side
                and existing.quantity == req.quantity and existing.order_type == req.order_type
                and existing.requested_limit_price == req.limit_price and existing.stop_price == req.stop_price
                and existing.time_in_force == req.time_in_force)

    def place(self, req: OrderRequest):
        if self.killed:
            raise RuntimeError("Gateway kill switch is active")
        existing = PaperOrder.objects.filter(internal_id=req.internal_id).select_related("account").first()
        if existing is not None:
            if not self._same_request(existing, req):
                raise ExecutorError(f"Order id {req.internal_id} was already used for a different order")
            return self.order_row(existing)
        now = self.clock()
        kind = req.instrument.kind
        rejection, pricing, requirement = None, None, ZERO
        try:
            pricing = self._validate(req, now)
            requirement, adds_risk = self._requirement(self._account(lock=False), req, pricing)
        except Rejection as exc:
            rejection = exc
        with transaction.atomic():
            account = self._account()
            if rejection is None:
                available = self.available_funds(account) + (ZERO if adds_risk else self.mtm_loss(account))
                if requirement > available:
                    rejection = Rejection("FFP_INSUFFICIENT_FUNDS",
                                          f"Insufficient funds. Required {requirement:.2f}, available {available:.2f}")
            is_stop = req.order_type in {"STP", "STP_LMT"}
            order = PaperOrder(
                account=account, internal_id=req.internal_id, broker_order_id=self._new_order_number(account),
                conid=req.instrument.conid, token=req.instrument.token, contract=req.contract,
                product=self.product_for(kind) if kind != "IND" else "", side=req.side, quantity=req.quantity,
                order_type=req.order_type, kite_order_type=(pricing or {}).get("kite_type", ""),
                limit_price=(pricing or {}).get("limit", req.limit_price), requested_limit_price=req.limit_price,
                stop_price=req.stop_price, time_in_force=req.time_in_force,
                status=INACTIVE if rejection else (PRE_SUBMITTED if is_stop else SUBMITTED),
                immediate_or_cancel=bool((pricing or {}).get("ioc")),
                eligible_at=now + timedelta(milliseconds=self.config.latency_ms),
                blocked_amount=ZERO if rejection else requirement, created_at=now, updated_at=now)
            if rejection:
                order.error_code, order.error_message = rejection.code, rejection.message[:500]
            self._log(order, order.status, rejection.message if rejection else "Accepted")
            order.save()
            self._emit(order)
        if rejection is None:
            self.market.ensure_streaming([req.instrument])
        return self.order_row(order)

    # ----------------------------------------------------------------- modify
    def modify(self, payload):
        internal_id = str(payload["internal_id"])
        order = PaperOrder.objects.select_related("account").filter(internal_id=internal_id).first()
        if order is None:
            raise ExecutorError(f"Broker order not found for {internal_id}")
        if order.status not in WORKING_STATUSES:
            raise ExecutorError(f"Order {internal_id} is {order.status} and cannot be modified")
        if str(payload.get("time_in_force") or "DAY").upper() != "DAY":
            raise ExecutorError("Only DAY orders are supported (GTC is not)")
        inst = self.market.resolve(order.conid)
        if inst is None:
            raise ExecutorError("The contract is no longer listed")
        quantity = _d(payload["quantity"]) if payload.get("quantity") not in (None, "") else order.quantity
        limit = _d(payload["limit_price"]) if payload.get("limit_price") not in (None, "") else order.requested_limit_price
        stop = _d(payload["stop_price"]) if payload.get("stop_price") not in (None, "") else order.stop_price
        if quantity <= order.filled_quantity:
            raise ExecutorError("Modified quantity must exceed the filled quantity")
        req = OrderRequest(internal_id=internal_id, account=order.account.account_id, side=order.side,
                           quantity=quantity - order.filled_quantity, order_type=order.order_type, limit_price=limit,
                           stop_price=stop if order.order_type in {"STP", "STP_LMT"} else None,
                           time_in_force="DAY", instrument=inst, contract=order.contract)
        try:
            # Validate against the book without this order's own reservation.
            with transaction.atomic():
                PaperOrder.objects.filter(pk=order.pk).update(blocked_amount=ZERO)
                pricing = self._validate(req, self.clock(), triggered=order.triggered)
                requirement, adds_risk = self._requirement(self._account(lock=False), req, pricing, exclude_pk=order.pk)
                account = self._account()
                available = self.available_funds(account) + (ZERO if adds_risk else self.mtm_loss(account))
                if requirement > available:
                    raise Rejection("FFP_INSUFFICIENT_FUNDS",
                                    f"Insufficient funds. Required {requirement:.2f}, available {available:.2f}")
                order = PaperOrder.objects.select_for_update().select_related("account").get(pk=order.pk)
                if order.status not in WORKING_STATUSES:
                    raise ExecutorError(f"Order {internal_id} is {order.status} and cannot be modified")
                order.quantity = quantity
                order.requested_limit_price = limit
                order.limit_price = pricing["limit"]
                order.stop_price = req.stop_price
                order.kite_order_type = pricing["kite_type"]
                order.blocked_amount = requirement
                order.arrived = False
                order.eligible_at = self.clock() + timedelta(milliseconds=self.config.latency_ms)
                order.error_message = ""
                self._set_status(order, order.status, message="Modified")
                order.save()
                self._emit(order)
        except Rejection as exc:
            raise ExecutorError(f"{exc.code}: {exc.message}") from None
        return self.order_row(order)

    # ----------------------------------------------------------------- cancel
    def cancel(self, payload, *, reason="Cancelled by request", operator=True, code=""):
        internal_id = str(payload["internal_id"])
        with transaction.atomic():
            order = PaperOrder.objects.select_for_update().select_related("account").filter(internal_id=internal_id).first()
            if order is None:
                raise ExecutorError(f"Broker order not found for {internal_id}")
            if order.status in WORKING_STATUSES:
                self._cancel_locked(order, reason, operator=operator, code=code)
        return self.order_row(order)

    def _cancel_locked(self, order, reason, *, operator=False, code=""):
        order.blocked_amount = ZERO
        order.operator_requested = operator
        self._set_status(order, CANCELLED, code=code, message=reason)
        order.save()
        self._emit(order)

    # ------------------------------------------------------------------ fills
    def _apply_fill(self, order, quantity, price, *, kind="TRADE", exercise=False, executed_at=None):
        """Book one execution. Caller holds the transaction and the order row lock."""
        account = self._account()
        contract = self._contract(order)
        instrument_kind = _kind(contract)
        quantity, price = Decimal(quantity), Decimal(price)
        signed = quantity if order.side == "BUY" else -quantity
        segment = charge_segment(instrument_kind, order.product)
        charges = self.charges.compute(segment, order.side, price, quantity,
                                       brokerage_already_charged=order.brokerage_charged, exercise=exercise)
        remaining_before = order.quantity - order.filled_quantity
        release = (order.blocked_amount * quantity / remaining_before) if remaining_before > 0 else order.blocked_amount
        order.blocked_amount = max(ZERO, order.blocked_amount - release)
        order.brokerage_charged += charges["brokerage"]

        position, _ = PaperPosition.objects.select_for_update().get_or_create(
            account=account, conid=order.conid, product=order.product,
            defaults={"token": order.token, "contract": contract, "kind": instrument_kind,
                      "expiry": datetime.strptime(contract["expiration"], "%Y%m%d").date() if contract.get("expiration") else None})
        held, average = position.quantity, position.average_price
        realised = ZERO
        if held and (held > 0) != (signed > 0):
            closed = min(abs(held), quantity)
            realised = (price - average) * closed * (1 if held > 0 else -1)
            new_qty = held + signed
            if new_qty == 0:
                average = ZERO
            elif (new_qty > 0) != (held > 0):
                average = price  # crossed through zero: the remainder opens at the fill price
        else:
            new_qty = held + signed
            average = ((average * abs(held)) + price * quantity) / abs(new_qty)
        position.quantity, position.average_price = new_qty, average
        position.realised_pnl += realised
        position.last_price = price
        position.token = order.token or position.token
        position.contract = contract or position.contract
        position.save()

        execution_number = order.fills.count() + 1
        execution_id = f"FFP-{order.broker_order_id}-{execution_number:03d}"
        reference = execution_id
        flow_cash = instrument_kind == "OPT" or (instrument_kind == "EQ" and order.product == "CNC")
        if flow_cash:
            account.cash -= signed * price
            self._ledger(account, "PREMIUM" if instrument_kind == "OPT" else "VALUE", -signed * price, reference,
                         f"{order.side} {quantity} {contract.get('local_symbol')} @ {price}")
        elif realised:
            account.cash += realised
            self._ledger(account, "REALISED", realised, reference, f"Realised P&L {contract.get('local_symbol')}")
        if charges["total"]:
            account.cash -= charges["total"]
            self._ledger(account, "CHARGES", -charges["total"], reference, "Zerodha charges")
        account.realised_pnl += realised
        account.day_realised_pnl += realised
        account.charges_total += charges["total"]
        account.day_charges += charges["total"]
        account.save()

        PaperFill.objects.create(
            account=account, order=order, execution_id=execution_id, kind=kind, conid=order.conid, contract=contract,
            side="BOT" if order.side == "BUY" else "SLD", quantity=quantity, price=price,
            charges=self.charges.as_strings(charges), commission=charges["total"], realised_pnl=realised,
            executed_at=executed_at or self.clock())
        filled = order.filled_quantity + quantity
        order.average_fill_price = ((order.average_fill_price * order.filled_quantity) + price * quantity) / filled
        order.filled_quantity = filled
        if filled >= order.quantity:
            order.blocked_amount = ZERO
            self._set_status(order, FILLED, message=f"Filled {quantity} @ {price}")
        else:
            self._set_status(order, order.status, message=f"Partial fill {quantity} @ {price}")
        order.save()
        self._emit(order)
        transaction.on_commit(self._mark_filled)
        self._margin_dirty = True
        return execution_id

    def _execute_market(self, order, quote, inst, *, cap=None, ioc=False, equity_sweep=False):
        """Walk the opposite book. Returns the unfilled quantity."""
        side = order.side
        remaining = order.quantity - order.filled_quantity
        lot = self._lot(order.contract)
        tick = inst.tick_size if inst is not None else Decimal("0.05")
        levels = quote.asks if side == "BUY" else quote.bids
        if not levels:
            if quote.last_price is None:
                return remaining
            price = slipped(quote.last_price, side, self.config.fallback_slippage_bps, tick)
            if cap is not None and ((side == "BUY" and price > cap) or (side == "SELL" and price < cap)):
                return remaining
            self._apply_fill(order, remaining, price)
            return ZERO
        fills, remaining = walk_depth(levels, side, remaining, cap=cap, lot=lot)
        for price, quantity in fills:
            self._apply_fill(order, quantity, price)
        if remaining > 0 and equity_sweep and cap is None:
            last_price = fills[-1][0] if fills else levels[-1][0]
            self._apply_fill(order, remaining, slipped(last_price, side, self.config.fallback_slippage_bps, tick))
            remaining = ZERO
        return remaining

    def _arrive(self, order, quote, inst):
        """First look at the book once the order is eligible (or just triggered)."""
        order.last_quote_sequence = quote.sequence
        kind = _kind(order.contract)
        kite_type = order.kite_order_type
        if kite_type in {"MARKET", "SL-M"} or order.immediate_or_cancel:
            cap = order.limit_price if kite_type == "LIMIT" else None
            remaining = self._execute_market(order, quote, inst, cap=cap, equity_sweep=(kind == "EQ"))
            if remaining > 0 and order.status in WORKING_STATUSES:
                self._cancel_locked(order, "Unfilled quantity cancelled (market protection)", code="FFP_IOC_REMAINDER")
            elif order.status in WORKING_STATUSES:
                order.save()
            return
        # LIMIT / SL: marketable part fills like a market order capped at the limit; the rest rests.
        self._execute_market(order, quote, inst, cap=order.limit_price)
        if order.status in WORKING_STATUSES:
            order.save()

    def _check_trigger(self, order, quote):
        ltp = quote.last_price
        if ltp is None or order.stop_price is None:
            return False
        return ltp >= order.stop_price if order.side == "BUY" else ltp <= order.stop_price

    def _rest(self, order, quote, inst):
        """Resting limit: fill at the limit only on a trade-through, capped by displayed quantity."""
        if quote.sequence <= order.last_quote_sequence:
            return
        order.last_quote_sequence = quote.sequence
        tick = inst.tick_size if inst is not None else Decimal("0.05")
        available, reason = trade_through_quantity(quote, order.side, order.limit_price, tick)
        if reason == "last_trade":
            previous = self._last_volume.get(order.pk)
            self._last_volume[order.pk] = quote.volume
            if quote.volume is None or previous is None or quote.volume <= previous:
                available = ZERO  # no new trade since the last look
        else:
            self._last_volume[order.pk] = quote.volume
        quantity = floor_to_lot(min(available, order.quantity - order.filled_quantity), self._lot(order.contract))
        if quantity > 0:
            self._apply_fill(order, quantity, order.limit_price)
        else:
            order.save(update_fields=["last_quote_sequence"])

    def _process(self, order, quote, now):
        if order.status not in WORKING_STATUSES or now < order.eligible_at or not self._now_open(now):
            return
        inst = self.market.resolve(order.conid)
        if not order.arrived:
            if quote.received_at < order.eligible_at:
                return  # the quote seen at acceptance (or inside the latency) is never used to fill
            order.arrived = True
            if order.order_type in {"STP", "STP_LMT"} and not order.triggered:
                if not self._check_trigger(order, quote):
                    order.last_quote_sequence = quote.sequence
                    order.save()
                    return
                order.triggered = True
                self._set_status(order, SUBMITTED, message="Triggered")
            self._arrive(order, quote, inst)
            return
        if order.order_type in {"STP", "STP_LMT"} and not order.triggered:
            if quote.sequence <= order.last_quote_sequence:
                return
            if self._check_trigger(order, quote):
                order.triggered = True
                self._set_status(order, SUBMITTED, message="Triggered")
                self._arrive(order, quote, inst)
            else:
                order.last_quote_sequence = quote.sequence
                order.save(update_fields=["last_quote_sequence"])
            return
        if order.limit_price is not None:
            self._rest(order, quote, inst)

    def _process_tokens(self, quotes, now):
        if self.killed:
            return
        account = self._account(lock=False)
        orders = list(self._working(account).filter(token__in=list(quotes)).order_by("id").values_list("pk", "token"))
        for pk, token in orders:
            with transaction.atomic():
                self._account()  # lock the account first, always in this order
                order = PaperOrder.objects.select_for_update().select_related("account").get(pk=pk)
                self._process(order, quotes[token], now)

    def on_market_update(self, quotes):
        if quotes:
            self._process_tokens(quotes, self.clock())
            self.refresh_position_margin()

    # --------------------------------------------------------------- periodic
    def periodic(self, now=None):
        now = now or self.clock()
        self._roll_day(now)
        # Orders whose latency elapsed with no new tick still need their first look.
        pending = list(PaperOrder.objects.filter(account__account_id=self.account_id, status__in=WORKING_STATUSES,
                                                 arrived=False, eligible_at__lte=now).values_list("conid", "token"))
        if pending and self._now_open(now):
            quotes = {}
            for conid, token in pending:
                inst = self.market.resolve(conid)
                quote = self.market.quote(inst, max_age_seconds=self.config.stale_quote_seconds) if inst else None
                if quote is not None:
                    quotes[token] = quote
            if quotes:
                self._process_tokens(quotes, now)
        local = cal.to_ist(now)
        trading_day = cal.is_trading_day(local.date(), self.config.holidays)
        account = self._account(lock=False)
        if trading_day and local.time() >= cal.MIS_SQUARE_OFF and (
                account.last_square_off_day != local.date() or self._mis_open(account)):
            self.square_off_mis(now)
        self.close_of_day(now, trading_day)
        self.update_marks()
        self.refresh_position_margin()

    def _mis_open(self, account):
        """A MIS position or working MIS order exists (a fill that landed after the square-off)."""
        return (PaperPosition.objects.filter(account=account, product="MIS").exclude(quantity=0).exists()
                or self._working(account).filter(product="MIS").exists())

    def update_marks(self):
        """Store the latest traded price on open positions, so the web process can value the account."""
        for position in PaperPosition.objects.filter(account__account_id=self.account_id).exclude(quantity=0):
            quote = self.market.cached_quote(position.token) if position.token else None
            if quote is not None and quote.last_price and quote.last_price != position.last_price:
                PaperPosition.objects.filter(pk=position.pk).update(last_price=quote.last_price)

    def _roll_day(self, now):
        today = cal.to_ist(now).date()
        account = self._account(lock=False)
        if account.trading_day == today:
            return
        nlv, _ = self.valuation(account)
        PaperAccount.objects.filter(pk=account.pk).update(trading_day=today, day_start_net_liquidation=nlv,
                                                          day_realised_pnl=ZERO, day_charges=ZERO)

    def _system_order(self, account, position, side, origin, now, quantity):
        number = self._new_order_number(account)
        return PaperOrder.objects.create(
            account=account, internal_id=f"FFP-{origin}-{number}", broker_order_id=number, origin=origin,
            conid=position.conid, token=position.token, contract=position.contract, product=position.product,
            side=side, quantity=quantity, order_type="MKT", kite_order_type="MARKET", status=SUBMITTED,
            arrived=True, eligible_at=now, created_at=now, updated_at=now,
            trade_log=[{"time": now.isoformat(), "status": SUBMITTED, "message": origin, "error_code": ""}])

    def square_off_mis(self, now):
        """15:20 IST: cancel working MIS orders and close MIS positions at market."""
        today = cal.to_ist(now).date()
        with transaction.atomic():
            account = self._account()
            for order in self._working(account).filter(product="MIS").select_for_update():
                self._cancel_locked(order, "MIS order cancelled at the 15:20 square-off", code="FFP_MIS_SQUARE_OFF")
        for position in list(PaperPosition.objects.filter(account__account_id=self.account_id, product="MIS").exclude(quantity=0)):
            inst = self.market.resolve(position.conid)
            quote = self.market.quote(inst, max_age_seconds=self.config.stale_quote_seconds) if inst else None
            if quote is None:
                quote = self.market.cached_quote(position.token)
            if quote is None or quote.last_price is None:
                logger.warning("finflock MIS square-off waiting for a price conid=%s", position.conid)
                return  # retried on the next pass; the day is not marked done
            with transaction.atomic():
                account = self._account()
                position = PaperPosition.objects.select_for_update().get(pk=position.pk)
                if not position.quantity:
                    continue
                side = "SELL" if position.quantity > 0 else "BUY"
                order = self._system_order(account, position, side, "SQUARE_OFF", now, abs(position.quantity))
                self._execute_market(order, quote, inst, equity_sweep=True)
                if order.status in WORKING_STATUSES:
                    self._cancel_locked(order, "Square-off remainder", code="FFP_IOC_REMAINDER")
        PaperAccount.objects.filter(account_id=self.account_id).update(last_square_off_day=today)

    def close_of_day(self, now, trading_day=True):
        """After 15:30 IST: cancel DAY orders and settle contracts that expired. A holiday cancels nothing."""
        local = cal.to_ist(now)
        today = local.date()
        after_close = local.time() >= cal.SESSION_CLOSE
        open_today = datetime.combine(today, cal.SESSION_OPEN, tzinfo=cal.IST)
        with transaction.atomic():
            account = self._account()
            for order in (self._working(account).select_for_update() if trading_day else []):
                stale = order.created_at < open_today.astimezone(timezone.utc)
                if after_close or stale:
                    self._cancel_locked(order, "DAY order expired at the market close", code="FFP_DAY_EXPIRED")
        settled_all = True
        positions = PaperPosition.objects.filter(account__account_id=self.account_id, kind__in=["OPT", "FUT"],
                                                 expiry__isnull=False).exclude(quantity=0)
        for position in list(positions):
            if position.expiry < today or (position.expiry == today and after_close):
                settled_all = self.settle_expiry(position, now) and settled_all
        if after_close and settled_all:
            PaperAccount.objects.filter(account_id=self.account_id).update(last_close_day=today)

    def settle_expiry(self, position, now):
        """Settle at the underlying's official close on the expiry date, stamped at that day's close.
        A contract that missed its expiry waits for that close and never takes a later day's price. On the
        expiry day itself the last tick is used only if the official close is not available yet."""
        contract = dict(position.contract or {})
        today = cal.to_ist(now).date()
        underlying = self.market.underlying_close(contract, position.expiry)
        if underlying is None and position.expiry >= today:
            underlying = self.market.underlying_price(contract)
        if underlying is None:
            logger.warning("finflock expiry settlement waiting for the underlying price conid=%s", position.conid)
            return False
        stamp = datetime.combine(position.expiry, cal.SESSION_CLOSE, tzinfo=cal.IST).astimezone(timezone.utc)
        stamp = min(stamp, now)
        underlying = Decimal(underlying)
        if position.kind == "OPT":
            strike = _d(contract.get("strike"))
            intrinsic = max(ZERO, underlying - strike) if contract.get("right") == "C" else max(ZERO, strike - underlying)
            price = intrinsic.quantize(Decimal("0.01"))
        else:
            price = underlying.quantize(Decimal("0.01"))
        with transaction.atomic():
            account = self._account()
            position = PaperPosition.objects.select_for_update().get(pk=position.pk)
            if not position.quantity:
                return True
            side = "SELL" if position.quantity > 0 else "BUY"
            order = self._system_order(account, position, side, "EXPIRY", now, abs(position.quantity))
            # Cash settlement, not a trade: no brokerage, exchange, SEBI or stamp duty. STT of
            # 0.125 % on intrinsic value applies only to a long ITM option (charges.py `exercise`).
            self._apply_fill(order, abs(position.quantity), price, kind="EXPIRY", exercise=True, executed_at=stamp)
        return True

    # ------------------------------------------------------- capital / reset
    def add_capital(self, amount):
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount == 0:
            raise ExecutorError("amount must be a non-zero number")
        with transaction.atomic():
            account = self._account()
            if amount < 0 and -amount > self.available_funds(account):
                raise ExecutorError("Withdrawal exceeds the available funds")
            account.cash += amount
            account.initial_capital += amount
            account.day_start_net_liquidation += amount  # a deposit or withdrawal is not today's profit
            account.save()
            self._ledger(account, "DEPOSIT" if amount > 0 else "WITHDRAWAL", amount, "capital",
                         "Capital added" if amount > 0 else "Capital withdrawn")
        return self.account_view()

    def reset(self, initial_capital):
        capital = Decimal(str(initial_capital))
        if not capital.is_finite() or capital <= 0:
            raise ExecutorError("initial_capital must be positive")
        with transaction.atomic():
            account = self._account()
            if self._working(account).exists():
                raise ExecutorError("FFP_ORDERS_OPEN: cancel open orders before a reset")
            if PaperPosition.objects.filter(account=account).exclude(quantity=0).exists():
                raise ExecutorError("FFP_POSITIONS_OPEN: close open positions before a reset")
            account.cash = capital
            account.initial_capital = capital
            account.realised_pnl = account.charges_total = account.position_margin = ZERO
            account.day_realised_pnl = account.day_charges = ZERO
            account.day_start_net_liquidation = capital
            account.save()
            PaperPosition.objects.filter(account=account).delete()
            self._ledger(account, "RESET", capital, "reset", "Account reset")
        return self.account_view()

    # ----------------------------------------------------------- what-if
    def what_if(self, legs):
        """legs: [(instrument, contract, side, quantity, price or None)]. Places nothing."""
        account = self._account(lock=False)
        extra, premium, commission, unpriced = [], ZERO, ZERO, False
        for inst, contract, side, quantity, price in legs:
            quantity = Decimal(quantity)
            signed = quantity if side == "BUY" else -quantity
            if price is None:
                quote = self.market.quote(inst, max_age_seconds=self.config.stale_quote_seconds)
                price = (quote.best_ask if side == "BUY" else quote.best_bid) or quote.last_price if quote else None
            kind = inst.kind
            product = self.product_for(kind)
            if not price and (kind == "OPT" and side == "BUY" or kind == "EQ" and product in {"CNC", "MIS"} and side == "BUY"):
                unpriced = True  # the premium or cost cannot be worked out without a price
            price = _d(price)
            commission += self.charges.compute(charge_segment(kind, product), side, price, quantity)["total"]
            if kind in {"OPT", "FUT"}:
                extra.append((inst.conid, contract, inst, signed))
                if kind == "OPT" and side == "BUY":
                    premium += price * quantity
            elif product == "CNC" and side == "BUY":
                premium += price * quantity
            elif product == "MIS":
                premium += price * quantity / self.config.mis_leverage
        if unpriced:
            return {"init_margin_change": None, "maint_margin_change": None, "equity_with_loan_after": None,
                    "commission": None, "warning": "Margin unknown: no price or fresh quote for a leg",
                    "currency": "INR", "margin_source": "unknown"}
        before, _ = self._risk_margin(self._fno_exposures(account))
        after, source = self._risk_margin(self._fno_exposures(account, extra=extra))
        change = after - before + premium
        nlv, _ = self.valuation(account)
        return {"init_margin_change": float(change), "maint_margin_change": float(change),
                "equity_with_loan_after": float(nlv - commission), "commission": float(commission),
                "warning": {"model": "Kite basket margin unavailable; margin model estimate",
                            "fallback": "Kite basket margin unavailable; fallback estimate"}.get(source, ""),
                "currency": "INR", "margin_source": source}

    # ------------------------------------------------------- basket margin
    def basket_report(self, legs, *, plan=False):
        """Margin of these F&O legs on their own (consider_positions=false), for `margins/basket/`.

        legs: [(instrument, contract, side, quantity, price or None)]. Kite first; the model when Kite fails;
        "unknown" when neither can answer. The model's figure is always reported next to Kite's. Places nothing."""
        money = (lambda amount: None if amount is None else f"{Decimal(amount):.2f}")
        rows, model_legs = [], []
        for inst, contract, side, quantity, price in legs:
            if inst.kind not in {"OPT", "FUT"}:
                raise ValueError(f"Basket margins are for F&O legs only: {inst.tradingsymbol}")
            quantity = Decimal(quantity)
            signed = quantity if side == "BUY" else -quantity
            rows.append({"conid": inst.conid, "tradingsymbol": inst.tradingsymbol, "side": side,
                         "quantity": _s(quantity), "price": _s(price) if price is not None else None})
            model_legs.append((contract, inst, signed, price))
        report = {"consider_positions": False, "at": self.clock().isoformat(), "legs": rows,
                  "kite": None, "kite_error": "", "model": None, "model_error": ""}
        kite_parts = None
        try:
            data = self.market.basket_margin([(inst, side, Decimal(quantity), None)
                                              for inst, _c, side, quantity, _p in legs]) or {}
            final = data.get("final") or {}
            kite_parts = {name: _d(final.get(name)) for name in ("span", "exposure", "additional")}
            kite_parts["total"] = sum(kite_parts.values(), ZERO)
            report["kite"] = {**{name: money(value) for name, value in kite_parts.items()},
                              "option_premium": money(_d(final.get("option_premium"))),
                              "orders": [{key: row.get(key) for key in ("tradingsymbol", "span", "exposure",
                                                                         "option_premium", "additional", "total")}
                                         for row in data.get("orders") or []]}
        except Exception as exc:  # noqa: BLE001 -- the model answers instead
            report["kite_error"] = f"{type(exc).__name__}: {exc}"[:300]
        model_parts = None
        try:
            model_parts = self.model.basket(model_legs)
            report["model"] = {**{name: money(model_parts[name]) for name in
                                  ("span", "exposure", "additional", "total", "premium_paid", "premium_received")},
                               "market": model_parts["market"]}
        except Exception as exc:  # noqa: BLE001
            report["model_error"] = f"{type(exc).__name__}: {exc}"[:300]
        if kite_parts is not None and model_parts is not None:
            self._record_drift("basket", model_legs, kite_parts, data, model_parts)
        chosen, source = (kite_parts, "kite") if kite_parts is not None else (
            (model_parts, "model") if model_parts is not None else (None, "unknown"))
        report["source"] = source
        for name in ("span", "exposure", "additional", "total"):
            report[name] = money(chosen[name]) if chosen is not None else None
        if plan:
            try:
                result = self.model.plan(model_legs, kite_blocked=kite_parts["total"] if kite_parts else None)
                report["plan"] = {key: (money(value) if isinstance(value, Decimal) else value)
                                  for key, value in result.items()}
                report["plan_error"] = ""
            except Exception as exc:  # noqa: BLE001
                report["plan"], report["plan_error"] = None, f"{type(exc).__name__}: {exc}"[:300]
        return report

    # ----------------------------------------------------------- snapshots
    def _summary(self, account):
        nlv, unrealised = self.valuation(account)
        blocked = self.blocked_total(account)
        available = account.cash - account.position_margin - blocked - self.mtm_loss(account)
        margin = account.position_margin + blocked
        daily = nlv - account.day_start_net_liquidation if account.trading_day else ZERO
        tags = {"NetLiquidation": nlv, "AvailableFunds": available, "TotalCashValue": account.cash,
                "BuyingPower": max(ZERO, available), "DailyPnL": daily,
                "RealizedPnL": account.day_realised_pnl - account.day_charges, "UnrealizedPnL": unrealised,
                "InitMarginReq": margin, "MaintMarginReq": margin, "ExcessLiquidity": nlv - margin}
        rows = [{"account": account.account_id, "tag": tag, "value": f"{value:.2f}", "currency": "INR", "model_code": ""}
                for tag, value in tags.items()]
        return rows, {"net_liquidation": nlv, "unrealised": unrealised, "available": available, "margin": margin}

    def snapshot(self):
        account = self._account(lock=False)
        since = self.clock() - timedelta(days=self.config.history_days)
        positions = {}
        for position in PaperPosition.objects.filter(account=account).exclude(quantity=0).order_by("id"):
            mark = self._mark(position)
            row = positions.get(position.conid)
            if row is None:
                positions[position.conid] = {"position": position, "quantity": position.quantity,
                                             "cost": position.average_price * position.quantity, "mark": mark}
            else:  # CNC and MIS legs of one stock are one contract for the engine
                row["quantity"] += position.quantity
                row["cost"] += position.average_price * position.quantity
        position_rows = []
        for conid, row in positions.items():
            if not row["quantity"]:
                continue
            position_rows.append({**self._contract(row["position"]), "account": account.account_id,
                                  "quantity": _s(row["quantity"]),
                                  "average_cost": _s((row["cost"] / row["quantity"]).quantize(Decimal("0.0001"))),
                                  "market_price": _s(row["mark"])})
        orders = PaperOrder.objects.filter(account=account).select_related("account")
        open_orders = [self.order_row(o) for o in orders.filter(status__in=WORKING_STATUSES).order_by("id")]
        completed = [self.order_row(o) for o in orders.exclude(status__in=WORKING_STATUSES)
                     .filter(updated_at__gte=since).order_by("id")]
        executions = [self.execution_row(fill) for fill in PaperFill.objects.filter(account=account, executed_at__gte=since)
                      .select_related("order").order_by("id")]
        summary, _ = self._summary(account)
        return {"accounts": [{"account_id": account.account_id}], "account_summary": summary,
                "positions": position_rows, "open_orders": open_orders, "completed_orders": completed,
                "executions": executions, "reconciled": True}

    def execution_row(self, fill):
        return {**dict(fill.contract or {}), "execution_id": fill.execution_id,
                "broker_order_id": fill.order.broker_order_id, "permanent_id": fill.order.broker_order_id,
                "account": self.account_id, "side": fill.side, "quantity": _s(fill.quantity), "price": _s(fill.price),
                "executed_at": fill.executed_at.astimezone(timezone.utc).isoformat(),
                "commission": f"{fill.commission:.2f}", "charges": dict(fill.charges or {}), "currency": "INR",
                "kind": fill.kind, "internal_id": fill.order.internal_id}

    def account_view(self):
        account = self._account(lock=False)
        _rows, values = self._summary(account)
        positions = []
        for position in PaperPosition.objects.filter(account=account).exclude(quantity=0).order_by("id"):
            mark = self._mark(position)
            positions.append({**self._contract(position), "product": position.product, "quantity": _s(position.quantity),
                              "average_price": _s(position.average_price), "last_price": _s(mark),
                              "unrealised_pnl": f"{(mark - position.average_price) * position.quantity:.2f}",
                              "realised_pnl": f"{position.realised_pnl:.2f}"})
        fills = [self.execution_row(fill) for fill in
                 PaperFill.objects.filter(account=account).select_related("order").order_by("-id")[:50]]
        ledger = [{"kind": entry.kind, "amount": f"{entry.amount:.2f}", "balance_after": f"{entry.balance_after:.2f}",
                   "reference": entry.reference, "description": entry.description,
                   "created_at": entry.created_at.isoformat()}
                  for entry in LedgerEntry.objects.filter(account=account).order_by("-id")[:200]]
        return {"account_id": account.account_id, "mode": "paper", "currency": "INR",
                "initial_capital": f"{account.initial_capital:.2f}", "cash": f"{account.cash:.2f}",
                "available_funds": f"{values['available']:.2f}", "margin_used": f"{values['margin']:.2f}",
                "realised_pnl": f"{account.realised_pnl:.2f}", "unrealised_pnl": f"{values['unrealised']:.2f}",
                "charges_today": f"{account.day_charges:.2f}", "charges_total": f"{account.charges_total:.2f}",
                "net_liquidation": f"{values['net_liquidation']:.2f}", "margin_source": account.margin_source,
                "margin_breakdown": dict(account.margin_breakdown or {}), "positions": positions, "recent_fills": fills, "ledger": ledger}

    # ----------------------------------------------------------- plumbing
    def drain_events(self):
        events, self.events = self.events, []
        return events

    def fills_since_drain(self):
        filled, self._filled = self._filled, False
        return filled

    def tokens_of_interest(self):
        tokens = set(PaperOrder.objects.filter(account__account_id=self.account_id, status__in=WORKING_STATUSES)
                     .values_list("token", flat=True))
        tokens |= set(PaperPosition.objects.filter(account__account_id=self.account_id).exclude(quantity=0)
                      .values_list("token", flat=True))
        return {int(token) for token in tokens if token}
