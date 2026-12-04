"""Unhandled exceptions in API views answer with the JSON envelope, not Django's HTML 500 page."""
import json

import pytest
from django.http import HttpResponse
from django.test import RequestFactory

from apps.broker_gateway.client import GatewayError
from apps.broker_gateway.qch import QCHError
from apps.core.middleware import ApiExceptionMiddleware


@pytest.fixture
def middleware():
    return ApiExceptionMiddleware(lambda request: HttpResponse("ok"))


@pytest.mark.parametrize(
    "exception, status, code",
    [
        (GatewayError("child unreachable"), 503, "BROKER_SESSION_UNAVAILABLE"),
        (QCHError("listing failed"), 503, "QCH_UNAVAILABLE"),
        (RuntimeError("secret detail"), 500, "INTERNAL_ERROR"),
    ],
)
def test_api_exceptions_become_json(middleware, exception, status, code):
    request = RequestFactory().get("/api/v1/broker-sessions/abc/accounts/")

    answer = middleware.process_exception(request, exception)

    assert answer.status_code == status
    body = json.loads(answer.content)
    assert body["ok"] is False and body["error"]["code"] == code
    if code == "INTERNAL_ERROR":
        assert "secret detail" not in body["error"]["message"]


def test_non_api_paths_keep_default_handling(middleware):
    request = RequestFactory().get("/healthz")

    assert middleware.process_exception(request, RuntimeError("boom")) is None
