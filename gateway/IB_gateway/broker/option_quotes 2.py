"""Bounded option observations on the worker's existing IBKR connection."""

import asyncio
from datetime import datetime, timezone
from math import isfinite

from django.conf import settings


def number(value, *, positive=False):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if isfinite(value) and (value > 0 if positive else value >= 0) else None


class OptionQuotesMixin:
    def option_quotes(self, payload):
        if payload["mode"] != settings.IBC_TRADING_MODE:
            raise ValueError("Option data mode must match the configured Gateway")
        # Fresh Contract objects prevent ib_async from reusing cached Ticker fields.
        contracts = [self._contract(row) for row in payload["contracts"]]
        async def details_for_contracts():
            return await asyncio.wait_for(asyncio.gather(*[
                self.ib.reqContractDetailsAsync(contract) for contract in contracts
            ]), timeout=20)

        details = self.ib.run(details_for_contracts())
        # A chain's strike/expiry cross product can contain unlisted contracts.
        # Keep only unambiguous identities returned by IBKR.
        exact = [items[0] for items in details if len(items) == 1]
        qualified = [item.contract for item in exact]
        metadata = {item.contract.conId: self._contract_data(item.contract, item) for item in exact}
        if not qualified:
            raise ValueError("No requested option contract qualified")
        tickers = []
        started = datetime.now(timezone.utc)
        try:
            # Paper is an account mode, not permission to substitute delayed data.
            self.ib.reqMarketDataType(1)
            for contract in qualified:
                ticker = self.ib.reqMktData(contract, "100,101,104,106" if contract.secType == "OPT" else "", False, False)
                tickers.append(ticker)

            async def collect():
                deadline = asyncio.get_running_loop().time() + 10
                while asyncio.get_running_loop().time() < deadline:
                    if all(self._option_quote_ready(ticker, started) for ticker in tickers):
                        break
                    await asyncio.sleep(0.2)

            self.ib.run(collect())
            rows = []
            for ticker in tickers:
                contract = ticker.contract
                greeks = ticker.modelGreeks
                rows.append({
                    **metadata[contract.conId],
                    "observed_at": ticker.time.isoformat() if ticker.time else None,
                    "market_data_type": ticker.marketDataType,
                    "bid": number(ticker.bid), "ask": number(ticker.ask),
                    "last": number(ticker.last, positive=True),
                    "oi": number(ticker.callOpenInterest if contract.right == "C" else ticker.putOpenInterest),
                    "volume": number(ticker.volume),
                    "iv": number(getattr(greeks, "impliedVol", None), positive=True),
                    "delta": getattr(greeks, "delta", None) if greeks and isfinite(greeks.delta) else None,
                })
            errors = [item for item in self.recent_errors
                if item.get("conid") in metadata and item.get("occurred_at", "") >= started.isoformat()]
            return {"provider": "IBKR", "mode": settings.IBC_TRADING_MODE, "rows": rows, "errors": errors}
        finally:
            for ticker in tickers:
                self.ib.cancelMktData(ticker.contract)
            self.ib.reqMarketDataType(3 if settings.IBKR_MARKET_DATA_TYPE == "DELAYED" else 1)

    @staticmethod
    def _option_quote_ready(ticker, started):
        if not ticker.time or ticker.time < started or ticker.marketDataType != 1:
            return False
        if ticker.contract.secType != "OPT":
            return number(ticker.last, positive=True) is not None
        oi = ticker.callOpenInterest if ticker.contract.right == "C" else ticker.putOpenInterest
        return all(number(value) is not None for value in (ticker.bid, ticker.ask, ticker.volume, oi)) and ticker.modelGreeks is not None
