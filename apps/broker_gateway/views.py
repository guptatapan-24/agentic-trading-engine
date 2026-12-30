import json
import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseRedirect
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from apps.core.views import method_guard, response

from .client import GatewayClient, GatewayCommandRejected, GatewayError
from .configuration import (
    ManagedBrokerGatewayUnavailable,
    managed_broker_deployment_configuration,
    managed_broker_unavailable_error,
)
from .crypto import (
    encrypt_secret,
    generate_novnc_password,
    generate_service_token,
    issue_novnc_access_token,
    mask_username,
)
from .models import BrokerGatewaySession, BrokerGatewaySessionSecret, normalize_broker_mode
from .qch import QCHBrokerClient, QCHError
from .services import (
    container_name_for,
    default_initial_capital,
    delete_session,
    recover_missing_child,
    temporary_secret_expiry,
)
from .tasks import provision_broker_session
from .zerodha import (
    ZerodhaLoginError,
    build_login_url,
    exchange_request_token,
    push_kite_token,
    store_kite_token,
    try_push_kite_token,
    validate_login_state,
)


logger = logging.getLogger(__name__)


CONTAINER_CONFIGURATION_FIELDS = {
    "image",
    "ibkr_gateway_image",
    "registry_username",
    "registry_password",
    "registry_token",
    "registry_auth",
    "docker_config",
    "pull_secret",
    "dockerhub_token",
    "dockerhub_password",
    "dockerhub_username",
    "dockerhub_auth",
    "docker_username",
    "docker_password",
    "docker_token",
}


def _payload(request):
    value = json.loads(request.body or b"{}")
    if not isinstance(value, dict):
        raise ValueError("Request body must be a JSON object")
    return value


def _bounded(value, field, maximum, *, required=True):
    result = str(value or "").strip()
    if required and not result:
        raise ValueError(f"{field} is required")
    if len(result) > maximum:
        raise ValueError(f"{field} cannot exceed {maximum} characters")
    return result


def _market_data_type(payload, mode, current=None):
    """The data type the login is entitled to, from its declared subscriptions.

    Omitted keeps the session's current type, or for a new session the type
    the mode used to imply, so older clients start sessions as before.
    """
    types = BrokerGatewaySession.MarketDataType
    declared = payload.get("market_data_subscription")
    if declared is None:
        result = current or (types.LIVE if mode == BrokerGatewaySession.Mode.LIVE else types.DELAYED)
    elif isinstance(declared, bool):
        result = types.LIVE if declared else types.DELAYED
    else:
        raise ValueError("market_data_subscription must be true or false")
    if mode == BrokerGatewaySession.Mode.LIVE and result != types.LIVE:
        raise ValueError("Live sessions require a real-time IBKR market-data subscription")
    return result


def _reject_container_configuration(payload):
    if {str(name).casefold() for name in payload} & CONTAINER_CONFIGURATION_FIELDS:
        raise ValueError("The Gateway image and registry authentication are configured by the server")


def _managed_broker_preflight(broker="IBKR"):
    configuration = managed_broker_deployment_configuration(broker)
    if configuration["available"]:
        return None
    return response(status=503, error=managed_broker_unavailable_error(configuration, broker=broker))


def _requested_broker(payload):
    value = str(payload.get("broker") or BrokerGatewaySession.Broker.IBKR).strip().upper()
    if value not in BrokerGatewaySession.Broker.values:
        raise ValueError("broker must be IBKR or ZERODHA")
    return value


def _initial_capital(value):
    if value is None or value == "":
        return default_initial_capital()
    if isinstance(value, bool):
        raise ValueError("initial_capital must be a positive amount in INR")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("initial_capital must be a positive amount in INR") from None
    if not amount.is_finite() or amount <= 0 or amount >= Decimal("1e17"):
        raise ValueError("initial_capital must be a positive amount in INR")
    return amount.quantize(Decimal("0.01"))


