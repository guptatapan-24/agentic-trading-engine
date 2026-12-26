"""The only door from agents into the engine.

Every order or strategy action calls the same view function the platform's own buttons call (in-process, through
Django's RequestFactory), so the engine's validation, idempotency, pre-trade risk checks, kill switches and
paper/live routing all apply unchanged. The request carries the agent's own service user (`agent-<name>`), so audit
trails show which agent acted. Agents never write engine tables directly.

Broker housekeeping that has no view (re-sending the stored Kite token to the broker child) calls the same service
function the broker health monitor calls.
"""
import json
import logging

from django.test import RequestFactory

logger = logging.getLogger(__name__)

AGENT_ACTOR_HEADER = "HTTP_X_AGENT_ACTOR"


def service_user(agent):
    """The agent's own user: it cannot log in (inactive, no usable password) and only appears in audit trails."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user, created = User.objects.get_or_create(username=f"agent-{agent}"[:150], defaults={"is_active": False})
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    return user


class EngineCallResult:
    def __init__(self, status, body):
        self.status = status
        self.body = body if isinstance(body, dict) else {"raw": body}

    @property
    def ok(self):
        return 200 <= self.status < 300 and self.body.get("ok", True) is not False and not self.body.get("error")

    @property
    def data(self):
        return self.body.get("data")

    @property
    def error(self):
        return self.body.get("error") or {}

    def as_dict(self):
        return {"status": self.status, "ok": self.ok, "data": self.data, "error": self.error}


def call_view(view, method, path, *, agent, body=None, idempotency_key=None, **view_kwargs):
    factory = RequestFactory()
    headers = {AGENT_ACTOR_HEADER: agent}
    if idempotency_key:
        headers["HTTP_IDEMPOTENCY_KEY"] = idempotency_key[:150]
    builder = getattr(factory, method.lower())
    if method.upper() == "GET":
        request = builder(path, data=body or {}, **headers)
    else:
        request = builder(path, data=json.dumps(body or {}), content_type="application/json", **headers)
    request.user = service_user(agent)
    request.agent_actor = agent  # an attribute, not a header: an HTTP client cannot set it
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
def cancel_order(agent, internal_id, key, reason=""):
    from apps.core.views import orders

    return call_view(orders, "POST", f"/api/v1/orders/{internal_id}/cancel/", agent=agent,
                     body={"reason": f"agent {agent}: {reason}"[:255]}, idempotency_key=key,
                     internal_id=internal_id, action="cancel")


def modify_order(agent, internal_id, changes, key):
    from apps.core.views import orders

    return call_view(orders, "PATCH", f"/api/v1/orders/{internal_id}/", agent=agent, body=changes,
                     idempotency_key=key, internal_id=internal_id, action="modify")


def strategy_action(agent, instance_id, action_name, key, payload=None):
    from apps.strategies.views import action

    return call_view(action, "POST", f"/api/v1/strategy-instances/{instance_id}/{action_name}/", agent=agent,
                     body=payload or {}, idempotency_key=key, instance_id=instance_id, action_name=action_name)


def push_kite_token(session_id):
    """Re-send the stored, still valid Kite token to the session's broker child (K1)."""
    from apps.broker_gateway.models import BrokerGatewaySession
    from apps.broker_gateway.zerodha import try_push_kite_token

    session = BrokerGatewaySession.objects.filter(pk=session_id, deleted_at__isnull=True).first()
    if session is None:
        return EngineCallResult(404, {"ok": False, "error": {"code": "SESSION_NOT_FOUND"}})
    if not session.has_valid_kite_token():
        return EngineCallResult(409, {"ok": False, "error": {"code": "ZERODHA_LOGIN_REQUIRED"}})
    try:
        accepted = try_push_kite_token(session)
    except Exception as exc:
        logger.exception("agents: token push raised")
        return EngineCallResult(500, {"ok": False, "error": {"code": "TOKEN_PUSH_FAILED", "message": type(exc).__name__}})
    if not accepted:
        return EngineCallResult(502, {"ok": False, "error": {"code": "TOKEN_PUSH_REFUSED"}})
    return EngineCallResult(200, {"ok": True, "data": {"pushed": True}})
