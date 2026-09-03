from datetime import date, datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal

import pytest
import requests
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from apps.accounts.models import BrokerAccount
from apps.allocation.models import RebalancePolicy
from apps.instruments.models import BrokerContract, Instrument, OptionContract
from apps.market_streams.models import InstrumentMarketState
from apps.market_data.dhan_options import DhanOptionChainClient, DhanOptionsTemporaryError
from apps.oms.models import Order, OrderIntent
from apps.oms.services import apply_execution
from apps.portfolios.models import CashLedgerEntry, PortfolioPosition, PositionLedgerEntry, TradingPortfolio
from apps.rebalancing.coordinator import build_portfolio_target_snapshot
from apps.rebalancing.services import plan_rebalance
from apps.risk.models import CapitalReservation
from apps.risk.services import evaluate_intent
from apps.strategies.framework import create_instance, evaluate_instance
from apps.strategies.models import OptionSelectionSnapshot, StrategyAttributedPosition, StrategyDefinition
from apps.strategies.option_execution import (
    RPS_SCORE_SCALE, RPS_SCORE_WEIGHTS, entry_score, prepare_option_context,
    select_template_legs, weighted_oi_wall,
)
from apps.strategies.option_templates import OPTION_TEMPLATES
from apps.strategies.plugins import get_plugin
from streaming.flink.jobs.processing import compute_indicator
from tests.managed_gateway import bind_gateway_mode


pytestmark = pytest.mark.django_db
D = Decimal


def _portfolio():
    account = BrokerAccount.objects.create(
        account_id="DU-OPTIONS", net_liquidation=100000,
        available_cash=100000, buying_power=200000, base_currency="INR",
    )
    portfolio = TradingPortfolio.objects.create(name="Automatic options", account=account)
    bind_gateway_mode(portfolio)
    return portfolio


def _underlying():
    item = Instrument.objects.create(
        symbol="NIFTY", asset_class="IND", exchange="NSE", currency="INR",
        trading_calendar="XNSE",
    )
    BrokerContract.objects.create(
        instrument=item, conid=910000, primary_exchange="NSE", local_symbol="NIFTY",
    )
    return item


def _option(underlying, expiration, strike, right, index):
    item = Instrument.objects.create(
        symbol=f"NIFTY-{expiration:%Y%m%d}-{strike}-{right}", asset_class="OPT",
        exchange="NFO", currency="INR", multiplier=50, lot_size=1,
        fractional_support=False, trading_calendar="XNSE",
    )
    BrokerContract.objects.create(
        instrument=item, conid=920000 + index, primary_exchange="NFO",
        local_symbol=item.symbol,
    )
    OptionContract.objects.create(
        instrument=item, underlying=underlying, underlying_conid=910000,
        expiration=expiration, strike=strike, right=right,
        trading_class="NIFTY", multiplier=50,
    )
    return item


def test_all_source_option_templates_and_auto_selector_are_seeded():
    expected = {*OPTION_TEMPLATES, "RPS_OPTIONS_AUTO_SELECTOR"}
    definitions = StrategyDefinition.objects.filter(key__in=expected)
    assert definitions.count() == 9
    assert set(definitions.values_list("key", flat=True)) == expected
    assert all(get_plugin(item).execution_model == "MULTI_LEG_QUANTITY" for item in definitions)


def test_full_strategy_seed_command_is_idempotent():
    call_command("seed_strategy_definitions", verbosity=0)
    call_command("seed_strategy_definitions", verbosity=0)
    assert StrategyDefinition.objects.count() == 14
    assert StrategyDefinition.objects.filter(key__in={*OPTION_TEMPLATES, "RPS_OPTIONS_AUTO_SELECTOR"}).count() == 9


