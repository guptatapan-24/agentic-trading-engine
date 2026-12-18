"""Idempotent, budget-aware LLM call that always leaves an LlmRunLog row.

Never raises for provider problems: returns the log row with a non-OK status so callers can fall back
to deterministic output (R2). Grounding validation (cited keys, quoted numbers) is added in Phase 3 on top
of the schema validation done here.
"""
import time
import uuid
from contextlib import contextmanager
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError
from django.db.models import Sum
from django.utils import timezone

from apps.intelligence import conf
from apps.intelligence.models import LlmRunLog

from .base import (
    LlmCircuitOpen, LlmError, LlmMalformedResponse, LlmTimeout, validate_against_schema,
)
from .limiter import LlmBusy


def estimate_tokens(*texts):
    """Cheap, conservative estimate (about 4 characters per token)."""
    return sum(len(t or "") for t in texts) // 4 + 1


def spent_today_usd():
    start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    total = LlmRunLog.objects.filter(created_at__gte=start).aggregate(total=Sum("cost_usd"))["total"]
    return Decimal(total or 0)


def cost_usd(model, usage):
    """Prices come from env (USD per million tokens). Unset prices cost 0 and are reported as unknown by health."""
    price_in = Decimal(str(getattr(settings, "INTELLIGENCE_PRICE_INPUT_PER_MTOK_USD", "0") or "0"))
    price_out = Decimal(str(getattr(settings, "INTELLIGENCE_PRICE_OUTPUT_PER_MTOK_USD", "0") or "0"))
    billed_out = usage.output_tokens + usage.thinking_tokens  # thinking bills as output
    return ((Decimal(usage.input_tokens) * price_in + Decimal(billed_out) * price_out) / Decimal(1_000_000)).quantize(
        Decimal("0.000001"))


def run_llm(*, client, scope, idempotency_key, system, user, schema, model, prompt_template=None,
            evidence_hash="", episode_id=None):
    existing = LlmRunLog.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing, False
    base = dict(scope=scope, provider=getattr(client, "provider", ""), model=model or "",
                prompt_template=prompt_template, evidence_hash=evidence_hash,
                idempotency_key=idempotency_key, episode_id=episode_id)

    def finish(status, **extra):
        try:
            return LlmRunLog.objects.create(status=status, **base, **extra), True
        except IntegrityError:  # concurrent duplicate: the other writer wins
            return LlmRunLog.objects.get(idempotency_key=idempotency_key), False

    if estimate_tokens(system, user) > conf.max_input_tokens():
        return finish(LlmRunLog.Status.BUDGET, validation_errors=["INPUT_TOKENS_OVER_LIMIT"])
    budget = conf.daily_budget_usd()
    if budget > 0 and spent_today_usd() >= budget:
        return finish(LlmRunLog.Status.BUDGET, validation_errors=["DAILY_BUDGET_EXHAUSTED"])
    try:
        result = client.generate_json(system, user, schema, model)
    except LlmMalformedResponse as exc:
        spent = {}
        if exc.usage is not None:  # a failed call still cost money: keep the budget guard honest
            spent = dict(input_tokens=exc.usage.input_tokens, output_tokens=exc.usage.output_tokens,
                         thinking_tokens=exc.usage.thinking_tokens,
                         cost_usd=exc.cost_usd if exc.cost_usd is not None else cost_usd(model, exc.usage))
        return finish(LlmRunLog.Status.SCHEMA_INVALID, raw_response=exc.raw_text[:20000],
                      validation_errors=["MALFORMED_JSON"], **spent)
    except LlmTimeout as exc:
        return finish(LlmRunLog.Status.TIMEOUT, validation_errors=[str(exc)[:300]])
    except LlmCircuitOpen as exc:
        return finish(LlmRunLog.Status.CIRCUIT_OPEN, validation_errors=[str(exc)[:300]])
    except LlmError as exc:
        return finish(LlmRunLog.Status.ERROR, validation_errors=[str(exc)[:300]])
    except Exception as exc:  # never let an unexpected client bug escape into callers
        return finish(LlmRunLog.Status.ERROR, validation_errors=[f"UNEXPECTED: {exc}"[:300]])
    usage = result.usage
    reported = getattr(result, "cost_usd", None)  # the gateway's own figure beats our price table
    common = dict(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                  thinking_tokens=usage.thinking_tokens, cost_usd=reported if reported is not None else cost_usd(model, usage),
                  latency_ms=result.latency_ms, raw_response=(result.raw_text or "")[:20000])
    errors = validate_against_schema(result.parsed, schema)
    if errors:
        return finish(LlmRunLog.Status.SCHEMA_INVALID, validation_errors=errors[:50], **common)
    row = finish(LlmRunLog.Status.OK, parsed_output=result.parsed, **common)
    from apps.intelligence.services.ops import check_budget_alarm

    check_budget_alarm()
    return row


# ---- chat and streaming: the call is logged and budgeted, the conversation is never stored --------------------------
def _chat_error(exc):
    """(status, code). Only the error's type is kept: a provider message can repeat what the user wrote."""
    if isinstance(exc, LlmTimeout):
        return LlmRunLog.Status.TIMEOUT, "TIMEOUT"
    if isinstance(exc, LlmCircuitOpen):
        return LlmRunLog.Status.CIRCUIT_OPEN, "CIRCUIT_OPEN"
    if isinstance(exc, LlmMalformedResponse):
        return LlmRunLog.Status.SCHEMA_INVALID, "MALFORMED_RESPONSE"
    if isinstance(exc, LlmBusy):
        return LlmRunLog.Status.ERROR, "BUSY"
    return LlmRunLog.Status.ERROR, type(exc).__name__[:100]


