"""The last step of Intelligence v2: REM AI, the company's own AI network, as the provider (OpenAI-compatible)."""
import json

import pytest
import responses
from django.test import Client

from apps.intelligence.llm import LlmError, get_client
from apps.intelligence.llm.circuit import CircuitBreaker, breaker_for, qch_breaker, remai_breaker
from apps.intelligence.llm.limiter import ConcurrencyLimiter
from apps.intelligence.llm.remai import RemaiClient, base_url_of
from tests.intelligence.test_phase7 import SCHEMA, FakeRedis, completion

pytestmark = pytest.mark.django_db
KEY = "remai_sk_test_only_0000"
URL = "https://ai.rem.test/v1/chat/completions"


@pytest.mark.parametrize("given", ["https://ai.rem.test", "https://ai.rem.test/", "https://ai.rem.test/v1",
                                   "https://ai.rem.test/v1/chat/completions", " https://ai.rem.test/v1/chat/completions/ "])
def test_the_host_or_the_full_endpoint_both_work(given):
    assert base_url_of(given) == "https://ai.rem.test"


def make(settings, base="https://ai.rem.test/v1/chat/completions"):
    settings.REMAI_BASE_URL, settings.REMAI_API_KEY = base, KEY
    settings.INTELLIGENCE_LLM_RETRY_BASE_SECONDS = 0
    return RemaiClient(breaker=CircuitBreaker(), limiter=ConcurrencyLimiter("t", max_concurrency=2, redis_client=FakeRedis()),
                       sleep=lambda s: None)


@responses.activate
def test_a_json_call_goes_to_rem_ai_with_its_key_and_model(settings):
    responses.post(URL, json=completion('{"verdict":"ok"}'))
    result = make(settings).generate_json("system", "user", SCHEMA, "remai")
    assert result.parsed == {"verdict": "ok"} and result.cost_usd is None   # no cost header: settings prices apply
    sent = json.loads(responses.calls[0].request.body)
    assert sent["model"] == "remai" and sent["response_format"] == {"type": "json_object"}
    assert responses.calls[0].request.headers["Authorization"] == f"Bearer {KEY}"


@responses.activate
def test_the_key_never_appears_in_an_error(settings):
    responses.post(URL, status=401, json={"error": {"message": f"bad key {KEY}"}})
    with pytest.raises(LlmError) as caught:
        make(settings).generate_json("s", "u", SCHEMA, "remai")
    assert KEY not in str(caught.value)


def test_missing_key_or_url_is_a_plain_error(settings):
    settings.REMAI_API_KEY, settings.REMAI_BASE_URL = "", "https://ai.rem.test"
    with pytest.raises(LlmError, match="REMAI_API_KEY"):
        RemaiClient()
    settings.REMAI_API_KEY, settings.REMAI_BASE_URL = KEY, ""
    with pytest.raises(LlmError, match="REMAI_BASE_URL"):
        RemaiClient()


def test_the_provider_switch_picks_rem_ai_with_its_own_breaker(settings):
    settings.INTELLIGENCE_LLM_PROVIDER, settings.REMAI_BASE_URL, settings.REMAI_API_KEY = "remai", "https://ai.rem.test", KEY
    client = get_client()
    assert isinstance(client, RemaiClient) and client.provider == "remai" and client.breaker is remai_breaker
    assert breaker_for("remai") is remai_breaker and breaker_for("qch") is qch_breaker and remai_breaker is not qch_breaker


def test_health_reports_rem_ai_without_the_key(settings):
    settings.INTELLIGENCE_LLM_PROVIDER, settings.REMAI_BASE_URL, settings.REMAI_API_KEY = "remai", "https://ai.rem.test", KEY
    body = Client().get("/api/v1/intelligence/health/")
    data = body.json()["data"]
    assert data["provider"] == "remai" and data["api_key_configured"] is True and KEY not in body.content.decode()