def test_completed_weekly_boundary_excludes_the_current_partial_week():
    start = datetime(2026, 1, 5, tzinfo=datetime_timezone.utc)
    bars = []
    for index in range(105):
        stamp = start + timedelta(days=index)
        if stamp.weekday() >= 5:
            continue
        close = D(100 + index)
        bars.append({
            "window_end": stamp.isoformat(), "open": str(close - 1),
            "high": str(close + 2), "low": str(close - 2), "close": str(close),
            "volume": "100", "is_final": True,
        })
    weekly_close = compute_indicator(bars, "weekly_close", {"window": 14})
    weekly_atr = compute_indicator(bars, "weekly_atr", {"window": 14})
    current_week = datetime.fromisoformat(bars[-1]["window_end"]).date().isocalendar()[:2]
    expected_close = D(next(
        row["close"] for row in reversed(bars)
        if datetime.fromisoformat(row["window_end"]).date().isocalendar()[:2] != current_week
    ))
    assert weekly_close == expected_close
    assert weekly_atr is not None and weekly_atr > 0


def test_atr_and_top_five_oi_gate_selects_exact_condor_legs():
    assert sum(RPS_SCORE_WEIGHTS.values()) == RPS_SCORE_SCALE == D(100)
    expiration = date(2026, 9, 24)
    rows = []
    for strike in range(21000, 23100, 100):
        for right in ("C", "P"):
            rows.append({
                "strike": D(strike), "right": right, "price": D("100"),
                "bid": D("99"), "ask": D("101"), "oi": 5000 - abs(22000 - strike),
                "volume": 100, "delta": D("0.2") if right == "C" else D("-0.2"),
                "expiration": expiration,
            })
    support = weighted_oi_wall(rows, "P", D(22000))
    resistance = weighted_oi_wall(rows, "C", D(22000))
    score = entry_score(D(22000), D(21000), D(23000), support, resistance)
    legs = select_template_legs(
        "IRON_CONDOR",
        {"main": {"rows": rows, "expiration": expiration}},
        {"minimum_open_interest": 100, "minimum_volume": 1},
        spot=D(22000), oi_support=support, oi_resistance=resistance,
    )
    assert score is not None and score >= 60
    assert [leg["role"] for leg in legs] == ["long_put", "short_put", "short_call", "long_call"]
    assert legs[0]["strike"] < legs[1]["strike"] <= D(22000)
    assert D(22000) <= legs[2]["strike"] < legs[3]["strike"]


def test_dhan_option_client_retries_rate_limit_payload_and_transport_errors(settings):
    settings.DHAN_OPTIONS_ENABLED = True
    settings.DHAN_CLIENT_ID = "client"
    settings.DHAN_ACCESS_TOKEN = "token"
    settings.DHAN_MAX_ATTEMPTS = 3
    settings.DHAN_RETRY_BASE_DELAY_SECONDS = 1
    settings.DHAN_RETRY_MAX_DELAY_SECONDS = 8

    class Response:
        def __init__(self, status_code, payload, headers=None):
            self.status_code = status_code
            self.payload = payload
            self.headers = headers or {}
            self.ok = 200 <= status_code < 300

        def json(self):
            return self.payload

    class Http:
        def __init__(self):
            self.responses = [
                requests.ConnectionError("temporary transport failure"),
                Response(200, {"status": "failure", "remarks": {"error_code": "DH-904"}}, {"Retry-After": "2"}),
                Response(200, {"data": ["2026-09-24"]}),
            ]

        def post(self, *args, **kwargs):
            result = self.responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

    delays = []
    client = DhanOptionChainClient(http=Http(), sleeper=delays.append)
    assert client.expiries(_underlying(), {}) == [date(2026, 9, 24)]
    assert delays == [1, 2]


