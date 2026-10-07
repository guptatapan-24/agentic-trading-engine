"""Gemini via the google-genai SDK. The SDK is imported lazily so web workers stay light."""
import json
import random
import time

from django.conf import settings

from .base import LlmCircuitOpen, LlmClient, LlmError, LlmMalformedResponse, LlmResult, LlmTimeout, LlmUsage
from .circuit import gemini_breaker


# Keywords the API rejected (HTTP 400) in a large nested schema on 2026-10-07. They are removed from the schema
# SENT to Gemini only; callers re-validate every response locally against the full schema (R11).
PROVIDER_UNSUPPORTED = {"maxItems", "minItems", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}


def provider_schema(schema):
    if isinstance(schema, dict):
        return {k: provider_schema(v) for k, v in schema.items() if k not in PROVIDER_UNSUPPORTED}
    if isinstance(schema, list):
        return [provider_schema(v) for v in schema]
    return schema


class GeminiClient(LlmClient):
    provider = "gemini"

    def __init__(self, api_key=None, breaker=None, sleep=time.sleep):
        self.api_key = api_key if api_key is not None else getattr(settings, "GEMINI_API_KEY", "")
        if not self.api_key:
            raise LlmError("GEMINI_API_KEY is not configured")
        self.breaker = breaker or gemini_breaker
        self._sleep = sleep
        self._client = None

    def _sdk(self):
        if self._client is None:
            from google import genai
            from google.genai import types

            timeout_ms = int(float(getattr(settings, "INTELLIGENCE_LLM_TIMEOUT_SECONDS", 60)) * 1000)
            self._client = genai.Client(api_key=self.api_key, http_options=types.HttpOptions(timeout=timeout_ms))
        return self._client

    def _config(self, system, schema):
        from google.genai import types

        kwargs = {
            "system_instruction": system,
            "response_mime_type": "application/json",
            "response_json_schema": provider_schema(schema),
            # thinking tokens bill as output, so this cap also bounds thinking cost
            "max_output_tokens": int(getattr(settings, "INTELLIGENCE_MAX_OUTPUT_TOKENS", 4096)),
        }
        temperature = getattr(settings, "INTELLIGENCE_TEMPERATURE", None)
        if temperature is not None:
            kwargs["temperature"] = float(temperature)
        level = getattr(settings, "INTELLIGENCE_THINKING_LEVEL", "")
        budget = getattr(settings, "INTELLIGENCE_THINKING_BUDGET", None)
        if level:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=level)
        elif budget is not None:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=int(budget))
        return types.GenerateContentConfig(**kwargs)

    def generate_json(self, system, user, schema, model):
        if not model:
            raise LlmError("No model id configured (set INTELLIGENCE_MODEL_REVIEW / _DEEP)")
        if not self.breaker.allow():
            raise LlmCircuitOpen("Gemini circuit breaker is open")
        attempts = max(1, int(getattr(settings, "INTELLIGENCE_LLM_MAX_ATTEMPTS", 3)))
        base_delay = float(getattr(settings, "INTELLIGENCE_LLM_RETRY_BASE_SECONDS", 1.0))
        last_error = None
        for attempt in range(attempts):
            started = time.monotonic()
            try:
                response = self._sdk().models.generate_content(
                    model=model, contents=user, config=self._config(system, schema)
                )
            except Exception as exc:  # SDK / network failure: retry with backoff
                self.breaker.record_failure()
                last_error = exc
                if attempt + 1 < attempts and self.breaker.allow():
                    self._sleep(base_delay * (2 ** attempt) + random.uniform(0, base_delay / 4))
                    continue
                break
            self.breaker.record_success()
            text = getattr(response, "text", None) or ""
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError) as exc:
                # A malformed answer is a model problem, not an outage: do not retry here.
                raise LlmMalformedResponse("Gemini returned non-JSON text", raw_text=text) from exc
            meta = getattr(response, "usage_metadata", None)
            usage = LlmUsage(
                input_tokens=int(getattr(meta, "prompt_token_count", 0) or 0),
                output_tokens=int(getattr(meta, "response_token_count", 0)
                                  or getattr(meta, "candidates_token_count", 0) or 0),
                thinking_tokens=int(getattr(meta, "thoughts_token_count", 0) or 0),
            )
            return LlmResult(parsed=parsed, raw_text=text, usage=usage, model=model,
                             latency_ms=int((time.monotonic() - started) * 1000))
        message = str(last_error)
        if "timeout" in message.lower() or "timed out" in message.lower():
            raise LlmTimeout(message[:300]) from last_error
        raise LlmError(message[:300]) from last_error
