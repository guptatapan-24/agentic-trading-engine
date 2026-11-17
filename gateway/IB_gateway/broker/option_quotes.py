"""Bounded option observations on the worker's existing IBKR connection."""

import asyncio
import copy
import time as monotonic_clock
from datetime import datetime, timezone
from math import isfinite

from django.conf import settings


def number(value, *, positive=False):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if isfinite(value) and (value > 0 if positive else value >= 0) else None


#: IBKR tick types. 2 (frozen) and 4 (delayed-frozen) are last-known values
#: from a closed book and never authorize an entry, so neither is requestable.
LIVE_TICK_TYPE = 1
DELAYED_TICK_TYPE = 3

#: Seconds an unlisted (or ambiguous) contract identity is remembered as such.
#: Short, so a strike listed later in the session is picked up.
UNLISTED_CACHE_SECONDS = 600
_UNLISTED = object()


def option_tick_type():
    """The tick type this Gateway's trading mode entitles it to.

    The mode is the decision: a paper account reads delayed data, a live
    account reads real time. `IBKR_MARKET_DATA_TYPE` defaults from the mode
    and can only narrow a paper session, never widen a live one.
    """
    if settings.IBKR_MARKET_DATA_TYPE == "DELAYED":
        if settings.IBC_TRADING_MODE != "paper":
            raise RuntimeError("Delayed market data is restricted to paper mode")
        return DELAYED_TICK_TYPE
    return LIVE_TICK_TYPE


def contract_identity(row):
    """A stable cache key for one requested contract dict."""
    if row.get("conid"):
        return ("conid", int(row["conid"]))
    strike = row.get("strike")
    try:
        strike = repr(float(strike)) if strike not in (None, "") else ""
    except (TypeError, ValueError):
        strike = str(strike)
    right = str(row.get("right") or "").upper()
    right = {"CALL": "C", "PUT": "P"}.get(right, right)
    return (
        "contract", str(row.get("asset_class") or "").upper(), str(row.get("symbol") or "").upper(),
        str(row.get("expiration") or row.get("expiry") or "").replace("-", "")[:8], strike, right,
        str(row.get("trading_class") or ""), str(row.get("exchange") or "").upper(),
        str(row.get("multiplier") or ""), str(row.get("currency") or "").upper(),
    )