def test_dhan_option_client_exhaustion_remains_retryable(settings):
    settings.DHAN_OPTIONS_ENABLED = True
    settings.DHAN_CLIENT_ID = "client"
    settings.DHAN_ACCESS_TOKEN = "token"
    settings.DHAN_MAX_ATTEMPTS = 2
    settings.DHAN_RETRY_BASE_DELAY_SECONDS = 0
    settings.DHAN_RETRY_MAX_DELAY_SECONDS = 0

    class Http:
        def post(self, *args, **kwargs):
            raise requests.ConnectionError("still unavailable")

    with pytest.raises(DhanOptionsTemporaryError, match="after 2 attempts") as raised:
        DhanOptionChainClient(http=Http(), sleeper=lambda delay: None).expiries(_underlying(), {})
    assert raised.value.retryable


def test_dhan_option_client_parses_nested_chain_and_normalizes_iv(settings):
    settings.DHAN_OPTIONS_ENABLED = True
    settings.DHAN_CLIENT_ID = "client"
    settings.DHAN_ACCESS_TOKEN = "token"
    settings.DHAN_MAX_ATTEMPTS = 1
    expiration = date(2026, 9, 24)

    class Response:
        status_code = 200
        ok = True
        headers = {}

        def json(self):
            return {"data": {"data": {"last_price": 22000, "oc": {"22000.000000": {
                "ce": {
                    "security_id": 777, "top_bid_price": 99, "top_ask_price": 101,
                    "last_price": 100, "implied_volatility": 20, "oi": 1200,
                    "volume": 300, "greeks": {"delta": 0.5},
                },
                "pe": {"last_price": 100, "oi": 1200, "volume": 300},
            }}}}}

    class Http:
        def post(self, *args, **kwargs):
            return Response()

    chain = DhanOptionChainClient(http=Http()).chain(_underlying(), {}, expiration)
    assert chain["spot"] == D(22000)
    assert len(chain["rows"]) == 1
    assert chain["rows"][0]["security_id"] == "777"
    assert chain["rows"][0]["price"] == D(100)
    assert chain["rows"][0]["iv"] == D("0.2")


