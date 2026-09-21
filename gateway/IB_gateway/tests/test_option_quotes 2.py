from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from broker.option_quotes import OptionQuotesMixin, number


def test_quote_numbers_reject_ibkr_missing_values():
    assert number(float("nan")) is None
    assert number(float("inf")) is None
    assert number(-1) is None
    assert number(0) == 0


def test_quote_readiness_requires_new_realtime_oi_and_greeks():
    start = datetime.now(timezone.utc)
    ticker = SimpleNamespace(
        time=start + timedelta(milliseconds=1), marketDataType=1,
        contract=SimpleNamespace(secType="OPT", right="P"),
        bid=10, ask=11, volume=12, putOpenInterest=100, modelGreeks=object(),
    )
    assert OptionQuotesMixin._option_quote_ready(ticker, start)
    ticker.putOpenInterest = float("nan")
    assert not OptionQuotesMixin._option_quote_ready(ticker, start)
    ticker.putOpenInterest = 100
    ticker.marketDataType = 3
    assert not OptionQuotesMixin._option_quote_ready(ticker, start)
    ticker.marketDataType = 1
    ticker.time = start - timedelta(seconds=1)
    assert not OptionQuotesMixin._option_quote_ready(ticker, start)


@pytest.mark.django_db
def test_quote_api_rejects_cross_mode_before_queueing(client):
    from gateway_service.models import GatewayCommand
    result = client.post("/api/v1/options/quotes/", {
        "mode": "live", "contracts": [{"conid": 1, "asset_class": "OPT"}],
    }, content_type="application/json", HTTP_AUTHORIZATION="Bearer test-token", HTTP_IDEMPOTENCY_KEY="wrong-mode")
    assert result.status_code == 400
    assert not GatewayCommand.objects.exists()


@pytest.mark.django_db
def test_quote_api_queues_bounded_exact_paper_contracts(client):
    from gateway_service.models import GatewayCommand
    payload = {"mode": "paper", "contracts": [{"conid": 1, "asset_class": "OPT"}]}
    result = client.post("/api/v1/options/quotes/", payload, content_type="application/json",
        HTTP_AUTHORIZATION="Bearer test-token", HTTP_IDEMPOTENCY_KEY="paper-quote")
    assert result.status_code == 202
    assert GatewayCommand.objects.get().command_type == "OPTION_QUOTES"
    payload["contracts"] *= 43
    result = client.post("/api/v1/options/quotes/", payload, content_type="application/json",
        HTTP_AUTHORIZATION="Bearer test-token", HTTP_IDEMPOTENCY_KEY="too-many")
    assert result.status_code == 400