def _create_zerodha_session(request, payload):
    """POST broker-sessions/ with broker ZERODHA: {display_name, mode, initial_capital}; no username or password."""
    if {"username", "password"} & set(payload):
        raise ValueError("Zerodha sessions take no username or password: log in with Zerodha after creating it")
    unavailable = _managed_broker_preflight(BrokerGatewaySession.Broker.ZERODHA)
    if unavailable:
        return unavailable
    display_name = _bounded(payload.get("display_name") or "Zerodha session", "display_name", 128)
    mode = normalize_broker_mode(payload.get("mode"))
    if mode == BrokerGatewaySession.Mode.LIVE and not settings.ALLOW_LIVE_TRADING:
        raise ValueError("Live Zerodha sessions require ALLOW_LIVE_TRADING=true")
    initial_capital = _initial_capital(payload.get("initial_capital"))
    with transaction.atomic():
        session = BrokerGatewaySession(
            broker=BrokerGatewaySession.Broker.ZERODHA,
            display_name=display_name,
            username_hint="zerodha",
            mode=mode,
            market_data_type=BrokerGatewaySession.MarketDataType.LIVE,
            initial_capital=initial_capital,
            encrypted_gateway_token=encrypt_secret(generate_service_token()),
            # Unused for Zerodha (no remote desktop); the column is required.
            encrypted_novnc_password=encrypt_secret(generate_novnc_password()),
            child_container_name="pending",
        )
        session.child_container_name = container_name_for(session.pk, BrokerGatewaySession.Broker.ZERODHA)
        session.full_clean()
        session.save()
        transaction.on_commit(lambda: provision_broker_session.delay(str(session.pk)))
    return response(serialize_session(request, session, include_accounts=True), status=202)


