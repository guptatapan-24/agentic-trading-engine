"""The Assistant's endpoints. Answers stream as one JSON event per line, so the chat shows what it is doing at once.

Nothing is stored: not the question, not the conversation, not the answer (only cost and status in the AI log).
A question always ends within the time limit: with the full answer, or with what was found so far and "Try again".
"""
import asyncio
import json
import logging
import math
import threading
import time

from django.http import StreamingHttpResponse

from apps.core.throttling import throttle_response
from apps.core.views import method_guard, response

from . import conf
from .api_utils import error, json_body

log = logging.getLogger(__name__)
# Questions answered at the same time by this server process; more get "busy" instead of piling up threads.
BUSY = threading.BoundedSemaphore(4)
GRACE = 3  # seconds after the time limit before the stream gives up waiting for the answer


def status(request):
    """Is the Assistant on, and can it use AI right now."""
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    return response({"enabled": conf.chat_enabled(), "ai": conf.chat_enabled() and conf.enabled(),
                     "forecasts": conf.predictions_enabled(), "starters": starters()})


def starters():
    from .assistant.agent import STARTERS

    return list(STARTERS)


def _finite(value):
    """JSON has no Infinity or NaN: a browser cannot read a line that holds one, and would drop the whole event."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def _line(event):
    return (json.dumps(_finite(event), default=str, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _start(work):
    """Runs the answer next to the request. Tests replace this to run it in the same thread (in-memory database)."""
    threading.Thread(target=work, daemon=True, name="assistant-answer").start()


def _too_slow(cards):
    return {"type": "answer", "answer": "This is taking too long. Here is what I found so far." if cards else
            "This is taking too long. Please try again.", "blocks": [], "followups": [], "missing": [], "open": None, "go": False,
            "ai": False, "partial": True, "sources": [{"id": c["id"], "title": c["title"], "link": c["link"], "as_of": c["as_of"]} for c in cards]}


async def _events(payload, client, seconds):
    from django.db import connections

    from .assistant import agent

    loop = asyncio.get_running_loop()
    queue = asyncio.Queue()
    deadline = time.monotonic() + seconds

    def put(item):
        loop.call_soon_threadsafe(queue.put_nowait, item)

    def work():
        try:
            for event in agent.answer(payload, client=client, deadline=deadline):
                put(event)
        except Exception:  # the chat must never hang on a bug: say so and stop
            log.exception("assistant answer failed")
            put({"type": "error", "code": "ASSISTANT_FAILED", "text": "Something went wrong while answering. Please try again."})
            put({"type": "done"})
        finally:
            put(None)
            BUSY.release()
            if threading.current_thread() is not threading.main_thread():
                connections.close_all()

    _start(work)
    cards, finished = [], False
    while True:
        try:
            event = await asyncio.wait_for(queue.get(), timeout=max(0.2, deadline - time.monotonic() + GRACE))
        except (asyncio.TimeoutError, TimeoutError):
            if not finished:
                yield _line(_too_slow(cards))
                yield _line({"type": "done"})
            return
        if event is None:
            return
        if event["type"] == "cards":
            cards += event["cards"]
        if event["type"] in ("answer", "error"):
            finished = True
        yield _line(event)


def chat(request):
    """POST {question, history: [{role, text}] (last 6), page, context: {strategy, trade, run}} -> NDJSON events:
    status {text} | cards {cards} | answer {answer, blocks, followups, missing, open, go, ai, sources} | error {code, text} | done."""
    invalid = method_guard(request, "POST") or (None if conf.chat_enabled() else
                                                error(503, "ASSISTANT_DISABLED", "The Assistant is switched off"))
    if invalid:
        return invalid
    limited = throttle_response(request, "assistant_chat", limit=conf.chat_per_minute())
    if limited:
        return limited
    payload = json_body(request)
    if not isinstance(payload, dict) or not str(payload.get("question") or "").strip():
        return error(400, "INVALID_QUESTION", "Send a question")
    if not BUSY.acquire(blocking=False):
        return error(429, "ASSISTANT_BUSY", "The Assistant is answering other questions. Try again in a moment.")
    client = None
    if conf.enabled():
        try:
            from .llm import get_client

            client = get_client()
        except Exception:  # no AI: the answer still comes, from the facts
            client = None
    try:
        stream = StreamingHttpResponse(_events(payload, client, conf.chat_seconds()), content_type="application/x-ndjson")
    except Exception:
        BUSY.release()
        raise
    stream["Cache-Control"] = "no-cache, no-store"
    stream["X-Accel-Buffering"] = "no"  # nginx: pass each line on at once
    return stream
