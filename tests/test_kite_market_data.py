"""Zerodha Kite (FinFlock Broker) as a primary market-data, option-chain and execution provider (zerodha.md 5.1).

No network: every gateway is an in-process fake.
"""
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.accounts.models import BrokerAccount
from apps.allocation.models import PortfolioFlow, RebalancePolicy
from apps.audit.models import OutboxEvent
from apps.execution.models import Fill
from apps.instruments.models import BrokerContract, Instrument, InstrumentProviderMapping
from apps.instruments.services import qualify_option_contract
from apps.market_data.fallback import classify_kite_error, handle_ibkr_failure, publish_provider_event
from apps.market_data.ibkr_options import (
    DELAYED_TICK_TYPE, LIVE_TICK_TYPE, IBKROptionChainClient, expected_tick_type,
)
from apps.market_data.providers.base import ProviderErrorCode
from apps.market_streams.models import (
    InstrumentMarketState, MarketDataConsumerLease, MarketDataProviderTransition, MarketDataSubscription,
)
from apps.market_streams.subscriptions import reconcile_market_subscription
from apps.oms.models import OrderIntent
from apps.oms.option_pricing import marketable_limit_price, protected_option_order, round_to_tick
from apps.portfolios.models import TradingPortfolio
from apps.rebalancing.coordinator import build_portfolio_target_snapshot
from apps.rebalancing.services import plan_rebalance
from apps.risk.models import PreTradeRiskPolicy, pretrade_defaults_for
from apps.strategies.framework import create_instance, evaluate_instance
from apps.strategies.models import OptionSelectionSnapshot
from apps.strategies.option_execution import prepare_option_context
from tests.managed_gateway import bind_gateway_mode
from tests.test_option_strategy_execution import _approved_entry, _option, _underlying


pytestmark = pytest.mark.django_db
D = Decimal


def _zerodha(session):
    session.broker = "ZERODHA"
    session.save()
    return session


def _portfolio(name="Kite", *, broker="ZERODHA", currency="INR"):
    account = BrokerAccount.objects.create(
        account_id=f"FFP-{name}", net_liquidation=1000000, available_cash=1000000,
        buying_power=1000000, base_currency=currency,
    )
    portfolio = TradingPortfolio.objects.create(name=name, account=account)
    session = bind_gateway_mode(portfolio)
    if broker == "ZERODHA":
        _zerodha(session)
    return portfolio, session


def _nifty(conid=1_000_001):
    item = Instrument.objects.create(symbol="NIFTY50", asset_class="IND", exchange="NSE", currency="INR")
    BrokerContract.objects.create(instrument=item, conid=conid, primary_exchange="NSE", local_symbol="NIFTY 50")
    return item


class FakeGateway:
    def __init__(self):
        self.subscribed = []

    def subscribe_market_data(self, payload, key):
        self.subscribed.append(payload)
        return {"command_id": len(self.subscribed)}

    def cancel_market_data(self, payload, key):
        return {"command_id": 0}


def _subscribe(session, instrument, timeframe="1m"):
    MarketDataConsumerLease.objects.create(
        gateway_session=session, instrument=instrument, timeframe=timeframe, consumer_type="MANUAL",
        lease_key=f"lease-{instrument.pk}", expires_at=timezone.now() + timedelta(minutes=5),
    )
    gateway = FakeGateway()
    subscription = reconcile_market_subscription(
        instrument, timeframe, gateway, connection_generation="g1", gateway_session=session,
    )
    return subscription, gateway