def test_prepare_option_context_persists_exact_dhan_to_ibkr_selection(monkeypatch, client):
    portfolio, underlying = _portfolio(), _underlying()
    expiration = date(2026, 9, 24)
    instance, _ = create_instance(
        name="NIFTY prepared spread", definition_key="PUT_CREDIT_SPREAD",
        portfolio=portfolio, instrument_id=underlying.pk, timeframe="1d",
        parameters={"lots": 1}, target_configuration={"target_weight": 0},
        execution_mode="PAPER", qualify=False,
    )
    version = instance.versions.get(version=instance.version)

    class Dhan:
        def expiries(self, instrument, parameters):
            assert instrument == underlying
            return [expiration]

        def chain(self, instrument, parameters, requested_expiration):
            assert instrument == underlying and requested_expiration == expiration
            return {
                "spot": D(22000), "expiration": expiration,
                "observed_at": timezone.now(),
                "rows": [
                    {"security_id": "1", "strike": D(21300), "right": "P", "price": D(75), "bid": D(74), "ask": D(76), "oi": 1000, "volume": 100, "delta": D("-0.10")},
                    {"security_id": "2", "strike": D(21400), "right": "P", "price": D(100), "bid": D(99), "ask": D(101), "oi": 5000, "volume": 500, "delta": D("-0.20")},
                    {"security_id": "3", "strike": D(22600), "right": "C", "price": D(100), "bid": D(99), "ask": D(101), "oi": 5000, "volume": 500, "delta": D("0.20")},
                    {"security_id": "4", "strike": D(22700), "right": "C", "price": D(75), "bid": D(74), "ask": D(76), "oi": 1000, "volume": 100, "delta": D("0.10")},
                ],
            }

    class Gateway:
        def __init__(self):
            self.qualified = []

        def option_chain(self, payload):
            assert payload["underlying_conid"] == 910000
            return {"chains": [{
                "exchange": "NFO", "trading_class": "NIFTY", "multiplier": "50",
                "expirations": [expiration.isoformat()], "strikes": [21300, 21400],
            }]}

        def qualify_contract_exact(self, payload, key):
            self.qualified.append((payload, key))
            return {
                **payload, "conid": 930000 + len(self.qualified),
                "local_symbol": f"NIFTY-{payload['expiration']}-{payload['strike']}-{payload['right']}",
                "primary_exchange": "NSE",
            }

    leased = []
    monkeypatch.setattr(
        "apps.strategies.option_execution._ensure_option_leases",
        lambda selected_instance, legs: leased.append((selected_instance.pk, legs)),
    )
    gateway = Gateway()
    bar = {"bar_id": "prepare-spread", "version": 1, "window_end": "2026-09-01T10:00:00+00:00"}
    context = prepare_option_context(
        instance, version, bar,
        {"weekly_atr": "1000", "weekly_close": "22000"},
        dhan_client=Dhan(), gateway=gateway,
    )
    snapshot = OptionSelectionSnapshot.objects.get(strategy_instance=instance)
    assert context["status"] == "WAITING_FOR_OPTION_QUOTES"
    assert snapshot.atr_support == D(21250) and snapshot.atr_resistance == D(22750)
    assert snapshot.selected_strategy == "PUT_CREDIT_SPREAD"
    assert len(snapshot.selected_legs) == 2 and len(gateway.qualified) == 2
    assert {leg["role"] for leg in snapshot.selected_legs} == {"long_put", "short_put"}
    assert all(leg["conid"] >= 930001 for leg in snapshot.selected_legs)
    assert leased and leased[-1][0] == instance.pk

    for leg in snapshot.selected_legs:
        InstrumentMarketState.objects.create(
            instrument_id=leg["instrument_id"], status="FRESH", reference_price=100,
            latest_event_at=timezone.now(), stale_after_seconds=3600,
            reference_price_provider="IBKR", reference_price_source="ibkr_realtime",
            market_data_type="LIVE",
        )
    ready = prepare_option_context(
        instance, version, bar,
        {"weekly_atr": "1000", "weekly_close": "22000"},
        dhan_client=Dhan(), gateway=gateway,
    )
    assert ready["status"] == "READY"
    assert ready["selection_snapshot_id"] == snapshot.pk
    assert OptionSelectionSnapshot.objects.filter(strategy_instance=instance).count() == 1
    assert len(gateway.qualified) == 2
    payload = client.get(f"/api/v1/strategy-instances/{instance.pk}/").json()["data"]
    assert payload["option_execution"]["selected_strategy"] == "PUT_CREDIT_SPREAD"
    assert payload["option_execution"]["atr_multiplier"] == "0.75"
    assert D(payload["option_execution"]["entry_score_scale"]) == D(100)
    assert sum(map(D, payload["option_execution"]["entry_score_weights"].values())) == D(100)
    assert len(payload["option_execution"]["legs"]) == 2
    assert all(leg["conid"] for leg in payload["option_execution"]["legs"])
    definition = client.get("/api/v1/strategy-definitions/PUT_CREDIT_SPREAD/").json()["data"]
    assert definition["strategy_kind"] == "OPTIONS"
    assert definition["execution_model"] == "MULTI_LEG_QUANTITY"
    snapshot.entry_score = 0
    with pytest.raises(ValidationError, match="immutable"):
        snapshot.save()


