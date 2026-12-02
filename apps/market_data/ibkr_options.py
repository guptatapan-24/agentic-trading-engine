"""Option chain observations from the portfolio's configured gateway session.

The gateway session is either an IB Gateway child (provider IBKR) or a FinFlock Broker child serving Zerodha Kite
(provider KITE). Both speak the same contract (`contracts/option-chain`, `contracts/qualify`, `options/quotes`), so
one client serves both; only the provider label and the accepted tick type differ.
"""

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_CEILING

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import logging

from apps.broker_gateway.client import GatewayClient
from apps.instruments.services import option_chain
from apps.market_data.primary import IBKR, KITE, is_kite_session

logger = logging.getLogger(__name__)


class IBKROptionDataUnavailable(ValueError):
    retryable = True


#: IBKR tick types. 2 (frozen) and 4 (delayed-frozen) are last-known values from
#: a closed book, so neither is accepted in either mode.
LIVE_TICK_TYPE = 1
DELAYED_TICK_TYPE = 3


def expected_tick_type(session, provider=None):
    """The only tick type this session may act on.

    A Kite session (FinFlock Broker) serves only live Kite prices, in paper and live alike, and reports them as tick
    type 1 with locally computed IV and delta, so it always requires LIVE_TICK_TYPE.

    The session's declared market-data entitlement is the decision, and its
    child requests exactly that type. IBKR serves real time to a subscribed
    login even when delayed is requested, so a paper login with subscriptions
    declares LIVE. Accepting the other type would authorize an entry on
    provenance the session never declared. Without a declaration the mode
    decides: paper reads delayed, live reads real time.
    """
    if str(provider or "").upper() == KITE or is_kite_session(session):
        return LIVE_TICK_TYPE
    declared = getattr(session, "market_data_type", None)
    if declared:
        return LIVE_TICK_TYPE if declared == "LIVE" else DELAYED_TICK_TYPE
    return DELAYED_TICK_TYPE if str(session.mode).lower() == "paper" else LIVE_TICK_TYPE


def decimal_value(value, *, positive=False):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and (result > 0 if positive else result >= 0) else None


def remember_option_quotes(rows):
    """Keep the latest gateway bid/ask on the contracts' market state, for marketable-limit pricing.

    Only existing market-state rows are touched (a leg that is held or traded has one through its lease); creating a
    row here would make an instrument without a reference price look unusable. Never raises.
    """
    try:
        from apps.instruments.models import BrokerContract
        from apps.market_streams.models import InstrumentMarketState

        quotes = {}
        for row in rows or []:
            bid, ask = decimal_value(row.get("bid")), decimal_value(row.get("ask"), positive=True)
            stamp = row.get("observed_at")
            stamp = stamp if hasattr(stamp, "tzinfo") else parse_datetime(str(stamp or ""))
            conid = row.get("conid")
            if bid is None or ask is None or ask < bid or not conid or not stamp:
                continue
            try:
                quotes[int(conid)] = (bid, ask, stamp)
            except (TypeError, ValueError):
                continue
        if not quotes:
            return 0
        instruments = dict(BrokerContract.objects.filter(conid__in=quotes).values_list("conid", "instrument_id"))
        updated = 0
        for conid, instrument_id in instruments.items():
            bid, ask, stamp = quotes[conid]
            updated += InstrumentMarketState.objects.filter(instrument_id=instrument_id).update(
                quote_bid=bid, quote_ask=ask, quote_observed_at=stamp,
            )
        return updated
    except Exception as exc:  # noqa: BLE001 -- pricing aid only; a quote read must never fail on it
        logger.warning("option_quotes stage=remember_failed error_type=%s error=%s", type(exc).__name__, exc)
        return 0