def _bar(subscription, *, provider, source, start=None, generation=None, close="22000.5"):
    start = start or timezone.now().replace(microsecond=0, second=0)
    return {
        "source_event_id": f"{provider}:{subscription.instrument_id}:{start.isoformat()}",
        "subscription_key": f"{subscription.gateway_session_id}:{subscription.instrument_id}:{subscription.timeframe}",
        "instrument_id": subscription.instrument_id, "conid": subscription.conid, "symbol": "NIFTY50",
        "event_kind": "BAR", "timeframe": "5s", "event_time": (start + timedelta(seconds=5)).isoformat(),
        "window_start": start.isoformat(), "window_end": (start + timedelta(seconds=5)).isoformat(),
        "open": "22000", "high": "22001", "low": "21999", "close": close, "volume": "0", "is_final": True,
        "provider": provider, "source": source, "market_data_type": "LIVE", "processing_mode": "LIVE",
        "provider_generation": str(generation or subscription.provider_generation),
    }


# --- market data -----------------------------------------------------------------------------------------------


def test_kite_session_subscribes_and_publishes_kite_bars_end_to_end(settings):
    settings.MARKET_DATA_PRIMARY_PROVIDER = "KITE"
    _, session = _portfolio()
    subscription, gateway = _subscribe(session, _nifty())

    assert subscription.primary_provider == "KITE" and subscription.active_provider == "KITE"
    assert gateway.subscribed[-1]["provider"] == "KITE"
    result = publish_provider_event(_bar(subscription, provider="KITE", source="kite_live"))
    assert result == {"accepted": True, "created": True, "provider": "KITE"}
    event = OutboxEvent.objects.get(topic="market.raw.v1")
    assert event.payload["provider"] == "KITE" and event.payload["market_data_type"] == "LIVE"
    subscription.refresh_from_db()
    assert subscription.state == "ACTIVE" and subscription.last_primary_event_at is not None
    # An IBKR event for a Kite subscription is someone else's stream.
    stray = publish_provider_event(_bar(
        subscription, provider="IBKR", source="ibkr_live", start=timezone.now() + timedelta(minutes=1),
    ))
    assert stray == {"accepted": False, "reason": "PROVIDER_MISMATCH"}


def test_kite_warmup_history_is_classified_as_warmup():
    _, session = _portfolio()
    subscription, _ = _subscribe(session, _nifty())
    payload = _bar(subscription, provider="KITE", source="kite_historical")
    payload.pop("processing_mode")
    assert publish_provider_event(payload)["accepted"] is True
    assert OutboxEvent.objects.get(topic="market.raw.v1").payload["processing_mode"] == "WARMUP"


def test_ibkr_session_keeps_ibkr_provider_under_a_kite_deployment(settings):
    settings.MARKET_DATA_PRIMARY_PROVIDER = "KITE"
    _, session = _portfolio("IB", broker="IBKR")
    subscription, gateway = _subscribe(session, _nifty())

    assert subscription.active_provider == "IBKR" and gateway.subscribed[-1]["provider"] == "IBKR"
    assert publish_provider_event(_bar(subscription, provider="IBKR", source="ibkr_live"))["accepted"] is True
    stray = publish_provider_event(_bar(
        subscription, provider="KITE", source="kite_live", start=timezone.now() + timedelta(minutes=1),
    ))
    assert stray["reason"] == "PROVIDER_MISMATCH"


def test_session_without_a_broker_follows_the_deployment_primary(settings):
    from apps.market_data.primary import is_kite_session, session_provider

    settings.MARKET_DATA_PRIMARY_PROVIDER = "IBKR"
    assert session_provider(None) == "IBKR" and session_provider(SimpleNamespace()) == "IBKR"
    settings.MARKET_DATA_PRIMARY_PROVIDER = "kite"
    assert session_provider(None) == "KITE"
    assert session_provider(SimpleNamespace(broker="IBKR")) == "IBKR"
    assert session_provider(SimpleNamespace(broker="ZERODHA")) == "KITE"
    # Only a session that records Zerodha is treated as one.
    assert not is_kite_session(SimpleNamespace()) and is_kite_session(SimpleNamespace(broker="ZERODHA"))
    settings.MARKET_DATA_PRIMARY_PROVIDER = "BOGUS"
    assert session_provider(None) == "IBKR"