def test_option_plugin_emits_multi_leg_entry_and_only_strategy_or_expiry_exit():
    portfolio, underlying = _portfolio(), _underlying()
    expiration = date(2026, 9, 4)
    option_instruments = [
        _option(underlying, expiration, 21800, "P", 1),
        _option(underlying, expiration, 21900, "P", 2),
        _option(underlying, expiration, 22100, "C", 3),
        _option(underlying, expiration, 22200, "C", 4),
    ]
    instance, _ = create_instance(
        name="NIFTY automatic condor", definition_key="IRON_CONDOR",
        portfolio=portfolio, instrument_id=underlying.pk, timeframe="1d",
        parameters={"lots": 2}, target_configuration={"target_weight": 0},
        execution_mode="PAPER", qualify=False,
    )
    instance.enabled = True
    instance.state = "FLAT"
    instance.save(update_fields=["enabled", "state", "updated_at"])
    legs = [
        {"instrument_id": item.pk, "role": role, "side": side, "ratio": 1,
         "right": item.option_contract.right, "strike": str(item.option_contract.strike),
         "expiration": expiration.isoformat(), "multiplier": "50"}
        for item, role, side in zip(
            option_instruments,
            ("long_put", "short_put", "short_call", "long_call"),
            ("BUY", "SELL", "SELL", "BUY"),
        )
    ]
    entry = evaluate_instance(
        instance,
        bar={"bar_id": "option-entry", "window_end": "2026-09-01T10:00:00+00:00", "is_final": True,
             "option_context": {"status": "READY", "selected_strategy": "IRON_CONDOR",
                                "entry_score": "75", "reason": "ATR/OI gate passed", "legs": legs}},
        indicators={"weekly_atr": "1000", "weekly_close": "22000"}, event_id="option-entry",
    )
    assert entry.targets.count() == 4
    assert sorted(entry.targets.values_list("target_quantity", flat=True)) == [D(-2), D(-2), D(2), D(2)]
    instance.refresh_from_db()
    for target in entry.targets.all():
        StrategyAttributedPosition.objects.create(
            strategy_instance=instance, portfolio=portfolio,
            instrument=target.instrument, quantity=target.target_quantity,
        )
    hold = evaluate_instance(
        instance,
        bar={"bar_id": "option-hold", "window_end": "2026-09-03T10:00:00+00:00", "is_final": True},
        indicators={"weekly_atr": "1000", "weekly_close": "22000"}, event_id="option-hold",
    )
    assert hold.targets.count() == 4
    assert sorted(hold.targets.values_list("target_quantity", flat=True)) == [D(-2), D(-2), D(2), D(2)]
    expiry_exit = evaluate_instance(
        instance,
        bar={"bar_id": "option-expiry", "window_end": "2026-09-04T10:00:00+00:00", "is_final": True},
        indicators={"weekly_atr": "1000", "weekly_close": "22000"}, event_id="option-expiry",
    )
    assert expiry_exit.targets.count() == 4
    assert set(expiry_exit.targets.values_list("target_quantity", flat=True)) == {D(0)}


def test_option_fills_apply_contract_multiplier_to_cash_pnl_and_position_value(client):
    portfolio, underlying = _portfolio(), _underlying()
    contract = _option(underlying, date.today() + timedelta(days=20), 22000, "C", 9)
    buy_intent = OrderIntent.objects.create(
        portfolio=portfolio, instrument=contract, side="BUY", quantity=1,
        reference_price=100, eligible=True, idempotency_key="option-ledger-buy",
    )
    buy_order = Order.objects.create(
        intent=buy_intent, internal_id="option-ledger-buy", status="ACKNOWLEDGED", quantity=1,
    )
    apply_execution(buy_order, {
        "execution_id": "option-ledger-buy-fill", "quantity": "1", "price": "100",
        "commission": "1", "currency": "INR", "executed_at": timezone.now(),
    })
    position = PortfolioPosition.objects.get(portfolio=portfolio, instrument=contract)
    assert position.quantity == 1 and position.average_cost == 100
    assert CashLedgerEntry.objects.get(reference="option-ledger-buy-fill").amount == -5001
    position_payload = client.get(f"/api/v1/positions/?portfolio={portfolio.pk}").json()["data"][0]
    assert D(position_payload["market_value"]) == 5000

    sell_intent = OrderIntent.objects.create(
        portfolio=portfolio, instrument=contract, side="SELL", quantity=1,
        reference_price=120, eligible=True, idempotency_key="option-ledger-sell",
    )
    sell_order = Order.objects.create(
        intent=sell_intent, internal_id="option-ledger-sell", status="ACKNOWLEDGED", quantity=1,
    )
    apply_execution(sell_order, {
        "execution_id": "option-ledger-sell-fill", "quantity": "1", "price": "120",
        "commission": "1", "currency": "INR", "executed_at": timezone.now(),
    })
    position.refresh_from_db()
    assert position.quantity == 0 and position.realized_pnl == 1000
    assert CashLedgerEntry.objects.get(reference="option-ledger-sell-fill").amount == 5999
    assert PositionLedgerEntry.objects.get(reference="option-ledger-sell-fill").realized_pnl == 1000