def _public_novnc_url(request, session):
    if session.broker == session.Broker.ZERODHA:
        return None
    if not session.child_container_name or session.status in {session.Status.STOPPING, session.Status.DELETED}:
        return None
    token, _ = issue_novnc_access_token(session.pk)
    base = str(getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    if not base:
        base = request.build_absolute_uri("/").rstrip("/")
    prefix = settings.APP_BASE_PATH.rstrip("/")
    api_path = f"/api/v1/broker-sessions/{session.pk}/novnc"
    public_root = base if not prefix or base.endswith(prefix) else f"{base}{prefix}"
    fragment = f"access_token={quote(token)}"
    return f"{public_root}{api_path}/connect/#{fragment}"


def _account_rows(session):
    rows = []
    mappings = session.session_accounts.select_related("broker_account").order_by("broker_account__account_id")
    for mapping in mappings:
        account = mapping.broker_account
        portfolio = session.portfolios.filter(account=account).order_by("pk").first()
        rows.append({
            "id": account.pk,
            "account_id": account.account_id,
            "alias": mapping.broker_alias or account.alias,
            "base_currency": account.base_currency,
            "net_liquidation": account.net_liquidation,
            "available_cash": account.available_cash,
            "buying_power": account.buying_power,
            "daily_pnl": account.daily_pnl,
            "is_reconciled": account.is_reconciled,
            "kill_switch": account.kill_switch,
            "updated_at": account.updated_at,
            "available": mapping.available,
            "last_seen_at": mapping.last_seen_at,
            "default_portfolio_id": portfolio.pk if portfolio else None,
        })
    return rows


def serialize_session(request, session, *, include_accounts=False):
    accounts = _account_rows(session) if include_accounts else None
    result = {
        "id": str(session.pk),
        "broker": session.broker,
        "display_name": session.display_name,
        "username_hint": session.username_hint,
        "mode": session.mode,
        "market_data_type": session.market_data_type,
        "status": session.status,
        "connected": session.status == session.Status.CONNECTED,
        "commands_enabled": session.commands_enabled,
        "container_status": session.last_qch_state.get("status", "") if session.last_qch_state else "",
        "account_count": session.session_accounts.filter(available=True).count(),
        "last_error": session.last_error,
        "last_gateway_state": session.last_gateway_state,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "provisioned_at": session.provisioned_at,
        "connected_at": session.connected_at,
        "last_checked_at": session.last_checked_at,
        "deleted_at": session.deleted_at,
        "needs_novnc": (
            session.broker == session.Broker.IBKR
            and session.mode == session.Mode.LIVE
            and session.status != session.Status.CONNECTED
        ),
        "novnc_url": _public_novnc_url(request, session),
        # Zerodha (zerodha.md section 5.2). The Kite access token itself is never serialized.
        "initial_capital": session.initial_capital,
        "zerodha_user_id": session.zerodha_user_id,
        "zerodha_token_expires_at": session.zerodha_token_expires_at,
        "needs_zerodha_login": session.needs_zerodha_login,
    }
    if include_accounts:
        result["accounts"] = accounts
        result["default_portfolio_id"] = next(
            (item["default_portfolio_id"] for item in accounts if item["available"] and item["default_portfolio_id"]), None
        )
    return result


def _reconnect_missing_child(request, session):
    """Answer a reconnect whose child container is gone, or None to reconnect as usual.

    A reconnect is a command to the child itself, so it cannot help once QCH
    has removed the child (for example on an app redeploy). A Zerodha child is
    recreated instead (202); an IBKR session needs its credentials again (409).
    """
    outcome, session = recover_missing_child(session)
    if outcome == "PRESENT":
        return None
    if outcome == BrokerGatewaySession.Status.LOGIN_FAILED:
        return _error(
            409,
            "BROKER_CONTAINER_MISSING",
            "The IBKR gateway container no longer exists. Re-enter credentials to start a new one.",
            {"session": serialize_session(request, session)},
        )
    return response({"session": serialize_session(request, session), "recreating_container": True}, status=202)


@csrf_exempt
def sessions(request, session_id=None, action=None):
    if session_id is None:
        invalid = method_guard(request, "GET", "POST")
    elif action in {"reconnect", "credentials"}:
        invalid = method_guard(request, "POST")
    elif action == "accounts":
        invalid = method_guard(request, "GET")
    else:
        invalid = method_guard(request, "GET", "DELETE")
    if invalid:
        return invalid
    try:
        if session_id is None and request.method == "GET":
            queryset = BrokerGatewaySession.objects.all().order_by("-created_at")
            if request.GET.get("include_deleted", "false").lower() != "true":
                queryset = queryset.exclude(status=BrokerGatewaySession.Status.DELETED)
            return response([serialize_session(request, item) for item in queryset])
        if session_id is None:
            try:
                broker = _requested_broker(_payload(request))
            except ValueError:  # includes invalid JSON; reported below, after the IBKR preflight as before
                broker = BrokerGatewaySession.Broker.IBKR
            if broker == BrokerGatewaySession.Broker.ZERODHA:
                payload = _payload(request)
                _reject_container_configuration(payload)
                return _create_zerodha_session(request, payload)
            unavailable = _managed_broker_preflight()
            if unavailable:
                return unavailable
            payload = _payload(request)
            _reject_container_configuration(payload)
            _requested_broker(payload)
            display_name = _bounded(payload.get("display_name") or "IBKR session", "display_name", 128)
            username = _bounded(payload.get("username"), "username", 128)
            password = _bounded(payload.get("password"), "password", 512)
            mode = normalize_broker_mode(payload.get("mode"))
            market_data_type = _market_data_type(payload, mode)
            gateway_token = generate_service_token()
            novnc_password = generate_novnc_password()
            with transaction.atomic():
                session = BrokerGatewaySession(
                    display_name=display_name,
                    username_hint=mask_username(username),
                    mode=mode,
                    market_data_type=market_data_type,
                    encrypted_gateway_token=encrypt_secret(gateway_token),
                    encrypted_novnc_password=encrypt_secret(novnc_password),
                    child_container_name="pending",
                )
                session.child_container_name = container_name_for(session.pk)
                session.full_clean()
                session.save()
                BrokerGatewaySessionSecret.objects.create(
                    session=session,
                    encrypted_username=encrypt_secret(username),
                    encrypted_password=encrypt_secret(password),
                    expires_at=temporary_secret_expiry(),
                )
                transaction.on_commit(lambda: provision_broker_session.delay(str(session.pk)))
            return response(serialize_session(request, session, include_accounts=True), status=202)

        session = BrokerGatewaySession.objects.get(pk=session_id)
        if action == "accounts":
            return response(_account_rows(session))
        if action == "reconnect":
            missing = _reconnect_missing_child(request, session)
            if missing is not None:
                return missing
            command = GatewayClient(session, purpose="reconnect").reconnect()
            BrokerGatewaySession.objects.filter(pk=session.pk).update(
                status=BrokerGatewaySession.Status.STARTING, last_error="", last_checked_at=timezone.now()
            )
            session.refresh_from_db()
            return response({"session": serialize_session(request, session), "gateway_command": command}, status=202)
        if action == "credentials":
            if session.broker == session.Broker.ZERODHA:
                raise ValueError("Zerodha sessions have no credentials: use the Zerodha login instead")
            unavailable = _managed_broker_preflight()
            if unavailable:
                return unavailable
            payload = _payload(request)
            _reject_container_configuration(payload)
            username = _bounded(payload.get("username"), "username", 128)
            password = _bounded(payload.get("password"), "password", 512)
            market_data_type = _market_data_type(payload, session.mode, session.market_data_type)
            if session.status in {session.Status.STOPPING, session.Status.DELETED}:
                raise ValueError("Deleted or stopping sessions cannot accept credentials")
            qch = QCHBrokerClient()
            if session.child_container_name:
                qch.delete_container(session.child_container_name)
            with transaction.atomic():
                session = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
                if session.status in {session.Status.STOPPING, session.Status.DELETED}:
                    raise ValueError("Deleted or stopping sessions cannot accept credentials")
                BrokerGatewaySessionSecret.objects.update_or_create(
                    session=session,
                    defaults={
                        "encrypted_username": encrypt_secret(username),
                        "encrypted_password": encrypt_secret(password),
                        "expires_at": temporary_secret_expiry(),
                    },
                )
                session.username_hint = mask_username(username)
                # The replacement child is created with this type, so a new
                # login can declare different subscriptions than the old one.
                session.market_data_type = market_data_type
                session.status = session.Status.CREATING
                session.commands_enabled = False
                session.last_qch_state = {}
                session.last_gateway_state = {}
                session.last_error = ""
                session.deleted_at = None
                session.lifecycle_version += 1
                session.save(update_fields=[
                    "username_hint", "market_data_type", "status", "commands_enabled", "last_qch_state",
                    "last_gateway_state", "last_error", "deleted_at", "lifecycle_version", "updated_at",
                ])
                transaction.on_commit(lambda: provision_broker_session.delay(str(session.pk)))
            return response(serialize_session(request, session, include_accounts=True), status=202)
        if request.method == "DELETE":
            unavailable = _managed_broker_preflight(session.broker)
            if unavailable:
                return unavailable
            session, removed = delete_session(session.pk)
            return response({
                "session": serialize_session(request, session, include_accounts=True),
                "container_deleted": removed,
                "warning": "The gateway container and monitoring stopped and bound strategies were paused. Existing IBKR orders were not automatically cancelled.",
            })
        return response(serialize_session(request, session, include_accounts=True))
    except BrokerGatewaySession.DoesNotExist:
        return response(status=404, error={"code": "BROKER_SESSION_NOT_FOUND", "message": "Broker session was not found", "details": {}})
    except json.JSONDecodeError:
        return response(status=400, error={"code": "INVALID_JSON", "message": "Request body must be valid JSON", "details": {}})
    except (ValueError, ValidationError) as exc:
        return response(status=400, error={"code": "BROKER_SESSION_INVALID", "message": str(exc), "details": {}})
    except ManagedBrokerGatewayUnavailable as exc:
        return response(status=503, error=managed_broker_unavailable_error(exc.configuration, broker=exc.broker))
    except QCHError as exc:
        return response(status=503, error={"code": "QCH_UNAVAILABLE", "message": str(exc), "details": {}})
    except GatewayError as exc:
        return response(status=503, error={"code": "BROKER_SESSION_UNAVAILABLE", "message": str(exc), "details": {}})


# --- Zerodha login and FinFlock Broker proxies (zerodha.md sections 4 and 5.2) ---------------------------------------

def _error(status, code, message, details=None):
    return response(status=status, error={"code": code, "message": message, "details": details or {}})


def _zerodha_session(session_id):
    session = BrokerGatewaySession.objects.get(pk=session_id)
    if session.broker != session.Broker.ZERODHA:
        raise ValueError("This endpoint is only for Zerodha sessions")
    if session.status in {session.Status.STOPPING, session.Status.DELETED} or session.deleted_at:
        raise ValueError("Deleted or stopping sessions cannot be used")
    return session


def _zerodha_view(handler):
    def view(request, session_id, *args, **kwargs):
        try:
            return handler(request, _zerodha_session(session_id), *args, **kwargs)
        except BrokerGatewaySession.DoesNotExist:
            return _error(404, "BROKER_SESSION_NOT_FOUND", "Broker session was not found")
        except json.JSONDecodeError:
            return _error(400, "INVALID_JSON", "Request body must be valid JSON")
        except ZerodhaLoginError as exc:
            return _error(exc.http_status, exc.code, str(exc))
        except (ValueError, ValidationError) as exc:
            return _error(400, "BROKER_SESSION_INVALID", str(exc))
        except GatewayCommandRejected as exc:
            status = exc.http_status if exc.http_status and 400 <= exc.http_status < 500 else 409
            return _error(status, exc.code, str(exc), exc.details)
        except GatewayError as exc:
            return _error(503, "BROKER_SESSION_UNAVAILABLE", str(exc))
    view.__name__ = handler.__name__
    return csrf_exempt(view)


@_zerodha_view
def zerodha_login_url(request, session):
    """GET broker-sessions/<uuid>/zerodha/login-url/ -> {login_url, expires_at}."""
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    login_url, expires_at = build_login_url(session)
    return response({
        "login_url": login_url,
        "expires_at": datetime.fromtimestamp(expires_at, tz=dt_timezone.utc),
    })


def _login_redirect(outcome, *, session_id=None, reason=None, fallback_status=200):
    """302 to ZERODHA_LOGIN_SUCCESS_REDIRECT with ?zerodha_login=ok|error&session=<uuid>[&reason=<CODE>]."""
    target = str(getattr(settings, "ZERODHA_LOGIN_SUCCESS_REDIRECT", "") or "").strip()
    params = {"zerodha_login": outcome}
    if session_id:
        params["session"] = str(session_id)
    if reason:
        params["reason"] = reason
    if not target:
        # No Frontend configured: answer in the envelope instead of redirecting.
        if outcome == "ok":
            return response(params)
        return _error(fallback_status, reason or "ZERODHA_LOGIN_FAILED", "Zerodha login failed", params)
    parts = urlsplit(target)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in params]
    query.extend(params.items())
    return HttpResponseRedirect(urlunsplit(parts._replace(query=urlencode(query))))