def test_unnamed_kite_event_is_inferred_from_its_source():
    _, session = _portfolio()
    subscription, _ = _subscribe(session, _nifty())
    payload = _bar(subscription, provider="KITE", source="kite_live")
    payload.pop("provider")
    assert publish_provider_event(payload)["provider"] == "KITE"


def test_kite_live_probe_recovers_the_primary(settings):
    settings.PRIMARY_RECOVERY_CONFIRMATION_EVENTS = 1
    _, session = _portfolio()
    subscription, _ = _subscribe(session, _nifty())
    probe = uuid.uuid4()
    MarketDataSubscription.objects.filter(pk=subscription.pk).update(
        active_provider="NONE", fallback_state="RECOVERING", primary_probe_generation=probe,
        primary_probe_started_at=timezone.now(),
    )
    subscription.refresh_from_db()
    now = timezone.now()
    start = now.replace(microsecond=0, second=(now.second // 5) * 5) - timedelta(seconds=5)
    payload = _bar(subscription, provider="KITE", source="kite_live", start=start, generation=probe)
    payload["event_time"] = now.isoformat()

    assert publish_provider_event(payload, received_at=now)["accepted"] is True
    subscription.refresh_from_db()
    assert subscription.active_provider == "KITE" and subscription.fallback_state == "PRIMARY"
    transition = MarketDataProviderTransition.objects.get(subscription=subscription, new_provider="KITE")
    assert transition.reason == "KITE_RECOVERED"


def test_kite_failures_are_not_read_as_ibkr_error_codes():
    # 354 is IBKR's "not subscribed"; on Kite it is just a number, and the message decides.
    assert classify_kite_error("354", "boom") == ProviderErrorCode.KITE_TEMPORARY
    assert classify_kite_error(None, "Kite token expired; waiting_for_login") == ProviderErrorCode.KITE_DISCONNECTED
    assert classify_kite_error(None, "Request timed out") == ProviderErrorCode.KITE_TIMEOUT
    _, session = _portfolio()
    subscription, _ = _subscribe(session, _nifty())

    result = handle_ibkr_failure(subscription, "354", "historical candles request failed")
    assert result.last_error.startswith("KITE error 354")
    assert result.active_provider == "NONE"


def test_live_kite_reference_prices_are_execution_usable_but_history_is_not():
    instrument = _nifty()
    state = InstrumentMarketState.objects.create(
        instrument=instrument, status="FRESH", reference_price=22000, latest_event_at=timezone.now(),
        stale_after_seconds=300, reference_price_provider="KITE", reference_price_source="kite_live",
        market_data_type="LIVE",
    )
    assert state.is_execution_usable(execution_mode="PAPER") and state.is_execution_usable(execution_mode="LIVE")
    state.reference_price_source = "kite_historical"
    assert not state.is_execution_usable(execution_mode="PAPER")


def test_market_raw_schema_accepts_kite():
    schema = json.loads(Path("assets/kafka/schemas/market-raw-v1.json").read_text(encoding="utf-8"))
    assert "KITE" in schema["properties"]["provider"]["enum"]
    assert {"IBKR", "FINNHUB"} <= set(schema["properties"]["provider"]["enum"])


# --- option quotes and context -----------------------------------------------------------------------------------


def _quotes(session, data_type, provider=None):
    gateway = SimpleNamespace(option_quotes=lambda contracts: {"mode": session.mode, "rows": [{
        "observed_at": timezone.now().isoformat(), "market_data_type": data_type,
    }]})
    return IBKROptionChainClient(session, gateway=gateway, provider=provider)._quotes([])


def test_kite_paper_session_acts_on_live_tick_type_only():
    session = SimpleNamespace(mode="paper", broker="ZERODHA", market_data_type="DELAYED")
    assert expected_tick_type(session) == LIVE_TICK_TYPE
    assert IBKROptionChainClient(session, gateway=SimpleNamespace()).provider == "KITE"
    assert len(_quotes(session, 1)) == 1
    assert _quotes(session, DELAYED_TICK_TYPE) == []
    # An IB Gateway paper session is unchanged: delayed only.
    ib = SimpleNamespace(mode="paper", broker="IBKR")
    assert expected_tick_type(ib) == DELAYED_TICK_TYPE and _quotes(ib, 1) == []


def test_kite_option_context_runs_the_same_gateway_path(monkeypatch, settings):
    portfolio, instance, version, now = _approved_entry(monkeypatch, settings)
    settings.OPTION_CHAIN_PROVIDER = "KITE"
    _zerodha(portfolio.gateway_session)
    instance.refresh_from_db()

    context = prepare_option_context(
        instance, version, {"bar_id": "kite-entry", "version": 1, "window_end": now.isoformat()}, {},
    )
    assert context["status"] in {"READY", "WAITING_FOR_OPTION_QUOTES"}
    snapshot = OptionSelectionSnapshot.objects.get(strategy_instance=instance)
    assert snapshot.provider == "KITE"
    assert {leg["selection_provider"] for leg in snapshot.selected_legs} == {"KITE"}


def test_option_activation_accepts_the_kite_chain_provider(settings):
    from apps.market_data.primary import GATEWAY_OPTION_CHAIN_PROVIDERS, uses_gateway_option_chain

    settings.OPTION_CHAIN_PROVIDER = "kite"
    assert uses_gateway_option_chain() and "KITE" in GATEWAY_OPTION_CHAIN_PROVIDERS


# --- instruments ---------------------------------------------------------------------------------------------------


def test_finflock_option_row_records_lots_tick_and_the_kite_token():
    underlying = _nifty()
    expiry = timezone.now().date() + timedelta(days=7)
    conid = 0x3A5F_1C2B_4D6E_7F80

    def qualify(payload, key):
        return {**payload, "conid": conid, "local_symbol": "NIFTY26DEC22000CE", "symbol": "NIFTY50",
                "asset_class": "OPT", "exchange": "NFO", "currency": "INR", "kite_instrument_token": 12345678,
                "underlying_conid": underlying.broker_contract.conid,
                "min_size": 65, "size_increment": 65, "min_tick": 0.05}

    option, contract, details = qualify_option_contract(
        underlying_instrument=underlying, expiration=expiry.isoformat(), strike="22000", right="C",
        multiplier="1", trading_class="NIFTY", exchange="NFO", gateway=SimpleNamespace(qualify_contract_exact=qualify),
    )
    assert contract.conid == conid and option.exchange == "NFO" and option.trading_calendar == "XNSE"
    assert option.lot_size == 65 and option.multiplier == 1 and option.min_tick == D("0.05")
    assert details.trading_class == "NIFTY" and details.underlying_id == underlying.pk
    mapping = InstrumentProviderMapping.objects.get(instrument=option, provider="KITE")
    assert mapping.status == "VERIFIED" and mapping.provider_symbol == "NIFTY26DEC22000CE"
    assert mapping.metadata["instrument_token"] == 12345678 and mapping.metadata["tick_size"] == "0.05"
    assert mapping.metadata["min_size"] == "65"
    # An IBKR row carries no token and gets no Kite mapping.
    assert not InstrumentProviderMapping.objects.filter(instrument=underlying, provider="KITE").exists()


# --- INR / NSE defaults ----------------------------------------------------------------------------------------------


def test_new_rows_default_to_the_deployment_currency_exchange_and_calendar(settings):
    settings.DEFAULT_ACCOUNT_CURRENCY = "INR"
    settings.DEFAULT_INSTRUMENT_EXCHANGE = "NSE"
    item = Instrument.objects.create(symbol="RELIANCE")
    assert (item.currency, item.exchange, item.trading_calendar) == ("INR", "NSE", "XNSE")
    assert Fill._meta.get_field("currency").get_default() == "INR"
    assert PortfolioFlow._meta.get_field("currency").get_default() == "INR"
    settings.DEFAULT_ACCOUNT_CURRENCY = "USD"
    settings.DEFAULT_INSTRUMENT_EXCHANGE = "SMART"
    item = Instrument.objects.create(symbol="AAPL")
    assert (item.currency, item.exchange, item.trading_calendar) == ("USD", "SMART", "XNYS")


def test_pre_trade_defaults_follow_the_account_currency(settings):
    settings.DEFAULT_ACCOUNT_CURRENCY = "INR"
    portfolio, _ = _portfolio()
    policy = PreTradeRiskPolicy.objects.create(portfolio=portfolio, **pretrade_defaults_for(portfolio))
    assert policy.maximum_order_notional == D("5000000")
    assert policy.estimated_fixed_fee == D("20") and policy.estimated_commission_rate == D("0.0015")
    usd, _ = _portfolio("US", broker="IBKR", currency="USD")
    assert pretrade_defaults_for(usd) == {
        "maximum_order_notional": D("100000"), "estimated_commission_rate": D("0.0005"),
        "estimated_fixed_fee": D("1"),
    }
    settings.PRETRADE_DEFAULT_FIXED_FEE = "15"
    assert pretrade_defaults_for(portfolio)["estimated_fixed_fee"] == D("15")


def test_strategy_creation_defaults_to_nse_inr(settings):
    settings.DEFAULT_ACCOUNT_CURRENCY = "INR"
    settings.DEFAULT_INSTRUMENT_EXCHANGE = "NSE"
    portfolio, _ = _portfolio()
    instance, _ = create_instance(
        name="INFY fixed", definition_key="FIXED_WEIGHT_REBALANCE", portfolio=portfolio, ticker="INFY",
        timeframe="5m", parameters={"direction": "LONG"}, target_configuration={"target_weight": "0.05"},
        qualify=False,
    )
    assert (instance.instrument.exchange, instance.instrument.currency) == ("NSE", "INR")
    assert instance.instrument.trading_calendar == "XNSE"


# --- protected option orders -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("side,quote,expected", [
    ("BUY", {"ask": D("10.02")}, D("10.25")),       # 10.2204 rounded up to 0.05
    ("SELL", {"bid": D("10.00")}, D("9.80")),        # 9.80 exactly
    ("SELL", {"bid": D("10.07")}, D("9.85")),        # 9.8686 rounded down
    ("SELL", {"bid": D("0.05")}, D("0.05")),         # never below one tick
    ("BUY", {"reference_price": D("100")}, D("102.00")),
    ("SELL", {"bid": D("0"), "reference_price": D("100")}, D("98.00")),
])
def test_marketable_limit_price_applies_the_band_and_tick(side, quote, expected):
    assert marketable_limit_price(side, tick=D("0.05"), band=D("0.02"), **quote) == expected


