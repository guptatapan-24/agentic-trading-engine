"""Margin plan phase M4: money needed per option strategy instance and per paper account."""
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from apps.instruments.models import BrokerContract, Instrument, OptionContract
from apps.strategies import capital
from apps.strategies.models import OptionSelectionSnapshot, StrategyAttributedPosition
from tests.test_strategy_reporting import _auto_selector

pytestmark = pytest.mark.django_db
D = Decimal
EXPIRY = date(2026, 12, 29)


def _underlying():
    item = Instrument.objects.create(symbol="NIFTY50", asset_class="IND", exchange="NSE", currency="INR",
                                     trading_calendar="XNSE")
    BrokerContract.objects.create(instrument=item, conid=256265001, primary_exchange="NSE", local_symbol="NIFTY 50")
    return item


def _option(underlying, strike, right, conid):
    item = Instrument.objects.create(symbol=f"NIFTY26DEC{strike}{right}E", asset_class="OPT", exchange="NFO",
                                     currency="INR", multiplier=1, lot_size=65, trading_calendar="XNSE")
    BrokerContract.objects.create(instrument=item, conid=conid, primary_exchange="NFO", local_symbol=item.symbol)
    OptionContract.objects.create(instrument=item, underlying=underlying, underlying_conid=256265001,
                                  expiration=EXPIRY, strike=strike, right=right, trading_class="NIFTY", multiplier=1)
    return item


def _portfolio():
    from tests.test_option_strategy_execution import _portfolio as make
    return make()


def plan(margin_now, expiry_day, stress, entry, recommended):
    return {"margin_now": margin_now, "margin_expiry_day": expiry_day, "expiry_day_addon": "0.00",
            "stress_peak": stress, "entry_cash_hedge_first": entry, "recommended_deposit": recommended,
            "required_deposit": recommended, "anchor": "kite"}


class FakeClient:
    def __init__(self, session, baskets=None, account=None, drift=None, error=None):
        self.session, self.payloads = session, []
        self.baskets = baskets or {}
        self.account = account or {"cash": "500000.00", "available_funds": "300000.00", "margin_used": "150000.00",
                                   "margin_source": "kite", "margin_breakdown": {"source": "kite"}}
        self.drift = drift or {"weeks": [], "alert": False}
        self.error = error

    def basket_margin(self, payload):
        if self.error:
            raise self.error
        self.payloads.append(payload)
        return {"baskets": {item["key"]: self.baskets.get(item["key"], {"source": "unknown", "total": None})
                            for item in payload["baskets"]}}

    def finflock_account(self):
        return self.account

    def margin_drift(self, weeks=8):
        return self.drift


@pytest.fixture
def book():
    portfolio = _portfolio()
    underlying = _underlying()
    short_call = _option(underlying, 26000, "C", 9001)
    long_call = _option(underlying, 26500, "C", 9002)
    short_put = _option(underlying, 25500, "P", 9003)
    instance = _auto_selector(portfolio, underlying, name="condor")
    instance.parameters = {**instance.parameters, "lots": 2}
    instance.save(update_fields=["parameters"])
    return {"portfolio": portfolio, "underlying": underlying, "instance": instance,
            "short_call": short_call, "long_call": long_call, "short_put": short_put}


def _hold(book):
    instance, portfolio = book["instance"], book["portfolio"]
    StrategyAttributedPosition.objects.create(strategy_instance=instance, portfolio=portfolio,
                                              instrument=book["short_call"], quantity=-130, average_cost=100)
    StrategyAttributedPosition.objects.create(strategy_instance=instance, portfolio=portfolio,
                                              instrument=book["long_call"], quantity=130, average_cost=20)


def _select(book):
    instance = book["instance"]
    legs = [{"instrument_id": book["long_call"].pk, "conid": 9002, "side": "BUY", "ratio": 1, "role": "long_call"},
            {"instrument_id": book["short_put"].pk, "conid": 9003, "side": "SELL", "ratio": 1, "role": "short_put"}]
    return OptionSelectionSnapshot.objects.create(
        strategy_instance=instance, strategy_version=instance.versions.order_by("-version").first(),
        market_bar_id="bar-1", observed_at=datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc),
        atr_reference=1, atr_value=1, atr_support=1, atr_resistance=1, spot=26000, entry_score=70,
        selected_strategy="BEAR_CALL_SPREAD", expiration=EXPIRY, selected_legs=legs)


