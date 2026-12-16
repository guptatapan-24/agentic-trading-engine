"""The only door from agents into the engine.

Every action tool calls the same view function the platform's own buttons call (in-process, through Django's
RequestFactory), so the engine's validation, idempotency, pre-trade risk checks, kill switches and paper/live
routing all apply unchanged. Agents never write engine tables directly.
"""
import json
import logging

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory

logger = logging.getLogger(__name__)

AGENT_ACTOR_HEADER = "HTTP_X_AGENT_ACTOR"


class EngineCallResult:
    def __init__(self, status, body):
        self.status = status
        self.body = body if isinstance(body, dict) else {"raw": body}

    @property
    def ok(self):
        return 200 <= self.status < 300 and self.body.get("ok", True) is not False

    @property
    def data(self):
        return self.body.get("data")

    @property
    def error(self):
        return self.body.get("error") or {}

    def as_dict(self):
        return {"status": self.status, "ok": self.ok, "data": self.data, "error": self.error}


def call_view(view, method, path, *, body=None, idempotency_key=None, actor="agent", **view_kwargs):
    factory = RequestFactory()
    headers = {AGENT_ACTOR_HEADER: actor}
    if idempotency_key:
        headers["HTTP_IDEMPOTENCY_KEY"] = idempotency_key[:150]
    data = json.dumps(body or {})
    builder = getattr(factory, method.lower())
    if method.upper() == "GET":
        request = builder(path, data=body or {}, **headers)
    else:
        request = builder(path, data=data, content_type="application/json", **headers)
    request.user = AnonymousUser()
    request._dont_enforce_csrf_checks = True
    try:
        response = view(request, **view_kwargs)
    except Exception as exc:  # an engine exception becomes a failed action, never a crashed agent
        logger.exception("agents: engine view %s raised", getattr(view, "__name__", view))
        return EngineCallResult(500, {"ok": False, "error": {"code": "ENGINE_EXCEPTION", "message": str(exc)[:300]}})
    try:
        payload = json.loads(response.content or b"{}")
    except ValueError:
        payload = {"raw": (response.content or b"")[:300].decode("utf-8", "replace")}
    return EngineCallResult(response.status_code, payload)


# ---- the engine endpoints agents may use --------------------------------------------------------------------------
def strategy_action(instance_id, action_name, key, payload=None):
    from apps.strategies.views import action

    return call_view(action, "POST", f"/api/v1/strategy-instances/{instance_id}/{action_name}/", body=payload or {},
                     idempotency_key=key, instance_id=instance_id, action_name=action_name)


def cancel_order(internal_id, key):
    from apps.core.views import orders

    return call_view(orders, "POST", f"/api/v1/orders/{internal_id}/cancel/", body={}, idempotency_key=key,
                     internal_id=internal_id, action="cancel")


def place_order(payload, key):
    from apps.core.views import orders

    return call_view(orders, "POST", "/api/v1/orders/", body=payload, idempotency_key=key)


def rebalance(portfolio_id, key, *, preview):
    from apps.rebalancing.views import execute

    path = "/api/v1/rebalancing/preview/" if preview else "/api/v1/rebalancing/run/"
    return call_view(execute, "POST", path, body={"portfolio_id": portfolio_id, "trigger": "AGENT"},
                     idempotency_key=key, preview=preview)