def test_round_to_tick_rounds_buys_up_and_sells_down():
    assert round_to_tick(D("10.01"), D("0.05"), "BUY") == D("10.05")
    assert round_to_tick(D("10.04"), D("0.05"), "SELL") == D("10.00")
    assert marketable_limit_price("BUY", tick=D("0.05"), band=D("0.02")) is None


def test_option_mkt_orders_on_kite_become_protected_limits(settings):
    settings.OPTION_MARKETABLE_LIMIT_BAND_PCT = 2
    kite, _ = _portfolio()
    ibkr, _ = _portfolio("IB", broker="IBKR")
    underlying = _nifty()
    option = _option(underlying, date.today() + timedelta(days=7), 22000, "P", 77)
    option.min_tick = D("0.05")
    option.save()
    InstrumentMarketState.objects.create(
        instrument=option, status="FRESH", reference_price=100, latest_event_at=timezone.now(),
        quote_bid=D("99.5"), quote_ask=D("100.5"), quote_observed_at=timezone.now(),
    )

    order_type, limit, evidence = protected_option_order(kite, option, "BUY", "MKT", None, D("100"))
    assert (order_type, limit, evidence["basis"]) == ("LMT", D("102.55"), "BID_ASK")
    order_type, limit, _ = protected_option_order(kite, option, "SELL", "MKT", None, D("100"))
    assert (order_type, limit) == ("LMT", D("97.50"))
    # IBKR sessions keep MKT; an explicit LMT is never re-priced; stocks are untouched.
    assert protected_option_order(ibkr, option, "BUY", "MKT", None, D("100")) == ("MKT", None, None)
    assert protected_option_order(kite, option, "BUY", "LMT", D("101"), D("100")) == ("LMT", D("101"), None)
    stock = Instrument.objects.create(symbol="TCS", asset_class="STK", exchange="NSE", currency="INR")
    assert protected_option_order(kite, stock, "BUY", "MKT", None, D("100")) == ("MKT", None, None)
    # A stale quote falls back to the reference price.
    InstrumentMarketState.objects.filter(instrument=option).update(
        quote_observed_at=timezone.now() - timedelta(minutes=30),
    )
    order_type, limit, evidence = protected_option_order(kite, option, "SELL", "MKT", None, D("100"))
    assert (limit, evidence["basis"]) == (D("98.00"), "REFERENCE_PRICE")


