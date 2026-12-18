"""REM AI client: the company's own AI network (OpenAI-compatible `/v1/chat/completions`, model `remai`).

Same wire format as the QCH gateway, so it reuses QchClient: JSON mode with the schema in the prompt and local
re-validation (R3), retries on 429/5xx with Retry-After, one shared concurrency limiter, and the key scrubbed from every
error. It has its own circuit breaker and limiter, so a QCH problem never trips REM AI and the other way round.
`REMAI_BASE_URL` may be the host (https://ai.remplatforms.com) or the full endpoint; both work. The key is read from
settings only and never logged. Cost: when the response carries no cost header, the per-token prices in settings apply.
"""
import re
import time

from django.conf import settings

from .base import LlmError
from .circuit import remai_breaker
from .limiter import ConcurrencyLimiter
from .qch import QchClient

_ENDPOINT = re.compile(r"/v1(?:/chat/completions)?/?$")


def base_url_of(url):
    return _ENDPOINT.sub("", (url or "").strip()).rstrip("/")


class RemaiClient(QchClient):
    provider = "remai"

    def __init__(self, api_key=None, base_url=None, breaker=None, limiter=None, session=None, sleep=time.sleep):
        key = api_key if api_key is not None else getattr(settings, "REMAI_API_KEY", "")
        if not key:
            raise LlmError("REMAI_API_KEY is not configured")
        url = base_url_of(base_url or getattr(settings, "REMAI_BASE_URL", ""))
        if not url:
            raise LlmError("REMAI_BASE_URL is not configured")
        super().__init__(api_key=key, base_url=url, breaker=breaker or remai_breaker,
                         limiter=limiter or ConcurrencyLimiter("remai"), session=session, sleep=sleep)