def test_held_legs_and_next_entry_go_to_the_broker_in_one_command(book):
    _hold(book)
    _select(book)
    instance = book["instance"]
    client = FakeClient(book["portfolio"].gateway_session, baskets={
        f"held:{instance.pk}": {"source": "kite", "total": "60000.00",
                                "plan": plan("60000.00", "76900.00", "90000.00", "62600.00", "110000.00")},
        f"entry:{instance.pk}": {"source": "kite", "total": "55000.00",
                                 "plan": plan("55000.00", "71900.00", "80000.00", "57600.00", "95000.00")}})
    result = capital.strategy_capital(instance, client=client)
    assert len(client.payloads) == 1
    baskets = {item["key"]: item for item in client.payloads[0]["baskets"]}
    assert baskets[f"held:{instance.pk}"] == {"key": f"held:{instance.pk}", "plan": True, "legs": [
        {"conid": 9001, "side": "SELL", "quantity": "130"}, {"conid": 9002, "side": "BUY", "quantity": "130"}]}
    # next entry of its structure: lots (2) x lot size (65) x ratio, hedge first as selected
    assert baskets[f"entry:{instance.pk}"]["legs"] == [
        {"conid": 9002, "side": "BUY", "quantity": "130"}, {"conid": 9003, "side": "SELL", "quantity": "130"}]
    strategy = result["strategy"]
    assert strategy["source"] == "kite" and strategy["holding"] is True
    assert (strategy["margin_now"], strategy["margin_expiry_day"], strategy["stress_peak"]) == (
        D("60000.00"), D("76900.00"), D("90000.00"))
    assert strategy["entry_cash_next_entry"] == D("57600.00")
    assert strategy["recommended"] == D("110000.00")       # the larger of holding and entering
    assert strategy["extra_needed"] == D("50000.00")       # its held margin is already out of the available funds
    assert result["account"]["available_funds"] == D("300000.00")
    assert result["headroom"] == D("250000.00")
    assert result["short"] is False


def test_a_flat_strategy_with_no_structure_yet_asks_the_broker_nothing(book):
    client = FakeClient(book["portfolio"].gateway_session)
    result = capital.strategy_capital(book["instance"], client=client)
    assert client.payloads == []
    strategy = result["strategy"]
    assert strategy["holding"] is False and strategy["recommended"] is None and strategy["source"] == "none"
    assert strategy["note"] == "No position and no selected structure yet"
    assert result["headroom"] == D("300000.00")


def test_a_flat_strategy_needs_its_next_entry_and_goes_red_when_the_account_is_short(book):
    _select(book)
    instance = book["instance"]
    client = FakeClient(book["portfolio"].gateway_session, baskets={
        f"entry:{instance.pk}": {"source": "model", "total": "55000.00",
                                 "plan": plan("55000.00", "71900.00", "80000.00", "57600.00", "395000.00")}})
    result = capital.strategy_capital(instance, client=client)
    strategy = result["strategy"]
    assert strategy["source"] == "model" and strategy["margin_now"] == D("0")
    assert strategy["recommended"] == D("395000.00") and strategy["extra_needed"] == D("395000.00")
    assert result["headroom"] == D("-95000.00") and result["short"] is True


def test_an_unknown_answer_is_reported_not_guessed(book):
    _hold(book)
    instance = book["instance"]
    client = FakeClient(book["portfolio"].gateway_session)
    strategy = capital.strategy_capital(instance, client=client)["strategy"]
    assert strategy["source"] == "unknown" and strategy["margin_now"] is None and strategy["recommended"] is None


def test_account_rollup_sums_the_option_strategies_against_the_account(book):
    _hold(book)
    first = book["instance"]
    second = _auto_selector(book["portfolio"], book["underlying"], name="condor two")
    StrategyAttributedPosition.objects.create(strategy_instance=second, portfolio=book["portfolio"],
                                              instrument=book["short_put"], quantity=-65, average_cost=80)
    session = book["portfolio"].gateway_session
    client = FakeClient(session, baskets={
        f"held:{first.pk}": {"source": "kite", "total": "60000.00",
                             "plan": plan("60000.00", "76900.00", "90000.00", "62600.00", "110000.00")},
        f"held:{second.pk}": {"source": "kite", "total": "100000.00",
                              "plan": plan("100000.00", "120000.00", "150000.00", "100000.00", "180000.00")}},
        drift={"weeks": [{"week": "2026-12-28", "samples": 3}], "alert": True})
    result = capital.account_capital(session, client=client)
    assert len(client.payloads) == 1
    assert [row["instance_id"] for row in result["strategies"]] == [first.pk, second.pk]
    totals = result["totals"]
    assert totals["margin_now"] == D("160000.00") and totals["recommended"] == D("290000.00")
    assert totals["extra_needed"] == D("130000.00")
    assert result["headroom"] == D("170000.00")                    # 300,000 available - 130,000
    assert result["cash_cover"] == D("210000.00")                  # 500,000 cash - 290,000 recommended
    assert result["drift"]["alert"] is True


