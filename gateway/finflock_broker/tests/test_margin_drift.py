"""Margin plan phase M4: drift log (the model next to every Kite basket answer) and its weekly summary."""

import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from django.test import Client

from broker.finflock.margin_drift import drift_summary
from broker.finflock.model_margin import ModelMargin
from gateway_service.models import MarginDriftSample

from .conftest import NIFTY_CE, NIFTY_CE_HEDGE, NIFTY_INDEX, row_for

pytestmark = pytest.mark.django_db
AUTH = {"HTTP_AUTHORIZATION": "Bearer test-token"}
SHORT = {NIFTY_CE.conid: (row_for(NIFTY_CE), NIFTY_CE, D(-75))}


def priced(market):
    market.underlying_prices[NIFTY_INDEX.conid] = 26000
    market.set_quote(NIFTY_INDEX, 26000, close=25900)
    market.set_quote(NIFTY_CE, 100)
    market.set_quote(NIFTY_CE_HEDGE, 20)


def kite_at(total, exposure="38850"):
    span = D(total) - D(exposure)
    return lambda legs: {"final": {"span": str(span), "exposure": exposure, "additional": "0", "option_premium": "-7500"},
                         "orders": [{"tradingsymbol": "NIFTY26DEC26000CE", "span": float(span),
                                     "exposure": float(exposure), "option_premium": 0, "additional": 0}]}


def model_total(ex, market, clock):
    return ModelMargin(market, ex.charges, clock=clock).basket([(row_for(NIFTY_CE), NIFTY_CE, D(-75), None)])["total"]


def test_every_kite_answer_is_stored_next_to_the_model(make_executor, market, clock):
    priced(market)
    ex = make_executor()
    market.basket = kite_at("150000")
    ex._risk_margin(SHORT)
    ex._risk_margin(SHORT)  # cached: Kite was not asked again, nothing new to store
    sample = MarginDriftSample.objects.get()
    model = model_total(ex, market, clock)
    assert sample.context == "margin" and sample.kite_total == D("150000") and sample.model_total == model
    assert sample.gap_pct == ((model - D("150000")) / D("150000") * 100).quantize(D("0.0001"))
    assert sample.legs == [{"tradingsymbol": "NIFTY26DEC26000CE", "quantity": "-75", "price": "100"}]
    assert sample.market[0]["prev_close"] == 25900 and sample.market[0]["spot"] == 26000
    # D1: exposure / (2 % x 75) = the base Kite used for this short option
    assert sample.exposure_bases == [{"tradingsymbol": "NIFTY26DEC26000CE", "base": 25900.0, "rate": 0.02,
                                      "prev_close": 25900.0, "spot": 26000.0}]


def test_basket_endpoint_answers_are_stored_too(make_executor, market, clock):
    priced(market)
    ex = make_executor()
    market.basket = kite_at("150000")
    ex.basket_report([(NIFTY_CE, row_for(NIFTY_CE), "SELL", D(75), None)])
    assert MarginDriftSample.objects.get().context == "basket"


def test_no_sample_without_a_kite_answer_or_without_the_model(make_executor, market, clock):
    priced(market)
    ex = make_executor()
    ex._risk_margin(SHORT)  # Kite down
    market.basket = kite_at("150000")
    market.quotes.pop(NIFTY_CE.token)
    ex._margin_cache.clear()
    ex._risk_margin(SHORT)  # the model has no price
    assert not MarginDriftSample.objects.exists()


def test_model_more_than_one_percent_below_kite_raises_an_alert(make_executor, market, clock, caplog):
    priced(market)
    ex = make_executor()
    model = model_total(ex, market, clock)
    market.basket = kite_at(str((model * D("1.02")).quantize(D("0.01"))))
    with caplog.at_level(logging.WARNING, logger="broker.finflock.paper"):
        ex._risk_margin(SHORT)
    assert any("below Kite" in record.getMessage() for record in caplog.records)
    assert MarginDriftSample.objects.get().gap_pct < D("-1")


def test_a_failing_drift_record_never_breaks_the_margin(make_executor, market, clock, monkeypatch):
    priced(market)
    ex = make_executor()
    market.basket = kite_at("150000")
    monkeypatch.setattr(MarginDriftSample.objects, "create", lambda **kw: (_ for _ in ()).throw(RuntimeError("db")))
    assert ex._risk_margin(SHORT) == (D("150000"), "kite")


def test_samples_older_than_ninety_days_are_pruned(make_executor, market, clock):
    priced(market)
    ex = make_executor()
    old = MarginDriftSample.objects.create(created_at=clock() - timedelta(days=91), context="margin",
                                           kite_total=D(1), model_total=D(1), gap=D(0), gap_pct=D(0))
    market.basket = kite_at("150000")
    ex._risk_margin(SHORT)
    assert not MarginDriftSample.objects.filter(pk=old.pk).exists()
    assert MarginDriftSample.objects.count() == 1


# ----------------------------------------------------------------------- summary
def sample(when, gap_pct, base=None, prev_close=25900.0, spot=26000.0):
    bases = [{"tradingsymbol": "X", "base": base, "rate": 0.02, "prev_close": prev_close, "spot": spot}] if base else []
    return MarginDriftSample.objects.create(created_at=when, context="margin", kite_total=D(100000),
                                            model_total=D(100000) * (1 + D(str(gap_pct)) / 100),
                                            gap=D(1000) * D(str(gap_pct)), gap_pct=D(str(gap_pct)),
                                            exposure_bases=bases)


def test_weekly_summary_groups_by_ist_week_and_flags_the_alert():
    now = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)  # Monday 11:30 IST
    sample(datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc), 2.0, base=25900.0)        # Mon 21 Dec
    sample(datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc), 4.0, base=25900.0)        # Thu 24 Dec
    sample(datetime(2026, 12, 27, 18, 45, tzinfo=timezone.utc), -1.5, base=26000.0)     # Mon 28 Dec 00:15 IST
    sample(datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc), 0.5)
    summary = drift_summary(weeks=4, now=now)
    assert [week["week"] for week in summary["weeks"]] == ["2026-12-21", "2026-12-28"]
    last, first = summary["weeks"][1], summary["weeks"][0]
    assert (first["samples"], first["mean_gap_pct"], first["min_gap_pct"], first["max_gap_pct"]) == (2, 3.0, 2.0, 4.0)
    assert first["below_minus_1pct"] == 0 and first["alert"] is False
    assert (last["samples"], last["below_minus_1pct"], last["alert"]) == (2, 1, True)
    assert summary["alert"] is True and summary["alert_threshold_pct"] == -1.0
    # D1: Kite's exposure base vs the previous close and the spot, over short options
    assert first["exposure_base_vs_prev_close"] == 1.0 and last["exposure_base_vs_spot"] == 1.0


def test_summary_alert_looks_at_the_latest_week_only():
    now = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)
    sample(datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc), -3.0)
    sample(datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc), 1.0)
    summary = drift_summary(weeks=4, now=now)
    assert summary["weeks"][0]["alert"] is True and summary["alert"] is False


def test_drift_endpoint_serves_the_summary():
    client = Client()
    assert client.get("/api/v1/margins/drift/").status_code == 401
    sample(datetime.now(timezone.utc) - timedelta(hours=1), 0.5)
    body = client.get("/api/v1/margins/drift/?weeks=2", **AUTH).json()
    assert body["ok"] and body["data"]["weeks"][-1]["samples"] == 1
    assert client.get("/api/v1/margins/drift/?weeks=0", **AUTH).status_code == 400
