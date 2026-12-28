"""FinFlock broker adapter: Kite market data + the PAPER (or, later, LIVE) executor behind the gateway contract."""

import hashlib
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from django.conf import settings

from .base import BrokerAdapter
from .finflock import black76
from .finflock import market_calendar as cal
from .finflock.bars import TickBarAggregator, timeframe_seconds
from .finflock.executor import ExecutorError, OrderRequest
from .finflock.instruments import InstrumentMaster, clean_decimal
from .finflock.kite_client import KiteClient, KiteError, KiteTokenError
from .finflock.market import KiteMarket, fetch_candles, quote_from_rest, warmup_lookback_days
from .finflock.quotes import QuoteBook
from .finflock.ticker import KiteTicker

logger = logging.getLogger(__name__)

BAR_SIZES = {"1 min": 60, "5 mins": 300, "15 mins": 900, "1 hour": 3600, "1 day": 86400}
UNIT_DAYS = {"D": 1, "W": 7, "M": 31, "Y": 366}


class WaitingForLogin(RuntimeError):
    pass


def _num(value, positive=False):
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value if (value > 0 if positive else value >= 0) else None


class FinFlockBrokerAdapter(BrokerAdapter):
    """One Kite login, one ticker connection, one executor.

    `client_factory`, `ticker_factory` and `credential_loader` are injectable
    so tests run without network.
    """

    def __init__(self, *, client_factory=None, ticker_factory=None, credential_loader=None, clock=None,
                 executor_factory=None):
        from gateway_service.kite_token import current_valid_credential
        self.client_factory = client_factory or (lambda key, token: KiteClient(key, token))
        self.ticker_factory = ticker_factory or (lambda key, token, callback: KiteTicker(key, token, callback))
        self.credential_loader = credential_loader or current_valid_credential
        self.executor_factory = executor_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.connected = False
        self.credential = None
        self.client = self.master = self.ticker = self.market = self.executor = None
        self.book = QuoteBook()
        self.aggregator = TickBarAggregator(5)
        self._lock = threading.Lock()
        self.market_events = deque()
        self.subscriptions = {}
        self._killed = False
        self._last_periodic = 0.0
        self._last_master_check = time.monotonic()
        self.last_error = ""

    # ------------------------------------------------------------ lifecycle
    @property
    def killed(self):
        return self._killed

    @killed.setter
    def killed(self, value):
        self._killed = bool(value)
        if self.executor is not None:
            self.executor.killed = self._killed

    def connect(self):
        credential = self.credential_loader()
        if credential is None:
            raise WaitingForLogin("Kite login required: no valid access token")
        self.credential = credential
        self.client = self.client_factory(credential.api_key, credential.access_token)
        try:
            self.client.profile()
        except KiteTokenError as exc:
            self._expire_rejected_token(credential)
            raise WaitingForLogin(f"Kite rejected the access token: {exc}") from None
        cache_dir = os.getenv("FINFLOCK_CACHE_DIR") or str(settings.FINFLOCK_CACHE_DIR)
        self.master = InstrumentMaster.load(self.client.instruments_csv, cache_dir, now=self.clock())
        # Streams die with the previous connection (as with IBKR): the Backend resubscribes.
        self.subscriptions.clear()
        self.book.clear()
        self.aggregator = TickBarAggregator(5)
        self.ticker = self.ticker_factory(credential.api_key, credential.access_token, self._on_quotes)
        self.market = KiteMarket(self.client, self.master, self.book, ticker=self.ticker, clock=self.clock,
                                 stale_seconds=float(os.getenv("FINFLOCK_STALE_QUOTE_SECONDS", "10")))
        self.executor = self._make_executor(credential)
        self.executor.killed = self._killed
        self.ticker.start()
        self._stream_executor_tokens()
        self.connected = True
        return {"connected": True, "account": self.account_id, "instruments": len(self.master)}

    def _expire_rejected_token(self, credential):
        """A token Kite refuses is no login: readyz must say waiting_for_login, not keep retrying it."""
        from gateway_service.models import KiteCredential
        KiteCredential.objects.filter(pk=1, version=credential.version).update(expires_at=self.clock())

    @property
    def account_id(self):
        if self.credential is None:
            return ""
        return f"FFP-{self.credential.user_id}" if settings.FINFLOCK_MODE == "paper" else self.credential.user_id

    def _make_executor(self, credential):
        if self.executor_factory is not None:
            return self.executor_factory(self)
        if settings.FINFLOCK_MODE == "live":
            from .finflock.live import KiteLiveExecutor
            return KiteLiveExecutor(self)
        from .finflock.paper import PaperExecutor
        return PaperExecutor(self.account_id, credential.user_id, self.market, clock=self.clock)

    def disconnect(self):
        if self.ticker is not None:
            self.ticker.stop()
        self.connected = False

    def token_changed(self):
        """True when the stored token was replaced, expired or rejected since connect."""
        if self.credential is None:
            return False
        current = self.credential_loader()
        if current is None or current.version != self.credential.version:
            return True
        if self.ticker is not None and self.ticker.auth_failed:
            self._expire_rejected_token(self.credential)
            return True
        return False

    def is_connected(self):
        if not self.connected or self.credential is None:
            return False
        if not self.credential.valid(self.clock()):
            return False
        return self.ticker is not None and self.ticker.running

    def wait(self, seconds):
        time.sleep(seconds)

    def _stream_executor_tokens(self):
        try:
            tokens = self.executor.tokens_of_interest()
        except (NotImplementedError, AttributeError):
            tokens = set()
        if tokens and self.ticker is not None:
            self.ticker.subscribe(tokens)

    # ------------------------------------------------------------- ticks
    def _on_quotes(self, quotes):
        """Runs on the ticker thread."""
        for quote in quotes:
            self.book.update(quote)
        with self._lock:
            for quote in quotes:
                if quote.last_price is None:
                    continue
                moment = quote.exchange_time or quote.received_at
                for bar in self.aggregator.on_tick(quote.token, quote.last_price, moment, quote.volume):
                    self._queue_live_bar(bar)

    def _queue_live_bar(self, bar):
        for runtime_key, payload in list(self.subscriptions.items()):
            if int(payload.get("_token") or 0) != bar.token:
                continue
            self.market_events.append(self.bar_event(payload, bar.start, 5, bar.open, bar.high, bar.low, bar.close,
                                                     bar.volume, "kite_live"))

    @staticmethod
    def bar_event(payload, start, seconds, open_, high, low, close, volume, source):
        timeframe = "5s" if source == "kite_live" else payload["timeframe"]
        end = start + timedelta(seconds=seconds)
        generation = str(payload.get("provider_generation") or "")
        stable = f"{payload['conid']}:{payload['subscription_key']}:{timeframe}:{start.isoformat()}:{generation}"
        return {
            "source_event_id": hashlib.sha256(stable.encode()).hexdigest(),
            "subscription_key": payload["subscription_key"], "instrument_id": int(payload["instrument_id"]),
            "conid": int(payload["conid"]), "symbol": payload["symbol"],
            "exchange": payload.get("exchange") or "NSE", "currency": payload.get("currency") or "INR",
            "event_kind": "BAR", "timeframe": timeframe, "event_time": start.isoformat(),
            "window_start": start.isoformat(), "window_end": end.isoformat(),
            "open": str(open_), "high": str(high), "low": str(low), "close": str(close),
            "volume": str(max(Decimal(0), Decimal(volume or 0))), "is_final": True, "source": source,
            "provider": "KITE", "provider_generation": generation, "market_data_type": "LIVE",
            "received_at": datetime.now(timezone.utc).isoformat(), "delay_seconds": 0,
            "processing_mode": "WARMUP" if source == "kite_historical" else "LIVE",
        }

    def drain_market_events(self):
        with self._lock:
            for bar in self.aggregator.flush(self.clock()):
                self._queue_live_bar(bar)
        events = []
        while self.market_events:
            events.append(self.market_events.popleft())
        return events

    def drain_order_events(self):
        return self.executor.drain_events() if self.executor is not None else []

    def pump(self):
        """Feed fresh quotes to the executor and run its timed rules. Called by the worker every loop."""
        if self.executor is None:
            return False
        changed = self.book.drain_changed()
        if changed:
            self.executor.on_market_update(changed)
        if time.monotonic() - self._last_periodic >= 1.0:
            self._last_periodic = time.monotonic()
            self.executor.periodic(self.clock())
            self._stream_executor_tokens()
        if time.monotonic() - self._last_master_check >= 600:
            self._last_master_check = time.monotonic()
            if self.master is not None and self.master.is_stale(self.clock()):
                cache_dir = os.getenv("FINFLOCK_CACHE_DIR") or str(settings.FINFLOCK_CACHE_DIR)
                self.master = InstrumentMaster.load(self.client.instruments_csv, cache_dir, now=self.clock())
                self.market.master = self.master
        return self.executor.fills_since_drain()

    # ------------------------------------------------------------- contracts
    def _require(self):
        if not self.connected or self.master is None:
            raise RuntimeError("Kite is not connected")

    def _instrument(self, payload):
        self._require()
        if payload.get("conid"):
            inst = self.master.by_conid_or_none(payload["conid"])
            if inst is None:
                raise ValueError("Unknown or expired contract identifier")
            return inst
        return self.master.qualify(payload, now=self.clock())

    def search_contracts(self, query, asset_classes=None):
        self._require()
        return self.master.search(query, asset_classes, limit=settings.GATEWAY_CONTRACT_SEARCH_MAX_RESULTS,
                                  today=cal.to_ist(self.clock()).date())

    def option_chain(self, payload):
        self._require()
        underlying = self.master.by_conid_or_none(payload["underlying_conid"])
        if underlying is None or underlying.kind not in {"IND", "EQ"}:
            raise RuntimeError("Underlying contract details were not found")
        chains = self.master.option_chain(underlying, today=cal.to_ist(self.clock()).date())
        return {"underlying": self.master.row(underlying), "chains": chains}

    def qualify_contract(self, payload):
        inst = self._instrument(payload)
        return {**self.master.row(inst), "qualified": True}

    # ------------------------------------------------------------- history
    def historical_bars(self, payload):
        self._require()
        continuous = str(payload.get("asset_class") or "").upper() == "CONTFUT"
        if str(payload.get("what_to_show") or "TRADES").upper() == "OPTION_IMPLIED_VOLATILITY":
            raise ValueError("Kite has no implied-volatility history")
        inst = self._instrument(payload if continuous else {"conid": payload["conid"]})
        seconds = BAR_SIZES.get(payload.get("bar_size", "1 day"))
        if seconds is None:
            raise ValueError("Unsupported bar_size")
        if continuous and seconds != 86400:
            # TODO-verify: Kite documents continuous candles for day bars only.
            raise ValueError("Continuous futures history is daily only")
        match = re.fullmatch(r"([1-9][0-9]*)\s+([DWMY])", str(payload.get("duration") or "").strip().upper())
        if not match:
            raise ValueError("duration must use D, W, M or Y units")
        days = int(match.group(1)) * UNIT_DAYS[match.group(2)]
        end = self.clock()
        if payload.get("end_time"):
            end = datetime.fromisoformat(str(payload["end_time"]).replace("Z", "+00:00"))
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
        rows = fetch_candles(self.client, inst, seconds, end - timedelta(days=days), end, now=self.clock(),
                             continuous=continuous)
        bars = [{"date": start.date().isoformat() if seconds == 86400 else start.isoformat(),
                 "open": str(o), "high": str(h), "low": str(l), "close": str(c), "volume": str(v),
                 "bar_count": 0, "average": str(c)} for start, o, h, l, c, v in rows]
        return {"conid": inst.conid, "symbol": payload.get("symbol") or self.master.row(inst)["symbol"],
                "provider": "KITE", "what_to_show": payload.get("what_to_show", "TRADES"),
                "bar_size": payload.get("bar_size", "1 day"), "bars": bars}

    def historical_schedule(self, payload):
        self._require()
        inst = self._instrument({"conid": payload["conid"]})
        end = cal.to_ist(self.clock()).date()
        if payload.get("end_time"):
            end = cal.to_ist(datetime.fromisoformat(str(payload["end_time"]).replace("Z", "+00:00"))).date()
        sessions = []
        for day in cal.trading_sessions(end, int(payload["days"])):
            start, close = cal.session_bounds(day)
            sessions.append({"reference_date": day.isoformat(), "start": start.astimezone(cal.IST).isoformat(),
                             "end": close.astimezone(cal.IST).isoformat()})
        return {"conid": inst.conid, "symbol": payload.get("symbol") or inst.tradingsymbol, "provider": "KITE",
                "timezone": "Asia/Kolkata", "sessions": sessions}

    # --------------------------------------------------------- subscriptions
    def subscribe_market_data(self, payload):
        self._require()
        key = payload["subscription_key"]
        runtime_key = payload.get("gateway_subscription_key") or key
        generation = str(payload.get("provider_generation") or "")
        held = self.subscriptions.get(runtime_key)
        if held and str(held.get("provider_generation") or "") != generation:
            self.cancel_market_data({"subscription_key": key, "gateway_subscription_key": runtime_key})
        if runtime_key in self.subscriptions:
            return {"subscription_key": key, "gateway_subscription_key": runtime_key, "state": "ACTIVE",
                    "historical_bar_count": 0, "reused": True, "probe": bool(payload.get("probe")),
                    "provider_generation": generation}
        inst = self._instrument({"conid": payload["conid"]})
        seconds = timeframe_seconds(payload["timeframe"])
        count = 0 if payload.get("probe") else max(0, int(payload.get("historical_bars") or 0))
        stored = {**payload, "_token": inst.token, "_gateway_subscription_key": runtime_key}
        history = []
        if count and seconds >= 60:
            now = self.clock()
            start = now - timedelta(days=warmup_lookback_days(count, seconds))
            history = fetch_candles(self.client, inst, seconds, start, now, now=now)[-count:]
            if not history:
                raise RuntimeError("Kite historical request returned no bars")
            for start_at, o, h, l, c, v in history:
                self.market_events.append(self.bar_event(stored, start_at, seconds, o, h, l, c, v, "kite_historical"))
        self.subscriptions[runtime_key] = stored
        self.ticker.subscribe([inst.token])
        return {"subscription_key": key, "gateway_subscription_key": runtime_key, "state": "ACTIVE",
                "historical_bar_count": len(history), "conid": inst.conid, "probe": bool(payload.get("probe")),
                "provider_generation": generation, "market_data_type": "LIVE", "delay_seconds": 0,
                "warmup_note": "Kite has no 5-second history; warm-up starts empty" if count and seconds < 60 else ""}

    def cancel_market_data(self, payload):
        key = payload["subscription_key"]
        names = [name for name, item in self.subscriptions.items()
                 if name == payload.get("gateway_subscription_key") or item.get("subscription_key") == key]
        tokens = set()
        for name in names:
            tokens.add(int(self.subscriptions.pop(name).get("_token") or 0))
        still = {int(item.get("_token") or 0) for item in self.subscriptions.values()}
        keep = self.executor.tokens_of_interest() if self.executor is not None else set()
        idle = tokens - still - keep - {0}
        if idle and self.ticker is not None:
            self.ticker.unsubscribe(idle)
        return {"subscription_key": key, "state": "INACTIVE", "cancelled": len(names)}

    # ---------------------------------------------------------------- orders
    def _order_request(self, payload, inst):
        def dec(name):
            value = payload.get(name)
            return Decimal(str(value)) if value not in (None, "") else None
        return OrderRequest(
            internal_id=str(payload["internal_id"]), account=str(payload.get("account") or self.account_id),
            side=str(payload["side"]).upper(), quantity=Decimal(str(payload["quantity"])),
            order_type=str(payload.get("order_type") or "MKT").upper(), limit_price=dec("limit_price"),
            stop_price=dec("stop_price"), time_in_force=str(payload.get("time_in_force") or "DAY").upper(),
            instrument=inst, contract=self.master.row(inst))

    def _check_account(self, payload):
        account = str(payload.get("account") or "")
        if account and account != self.account_id:
            raise ValueError(f"Order account {account} is not this session's account {self.account_id}")

    def place_order(self, payload):
        self._require()
        self._check_account(payload)
        inst = self._instrument(payload)
        try:
            return self.executor.place(self._order_request(payload, inst))
        except ExecutorError as exc:
            raise ValueError(str(exc)) from None

    def place_option_order(self, payload):
        self._require()
        if str(payload.get("asset_class") or "").upper() != "OPT":
            raise ValueError("Option order requires asset_class OPT")
        inst = self._instrument({"conid": payload["conid"]})
        row = self.master.row(inst)
        expected = {
            "expiration": str(payload.get("expiration") or "").replace("-", "")[:8],
            "right": str(payload.get("right") or "").upper(),
            "strike": clean_decimal(payload.get("strike")),
            "multiplier": clean_decimal(payload.get("multiplier")),
            "trading_class": str(payload.get("trading_class") or ""),
        }
        actual = {"expiration": row["expiration"], "right": row["right"], "strike": row["strike"],
                  "multiplier": clean_decimal(row["multiplier"]), "trading_class": row["trading_class"]}
        if inst.kind != "OPT" or expected != actual:
            raise RuntimeError("Qualified option identity does not match the selected contract")
        return self.place_order(payload)

    def place_combo_order(self, payload):
        raise ValueError("COMBO_NOT_SUPPORTED: Kite has no combo orders; send the legs separately, hedge first")

    def modify_order(self, payload):
        self._require()
        try:
            return self.executor.modify(payload)
        except ExecutorError as exc:
            raise ValueError(str(exc)) from None

    def cancel_order(self, payload):
        self._require()
        try:
            return self.executor.cancel(payload)
        except ExecutorError as exc:
            raise ValueError(str(exc)) from None

    def what_if_order(self, payload):
        self._require()
        legs = []
        if payload.get("legs"):
            quantity = Decimal(str(payload["quantity"]))
            action = str(payload.get("action") or "BUY").upper()
            for leg in payload["legs"]:
                inst = self._instrument({"conid": leg["conid"]})
                side = str(leg["side"]).upper()
                if action == "SELL":
                    side = "SELL" if side == "BUY" else "BUY"
                legs.append((inst, self.master.row(inst), side, quantity * int(leg.get("ratio") or 1), None))
        else:
            inst = self._instrument({"conid": payload["conid"]})
            price = payload.get("limit_price")
            legs.append((inst, self.master.row(inst), str(payload["side"]).upper(),
                         Decimal(str(payload.get("quantity") or inst.lot_size)), price))
        return self.executor.what_if(legs)

    def basket_margin(self, payload):
        """Read-only margin of the given legs on their own (`margins/basket/`). Places nothing.
        With "baskets", each basket is margined on its own; one that cannot be read reports its error."""
        self._require()
        if not hasattr(self.executor, "basket_report"):
            raise ValueError("Basket margins are only available in PAPER mode")
        if "baskets" not in payload:
            return self._basket_report(payload)
        result = {}
        for item in payload["baskets"]:
            try:
                result[item["key"]] = self._basket_report(item)
            except Exception as exc:  # noqa: BLE001 -- one basket never spoils the others
                result[item["key"]] = {"source": "unknown", "error": f"{type(exc).__name__}: {exc}"[:300],
                                       "span": None, "exposure": None, "additional": None, "total": None}
        return {"baskets": result}

    def _basket_report(self, payload):
        legs = []
        for leg in payload["legs"]:
            inst = self._instrument({"conid": leg["conid"]})
            quantity = Decimal(str(leg["quantity"])) if leg.get("quantity") not in (None, "") else Decimal(inst.lot_size)
            price = Decimal(str(leg["price"])) if leg.get("price") not in (None, "") else None
            legs.append((inst, self.master.row(inst), str(leg["side"]).upper(), quantity, price))
        return self.executor.basket_report(legs, plan=bool(payload.get("plan")))

    def refresh_state(self):
        if self.executor is None:
            return {"accounts": [], "account_summary": [], "positions": [], "open_orders": [],
                    "completed_orders": [], "executions": [], "reconciled": False}
        return self.executor.snapshot()

    # --------------------------------------------------------- option quotes
    def option_quotes(self, payload):
        self._require()
        if payload["mode"] != settings.FINFLOCK_MODE:
            raise ValueError("Option data mode must match the configured Gateway")
        now = self.clock()
        errors, requested, seen = [], [], set()
        for contract in payload["contracts"]:
            try:
                inst = self._instrument(contract)
            except ValueError as exc:
                errors.append({"conid": contract.get("conid"), "error_code": "NOT_LISTED", "error_message": str(exc),
                               "occurred_at": now.isoformat()})
                continue
            if inst.conid not in seen:
                seen.add(inst.conid)
                requested.append(inst)
        if not requested:
            raise ValueError("No requested option contract qualified")
        options = [inst for inst in requested if inst.kind == "OPT"]
        extra, future_for = [], {}
        for inst in options:
            underlying = self.master.underlying_of(inst)
            if underlying is not None and underlying.conid not in seen:
                seen.add(underlying.conid)
                extra.append(underlying)
            futures = self.master.futures(inst.name, inst.exchange, on_or_after=inst.expiry)
            if futures:
                future_for[inst.conid] = futures[0]
                if futures[0].conid not in seen:
                    seen.add(futures[0].conid)
                    extra.append(futures[0])
        everything = requested + extra
        data = self.client.quote([inst.key for inst in everything])
        quotes = {}
        for inst in everything:
            if inst.key in data:
                quotes[inst.conid] = quote_from_rest(inst.token, data[inst.key], now)
                self.book.update(quotes[inst.conid])
        rate = float(settings.FINFLOCK_RISK_FREE_RATE)
        rows = []
        for inst in requested:
            quote = quotes.get(inst.conid)
            if quote is None:
                errors.append({"conid": inst.conid, "error_code": "NO_QUOTE", "error_message": "Kite returned no quote",
                               "occurred_at": now.isoformat()})
                continue
            row = {**self.master.row(inst), "observed_at": now.isoformat(), "market_data_type": 1,
                   "bid": _num(quote.best_bid, positive=True), "ask": _num(quote.best_ask, positive=True),
                   "last": _num(quote.last_price, positive=True), "oi": _num(quote.oi), "volume": _num(quote.volume),
                   "iv": None, "delta": None, "forward": None, "forward_source": None}
            if inst.kind == "OPT":
                self._greeks(row, inst, quote, quotes, future_for.get(inst.conid), requested, rate, now)
            rows.append(row)
        return {"provider": "KITE", "mode": settings.FINFLOCK_MODE, "rows": rows, "errors": errors, "reused_rows": 0}

    @staticmethod
    def _mid(quote):
        if quote is None:
            return None
        mid = quote.mid
        if mid is not None:
            return float(mid)
        return float(quote.last_price) if quote.last_price else None

    def _greeks(self, row, inst, quote, quotes, future, requested, rate, now):
        years = black76.years_between(now, cal.expiry_close(inst.expiry))
        if years <= 0:
            return
        underlying = self.master.underlying_of(inst)
        spot = self._mid(quotes.get(underlying.conid)) if underlying else None
        if underlying is not None and quotes.get(underlying.conid) and quotes[underlying.conid].last_price:
            spot = float(quotes[underlying.conid].last_price)
        forward, source = None, None
        if future is not None and future.conid in quotes:
            future_price = self._mid(quotes[future.conid])
            future_years = black76.years_between(now, cal.expiry_close(future.expiry))
            if future_price:
                if future.expiry == inst.expiry or not spot:
                    forward, source = future_price, "future"
                else:
                    forward, source = black76.implied_forward(spot, future_price, years, future_years), "future_carry"
        if forward is None and spot:
            # Put-call parity at the listed strike nearest the spot, when both legs were requested.
            pairs = {}
            for other in requested:
                if other.kind == "OPT" and other.name == inst.name and other.expiry == inst.expiry and other.conid in quotes:
                    pairs.setdefault(other.strike, {})[other.right] = self._mid(quotes[other.conid])
            complete = [(abs(float(strike) - spot), strike, legs) for strike, legs in pairs.items() if legs.get("C") and legs.get("P")]
            if complete:
                _distance, strike, legs = min(complete)
                forward = black76.parity_forward(float(strike), legs["C"], legs["P"], years, rate)
                source = "put_call_parity" if forward else None
            if forward is None:
                forward, source = spot * pow(2.718281828459045, rate * years), "spot_carry"
        premium = self._mid(quote)
        if not forward or not premium:
            return
        sigma = black76.implied_vol(premium, forward, float(inst.strike), years, rate, inst.right == "C")
        row["forward"], row["forward_source"] = round(forward, 4), source
        if sigma is None:
            return
        row["iv"] = sigma
        row["delta"] = black76.black76_delta(forward, float(inst.strike), years, sigma, inst.right == "C")