def test_exact_option_quantities_reach_rebalance_with_hedge_first_staging():
    portfolio, underlying = _portfolio(), _underlying()
    expiration = date.today() + timedelta(days=20)
    long_put = _option(underlying, expiration, 21900, "P", 11)
    short_put = _option(underlying, expiration, 22000, "P", 12)
    instance, _ = create_instance(
        name="NIFTY put spread", definition_key="PUT_CREDIT_SPREAD",
        portfolio=portfolio, instrument_id=underlying.pk, timeframe="1d",
        parameters={"lots": 1}, target_configuration={"target_weight": 0},
        execution_mode="PAPER", qualify=False,
    )
    instance.enabled = True; instance.state = "FLAT"; instance.save(update_fields=["enabled", "state", "updated_at"])
    evaluate_instance(
        instance,
        bar={"bar_id":"spread-entry","window_end":timezone.now().isoformat(),"is_final":True,
             "option_context":{"status":"READY","selected_strategy":"PUT_CREDIT_SPREAD","entry_score":"80","reason":"ATR/OI gate passed","legs":[
                 {"instrument_id":long_put.pk,"role":"long_put","side":"BUY","ratio":1,"right":"P","strike":"21900","expiration":expiration.isoformat(),"multiplier":"50"},
                 {"instrument_id":short_put.pk,"role":"short_put","side":"SELL","ratio":1,"right":"P","strike":"22000","expiration":expiration.isoformat(),"multiplier":"50"},
             ]}},
        indicators={"weekly_atr":"1000","weekly_close":"22000"},event_id="spread-entry",
    )
    stock = Instrument.objects.create(
        symbol="RELIANCE", asset_class="STK", exchange="NSE", currency="INR",
        trading_calendar="XNSE",
    )
    BrokerContract.objects.create(
        instrument=stock, conid=940000, primary_exchange="NSE", local_symbol="RELIANCE",
    )
    stock_instance, _ = create_instance(
        name="RELIANCE fixed target", definition_key="FIXED_WEIGHT_REBALANCE",
        portfolio=portfolio, instrument_id=stock.pk, timeframe="5m",
        parameters={"direction": "LONG"}, target_configuration={"target_weight": "0.10"},
        execution_mode="PAPER", qualify=False,
    )
    stock_instance.enabled = True
    stock_instance.state = "FLAT"
    stock_instance.save(update_fields=["enabled", "state", "updated_at"])
    evaluate_instance(
        stock_instance,
        bar={"bar_id": "stock-target", "window_end": timezone.now().isoformat(), "is_final": True, "close": "100"},
        indicators={}, event_id="stock-target",
    )
    for item, price in ((long_put, 80), (short_put, 100)):
        InstrumentMarketState.objects.create(
            instrument=item,status="FRESH",reference_price=price,
            latest_event_at=timezone.now(),stale_after_seconds=3600,
        )
    InstrumentMarketState.objects.create(
        instrument=stock, status="FRESH", reference_price=100,
        latest_event_at=timezone.now(), stale_after_seconds=3600,
    )
    RebalancePolicy.objects.create(
        portfolio=portfolio,mode="PAPER",instrument_drift_threshold=0,
        minimum_trade_notional=1,fee_buffer=0,cash_buffer_percent=0,maximum_turnover=2,
    )
    snapshot = build_portfolio_target_snapshot(portfolio)
    assert snapshot.status == "READY"
    assert D(snapshot.net_target_quantities[str(long_put.pk)]) == 1
    assert D(snapshot.net_target_quantities[str(short_put.pk)]) == -1
    assert str(stock.pk) not in snapshot.net_target_quantities
    rebalance = plan_rebalance(
        portfolio,"STRATEGY_TARGETS","option-spread-rebalance",
        target_snapshot=snapshot,automatic=True,strict_market_state=False,
    )
    intents = {intent.instrument_id:intent for intent in OrderIntent.objects.filter(rebalance=rebalance)}
    assert rebalance.phase == "OPTION_HEDGES"
    assert intents[long_put.pk].side == "BUY" and intents[long_put.pk].eligible
    assert intents[short_put.pk].side == "SELL" and not intents[short_put.pk].eligible
    assert intents[stock.pk].side == "BUY" and intents[stock.pk].eligible

    PortfolioPosition.objects.create(
        portfolio=portfolio, instrument=long_put, quantity=1,
        average_cost=80, market_price=80,
    )
    StrategyAttributedPosition.objects.create(
        strategy_instance=instance, portfolio=portfolio,
        instrument=long_put, quantity=1, average_cost=80,
    )
    short_intent = intents[short_put.pk]
    short_intent.eligible = True
    short_intent.save(update_fields=["eligible"])
    decision, approved, checks = evaluate_intent(
        short_intent,
        {"connected": True, "reconciled": True, "mode": "paper"},
    )
    assert decision == "APPROVED" and approved == 1
    assert any(check.check_name == "option_short_coverage" for check in checks)
    assert CapitalReservation.objects.filter(
        order_intent=short_intent,
        reference_type="OPTION_SHORT_COLLATERAL",
        amount=5000,
    ).exists()