class IBKROptionChainClient:
    """Gateway option chain client (IBKR or KITE; see the module docstring)."""

    provider = IBKR

    def __init__(self, session, *, gateway=None, provider=None):
        self.session = session
        self.gateway = gateway or GatewayClient(session, require_commands=True)
        self.definitions = None
        if provider:
            self.provider = str(provider).upper()
        elif is_kite_session(session):
            self.provider = KITE

    def expiries(self, instrument, parameters):
        self.definitions = option_chain(underlying_instrument=instrument, gateway=self.gateway)
        return sorted({date.fromisoformat(expiry) for row in self.definitions["chains"] for expiry in row["expirations"]})

    def _gateway_quotes(self, contracts):
        """One logical quote request, sent in gateway-sized chunks.

        The gateway accepts at most 42 contracts per request (one 21-strike
        chain), which also bounds how many IBKR market-data lines one request
        holds. The two-sided selector asks for 41 strikes (82 contracts); sent
        whole, the gateway refused it with HTTP 400, which the evaluation
        treated as a configuration error and put the strategy into ERROR.
        """
        size = max(1, int(getattr(settings, "GATEWAY_OPTION_QUOTES_MAX_CONTRACTS", 42)))
        rows, errors, mode = [], [], None
        chunks = [contracts[start:start + size] for start in range(0, len(contracts), size)] or [contracts]
        for chunk in chunks:
            result = self.gateway.option_quotes(chunk)
            if result.get("mode") != self.session.mode:
                raise IBKROptionDataUnavailable(f"{self.provider} quote mode differs from the portfolio gateway session")
            mode = result.get("mode")
            rows.extend(result.get("rows") or [])
            errors.extend(result.get("errors") or [])
        return {"mode": mode, "rows": rows, "errors": errors}

    def _quotes(self, contracts):
        return self._filter_quote_rows(self._gateway_quotes(contracts))

    def _filter_quote_rows(self, result):
        if result.get("mode") != self.session.mode:
            raise IBKROptionDataUnavailable(f"{self.provider} quote mode differs from the portfolio gateway session")
        now = timezone.now()
        tick_type = expected_tick_type(self.session, self.provider)
        max_age = (settings.OPTION_QUOTE_DELAYED_MAX_AGE_SECONDS
                   if tick_type == DELAYED_TICK_TYPE else settings.OPTION_QUOTE_MAX_AGE_SECONDS)
        rows = []
        # Why each row was discarded, so an empty result names its cause.
        self.rejected_quotes = []
        for row in result.get("rows", []):
            stamp = parse_datetime(str(row.get("observed_at") or ""))
            if not stamp or timezone.is_naive(stamp):
                self.rejected_quotes.append(f"conid {row.get('conid')}: observed_at {row.get('observed_at')!r} is missing or zone-less")
                continue
            age = (now - stamp).total_seconds()
            if not 0 <= age <= max_age:
                self.rejected_quotes.append(f"conid {row.get('conid')}: observed {age:.0f}s ago, allowed 0-{max_age}s")
                continue
            if row.get("market_data_type") != tick_type:
                declared = "real-time" if tick_type == LIVE_TICK_TYPE else "delayed"
                reason = (f"conid {row.get('conid')}: {self.provider} tick type {row.get('market_data_type')}, "
                    f"the session is set to {declared} data and requires {tick_type}")
                if row.get("market_data_type") == LIVE_TICK_TYPE and self.provider == IBKR:
                    # Real time arriving on a delayed session means the login is subscribed.
                    reason += "; the login has real-time subscriptions, so re-enter its credentials and answer yes"
                self.rejected_quotes.append(reason)
                continue
            rows.append(row)
        if not rows and result.get("errors"):
            errors = "; ".join(f"{item.get('error_code')}: {item.get('error_message')}" for item in result["errors"])
            raise IBKROptionDataUnavailable(f"{self.provider} option market data unavailable: {errors}")
        return rows

    def underlying_price(self, instrument):
        """The fresh real-time underlying quote, or None when none is available."""
        rows = self._quotes([{
            "conid": instrument.broker_contract.conid, "asset_class": instrument.asset_class,
            "exchange": instrument.exchange, "currency": instrument.currency,
        }])
        return decimal_value(rows[0].get("last"), positive=True) if rows else None

    def underlying_and_leg_quotes(self, instrument, contracts):
        """`underlying_price` and `contract_quotes` in one gateway request.

        Same rows, same filters, same freshness rules as the two separate
        calls; one queue slot and one IBKR wait instead of two. Returns
        `(spot, quotes, legs_error)`. Raises only when nothing came back at all
        and IBKR reported errors, exactly as the underlying call did first.
        `legs_error` carries the message the separate leg call would have
        raised (no leg rows while IBKR reported errors), so callers can keep
        reporting it.
        """
        underlying_conid = str(instrument.broker_contract.conid)
        result = self._gateway_quotes([
            {"conid": instrument.broker_contract.conid, "asset_class": instrument.asset_class,
             "exchange": instrument.exchange, "currency": instrument.currency},
            *[{**contract, "asset_class": "OPT"} for contract in contracts],
        ])
        underlying_raw = [row for row in result["rows"] if str(row.get("conid")) == underlying_conid]
        leg_raw = [row for row in result["rows"] if str(row.get("conid")) != underlying_conid]
        if not result["rows"] and result["errors"]:
            errors = "; ".join(f"{item.get('error_code')}: {item.get('error_message')}" for item in result["errors"])
            raise IBKROptionDataUnavailable(f"{self.provider} option market data unavailable: {errors}")
        underlying_rows = self._filter_quote_rows({**result, "rows": underlying_raw, "errors": []})
        rejected = list(self.rejected_quotes)
        spot = decimal_value(underlying_rows[0].get("last"), positive=True) if underlying_rows else None
        leg_rows = self._filter_quote_rows({**result, "rows": leg_raw, "errors": []})
        self.rejected_quotes = rejected + self.rejected_quotes
        legs_error = None
        if not leg_rows and result["errors"]:
            errors = "; ".join(f"{item.get('error_code')}: {item.get('error_message')}" for item in result["errors"])
            legs_error = f"{self.provider} option market data unavailable: {errors}"
        remember_option_quotes(leg_rows)
        return spot, self._leg_quotes(leg_rows), legs_error

    def contract_quotes(self, contracts):
        """Fresh quotes for already-qualified contracts, keyed by conid.

        Used to mark an open structure for the soft-exit policy, so it asks for
        exact conids rather than re-deriving a chain. `close` is the midpoint --
        the mark a position is valued at, and the analogue of the candle close
        the source policy reads.
        """
        rows = self._quotes([{**contract, "asset_class": "OPT"} for contract in contracts])
        remember_option_quotes(rows)
        return self._leg_quotes(rows)

    @staticmethod
    def _leg_quotes(rows):
        quotes = {}
        for row in rows:
            bid, ask = decimal_value(row.get("bid")), decimal_value(row.get("ask"), positive=True)
            if bid is None or ask is None or ask < bid or not row.get("conid"):
                continue
            # Keyed by string: a conid crosses the gateway as JSON and comes back
            # as either a number or a string, while the caller holds the stored
            # integer. One representation on both sides keeps the join exact.
            quotes[str(row["conid"])] = {
                "conid": str(row["conid"]), "bid": bid, "ask": ask, "close": (bid + ask) / 2,
                "iv": decimal_value(row.get("iv"), positive=True),
                "volume": decimal_value(row.get("volume")),
                # When the quote was observed; the exit gate judges staleness on it.
                "observed_at": parse_datetime(str(row.get("observed_at") or "")),
            }
        return quotes

    def chain(self, instrument, parameters, expiration):
        spot = self.underlying_price(instrument)
        if spot is None:
            detail = "; ".join(getattr(self, "rejected_quotes", [])) or f"{self.provider} returned no positive last price"
            raise IBKROptionDataUnavailable(f"A fresh real-time {self.provider} underlying quote is required ({detail})")
        if self.definitions is None:
            self.expiries(instrument, parameters)
        chains = [row for row in self.definitions["chains"] if expiration.isoformat() in row["expirations"]]
        if not chains:
            raise IBKROptionDataUnavailable(f"{self.provider} has no chain for the requested expiry")
        requested_class = parameters.get("option_trading_class")
        if requested_class:
            chains = [row for row in chains if row["trading_class"] == requested_class]
        if not chains:
            raise IBKROptionDataUnavailable(f"{self.provider} has no chain for the requested trading class")
        chain = min(chains, key=lambda row: (row["trading_class"] != instrument.symbol, row["exchange"] != instrument.exchange, row["exchange"] != "SMART", row["trading_class"]))
        count = int(parameters.get("option_strike_count", 21))
        strikes = sorted(sorted(chain["strikes"], key=lambda value: abs(Decimal(value) - spot))[:count], key=Decimal)
        contracts = [{
            "symbol": instrument.symbol, "asset_class": "OPT", "currency": instrument.currency,
            "exchange": chain["exchange"], "trading_class": chain["trading_class"],
            "multiplier": chain["multiplier"], "expiration": expiration.isoformat(),
            "strike": strike, "right": right,
        } for strike in strikes for right in ("C", "P")]
        rows = []
        for row in self._quotes(contracts):
            bid, ask = decimal_value(row.get("bid")), decimal_value(row.get("ask"), positive=True)
            oi, volume = decimal_value(row.get("oi")), decimal_value(row.get("volume"))
            strike = decimal_value(row.get("strike"), positive=True)
            if bid is None or ask is None or ask < bid or oi is None or volume is None or strike is None:
                continue
            if row.get("right") not in {"C", "P"} or not row.get("conid") or strike not in {Decimal(value) for value in strikes}:
                continue
            if str(row.get("expiration", "")).replace("-", "")[:8] != expiration.strftime("%Y%m%d"):
                continue
            if row.get("trading_class") != chain["trading_class"] or decimal_value(row.get("multiplier")) != Decimal(chain["multiplier"]):
                continue
            minimum = decimal_value(row.get("min_size"), positive=True)
            increment = decimal_value(row.get("size_increment"), positive=True)
            if minimum is None or increment is None:
                continue
            lot_size = (minimum / increment).to_integral_value(rounding=ROUND_CEILING) * increment
            rows.append({**row, "lot_size": str(lot_size), "strike": strike, "bid": bid, "ask": ask,
                "price": (bid + ask) / 2, "oi": int(oi), "volume": int(volume),
                "iv": decimal_value(row.get("iv"), positive=True),
                "delta": Decimal(str(row["delta"])) if row.get("delta") is not None else None,
                "expiration": expiration, "chain_definition": chain,
            })
        if not rows:
            raise IBKROptionDataUnavailable(f"{self.provider} returned no fresh option bid/ask, OI and volume observations; check market-data permissions")
        remember_option_quotes(rows)
        result = {"rows": rows, "spot": spot, "expiration": expiration,
            "observed_at": min(parse_datetime(row["observed_at"]) for row in rows), "provider": self.provider}
        return result


#: Broker-neutral name for the gateway option chain client.
GatewayOptionChainClient = IBKROptionChainClient