def test_kite_option_rebalance_sends_protected_limit_orders():
    portfolio, _ = _portfolio("Kite spread")
    underlying = _underlying()
    expiration = date.today() + timedelta(days=20)
    long_put = _option(underlying, expiration, 21900, "P", 31)
    short_put = _option(underlying, expiration, 22000, "P", 32)
    for item in (long_put, short_put):
        item.min_tick = D("0.05")
        item.save()
    instance, _ = create_instance(
        name="NIFTY put spread kite", definition_key="PUT_CREDIT_SPREAD", portfolio=portfolio,
        instrument_id=underlying.pk, timeframe="1d", parameters={"lots": 1},
        target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False,
    )
    instance.enabled = True
    instance.state = "FLAT"
    instance.save(update_fields=["enabled", "state", "updated_at"])
    evaluate_instance(
        instance,
        bar={"bar_id": "kite-spread-entry", "window_end": timezone.now().isoformat(), "is_final": True,
             "option_context": {"status": "READY", "selected_strategy": "PUT_CREDIT_SPREAD", "entry_score": "80",
                                "reason": "fixture", "legs": [
                 {"instrument_id": long_put.pk, "role": "long_put", "side": "BUY", "ratio": 1, "right": "P",
                  "strike": "21900", "expiration": expiration.isoformat(), "multiplier": "50"},
                 {"instrument_id": short_put.pk, "role": "short_put", "side": "SELL", "ratio": 1, "right": "P",
                  "strike": "22000", "expiration": expiration.isoformat(), "multiplier": "50"},
             ]}},
        indicators={"weekly_atr": "1000", "weekly_close": "22000"}, event_id="kite-spread-entry",
    )
    now = timezone.now()
    InstrumentMarketState.objects.create(
        instrument=long_put, status="FRESH", reference_price=80, latest_event_at=now, stale_after_seconds=3600,
        quote_bid=D("79"), quote_ask=D("81"), quote_observed_at=now,
    )
    InstrumentMarketState.objects.create(
        instrument=short_put, status="FRESH", reference_price=100, latest_event_at=now, stale_after_seconds=3600,
    )
    RebalancePolicy.objects.create(
        portfolio=portfolio, mode="PAPER", instrument_drift_threshold=0, minimum_trade_notional=1,
        fee_buffer=0, cash_buffer_percent=0, maximum_turnover=2,
    )
    snapshot = build_portfolio_target_snapshot(portfolio)
    rebalance = plan_rebalance(
        portfolio, "STRATEGY_TARGETS", "kite-option-rebalance", target_snapshot=snapshot, automatic=True,
        strict_market_state=False,
    )
    intents = {intent.instrument_id: intent for intent in OrderIntent.objects.filter(rebalance=rebalance)}
    assert intents[long_put.pk].order_type == "LMT" and intents[long_put.pk].limit_price == D("82.65")
    assert intents[short_put.pk].order_type == "LMT" and intents[short_put.pk].limit_price == D("98.00")