class OptionQuotesMixin:
    """Quotes for exact contracts, shared across callers.

    Several strategies on one underlying ask for the same chain on the same
    bar. Two caches make the second and later requests cheap without changing
    what any caller decides on:

    * contract details per identity (conid, multiplier, trading class do not
      change inside a session), so a warm chain skips 42 contract lookups;
    * complete quote rows per conid for `GATEWAY_QUOTE_REUSE_SECONDS`. A row is
      cached only when it passed the same completeness check a fresh request
      waits for, and it keeps its real `observed_at`, so the Backend's quote
      freshness rule still decides whether it is usable.
    """

    def _option_caches(self):
        if not hasattr(self, "_details_cache"):
            self._details_cache = {}
        if not hasattr(self, "_quote_cache"):
            self._quote_cache = {}
        return self._details_cache, self._quote_cache

    def _resolve_contract_details(self, requested):
        """Exact contract details for each requested row, in request order.

        Unlisted or ambiguous identities are dropped, as before: a chain's
        strike/expiry cross product can contain contracts that do not exist.
        """
        details_cache, _ = self._option_caches()
        ttl = float(getattr(settings, "GATEWAY_CONTRACT_DETAILS_CACHE_SECONDS", 0))
        now = monotonic_clock.monotonic()
        resolved = [None] * len(requested)
        missing = []
        for index, row in enumerate(requested):
            hit = details_cache.get(contract_identity(row)) if ttl > 0 else None
            if hit and now < hit[1]:
                resolved[index] = hit[0]
            else:
                missing.append(index)
        if missing:
            # Fresh Contract objects prevent ib_async from reusing cached Ticker fields.
            contracts = [self._contract(requested[index]) for index in missing]

            async def details_for_contracts():
                return await asyncio.wait_for(asyncio.gather(*[
                    self.ib.reqContractDetailsAsync(contract) for contract in contracts
                ]), timeout=20)

            details = self.ib.run(details_for_contracts())
            for index, items in zip(missing, details):
                item = items[0] if len(items) == 1 else _UNLISTED
                if ttl > 0:
                    keep = ttl if item is not _UNLISTED else min(ttl, UNLISTED_CACHE_SECONDS)
                    details_cache[contract_identity(requested[index])] = (item, now + keep)
                resolved[index] = item
        exact, seen = [], set()
        for item in resolved:
            if item is _UNLISTED or item is None or item.contract.conId in seen:
                continue
            seen.add(item.contract.conId)
            exact.append(item)
        return exact

    def _quote_row(self, ticker, metadata):
        contract = ticker.contract
        greeks = ticker.modelGreeks
        return {
            **metadata[contract.conId],
            "observed_at": ticker.time.isoformat() if ticker.time else None,
            "market_data_type": ticker.marketDataType,
            "bid": number(ticker.bid), "ask": number(ticker.ask),
            "last": number(ticker.last, positive=True),
            "oi": number(ticker.callOpenInterest if contract.right == "C" else ticker.putOpenInterest),
            "volume": number(ticker.volume),
            "iv": number(getattr(greeks, "impliedVol", None), positive=True),
            "delta": getattr(greeks, "delta", None) if greeks and isfinite(greeks.delta) else None,
        }

    def option_quotes(self, payload):
        if payload["mode"] != settings.IBC_TRADING_MODE:
            raise ValueError("Option data mode must match the configured Gateway")
        tick_type = option_tick_type()
        exact = self._resolve_contract_details(payload["contracts"])
        metadata = {item.contract.conId: self._contract_data(item.contract, item) for item in exact}
        if not exact:
            raise ValueError("No requested option contract qualified")

        _, quote_cache = self._option_caches()
        reuse = float(getattr(settings, "GATEWAY_QUOTE_REUSE_SECONDS", 0))
        now = monotonic_clock.monotonic()
        rows_by_conid, to_fetch = {}, []
        for item in exact:
            conid = item.contract.conId
            hit = quote_cache.get((conid, tick_type)) if reuse > 0 else None
            if hit and now - hit[1] <= reuse:
                rows_by_conid[conid] = hit[0]
            else:
                to_fetch.append(item)

        errors = []
        if to_fetch:
            tickers = []
            started = datetime.now(timezone.utc)
            try:
                self.ib.reqMarketDataType(tick_type)
                for item in to_fetch:
                    # A copy per request: a cached details object must not hand
                    # ib_async a Contract it already holds a Ticker for.
                    contract = copy.copy(item.contract)
                    ticker = self.ib.reqMktData(contract, "100,101,104,106" if contract.secType == "OPT" else "", False, False)
                    tickers.append(ticker)

                async def collect():
                    deadline = asyncio.get_running_loop().time() + 10
                    while asyncio.get_running_loop().time() < deadline:
                        if all(self._option_quote_ready(ticker, started, tick_type) for ticker in tickers):
                            break
                        await asyncio.sleep(0.2)

                self.ib.run(collect())
                cached_at = monotonic_clock.monotonic()
                for ticker in tickers:
                    row = self._quote_row(ticker, metadata)
                    rows_by_conid[ticker.contract.conId] = row
                    if reuse > 0 and self._option_quote_ready(ticker, started, tick_type):
                        quote_cache[(ticker.contract.conId, tick_type)] = (row, cached_at)
                errors = [item for item in self.recent_errors
                    if item.get("conid") in metadata and item.get("occurred_at", "") >= started.isoformat()]
            finally:
                for ticker in tickers:
                    self.ib.cancelMktData(ticker.contract)
                self.ib.reqMarketDataType(tick_type)
            if len(quote_cache) > 5000:
                horizon = monotonic_clock.monotonic() - reuse
                for key in [key for key, (_row, stamp) in quote_cache.items() if stamp < horizon]:
                    quote_cache.pop(key, None)

        rows = [rows_by_conid[item.contract.conId] for item in exact if item.contract.conId in rows_by_conid]
        return {"provider": "IBKR", "mode": settings.IBC_TRADING_MODE, "rows": rows, "errors": errors,
                "reused_rows": len(exact) - len(to_fetch)}

    @staticmethod
    def _option_quote_ready(ticker, started, tick_type=LIVE_TICK_TYPE):
        # An exact match rejects the frozen fallbacks IBKR substitutes when a
        # book is closed, and rejects real-time data a paper session did not ask
        # for, so provenance always matches what the mode entitled.
        if not ticker.time or ticker.time < started or ticker.marketDataType != tick_type:
            return False
        if ticker.contract.secType != "OPT":
            return number(ticker.last, positive=True) is not None
        oi = ticker.callOpenInterest if ticker.contract.right == "C" else ticker.putOpenInterest
        return all(number(value) is not None for value in (ticker.bid, ticker.ask, ticker.volume, oi)) and ticker.modelGreeks is not None