def zerodha_callback(request):
    """GET broker/zerodha/callback/?request_token=..&status=success&state=.. (browser redirect from Kite).

    Exempt from the API login gate (apps/core/middleware.py): it arrives as a top-level redirect from
    kite.zerodha.com, and the signed, 10-minute `state` issued by the login-url endpoint (which does require a
    logged-in user) authenticates it and binds it to exactly one session. The request_token is single use and only
    exchangeable with our API secret.
    """
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    try:
        session_id = validate_login_state(request.GET.get("state"))
    except ZerodhaLoginError as exc:
        logger.warning("zerodha_login stage=callback_rejected reason=%s", exc.code)
        return _login_redirect("error", reason=exc.code, fallback_status=400)
    try:
        session = _zerodha_session(session_id)
    except (BrokerGatewaySession.DoesNotExist, ValueError):
        return _login_redirect("error", session_id=session_id, reason="BROKER_SESSION_NOT_FOUND", fallback_status=404)
    if str(request.GET.get("status") or "").lower() != "success":
        return _login_redirect("error", session_id=session_id, reason="LOGIN_NOT_COMPLETED", fallback_status=400)
    try:
        result = exchange_request_token(request.GET.get("request_token"))
    except ZerodhaLoginError as exc:
        return _login_redirect("error", session_id=session_id, reason=exc.code, fallback_status=exc.http_status)
    session = store_kite_token(session.pk, user_id=result["user_id"], access_token=result["access_token"])
    logger.info("zerodha_login stage=token_stored session_id=%s", session.pk)
    if session.internal_base_url:
        # Best effort: a child that is not up yet gets the token from the session monitor. A child bound to a
        # different Kite user refuses it (409 KITE_USER_MISMATCH): that login must not stay stored for this session.
        try:
            push_kite_token(session)
        except GatewayCommandRejected as exc:
            if exc.code == "KITE_USER_MISMATCH":
                BrokerGatewaySession.objects.filter(pk=session.pk).update(
                    encrypted_kite_access_token="", zerodha_token_expires_at=None, updated_at=timezone.now()
                )
                logger.warning("zerodha_login stage=token_push_refused session_id=%s reason=%s", session.pk, exc.code)
                return _login_redirect("error", session_id=session.pk, reason=exc.code, fallback_status=409)
            logger.warning("zerodha_login stage=token_push_failed session_id=%s error_code=%s", session.pk, exc.code)
        except (GatewayError, ZerodhaLoginError) as exc:
            logger.warning(
                "zerodha_login stage=token_push_failed session_id=%s error_code=%s",
                session.pk, getattr(exc, "code", type(exc).__name__),
            )
    return _login_redirect("ok", session_id=session.pk)


