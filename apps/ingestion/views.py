"""HTTP layer. Operator endpoints need a staff session; runner endpoints need the shared bearer token.

Both are switched off with a 503 while INGESTION_ENABLED is false. Nothing here is read by execution readiness.
"""
import hmac
import json
from functools import wraps

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from apps.core.idempotency import canonical_request_hash
from apps.core.views import method_guard, response

from . import services
from .models import IngestionRun
from .services import IngestionError


def _error(status, code, message, details=None):
    return response(status=status, error={"code": code, "message": message, "details": details or {}})


def _json_response(data, status=200):
    # Datetimes are already ISO strings; this keeps stray dates/Decimals from breaking the envelope.
    body = json.loads(json.dumps({"ok": True, "data": data, "error": None, "meta": {}}, cls=DjangoJSONEncoder))
    return JsonResponse(body, status=status, safe=False)


def enabled_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not getattr(settings, "INGESTION_ENABLED", False):
            return _error(503, "INGESTION_DISABLED", "NFO data ingestion is not enabled on this deployment")
        return view(request, *args, **kwargs)
    return wrapper


def staff_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not getattr(settings, "INGESTION_REQUIRE_STAFF", True):
            return view(request, *args, **kwargs)  # open deployment: same access model as the rest of the API
        user = getattr(request, "user", None)
        if not (user and user.is_authenticated):
            return _error(401, "AUTHENTICATION_REQUIRED", "Sign in as a staff user")
        if not (user.is_active and user.is_staff):
            return _error(403, "ADMIN_REQUIRED", "A staff administrator account is required")
        return view(request, *args, **kwargs)
    return wrapper


def runner_token_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        expected = getattr(settings, "INGESTION_RUNNER_TOKEN", "") or ""
        scheme, _, supplied = request.META.get("HTTP_AUTHORIZATION", "").partition(" ")
        supplied = supplied.strip()
        # An empty configured token must never match, not even an empty or missing header.
        if not expected or scheme.lower() != "bearer" or not supplied or not hmac.compare_digest(
                supplied.encode("utf-8"), expected.encode("utf-8")):
            return _error(401, "RUNNER_UNAUTHORIZED", "A valid runner token is required")
        return view(request, *args, **kwargs)
    return wrapper


def _body(request):
    try:
        payload = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _actor(request):
    user = getattr(request, "user", None)
    return user.get_username() if user and user.is_authenticated else "operator"


def handles_errors(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except IngestionError as exc:
            return _error(exc.status, exc.code, str(exc), exc.details)
    return wrapper


# --- operator ----------------------------------------------------------------------------------------------------

@enabled_required
@staff_required
@handles_errors
def status(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    return _json_response(services.status_payload())


@enabled_required
@staff_required
@handles_errors
def runs(request):
    invalid = method_guard(request, "GET", "POST")
    if invalid:
        return invalid
    if request.method == "GET":
        services.recover_leases()
        try:
            limit = min(max(int(request.GET.get("limit", 50)), 1), 200)
        except ValueError:
            limit = 50
        return _json_response({"runs": [services.serialize_run(r) for r in IngestionRun.objects.all()[:limit]]})
    payload = _body(request)
    if payload is None:
        return _error(400, "INVALID_REQUEST", "Request body must be a JSON object")
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key or len(key) > 150:
        return _error(400, "IDEMPOTENCY_KEY_REQUIRED", "A valid Idempotency-Key header is required")
    run = services.request_run(_actor(request), key, canonical_request_hash("ingestion.run.create", payload))
    return _json_response({"run": services.serialize_run(run)}, status=202)


@enabled_required
@staff_required
@handles_errors
def run_detail(request, run_id):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    services.recover_leases()
    run = IngestionRun.objects.filter(pk=run_id).first()
    if run is None:
        return _error(404, "RUN_NOT_FOUND", "No such ingestion run")
    return _json_response({"run": services.serialize_run(run, with_events=True)})


# --- runner ------------------------------------------------------------------------------------------------------

def _runner_view(view):
    return csrf_exempt(enabled_required(runner_token_required(handles_errors(view))))


def _runner_payload(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return None, invalid
    payload = _body(request)
    if payload is None:
        return None, _error(400, "INVALID_REQUEST", "Request body must be a JSON object")
    return payload, None


@_runner_view
def runner_heartbeat(request):
    payload, invalid = _runner_payload(request)
    if invalid:
        return invalid
    services.record_heartbeat(payload)
    return _json_response({"server_time": timezone.now().isoformat()})


@_runner_view
def runner_claim(request):
    payload, invalid = _runner_payload(request)
    if invalid:
        return invalid
    run = services.claim_run(payload)
    if run is None:
        return _json_response({"run": None})
    return _json_response({"run": {"id": run.pk, "created_at": run.created_at.isoformat(),
                                   "lease_expires_at": run.lease_expires_at.isoformat()}})


@_runner_view
def runner_events(request, run_id):
    payload, invalid = _runner_payload(request)
    if invalid:
        return invalid
    return _json_response({"lease_expires_at": services.record_events(run_id, payload).isoformat()})


@_runner_view
def runner_complete(request, run_id):
    payload, invalid = _runner_payload(request)
    if invalid:
        return invalid
    run = services.complete_run(run_id, payload)
    return _json_response({"run": services.serialize_run(run)})
