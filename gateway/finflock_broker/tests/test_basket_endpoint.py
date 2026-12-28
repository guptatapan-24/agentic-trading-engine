"""Margin plan phase M4: read-only `margins/basket/` (a set of legs on its own, Kite first, the model when Kite fails)."""

import json
from decimal import Decimal as D

import pytest
from django.test import Client

from broker.finflock.conids import kite_conid
from broker.finflock.model_margin import ModelMargin
from gateway_service.models import GatewayCommand, LedgerEntry, PaperAccount, PaperOrder

from .conftest import NIFTY_CE, NIFTY_CE_HEDGE, NIFTY_INDEX, row_for
from .test_kite_adapter import connected, kite  # noqa: F401 -- fixtures

pytestmark = pytest.mark.django_db
AUTH = {"HTTP_AUTHORIZATION": "Bearer test-token"}


def kite_basket(legs):
    shorts = sum(q for _inst, side, q, _p in legs if side == "SELL")
    longs = sum(q for _inst, side, q, _p in legs if side == "BUY")
    return {"final": {"span": str(max(0, shorts - longs) * 900 + 3000), "exposure": str(shorts * 500),
                      "additional": "0", "option_premium": "-6000", "total": "0"},
            "orders": [{"tradingsymbol": inst.tradingsymbol, "exposure": str(q * 500 if side == "SELL" else 0)}
                       for inst, side, q, _p in legs]}


def priced(market):
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_INDEX, 26000, close=25900)
    market.set_quote(NIFTY_CE, 100)
    market.set_quote(NIFTY_CE_HEDGE, 20)


SPREAD = [(NIFTY_CE_HEDGE, row_for(NIFTY_CE_HEDGE), "BUY", D(75), None),
          (NIFTY_CE, row_for(NIFTY_CE), "SELL", D(75), None)]


def model_legs():
    return [(row_for(NIFTY_CE_HEDGE), NIFTY_CE_HEDGE, D(75), None), (row_for(NIFTY_CE), NIFTY_CE, D(-75), None)]


# ------------------------------------------------------------------- executor
def test_kite_answer_is_the_source_and_the_model_rides_along(make_executor, market, clock):
    market.basket = kite_basket
    priced(market)
    ex = make_executor()
    report = ex.basket_report(SPREAD)
    assert report["source"] == "kite" and report["consider_positions"] is False
    assert (report["span"], report["exposure"], report["additional"], report["total"]) == (
        "3000.00", "37500.00", "0.00", "40500.00")
    model = ModelMargin(market, ex.charges, clock=clock).basket(model_legs())
    assert report["model"]["total"] == f"{model['total']:.2f}"
    assert report["kite"]["orders"][1]["tradingsymbol"] == "NIFTY26DEC26000CE"
    assert [(row["tradingsymbol"], row["side"], row["quantity"]) for row in report["legs"]] == [
        ("NIFTY26DEC26500CE", "BUY", "75"), ("NIFTY26DEC26000CE", "SELL", "75")]
    assert "plan" not in report


def test_without_kite_the_model_answers(make_executor, market, clock):
    priced(market)
    ex = make_executor()
    report = ex.basket_report(SPREAD)
    model = ModelMargin(market, ex.charges, clock=clock).basket(model_legs())
    assert report["source"] == "model" and report["kite"] is None
    assert report["total"] == f"{model['total']:.2f}" and report["span"] == f"{model['span']:.2f}"
    assert report["kite_error"]


def test_without_kite_or_a_price_the_margin_is_unknown(make_executor, market):
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    ex = make_executor()
    report = ex.basket_report(SPREAD)
    assert report["source"] == "unknown" and report["total"] is None and report["span"] is None
    assert report["model"] is None and report["model_error"]


def test_the_basket_ignores_open_positions_and_places_nothing(make_executor, market, clock):
    market.basket = kite_basket
    priced(market)
    ex = make_executor()
    from .conftest import order
    from .test_margin_paper import tick
    ex.place(order(NIFTY_CE, "SELL", 75, "LMT", limit=100))
    tick(ex, market, clock, NIFTY_CE, 100, bids=[(100, 300)], asks=[(100.5, 300)])
    orders, ledger, cash = PaperOrder.objects.count(), LedgerEntry.objects.count(), PaperAccount.objects.get().cash
    ex.basket_report([(NIFTY_CE_HEDGE, row_for(NIFTY_CE_HEDGE), "BUY", D(75), None)])
    sent = market.basket_calls[-1]
    assert [(inst.tradingsymbol, side, q) for inst, side, q, _p in sent] == [("NIFTY26DEC26500CE", "BUY", D(75))]
    assert (PaperOrder.objects.count(), LedgerEntry.objects.count(), PaperAccount.objects.get().cash) == (
        orders, ledger, cash)


def test_plan_is_anchored_to_kite(make_executor, market, clock):
    market.basket = kite_basket
    priced(market)
    ex = make_executor()
    report = ex.basket_report(SPREAD, plan=True)
    plan = ModelMargin(market, ex.charges, clock=clock).plan(model_legs(), kite_blocked=D("40500"))
    assert report["plan"]["anchor"] == "kite"
    assert report["plan"]["margin_now"] == f"{plan['margin_now']:.2f}" == "40500.00"
    assert report["plan"]["recommended_deposit"] == f"{plan['recommended_deposit']:.2f}"
    assert report["plan"]["entry_cash_hedge_first"] == f"{plan['entry_cash_hedge_first']:.2f}"


def test_equity_legs_are_refused(make_executor, market):
    from .conftest import INFY
    ex = make_executor()
    with pytest.raises(ValueError, match="F&O"):
        ex.basket_report([(INFY, row_for(INFY), "BUY", D(1), None)])