def test_broker_errors_become_a_clear_unavailable_answer(book):
    from apps.broker_gateway.client import GatewayError
    _hold(book)
    client = FakeClient(book["portfolio"].gateway_session, error=GatewayError("child down"))
    with pytest.raises(capital.CapitalUnavailable):
        capital.strategy_capital(book["instance"], client=client)


def test_capital_route_serves_the_strategy_answer(client, book, monkeypatch):
    _hold(book)
    instance = book["instance"]
    fake = FakeClient(book["portfolio"].gateway_session, baskets={
        f"held:{instance.pk}": {"source": "kite", "total": "60000.00",
                                "plan": plan("60000.00", "76900.00", "90000.00", "62600.00", "110000.00")}})
    monkeypatch.setattr(capital, "client_for", lambda session: fake)
    body = client.get(f"/api/v1/strategy-instances/{instance.pk}/capital/").json()
    assert body["ok"] and body["data"]["strategy"]["recommended"] == "110000.00"
    assert body["data"]["headroom"] == "250000.00"
    assert client.get("/api/v1/strategy-instances/999999/capital/").status_code == 404
    monkeypatch.setattr(capital, "client_for", lambda session: FakeClient(session, error=capital.CapitalUnavailable("x")))
    assert client.get(f"/api/v1/strategy-instances/{instance.pk}/capital/").status_code == 503


def test_capital_route_refuses_a_strategy_that_is_not_an_option_strategy(client, book):
    from apps.strategies.framework import create_instance
    equity = Instrument.objects.create(symbol="RELIANCE", asset_class="STK", exchange="NSE", currency="INR",
                                       trading_calendar="XNSE")
    instance, _ = create_instance(name="sma", definition_key="SMA_CROSSOVER", portfolio=book["portfolio"],
                                  instrument_id=equity.pk, timeframe="1d", parameters={},
                                  target_configuration={"target_weight": 0.01}, execution_mode="PAPER", qualify=False)
    assert client.get(f"/api/v1/strategy-instances/{instance.pk}/capital/").status_code == 400


def test_money_needed_route_rolls_up_the_paper_account(client, book, monkeypatch):
    _hold(book)
    session = book["portfolio"].gateway_session
    session.broker = session.Broker.ZERODHA
    session.save(update_fields=["broker"])
    instance = book["instance"]
    fake = FakeClient(session, baskets={
        f"held:{instance.pk}": {"source": "kite", "total": "60000.00",
                                "plan": plan("60000.00", "76900.00", "90000.00", "62600.00", "110000.00")}})
    monkeypatch.setattr(capital, "client_for", lambda session: fake)
    body = client.get(f"/api/v1/broker-sessions/{session.pk}/finflock/money-needed/").json()
    assert body["ok"], body
    assert body["data"]["totals"]["recommended"] == "110000.00" and body["data"]["headroom"] == "250000.00"


def test_gateway_client_asks_the_broker_for_basket_margins_as_a_read_only_command(book, monkeypatch):
    from apps.broker_gateway.client import GatewayClient
    seen = {}

    def execute(self, path, payload, key, operation):
        seen.update(path=path, payload=payload, key=key, operation=operation)
        return {"baskets": {}}
    monkeypatch.setattr(GatewayClient, "_execute_retryable_command", execute)
    monkeypatch.setattr(GatewayClient, "request", lambda self, method, path, **kw: {"method": method, "path": path})
    client = GatewayClient(book["portfolio"].gateway_session)
    assert client.basket_margin({"baskets": []}) == {"baskets": {}}
    assert (seen["path"], seen["operation"]) == ("margins/basket/", "BASKET_MARGIN")
    assert seen["key"].startswith("basket-margin:")
    assert client.margin_drift(4) == {"method": "GET", "path": "margins/drift/?weeks=4"}