def test_single_sided_option_structure_does_not_wait_for_a_missing_hedge_stage():
    portfolio, underlying = _portfolio(), _underlying()
    expiration = date.today() + timedelta(days=20)
    short_put = _option(underlying, expiration, 21000, "P", 21)
    instance, _ = create_instance(
        name="NIFTY cash secured put", definition_key="CASH_SECURED_PUT",
        portfolio=portfolio, instrument_id=underlying.pk, timeframe="1d",
        parameters={"lots": 1}, target_configuration={"target_weight": 0},
        execution_mode="PAPER", qualify=False,
    )
    instance.enabled = True
    instance.state = "FLAT"
    instance.save(update_fields=["enabled", "state", "updated_at"])
    evaluate_instance(
        instance,
        bar={
            "bar_id": "cash-put-entry", "window_end": timezone.now().isoformat(),
            "is_final": True,
            "option_context": {
                "status": "READY", "selected_strategy": "CASH_SECURED_PUT",
                "entry_score": "80", "reason": "ATR/OI gate passed",
                "legs": [{
                    "instrument_id": short_put.pk, "role": "short_put", "side": "SELL",
                    "ratio": 1, "right": "P", "strike": "21000",
                    "expiration": expiration.isoformat(), "multiplier": "50",
                }],
            },
        },
        indicators={"weekly_atr": "1000", "weekly_close": "22000"},
        event_id="cash-put-entry",
    )
    InstrumentMarketState.objects.create(
        instrument=short_put, status="FRESH", reference_price=100,
        latest_event_at=timezone.now(), stale_after_seconds=3600,
    )
    RebalancePolicy.objects.create(
        portfolio=portfolio, mode="PAPER", instrument_drift_threshold=0,
        minimum_trade_notional=1, fee_buffer=0, cash_buffer_percent=0,
        maximum_turnover=2,
    )
    snapshot = build_portfolio_target_snapshot(portfolio)
    rebalance = plan_rebalance(
        portfolio, "STRATEGY_TARGETS", "cash-put-rebalance",
        target_snapshot=snapshot, automatic=True, strict_market_state=False,
    )
    intent = OrderIntent.objects.get(rebalance=rebalance, instrument=short_put)
    assert rebalance.phase == "OPTION_SHORTS"
    assert intent.eligible
