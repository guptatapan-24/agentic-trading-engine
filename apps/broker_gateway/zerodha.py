"""Zerodha (Kite Connect) daily login for FinFlock Broker sessions (zerodha.md section 4).

The Backend owns the Kite login: it builds the login URL with a signed `state`, takes the browser redirect from Kite,
exchanges the one-time `request_token` for an access token with the API secret (which never leaves this process),
stores the token Fernet-encrypted and pushes it to the session's FinFlock Broker child.

Nothing in this module logs or returns the access token, the request token or the API secret.
"""
import base64
import hashlib
import hmac
import logging
import time
from datetime import datetime, time as dt_time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .client import GatewayClient, GatewayError
from .crypto import decrypt_secret, encrypt_secret


logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
STATE_VERSION = "z1"
DEFAULT_STATE_TTL_SECONDS = 600


class ZerodhaLoginError(RuntimeError):
    """A login step failed. `code` is safe to show; the message never carries a token or secret."""

    def __init__(self, message, *, code="ZERODHA_LOGIN_FAILED", http_status=400):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class ZerodhaNotConfigured(ZerodhaLoginError):
    def __init__(self, missing):
        super().__init__(
            f"Zerodha login is not configured: {', '.join(missing)} missing",
            code="KITE_NOT_CONFIGURED",
            http_status=503,
        )
        self.missing = list(missing)


def _require_kite(*names):
    missing = [name for name in names if not str(getattr(settings, name, "") or "").strip()]
    if missing:
        raise ZerodhaNotConfigured(missing)


# --- signed login state -------------------------------------------------------------------------------------------

def _state_signature(session_id, expires_at):
    message = f"zerodha-login:{STATE_VERSION}:{session_id}:{int(expires_at)}".encode("utf-8")
    key = str(settings.SECRET_KEY).encode("utf-8")
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def issue_login_state(session_id, *, now=None, ttl_seconds=None):
    """`z1.<session uuid hex>.<expiry epoch>.<HMAC-SHA256 over both, keyed with SECRET_KEY>`."""
    ttl = int(ttl_seconds or getattr(settings, "ZERODHA_LOGIN_STATE_TTL_SECONDS", DEFAULT_STATE_TTL_SECONDS))
    expires_at = int(now if now is not None else time.time()) + max(30, ttl)
    session_hex = _session_hex(session_id)
    return f"{STATE_VERSION}.{session_hex}.{expires_at}.{_state_signature(session_hex, expires_at)}", expires_at


def _session_hex(session_id):
    import uuid

    return uuid.UUID(str(session_id)).hex


def validate_login_state(state, *, now=None):
    """Return the session uuid the state was issued for. Raises ZerodhaLoginError if forged, malformed or expired."""
    import uuid

    try:
        version, session_hex, raw_expiry, supplied = str(state or "").split(".", 3)
        expires_at = int(raw_expiry)
        session_id = uuid.UUID(hex=session_hex)
    except (TypeError, ValueError):
        raise ZerodhaLoginError("The login state is malformed", code="INVALID_STATE") from None
    if version != STATE_VERSION or session_id.hex != session_hex:
        raise ZerodhaLoginError("The login state is malformed", code="INVALID_STATE")
    if not hmac.compare_digest(str(supplied), _state_signature(session_hex, expires_at)):
        raise ZerodhaLoginError("The login state signature is invalid", code="INVALID_STATE")
    if expires_at < int(now if now is not None else time.time()):
        raise ZerodhaLoginError("The login link expired; start the Zerodha login again", code="STATE_EXPIRED")
    return session_id


def build_login_url(session, *, now=None):
    _require_kite("KITE_API_KEY")
    state, expires_at = issue_login_state(session.pk, now=now)
    query = urlencode({
        "v": "3",
        "api_key": settings.KITE_API_KEY,
        # Kite appends redirect_params, decoded, to the registered redirect URL.
        "redirect_params": urlencode({"state": state}),
    })
    base = str(getattr(settings, "KITE_LOGIN_URL", "") or "https://kite.zerodha.com/connect/login")
    return f"{base}?{query}", expires_at


# --- token exchange -----------------------------------------------------------------------------------------------

def next_token_expiry(now=None):
    """A Kite access token is valid until about 06:00 IST the next morning."""
    current = (now or timezone.now()).astimezone(IST)
    expiry = datetime.combine(current.date(), dt_time(6, 0), tzinfo=IST)
    if current >= expiry:
        expiry += timedelta(days=1)
    return expiry


