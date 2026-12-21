"""Safe, credential-free diagnostics and readiness for the FinFlock Broker container."""

import os
import re
import socket

from django.conf import settings
from django.db import DatabaseError

from broker.finflock.market_calendar import configured_holidays

from .models import GatewayEvent, GatewayHealthSnapshot, GatewaySession

REQUIRED_INTERNAL_PORTS = (8001, 8080)
KNOWN_BROKER_STATES = {"CONNECTING", "CONNECTED", "DISCONNECTED", "WAITING_FOR_LOGIN"}
SENSITIVE_ENVIRONMENT_NAME = re.compile(r"(?:PASSWORD|PASSWD|TOKEN|SECRET|CREDENTIAL|AUTH|COOKIE|SESSION|KEY)", re.I)
SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b(?:password|passwd|pwd|token|secret|credential|authorization|access_token|api_key)\b\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)")
BEARER_VALUE = re.compile(r"(?i)\b(?:bearer|token)\s+[^\s,;]+")


def port_is_listening(port, timeout=0.1):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            return connection.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def sanitize_broker_error(value):
    if value in (None, ""):
        return None
    text = " ".join(str(value).split())
    for name, secret in os.environ.items():
        if SENSITIVE_ENVIRONMENT_NAME.search(name) and secret and len(secret) >= 4:
            text = text.replace(secret, "[REDACTED]")
    text = BEARER_VALUE.sub("[REDACTED]", text)
    text = SENSITIVE_ASSIGNMENT.sub("[REDACTED]", text)
    return text[:500] or None


def _latest_broker_error():
    try:
        event = GatewayEvent.objects.filter(event_type__in=("session.disconnected", "market.error")).order_by("-id").first()
        snapshot = GatewayHealthSnapshot.objects.filter(connected=False).order_by("-id").first()
    except DatabaseError:
        return None
    candidates = []
    if event and (event.payload.get("error") or event.payload.get("error_message")):
        candidates.append((event.created_at, event.event_type, event.payload.get("error") or event.payload.get("error_message")))
    if snapshot and snapshot.details.get("error"):
        candidates.append((snapshot.created_at, "broker.health", snapshot.details["error"]))
    if not candidates:
        return None
    occurred_at, source, message = max(candidates, key=lambda item: item[0])
    message = sanitize_broker_error(message)
    return {"source": source, "message": message, "occurred_at": occurred_at.isoformat()} if message else None


def _broker_state():
    try:
        session = GatewaySession.objects.filter(pk=1).only("state", "reconciled").first()
    except DatabaseError:
        return "UNKNOWN", False, False
    if not session:
        return "DISCONNECTED", False, True
    state = str(session.state or "").upper()
    return (state if state in KNOWN_BROKER_STATES else "UNKNOWN"), bool(session.reconciled), True


def collect_gateway_diagnostics():
    from .kite_token import credential_status
    state, reconciled, database_available = _broker_state()
    try:
        login = credential_status() if database_available else {"present": False, "valid": False}
    except DatabaseError:
        login = {"present": False, "valid": False}
    return {
        "internal_ports": {str(port): port_is_listening(port) for port in REQUIRED_INTERNAL_PORTS},
        "broker_connection_state": state,
        "broker_reconciled": reconciled,
        "database_available": database_available,
        "kite_login": {"present": login.get("present", False), "valid": login.get("valid", False),
                       "expires_at": login.get("expires_at")},
        "mode": settings.FINFLOCK_MODE,
        "holidays": sorted(d.isoformat() for d in configured_holidays()),
        "latest_broker_error": _latest_broker_error() if database_available else None,
    }


def readiness_state(diagnostics, adapter):
    if not diagnostics["database_available"]:
        return False, "database_unavailable", {}
    if settings.GATEWAY_READINESS_PORT_CHECKS:
        unavailable = [port for port in map(str, REQUIRED_INTERNAL_PORTS) if not diagnostics["internal_ports"].get(port)]
        if unavailable:
            return False, "internal_services_unavailable", {"unavailable_ports": unavailable}
    if adapter != "mock" and not diagnostics["kite_login"]["valid"]:
        return False, "waiting_for_login", {}
    if diagnostics["broker_connection_state"] != "CONNECTED":
        return False, "broker_connecting", {}
    if not diagnostics["broker_reconciled"]:
        return False, "broker_reconciling", {}
    return True, "ready", {}