CHAT_WAIT_SECONDS = 10.0
_chat_limiters = {}


def _chat_limiter(client):
    """Chat may hold at most one slot fewer than the client's shared limiter, so a trade review or the morning insight
    always finds a free slot (ASSISTANT_PLAN 9: "Trade reviews are never delayed by chat"). Clients without a limiter
    (tests, fakes) are not gated."""
    shared = getattr(client, "limiter", None)
    if shared is None:
        return None
    key = (getattr(client, "provider", ""), shared.max)
    if key not in _chat_limiters:
        from .limiter import ConcurrencyLimiter

        _chat_limiters[key] = ConcurrencyLimiter(f"chat-{key[0]}", max_concurrency=max(1, shared.max - 1))
    return _chat_limiters[key]


@contextmanager
def _chat_slot(client):
    limiter = _chat_limiter(client)
    if limiter is None:
        yield
        return
    with limiter.slot(wait_seconds=CHAT_WAIT_SECONDS):
        yield


def _chat_blocked(messages, tools):
    """The same limits as run_llm. Returns a code, or None when the call may go out."""
    import json

    if estimate_tokens(json.dumps(messages, default=str), json.dumps(tools or [], default=str)) > conf.max_input_tokens():
        return "INPUT_TOKENS_OVER_LIMIT"
    budget = conf.daily_budget_usd()
    return "DAILY_BUDGET_EXHAUSTED" if budget > 0 and spent_today_usd() >= budget else None


def _log_chat(client, scope, model, status, *, started, usage=None, reported_cost=None, code=None):
    from apps.intelligence.services.ops import check_budget_alarm

    tokens = {} if usage is None else dict(
        input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, thinking_tokens=usage.thinking_tokens,
        cost_usd=reported_cost if reported_cost is not None else cost_usd(model, usage))
    row = LlmRunLog.objects.create(
        scope=scope, provider=getattr(client, "provider", ""), model=model or "", status=status,
        idempotency_key=f"{scope.lower()}:{uuid.uuid4()}", validation_errors=[code] if code else [],
        latency_ms=int((time.monotonic() - started) * 1000), **tokens)
    check_budget_alarm()
    return row


def run_chat(*, client, scope, messages, model, tools=None):
    """One logged chat turn. Returns (ChatResult or None, log row); provider problems never raise (R2)."""
    started = time.monotonic()
    blocked = _chat_blocked(messages, tools)
    if blocked:
        return None, _log_chat(client, scope, model, LlmRunLog.Status.BUDGET, started=started, code=blocked)
    try:
        with _chat_slot(client):
            result = client.chat(messages, model, tools=tools)
    except Exception as exc:
        status, code = _chat_error(exc)
        return None, _log_chat(client, scope, model, status, started=started, code=code,
                               usage=getattr(exc, "usage", None), reported_cost=getattr(exc, "cost_usd", None))
    return result, _log_chat(client, scope, model, LlmRunLog.Status.OK, started=started, usage=result.usage,
                             reported_cost=result.cost_usd)


def run_chat_stream(*, client, scope, messages, model, tools=None):
    """Yield the client's events and log the call once, also when it fails or the reader goes away. A problem is
    yielded as {"type": "error", "status", "code"} instead of raised."""
    started = time.monotonic()
    blocked = _chat_blocked(messages, tools)
    if blocked:
        _log_chat(client, scope, model, LlmRunLog.Status.BUDGET, started=started, code=blocked)
        yield {"type": "error", "status": "BUDGET", "code": blocked}
        return
    status, code, usage, reported = LlmRunLog.Status.ERROR, "STOPPED_EARLY", None, None
    failure = None
    try:
        with _chat_slot(client):
            for event in client.stream(messages, model, tools=tools):
                if event["type"] == "done":
                    usage, reported = event.get("usage"), event.get("cost_usd")
                    status, code = LlmRunLog.Status.OK, None
                yield event
    except Exception as exc:
        status, code = _chat_error(exc)
        failure = {"type": "error", "status": str(status), "code": code}
    finally:
        _log_chat(client, scope, model, status, started=started, usage=usage, reported_cost=reported, code=code)
    if failure:
        yield failure


def run_chat_json(*, client, scope, system, user, schema, model):
    """One JSON-mode call for the Assistant. The same limits and cost log as the other calls, but neither the question nor
    the answer is stored. Returns (parsed dict or None, log row); never raises (R2). The answer is re-validated here."""
    started = time.monotonic()
    blocked = _chat_blocked([{"role": "system", "content": system}, {"role": "user", "content": user}], None)
    if blocked:
        return None, _log_chat(client, scope, model, LlmRunLog.Status.BUDGET, started=started, code=blocked)
    try:
        with _chat_slot(client):
            result = client.generate_json(system, user, schema, model)
    except Exception as exc:
        status, code = _chat_error(exc)
        return None, _log_chat(client, scope, model, status, started=started, code=code,
                               usage=getattr(exc, "usage", None), reported_cost=getattr(exc, "cost_usd", None))
    errors = validate_against_schema(result.parsed, schema)
    status = LlmRunLog.Status.SCHEMA_INVALID if errors else LlmRunLog.Status.OK
    row = _log_chat(client, scope, model, status, started=started, usage=result.usage, reported_cost=getattr(result, "cost_usd", None),
                    code="SCHEMA_INVALID" if errors else None)
    return (None if errors else result.parsed), row