# --------------------------------------------------------------------- adapter
def test_adapter_sends_only_the_given_legs_to_kite(connected, kite):  # noqa: F811
    ce = kite_conid("NFO", "NIFTY26DEC26000CE")
    report = connected.basket_margin({"legs": [{"conid": ce, "side": "SELL", "quantity": "65"}]})
    assert report["source"] == "kite" and report["total"] == "115000.00"
    call = [c for c in kite.calls if c[1] == "/margins/basket"][-1]
    assert call[2] == {"consider_positions": "false"}
    assert [(o["tradingsymbol"], o["transaction_type"], o["quantity"]) for o in call[3]] == [
        ("NIFTY26DEC26000CE", "SELL", 65)]


# ------------------------------------------------------------------------- API
def post(client, path, body, key=None):
    extra = dict(AUTH)
    if key:
        extra["HTTP_IDEMPOTENCY_KEY"] = key
    return client.post(f"/api/v1/{path}", data=json.dumps(body), content_type="application/json", **extra)


def test_api_queues_a_read_only_basket_command():
    client = Client()
    assert client.post("/api/v1/margins/basket/", data="{}", content_type="application/json").status_code == 401
    assert post(client, "margins/basket/", {"legs": []}, key="b-1").status_code == 400
    assert post(client, "margins/basket/", {"legs": [{"conid": 5, "side": "HOLD"}]}, key="b-2").status_code == 400
    response = post(client, "margins/basket/", {"legs": [{"conid": 5, "side": "sell", "quantity": "75"}],
                                                "plan": True}, key="b-3")
    assert response.status_code == 202, response.content
    command = GatewayCommand.objects.get(idempotency_key="b-3")
    assert command.command_type == "BASKET_MARGIN"
    assert command.payload == {"legs": [{"conid": 5, "side": "SELL", "quantity": "75", "price": None}], "plan": True}
    assert post(client, "margins/basket/", {"legs": [{"conid": 5, "side": "SELL"}]}).status_code == 400  # key needed


def test_worker_runs_the_basket_command_with_the_adapter(monkeypatch):
    from gateway_service import services
    seen = {}

    class Adapter:
        def basket_margin(self, payload):
            seen["payload"] = payload
            return {"source": "kite"}
    command = services.enqueue("BASKET_MARGIN", {"legs": [{"conid": 5, "side": "SELL", "quantity": "75",
                                                           "price": None}], "plan": False}, "b-9")
    assert "BASKET_MARGIN" in services.DECISION_DATA_COMMANDS and "BASKET_MARGIN" not in services.ORDER_COMMANDS
    services.process_command(command, Adapter())
    command.refresh_from_db()
    assert command.status == "COMPLETED" and command.result == {"source": "kite"}
    assert seen["payload"]["legs"][0]["conid"] == 5


# ------------------------------------------------------------------ several baskets in one command
def test_several_baskets_in_one_command_each_margined_on_its_own(connected, kite):  # noqa: F811
    ce, pe = kite_conid("NFO", "NIFTY26DEC26000CE"), kite_conid("NFO", "NIFTY26DEC26000PE")
    result = connected.basket_margin({"baskets": [
        {"key": "held:7", "legs": [{"conid": ce, "side": "SELL", "quantity": "65"}], "plan": False},
        {"key": "entry:7", "legs": [{"conid": pe, "side": "SELL", "quantity": "65"}], "plan": False}]})
    assert list(result["baskets"]) == ["held:7", "entry:7"]
    assert result["baskets"]["held:7"]["legs"][0]["tradingsymbol"] == "NIFTY26DEC26000CE"
    assert result["baskets"]["entry:7"]["legs"][0]["tradingsymbol"] == "NIFTY26DEC26000PE"
    calls = [c for c in kite.calls if c[1] == "/margins/basket"]
    assert [[o["tradingsymbol"] for o in c[3]] for c in calls[-2:]] == [["NIFTY26DEC26000CE"], ["NIFTY26DEC26000PE"]]


def test_one_bad_basket_does_not_spoil_the_others(connected, kite):  # noqa: F811
    ce = kite_conid("NFO", "NIFTY26DEC26000CE")
    result = connected.basket_margin({"baskets": [
        {"key": "gone", "legs": [{"conid": 999999999, "side": "SELL", "quantity": "65"}], "plan": False},
        {"key": "ok", "legs": [{"conid": ce, "side": "SELL", "quantity": "65"}], "plan": False}]})
    assert result["baskets"]["gone"]["source"] == "unknown" and result["baskets"]["gone"]["error"]
    assert result["baskets"]["ok"]["source"] == "kite"


def test_api_accepts_baskets_with_keys():
    client = Client()
    body = {"baskets": [{"key": "a", "legs": [{"conid": 5, "side": "BUY"}], "plan": True},
                        {"key": "b", "legs": [{"conid": 6, "side": "SELL", "quantity": "75"}]}]}
    response = post(client, "margins/basket/", body, key="bb-1")
    assert response.status_code == 202, response.content
    assert GatewayCommand.objects.get(idempotency_key="bb-1").payload == {"baskets": [
        {"key": "a", "legs": [{"conid": 5, "side": "BUY", "quantity": None, "price": None}], "plan": True},
        {"key": "b", "legs": [{"conid": 6, "side": "SELL", "quantity": "75", "price": None}], "plan": False}]}
    assert post(client, "margins/basket/", {"baskets": [{"key": "a", "legs": []}]}, key="bb-2").status_code == 400
    duplicate = {"baskets": [{"key": "a", "legs": [{"conid": 5, "side": "BUY"}]}] * 2}
    assert post(client, "margins/basket/", duplicate, key="bb-3").status_code == 400