def _required_idempotency_key(request):
    key = str(request.headers.get("Idempotency-Key") or "").strip()
    if not key:
        return None, _error(400, "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key header is required")
    if len(key) > 128:
        return None, _error(400, "IDEMPOTENCY_KEY_INVALID", "Idempotency-Key cannot exceed 128 characters")
    return key, None


def _amount(value, field, *, allow_negative=False):
    if value is None or value == "" or isinstance(value, bool):
        raise ValueError(f"{field} is required")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be a number") from None
    if not amount.is_finite() or amount == 0 or (amount < 0 and not allow_negative) or abs(amount) >= Decimal("1e17"):
        raise ValueError(f"{field} must be a {'non-zero' if allow_negative else 'positive'} amount in INR")
    return amount.quantize(Decimal("0.01"))


@_zerodha_view
def finflock(request, session, action):
    """Proxies to the session's FinFlock Broker: account (GET), reset and capital (POST, Idempotency-Key), and the
    money needed by the session's option strategies (GET, margin plan M4)."""
    if action == "account":
        invalid = method_guard(request, "GET")
        if invalid:
            return invalid
        return response(GatewayClient(session).finflock_account())
    if action == "money-needed":
        invalid = method_guard(request, "GET")
        if invalid:
            return invalid
        from apps.strategies import capital
        try:
            return response(capital.account_capital(session, client=capital.client_for(session)))
        except capital.CapitalUnavailable as exc:
            return _error(503, "BROKER_SESSION_UNAVAILABLE", str(exc))
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    key, missing = _required_idempotency_key(request)
    if missing:
        return missing
    if session.mode != session.Mode.PAPER:
        raise ValueError("The FinFlock virtual account can only be changed on paper sessions")
    payload = _payload(request)
    client = GatewayClient(session)
    if action == "reset":
        capital = _amount(payload.get("initial_capital", session.initial_capital), "initial_capital")
        result = client.finflock_reset({"initial_capital": str(capital)}, f"finflock-reset:{key}")
        BrokerGatewaySession.objects.filter(pk=session.pk).update(initial_capital=capital, updated_at=timezone.now())
        return response(result)
    amount = _amount(payload.get("amount"), "amount", allow_negative=True)
    return response(client.finflock_capital({"amount": str(amount)}, f"finflock-capital:{key}"))