def exchange_request_token(request_token, *, http=None):
    """POST /session/token. Returns {"user_id", "access_token"}; raises ZerodhaLoginError on any failure."""
    _require_kite("KITE_API_KEY", "KITE_API_SECRET")
    request_token = str(request_token or "").strip()
    if not request_token:
        raise ZerodhaLoginError("Kite did not return a request token", code="REQUEST_TOKEN_MISSING")
    api_key = settings.KITE_API_KEY
    checksum = hashlib.sha256(f"{api_key}{request_token}{settings.KITE_API_SECRET}".encode("utf-8")).hexdigest()
    root = str(getattr(settings, "KITE_API_ROOT", "") or "https://api.kite.trade").rstrip("/")
    try:
        response = (http or requests).post(
            f"{root}/session/token",
            data={"api_key": api_key, "request_token": request_token, "checksum": checksum},
            headers={"X-Kite-Version": "3"},
            timeout=float(getattr(settings, "KITE_HTTP_TIMEOUT_SECONDS", 10)),
        )
    except requests.RequestException as exc:
        logger.warning("zerodha_login stage=token_exchange_unreachable error_type=%s", type(exc).__name__)
        raise ZerodhaLoginError("Kite could not be reached", code="KITE_UNAVAILABLE", http_status=503) from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    data = body.get("data") if isinstance(body, dict) else None
    if response.status_code != 200 or not isinstance(body, dict) or body.get("status") != "success" or not isinstance(data, dict):
        error_type = str(body.get("error_type") or "") if isinstance(body, dict) else ""
        logger.warning(
            "zerodha_login stage=token_exchange_rejected http_status=%s error_type=%s",
            response.status_code, error_type or "-",
        )
        message = str(body.get("message") or "") if isinstance(body, dict) else ""
        raise ZerodhaLoginError(
            f"Kite rejected the login{': ' + message[:200] if message else ''}", code="KITE_TOKEN_EXCHANGE_FAILED"
        )
    access_token = str(data.get("access_token") or "")
    user_id = str(data.get("user_id") or "").strip()
    if not access_token or not user_id:
        raise ZerodhaLoginError("Kite returned an incomplete session", code="KITE_TOKEN_EXCHANGE_FAILED")
    return {"user_id": user_id[:64], "access_token": access_token}


def store_kite_token(session_id, *, user_id, access_token, now=None):
    from .models import BrokerGatewaySession

    expires_at = next_token_expiry(now)
    with transaction.atomic():
        session = BrokerGatewaySession.objects.select_for_update().get(pk=session_id)
        session.encrypted_kite_access_token = encrypt_secret(access_token)
        session.zerodha_user_id = user_id
        session.zerodha_token_expires_at = expires_at
        session.save(update_fields=[
            "encrypted_kite_access_token", "zerodha_user_id", "zerodha_token_expires_at", "updated_at",
        ])
    return session


def push_kite_token(session, *, client=None):
    """Send the stored token to the session's child. Returns the child's answer; raises GatewayError on failure."""
    if not session.has_valid_kite_token():
        raise ZerodhaLoginError("The session has no valid Kite token", code="ZERODHA_LOGIN_REQUIRED")
    access_token = decrypt_secret(session.encrypted_kite_access_token)
    client = client or GatewayClient(session)
    payload = {
        "api_key": settings.KITE_API_KEY,
        "access_token": access_token,
        "user_id": session.zerodha_user_id,
        "expires_at": session.zerodha_token_expires_at.isoformat(),
    }
    # Keyed on the ciphertext, so a re-push of the same token is idempotent at the child and a new login is not.
    key = "kite-token:" + hashlib.sha256(session.encrypted_kite_access_token.encode("ascii")).hexdigest()[:32]
    result = client.push_kite_token(payload, key)
    logger.info(
        "zerodha_login stage=token_pushed session_id=%s connected=%s",
        session.pk, bool((result or {}).get("connected")),
    )
    return result or {}


def try_push_kite_token(session, *, client=None):
    """Best effort: True when the child accepted the token. Failures are logged without any secret."""
    try:
        push_kite_token(session, client=client)
        return True
    except (GatewayError, ZerodhaLoginError) as exc:
        logger.warning(
            "zerodha_login stage=token_push_failed session_id=%s error_code=%s",
            session.pk, getattr(exc, "code", type(exc).__name__),
        )
        return False


def child_waiting_for_login(session, state=None):
    """True when the child reports it has no usable Kite token (readyz.details.status == waiting_for_login)."""
    def _says_waiting(value):
        if not isinstance(value, dict):
            return False
        details = value.get("details") if isinstance(value.get("details"), dict) else {}
        candidates = (value.get("status"), value.get("login_status"), value.get("kite_status"), details.get("status"))
        return any(str(item or "").strip().lower() == "waiting_for_login" for item in candidates)

    if _says_waiting(state):
        return True
    base = str(session.internal_base_url or "")
    if not base:
        return False
    root = base[: -len("/api/v1")] if base.rstrip("/").endswith("/api/v1") else base
    try:
        response = requests.get(
            f"{root.rstrip('/')}/readyz",
            timeout=float(getattr(settings, "BROKER_SESSION_HEALTH_TIMEOUT_SECONDS", 5)),
        )
        body = response.json()
    except (requests.RequestException, ValueError):
        return False
    return _says_waiting(body) or (isinstance(body, dict) and _says_waiting(body.get("data")))
