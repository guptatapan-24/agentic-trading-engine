import logging
import re
import secrets
import time
from datetime import datetime, timedelta

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import BrokerAccount
from apps.execution.modes import normalize_gateway_mode
from apps.portfolios.models import TradingPortfolio

from .client import GatewayClient, GatewayError
from .configuration import (
    configured_finflock_broker_image,
    configured_gateway_image,
    require_managed_broker_deployment,
)
from .crypto import decrypt_secret, encrypt_secret
from .models import (
    BrokerGatewaySession,
    BrokerGatewaySessionSecret,
    BrokerSessionAccount,
)
from .qch import QCHBrokerClient, QCHError
from .vnc import normalize_vnc_password


logger = logging.getLogger(__name__)

CONTAINER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
RUNNING_CONTAINER_STATES = {"RUNNING", "STARTED", "UP", "HEALTHY"}
EXITED_CONTAINER_STATES = {"EXITED", "DEAD", "FAILED", "STOPPED", "REMOVED"}


def container_name_for(session_id, broker="IBKR"):
    if str(broker or "").upper() == BrokerGatewaySession.Broker.ZERODHA:
        prefix = str(getattr(settings, "FINFLOCK_BROKER_CONTAINER_PREFIX", "") or "zerodha-finflock-broker").strip()
        name = f"{prefix}-{str(session_id).replace('-', '')}"
        if not CONTAINER_NAME_RE.fullmatch(name):
            raise ValueError("FINFLOCK_BROKER_CONTAINER_PREFIX produces an invalid container name")
        return name
    return f"trading-engine-ibkr-{str(session_id).replace('-', '')}"


def default_account_alias(account_id, gateway_session=None):
    """Alias for a newly seen account: "IBKR <id>", or for Zerodha sessions "FinFlock Paper <id>" / "Zerodha <id>"."""
    account_id = account_id or "UNKNOWN"
    if gateway_session is not None and gateway_session.broker == BrokerGatewaySession.Broker.ZERODHA:
        if gateway_session.mode == BrokerGatewaySession.Mode.PAPER:
            return f"FinFlock Paper {account_id}"[:128]
        return f"Zerodha {account_id}"[:128]
    return f"IBKR {account_id}"[:128]


def default_initial_capital():
    from decimal import Decimal

    return Decimal(str(getattr(settings, "FINFLOCK_DEFAULT_INITIAL_CAPITAL_INR", "") or "1000000"))


def temporary_secret_expiry():
    return timezone.now() + timedelta(seconds=int(settings.BROKER_CREDENTIAL_TTL_SECONDS))


def gateway_database_environment(session):
    if not settings.IB_GATEWAY_POSTGRES_HOST:
        return {}
    return {
        "POSTGRES_HOST": settings.IB_GATEWAY_POSTGRES_HOST,
        "POSTGRES_PORT": settings.IB_GATEWAY_POSTGRES_PORT,
        # One database per session; see IB_GATEWAY_POSTGRES_HOST in settings.
        "POSTGRES_DB": f"{settings.IB_GATEWAY_POSTGRES_DB}_{session.pk.hex}",
        "POSTGRES_USER": settings.IB_GATEWAY_POSTGRES_USER,
        "POSTGRES_PASSWORD": settings.IB_GATEWAY_POSTGRES_PASSWORD,
    }


def gateway_environment(session, username, password, gateway_token, novnc_password):
    return {
        **gateway_database_environment(session),
        # This secret exists only in the QCH create request and the child
        # process environment. It is intentionally not stored on the session.
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(64),
        "IB_USERNAME": username,
        "IB_PASSWORD": password,
        "IBC_TRADING_MODE": session.mode,
        # LIVE on a paper login with real-time subscriptions: requesting
        # delayed still yields real-time ticks there, which the tick-type
        # checks on both sides would refuse.
        "IBKR_MARKET_DATA_TYPE": session.market_data_type,
        "GATEWAY_SERVICE_TOKEN": gateway_token,
        "NOVNC_PASSWORD": normalize_vnc_password(novnc_password),
        # Managed sessions are exactly the ones a human logs into through the
        # browser: the Backend proxies the child's noVNC at
        # /api/v1/broker-sessions/<uuid>/novnc/ and a LIVE session parks in
        # WAITING_FOR_2FA until someone completes the dialog there. The child
        # entrypoint defaults this to false so unattended stacks skip the
        # ~64MB x11vnc + websockify pair, which would leave that proxy with
        # nothing to reach, so managed children must opt in explicitly.
        "GATEWAY_REMOTE_DESKTOP_ENABLED": "true",
        "BROKER_ADAPTER": "ib_async",
        "PORT": "8080",
        "GATEWAY_CONTRACT_SEARCH_MAX_RESULTS": str(settings.GATEWAY_CONTRACT_SEARCH_MAX_RESULTS),
        "GATEWAY_IBKR_REQUEST_TIMEOUT_SEARCH_CONTRACTS_SECONDS": str(
            settings.GATEWAY_IBKR_REQUEST_TIMEOUT_SEARCH_CONTRACTS_SECONDS
        ),
        "GATEWAY_IBKR_REQUEST_TIMEOUT_QUALIFY_SECONDS": str(
            settings.GATEWAY_IBKR_REQUEST_TIMEOUT_QUALIFY_SECONDS
        ),
    }


_LOOPBACK_HOSTS = {"", "localhost", "127.0.0.1", "::1"}


class FinflockDatabaseUnavailable(ValueError):
    """A managed FinFlock Broker child would have no durable database for its paper account."""


def _platform_postgres():
    """The platform's own PostgreSQL server, when the Backend runs on one a sub-container can reach."""
    database = settings.DATABASES.get("default") or {}
    if database.get("ENGINE") != "django.db.backends.postgresql":
        return None
    host = str(database.get("HOST") or "").strip()
    if host in _LOOPBACK_HOSTS or host.startswith("/"):
        return None
    return {"host": host, "port": str(database.get("PORT") or "5432"), "user": str(database.get("USER") or ""),
            "password": str(database.get("PASSWORD") or ""), "name": str(database.get("NAME") or "")}


def finflock_table_prefix(session):
    """The name prefix of every table of this session's paper account: from the session id only, so every
    recreation of the same session finds the same account (gateway/finflock_broker/config/table_prefix.py)."""
    return f"ffb_{session.pk.hex[:12]}_"


def finflock_database_environment(session):
    """Where a FinFlock Broker child keeps its paper account: a PostgreSQL database that outlives the container.

    QCH deletes sub-containers when the app is redeployed. A child that kept its account in SQLite inside the
    container came back as a fresh account with order numbers restarting at 1 (11 Dec 2026, errorfixx.md F1),
    so a managed child always gets a database. The platform refuses CREATE DATABASE and CREATE SCHEMA
    (`qfs_guard.no_new_schema`, errorfixx.md F13), so the child uses the database it is given: the Backend's own
    (or FINFLOCK_BROKER_POSTGRES_* when set), with its tables named by a per-session prefix. They are not
    Backend models, so the Backend's `manage.py flush` never touches them. Without the platform on PostgreSQL
    (local runs, tests) the child keeps SQLite, which docker-compose puts on a volume.
    """
    platform = _platform_postgres()
    if settings.FINFLOCK_BROKER_POSTGRES_HOST:
        server = {"host": settings.FINFLOCK_BROKER_POSTGRES_HOST, "port": settings.FINFLOCK_BROKER_POSTGRES_PORT,
                  "user": settings.FINFLOCK_BROKER_POSTGRES_USER,
                  "password": settings.FINFLOCK_BROKER_POSTGRES_PASSWORD,
                  "name": settings.FINFLOCK_BROKER_POSTGRES_DB}
    else:
        server = platform
        if server is None:
            database = settings.DATABASES.get("default") or {}
            if database.get("ENGINE") == "django.db.backends.postgresql":
                raise FinflockDatabaseUnavailable(
                    "The Zerodha paper broker needs a PostgreSQL server its container can reach, so the paper "
                    "account survives a redeploy. The platform database is on a local address; set "
                    "FINFLOCK_BROKER_POSTGRES_HOST/DB/USER/PASSWORD."
                )
            return {}
    if not server["user"] or not server["password"] or not server["name"]:
        raise FinflockDatabaseUnavailable(
            "FINFLOCK_BROKER_POSTGRES_DB, FINFLOCK_BROKER_POSTGRES_USER and FINFLOCK_BROKER_POSTGRES_PASSWORD "
            "must be set with FINFLOCK_BROKER_POSTGRES_HOST."
        )
    return {
        # FINFLOCK_POSTGRES_*, not POSTGRES_*: the platform injects its own POSTGRES_* into every sub-container,
        # and the child must never read those (the IB Gateway child's same-named tables live there unprefixed).
        "FINFLOCK_POSTGRES_HOST": server["host"],
        "FINFLOCK_POSTGRES_PORT": server["port"],
        "FINFLOCK_POSTGRES_DB": server["name"],
        "FINFLOCK_POSTGRES_USER": server["user"],
        "FINFLOCK_POSTGRES_PASSWORD": server["password"],
        "FINFLOCK_POSTGRES_TABLE_PREFIX": finflock_table_prefix(session),
    }


def finflock_environment(session, gateway_token):
    """Environment of a FinFlock Broker child. KITE_API_SECRET is never sent: the Backend exchanges the token."""
    capital = session.initial_capital if session.initial_capital is not None else default_initial_capital()
    from config import nse_holidays
    holidays = nse_holidays.as_env()
    return {
        **finflock_database_environment(session),
        # Ephemeral, like the IBKR children: only in the QCH create request and the child process.
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(64),
        "GATEWAY_SERVICE_TOKEN": gateway_token,
        "BROKER_ADAPTER": "finflock",
        "FINFLOCK_MODE": session.mode,
        "FINFLOCK_INITIAL_CAPITAL": str(capital),
        "KITE_API_KEY": str(getattr(settings, "KITE_API_KEY", "") or ""),
        "NSE_TRADING_HOLIDAYS": holidays,
        "PORT": "8080",
    }


def _container_state(container):
    return {"id": container.id, "name": container.name, "status": container.status}


def _child_answers_healthz(session):
    """Ask the child directly whether it is alive.

    QCH's listing is the only thing that can assert a child is absent, and it
    has been observed both returning HTTP 404 and returning HTTP 200 with an
    empty list while a child was running. Docker DNS resolves the child by
    container name without going through QCH at all, so the child's own
    /healthz is an independent second opinion on the one question the listing
    is being trusted to answer.
    """
    try:
        response = requests.get(
            f"http://{session.child_container_name}:8080/healthz",
            timeout=float(settings.BROKER_SESSION_HEALTH_TIMEOUT_SECONDS),
        )
        response.raise_for_status()
    except requests.RequestException:
        return False
    return True


def _log_child_diagnostics(session, client):
    """Explain a child that is up but not connected, from its own diagnostics.

    `health()` reports only connected/reconciled, so a child whose IB Gateway
    process never started, or whose TWS API port never opened, is
    indistinguishable from one legitimately waiting at the login dialog --
    both sit in WAITING_FOR_LOGIN forever. The child's diagnostics separate
    them and are sanitized by contract: process, port and broker state only,
    never configuration or secret values.
    """
    try:
        data = client.diagnostics() or {}
    except Exception as exc:
        logger.warning(
            "broker_gateway stage=child_diagnostics_unavailable session_id=%s error=%s",
            session.pk, exc.__class__.__name__,
        )
        return
    latest = data.get("latest_broker_error")
    logger.info(
        "broker_gateway stage=child_diagnostics session_id=%s ib_gateway_running=%s "
        "tws_port=%s tws_port_listening=%s broker_state=%s internal_ports=%s last_broker_error=%s",
        session.pk,
        data.get("ib_gateway_process_running"),
        data.get("expected_tws_api_port"),
        data.get("tws_api_port_listening"),
        data.get("broker_connection_state"),
        data.get("internal_ports"),
        (latest or {}).get("message", "-") if isinstance(latest, dict) else "-",
    )


def _safe_provision_error(exc):
    if isinstance(exc, QCHError):
        return str(exc)[:4000]
    if isinstance(exc, ValueError):
        return str(exc)[:4000]
    return "Broker session provisioning failed"


def record_provision_failure(session_id, exc, *, final):
    """Record a provisioning failure without ever copying request secrets."""
    with transaction.atomic():
        session = BrokerGatewaySession.objects.select_for_update().get(pk=session_id)
        if session.status not in {session.Status.STOPPING, session.Status.DELETED}:
            retryable = isinstance(exc, QCHError) and exc.retryable and not final
            if retryable:
                session.status = session.Status.STARTING if session.provisioned_at else session.Status.CREATING
            else:
                session.status = session.Status.LOGIN_FAILED if isinstance(exc, ValueError) else session.Status.ERROR
            session.commands_enabled = False
            session.last_error = _safe_provision_error(exc)
            session.last_checked_at = timezone.now()
            session.lifecycle_version += 1
            session.save(update_fields=[
                "status", "commands_enabled", "last_error", "last_checked_at", "lifecycle_version", "updated_at"
            ])
    if final or not (isinstance(exc, QCHError) and exc.retryable):
        BrokerGatewaySessionSecret.objects.filter(session_id=session_id).delete()
    return session.status


def _adopt_container(session_id, container):
    with transaction.atomic():
        session = BrokerGatewaySession.objects.select_for_update().get(pk=session_id)
        if session.status in {session.Status.STOPPING, session.Status.DELETED}:
            return session
        if container.name != session.child_container_name:
            logger.error(
                "broker_gateway stage=qch_adopt_name_mismatch session_id=%s expected=%s returned=%s",
                session.pk, session.child_container_name, container.name,
            )
            raise QCHError(
                f"QCH returned a child container named {container.name!r} "
                f"but {session.child_container_name!r} was requested"
            )
        session.child_container_id = container.id or session.child_container_id or container.name
        session.internal_base_url = f"http://{session.child_container_name}:8080/api/v1"
        session.last_qch_state = _container_state(container)
        session.status = session.Status.STARTING
        session.last_error = ""
        session.provisioned_at = session.provisioned_at or timezone.now()
        session.lifecycle_version += 1
        session.save(update_fields=[
            "child_container_id", "internal_base_url", "last_qch_state", "status", "last_error",
            "provisioned_at", "lifecycle_version", "updated_at",
        ])
        return session


def synchronize_accounts(session, client, account_rows=None, summary_rows=None):
    account_rows = client.accounts() if account_rows is None else account_rows
    summary_rows = client.account_summary() if summary_rows is None else summary_rows
    summaries = {}
    for row in summary_rows or []:
        account_id = str(row.get("account") or row.get("account_id") or "")
        if account_id and row.get("tag"):
            summaries.setdefault(account_id, {})[str(row["tag"])] = row
    seen = set()
    with transaction.atomic():
        BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
        for row in account_rows or []:
            account_id = str(row if isinstance(row, str) else row.get("account_id") or row.get("account") or "").strip()
            if not account_id:
                continue
            seen.add(account_id)
            alias = "" if isinstance(row, str) else str(row.get("alias") or "")[:128]
            account, _ = BrokerAccount.objects.get_or_create(
                account_id=account_id, defaults={"alias": alias or default_account_alias(account_id, session)}
            )
            if alias and account.alias != alias:
                account.alias = alias
                account.save(update_fields=["alias", "updated_at"])
            BrokerSessionAccount.objects.update_or_create(
                session=session,
                broker_account=account,
                defaults={"broker_alias": alias, "available": True},
            )
            if not TradingPortfolio.objects.filter(account=account, gateway_session=session).exists():
                TradingPortfolio.objects.create(
                    account=account, gateway_session=session, name=f"{session.display_name} · {account_id}"[:128]
                )
        BrokerSessionAccount.objects.filter(session=session).exclude(
            broker_account__account_id__in=seen
        ).update(available=False)
    # Reuse the broker projection logic without ever exposing a global route.
    from .sync import sync_account_summary
    sync_account_summary(summary_rows or [], gateway_session=session)
    return len(seen)


def synchronize_local_paper_gateway():
    """Bind and synchronize the static Docker paper Gateway without QCH."""
    base_url=str(getattr(settings,"LOCAL_PAPER_GATEWAY_URL","") or "").strip()
    token=str(getattr(settings,"LOCAL_PAPER_GATEWAY_SERVICE_TOKEN","") or "").strip()
    configured_novnc_password=getattr(
        settings, "LOCAL_PAPER_GATEWAY_NOVNC_PASSWORD", ""
    )
    child_name=str(getattr(
        settings,"LOCAL_PAPER_GATEWAY_CONTAINER_NAME","paper-ibkr-gateway"
    ) or "").strip()
    if not base_url or not token:
        return None
    novnc_password=normalize_vnc_password(configured_novnc_password)
    if settings.ALLOW_LIVE_TRADING:
        raise ValueError("The local paper Gateway requires ALLOW_LIVE_TRADING=false")
    if not CONTAINER_NAME_RE.fullmatch(child_name):
        raise ValueError("LOCAL_PAPER_GATEWAY_CONTAINER_NAME is invalid")
    if child_name not in base_url:
        raise ValueError("LOCAL_PAPER_GATEWAY_URL must use the configured container name")
    session=BrokerGatewaySession.objects.filter(child_container_name=child_name).first()
    if session is None:
        session=BrokerGatewaySession.objects.create(
            display_name="Local paper IBKR Gateway",
            username_hint="local-paper",
            mode=BrokerGatewaySession.Mode.PAPER,
            status=BrokerGatewaySession.Status.STARTING,
            child_container_id=child_name,
            child_container_name=child_name,
            internal_base_url=base_url,
            encrypted_gateway_token=encrypt_secret(token),
            encrypted_novnc_password=encrypt_secret(novnc_password),
            commands_enabled=False,
            provisioned_at=timezone.now(),
        )
    else:
        if session.mode != BrokerGatewaySession.Mode.PAPER:
            raise ValueError("The static local Gateway session must remain paper-only")
        encrypted_token=session.encrypted_gateway_token
        try:
            token_changed=decrypt_secret(encrypted_token)!=token
        except Exception:
            token_changed=True
        try:
            stored_novnc_password=decrypt_secret(session.encrypted_novnc_password)
            normalized_stored_novnc_password=normalize_vnc_password(
                stored_novnc_password
            )
            novnc_password_changed=(
                normalized_stored_novnc_password != novnc_password
                or stored_novnc_password != normalized_stored_novnc_password
            )
        except Exception:
            novnc_password_changed=True
        updates={
            "display_name":"Local paper IBKR Gateway",
            "child_container_id":child_name,
            "internal_base_url":base_url,
            "deleted_at":None,
        }
        if token_changed:
            updates["encrypted_gateway_token"]=encrypt_secret(token)
        if novnc_password_changed:
            updates["encrypted_novnc_password"]=encrypt_secret(novnc_password)
        BrokerGatewaySession.objects.filter(pk=session.pk).update(**updates)
        session=BrokerGatewaySession.objects.get(pk=session.pk)
    try:
        client=GatewayClient(session)
        state=client.health() or {}
        reported_mode=normalize_gateway_mode(state.get("mode"))
        if reported_mode != BrokerGatewaySession.Mode.PAPER:
            raise ValueError("The local Gateway did not report paper mode")
        connected=bool(state.get("connected"))
        if connected:
            synchronize_accounts(session,client)
            from .sync import sync_events
            sync_events(
                client,
                gateway_session=session,
                connection_generation=state.get("connection_generation"),
            )
        with transaction.atomic():
            locked=BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
            locked.mark_checked(
                status=(
                    locked.Status.CONNECTED if connected
                    else locked.Status.WAITING_FOR_LOGIN
                ),
                gateway_state=state,
                qch_state={"name":child_name,"status":"STATIC_DOCKER_COMPOSE"},
            )
            locked.commands_enabled=connected
            if connected:
                locked.connected_at=locked.connected_at or timezone.now()
            locked.lifecycle_version+=1
            fields=[
                "status","last_gateway_state","last_qch_state","last_error",
                "last_checked_at","commands_enabled","lifecycle_version","updated_at",
            ]
            if connected:
                fields.append("connected_at")
            locked.save(update_fields=fields)
        return BrokerGatewaySession.objects.get(pk=session.pk)
    except Exception as exc:
        with transaction.atomic():
            locked=BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
            locked.mark_checked(
                status=locked.Status.DISCONNECTED,
                qch_state={"name":child_name,"status":"STATIC_DOCKER_COMPOSE"},
                error=str(exc),
            )
            locked.commands_enabled=False
            locked.save(update_fields=[
                "status","last_qch_state","last_error","last_checked_at",
                "commands_enabled","updated_at",
            ])
        if isinstance(exc,(GatewayError,ValueError)):
            raise
        raise GatewayError("Local paper Gateway synchronization failed") from exc


def synchronize_local_finflock_broker():
    """Bind and synchronize the static docker-compose FinFlock Broker (paper only) without QCH.

    Mirrors synchronize_local_paper_gateway for Zerodha: one ZERODHA paper session whose child is the compose
    service at LOCAL_FINFLOCK_BROKER_URL. The Kite token is pushed again whenever the child waits for a login.
    """
    base_url = str(getattr(settings, "LOCAL_FINFLOCK_BROKER_URL", "") or "").strip()
    token = str(getattr(settings, "LOCAL_FINFLOCK_BROKER_SERVICE_TOKEN", "") or "").strip()
    child_name = str(getattr(settings, "LOCAL_FINFLOCK_BROKER_CONTAINER_NAME", "finflock-broker") or "").strip()
    if not base_url or not token:
        return None
    if settings.ALLOW_LIVE_TRADING:
        raise ValueError("The local FinFlock Broker requires ALLOW_LIVE_TRADING=false")
    if not CONTAINER_NAME_RE.fullmatch(child_name):
        raise ValueError("LOCAL_FINFLOCK_BROKER_CONTAINER_NAME is invalid")
    if child_name not in base_url:
        raise ValueError("LOCAL_FINFLOCK_BROKER_URL must use the configured container name")
    session = BrokerGatewaySession.objects.filter(child_container_name=child_name).first()
    if session is None:
        session = BrokerGatewaySession.objects.create(
            broker=BrokerGatewaySession.Broker.ZERODHA,
            display_name="Local FinFlock Broker (paper)",
            username_hint="zerodha",
            mode=BrokerGatewaySession.Mode.PAPER,
            status=BrokerGatewaySession.Status.STARTING,
            child_container_id=child_name,
            child_container_name=child_name,
            internal_base_url=base_url,
            encrypted_gateway_token=encrypt_secret(token),
            # Unused for Zerodha (no remote desktop); the column is required.
            encrypted_novnc_password=encrypt_secret(secrets.token_urlsafe(12)),
            initial_capital=default_initial_capital(),
            commands_enabled=False,
            provisioned_at=timezone.now(),
        )
    else:
        if session.mode != BrokerGatewaySession.Mode.PAPER or session.broker != BrokerGatewaySession.Broker.ZERODHA:
            raise ValueError("The static local FinFlock Broker session must remain a Zerodha paper session")
        try:
            token_changed = decrypt_secret(session.encrypted_gateway_token) != token
        except Exception:
            token_changed = True
        updates = {"child_container_id": child_name, "internal_base_url": base_url, "deleted_at": None}
        if token_changed:
            updates["encrypted_gateway_token"] = encrypt_secret(token)
        BrokerGatewaySession.objects.filter(pk=session.pk).update(**updates)
        session = BrokerGatewaySession.objects.get(pk=session.pk)
    qch_state = {"name": child_name, "status": "STATIC_DOCKER_COMPOSE"}
    try:
        client = GatewayClient(session)
        state = client.health() or {}
        if normalize_gateway_mode(state.get("mode")) != BrokerGatewaySession.Mode.PAPER:
            raise ValueError("The local FinFlock Broker did not report paper mode")
        connected = bool(state.get("connected"))
        status = BrokerGatewaySession.Status.CONNECTED
        if connected:
            synchronize_accounts(session, client)
            from .sync import sync_events
            sync_events(client, gateway_session=session, connection_generation=state.get("connection_generation"))
        else:
            status = zerodha_unconnected_status(session, state, client)
        with transaction.atomic():
            locked = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
            locked.mark_checked(status=status, gateway_state=_with_holiday_warning(session, state), qch_state=qch_state)
            locked.commands_enabled = connected
            if connected:
                locked.connected_at = locked.connected_at or timezone.now()
            locked.lifecycle_version += 1
            fields = [
                "status", "last_gateway_state", "last_qch_state", "last_error",
                "last_checked_at", "commands_enabled", "lifecycle_version", "updated_at",
            ]
            if connected:
                fields.append("connected_at")
            locked.save(update_fields=fields)
        return BrokerGatewaySession.objects.get(pk=session.pk)
    except Exception as exc:
        with transaction.atomic():
            locked = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
            locked.mark_checked(status=locked.Status.DISCONNECTED, qch_state=qch_state, error=str(exc))
            locked.commands_enabled = False
            locked.save(update_fields=[
                "status", "last_qch_state", "last_error", "last_checked_at", "commands_enabled", "updated_at",
            ])
        if isinstance(exc, (GatewayError, ValueError)):
            raise
        raise GatewayError("Local FinFlock Broker synchronization failed") from exc


def zerodha_unconnected_status(session, state, client):
    """Status of a Zerodha child that is up but not connected.

    No Kite token (or an expired one) means the user must log in: WAITING_FOR_LOGIN. A child that restarted and
    waits for a login while the Backend still holds a valid token gets the token again and is STARTING; a child
    that is not waiting for a login is DISCONNECTED (for example its ticker dropped).
    """
    from .zerodha import child_waiting_for_login, try_push_kite_token

    if not session.has_valid_kite_token():
        return BrokerGatewaySession.Status.WAITING_FOR_LOGIN
    if child_waiting_for_login(session, state):
        if try_push_kite_token(session, client=client):
            return BrokerGatewaySession.Status.STARTING
        return BrokerGatewaySession.Status.WAITING_FOR_LOGIN
    return BrokerGatewaySession.Status.DISCONNECTED


MISSING_CONTAINER_STATUS = "MISSING"


def _missing_child_state(session, *, recreate_requested_at=None):
    state = {"name": session.child_container_name, "status": MISSING_CONTAINER_STATUS}
    if recreate_requested_at:
        state["recreate_requested_at"] = recreate_requested_at
    return state


def _recreate_recently_requested(session, now):
    """True while an earlier recreation of this child is inside its cooldown.

    The marker lives in last_qch_state: provisioning replaces it with the new
    container's state on success, and record_provision_failure leaves it in
    place, so a child that cannot be recreated is retried once per cooldown
    rather than on every monitor tick.
    """
    state = session.last_qch_state or {}
    if state.get("status") != MISSING_CONTAINER_STATUS or not state.get("recreate_requested_at"):
        return False
    try:
        requested_at = datetime.fromisoformat(str(state["recreate_requested_at"]))
    except ValueError:
        return False
    cooldown = max(0, int(getattr(settings, "BROKER_SESSION_RECREATE_COOLDOWN_SECONDS", 300)))
    return now - requested_at < timedelta(seconds=cooldown)


def _handle_missing_child(session, *, recreate):
    """Record a child that QCH no longer lists and that does not answer /healthz.

    QCH removes an app's sub-containers when the app is redeployed or
    restarted, and nothing else brings them back. With `recreate` (the session
    monitor), a Zerodha child is provisioned again: it holds no login state and
    the Backend pushes the stored Kite token to the new child. An IBKR child
    cannot be: its credentials were single-use and are gone, so the session
    moves to LOGIN_FAILED and asks for them again. Without `recreate` the
    session goes to ERROR, as before. Either way last_qch_state says MISSING,
    so the UI stops showing the RUNNING state recorded before the child left.
    """
    now = timezone.now()
    container_name = session.child_container_name
    enqueue = False
    with transaction.atomic():
        locked = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
        if locked.status in {locked.Status.STOPPING, locked.Status.DELETED}:
            return locked
        auto_recreate = recreate and bool(getattr(settings, "BROKER_SESSION_AUTO_RECREATE", True))
        qch_state = _missing_child_state(locked)
        if auto_recreate and locked.broker == locked.Broker.ZERODHA:
            if _recreate_recently_requested(locked, now):
                # A recreation is already in flight or failed recently: keep its
                # marker, and keep STARTING/CREATING while it may still succeed.
                qch_state = dict(locked.last_qch_state)
                status = (
                    locked.status
                    if locked.status in {locked.Status.STARTING, locked.Status.CREATING}
                    else locked.Status.ERROR
                )
                error = (
                    f"QCH listed no child container named {container_name!r}; "
                    "recreating it was requested recently and has not succeeded yet"
                )
            else:
                qch_state = _missing_child_state(locked, recreate_requested_at=now.isoformat())
                status = locked.Status.STARTING if locked.provisioned_at else locked.Status.CREATING
                error = (
                    f"QCH listed no child container named {container_name!r}, "
                    "and it did not answer /healthz; recreating it"
                )
                enqueue = True
        elif auto_recreate and locked.broker == locked.Broker.IBKR:
            status = locked.Status.LOGIN_FAILED
            error = (
                f"QCH listed no child container named {container_name!r}, and it did not answer /healthz. "
                "IBKR credentials are not kept after login: re-enter credentials to start a new gateway"
            )
        else:
            status = locked.Status.ERROR
            error = (
                "QCH listed no child container named "
                f"{container_name!r}, and it did not answer /healthz"
            )
        locked.mark_checked(status=status, qch_state=qch_state, error=error)
        locked.commands_enabled = False
        locked.lifecycle_version += 1
        locked.save(update_fields=[
            "status", "commands_enabled", "last_qch_state", "last_error", "last_checked_at",
            "lifecycle_version", "updated_at",
        ])
        if enqueue:
            from .tasks import provision_broker_session

            session_id = str(locked.pk)
            transaction.on_commit(lambda: provision_broker_session.delay(session_id))
    if enqueue:
        logger.warning(
            "broker_gateway stage=qch_child_recreate_requested session_id=%s container=%s",
            session.pk, container_name,
        )
    return locked


def is_static_local_session(session):
    """The docker-compose children that run without QCH (never listed by it)."""
    names = set()
    local_paper = str(getattr(settings, "LOCAL_PAPER_GATEWAY_CONTAINER_NAME", "") or "")
    if local_paper:
        names.add(local_paper)
    local_finflock = str(getattr(settings, "LOCAL_FINFLOCK_BROKER_CONTAINER_NAME", "") or "")
    if local_finflock and str(getattr(settings, "LOCAL_FINFLOCK_BROKER_URL", "") or "").strip():
        names.add(local_finflock)
    return session.child_container_name in names


def recover_missing_child(session, *, qch_client=None):
    """Before a reconnect: make sure the child the command goes to still exists.

    Returns PRESENT when the child is listed, answers /healthz, or cannot be
    checked (static local children, a broker without a QCH deployment, or a
    failed listing: the reconnect then proceeds exactly as before). Returns the
    refreshed session's status otherwise: STARTING/CREATING when a Zerodha child
    is being recreated, LOGIN_FAILED when an IBKR child needs credentials again.
    """
    from .configuration import managed_broker_deployment_configuration

    if is_static_local_session(session):
        return "PRESENT", session
    if not managed_broker_deployment_configuration(session.broker)["available"]:
        return "PRESENT", session
    try:
        qch = qch_client or QCHBrokerClient()
        if qch.find_by_name(session.child_container_name) is not None:
            return "PRESENT", session
    except QCHError:
        return "PRESENT", session
    if _child_answers_healthz(session):
        return "PRESENT", session
    locked = _handle_missing_child(session, recreate=True)
    return locked.status, locked


def _with_holiday_warning(session, state):
    """O12: a Zerodha child keeps the NSE holiday list it was created with. Compare it with the terminal's list and
    store a warning (never a blocker, never an automatic recreate: that drops the Kite token) in the session state."""
    if session.broker != session.Broker.ZERODHA:
        return state
    from config import nse_holidays
    state = dict(state)
    warnings = [w for w in state.get("warnings", []) if w.get("code") != "BROKER_HOLIDAYS_OUT_OF_DATE"]
    reported = nse_holidays.parse(state.get("holidays"))
    if state.get("holidays") is None or reported != nse_holidays.configured():
        warnings.append({
            "code": "BROKER_HOLIDAYS_OUT_OF_DATE",
            "message": "This broker session's NSE holiday list differs from the terminal's"
                       + (" (the child does not report one)" if state.get("holidays") is None else "")
                       + ". Recreate this broker session outside market hours, then log in to Zerodha again",
        })
    if warnings:
        state["warnings"] = warnings
    return state


def inspect_gateway_session(session, *, qch_client=None, container=None, synchronize=True, recreate_missing=False):
    require_managed_broker_deployment(session.broker)
    qch = qch_client or QCHBrokerClient()
    if container is None:
        container = qch.find_by_name(session.child_container_name)
    if container is None:
        if _child_answers_healthz(session):
            # The listing and the running container disagree. The container
            # wins: it answered on its own port.
            logger.error(
                "broker_gateway stage=qch_listing_contradicted session_id=%s container=%s",
                session.pk, session.child_container_name,
            )
            raise QCHError(
                f"QCH listed no child container named {session.child_container_name!r}, "
                "but that container answered /healthz; refusing to act on the listing",
                retryable=True,
            )
        logger.error(
            "broker_gateway stage=qch_child_missing session_id=%s expected=%s healthz=unreachable",
            session.pk, session.child_container_name,
        )
        return _handle_missing_child(session, recreate=recreate_missing)
    if container.status in EXITED_CONTAINER_STATES:
        with transaction.atomic():
            locked = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
            locked.mark_checked(
                status=locked.Status.DISCONNECTED,
                qch_state=_container_state(container),
                error=f"QCH child container is {container.status.lower()} and does not auto-restart",
            )
            locked.commands_enabled = False
            locked.lifecycle_version += 1
            locked.save(update_fields=[
                "status", "commands_enabled", "last_qch_state", "last_error", "last_checked_at",
                "lifecycle_version", "updated_at",
            ])
            return locked
    try:
        public_health = requests.get(
            f"http://{session.child_container_name}:8080/healthz",
            timeout=float(settings.BROKER_SESSION_HEALTH_TIMEOUT_SECONDS),
        )
        public_health.raise_for_status()
    except requests.RequestException as exc:
        # The child exists in QCH but the Backend cannot reach it by container
        # name. That is almost always a shared-network problem
        # (QCH_SUBCONTAINER_NETWORK) rather than a slow start, and without this
        # line it is indistinguishable from an ordinary STARTING poll.
        logger.warning(
            "broker_gateway stage=child_health_unreachable session_id=%s host=%s error=%s detail=%s",
            session.pk, session.child_container_name, exc.__class__.__name__, exc,
        )
        with transaction.atomic():
            locked = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
            locked.mark_checked(status=locked.Status.STARTING, qch_state=_container_state(container))
            locked.commands_enabled = False
            locked.save(update_fields=[
                "status", "commands_enabled", "last_qch_state", "last_error", "last_checked_at", "updated_at"
            ])
            return locked
    try:
        client = GatewayClient(session)
        state = client.health() or {}
        try:
            reported_mode = normalize_gateway_mode(state.get("mode"))
        except ValueError:
            reported_mode = "<invalid>"
        if reported_mode != session.mode:
            with transaction.atomic():
                locked = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
                locked.mark_checked(
                    status=locked.Status.ERROR,
                    gateway_state=state,
                    qch_state=_container_state(container),
                    error=(
                        "Gateway health mode does not match its BrokerGatewaySession "
                        f"({reported_mode} != {session.mode})"
                    ),
                )
                locked.commands_enabled = False
                locked.lifecycle_version += 1
                locked.save(update_fields=[
                    "status", "commands_enabled", "last_gateway_state", "last_qch_state",
                    "last_error", "last_checked_at", "lifecycle_version", "updated_at",
                ])
                return locked
        connected = bool(state.get("connected"))
        if session.broker == session.Broker.ZERODHA:
            # No 2FA dialog and no noVNC for Zerodha: the login is the Kite redirect (zerodha.md section 4).
            status = session.Status.CONNECTED if connected else zerodha_unconnected_status(session, state, client)
        else:
            if not connected:
                _log_child_diagnostics(session, client)
            status = session.Status.CONNECTED if connected else (
                session.Status.WAITING_FOR_2FA if session.mode == session.Mode.LIVE else session.Status.WAITING_FOR_LOGIN
            )
        if synchronize and connected:
            synchronize_accounts(session, client)
            from .sync import sync_events
            sync_events(
                client,
                gateway_session=session,
                connection_generation=state.get("connection_generation"),
            )
        with transaction.atomic():
            locked = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
            locked.mark_checked(status=status, gateway_state=_with_holiday_warning(session, state),
                                qch_state=_container_state(container))
            locked.commands_enabled = connected
            if connected:
                locked.connected_at = locked.connected_at or timezone.now()
            locked.lifecycle_version += 1
            fields = [
                "status", "last_gateway_state", "last_qch_state", "last_error", "last_checked_at",
                "commands_enabled", "lifecycle_version", "updated_at",
            ]
            if connected:
                fields.append("connected_at")
            locked.save(update_fields=fields)
            return locked
    except GatewayError as exc:
        with transaction.atomic():
            locked = BrokerGatewaySession.objects.select_for_update().get(pk=session.pk)
            if locked.broker == locked.Broker.ZERODHA:
                status = locked.Status.WAITING_FOR_LOGIN if locked.needs_zerodha_login else locked.Status.DISCONNECTED
            else:
                status = locked.Status.WAITING_FOR_2FA if locked.mode == locked.Mode.LIVE else locked.Status.WAITING_FOR_LOGIN
            locked.mark_checked(status=status, qch_state=_container_state(container), error=str(exc))
            locked.commands_enabled = False
            locked.save(update_fields=[
                "status", "commands_enabled", "last_qch_state", "last_error", "last_checked_at", "updated_at"
            ])
            return locked


def _session_broker(session_id):
    return (
        BrokerGatewaySession.objects.filter(pk=session_id).values_list("broker", flat=True).first()
        or BrokerGatewaySession.Broker.IBKR
    )


def provision_session(session_id, *, qch_client=None, sleep=time.sleep):
    broker = _session_broker(session_id)
    require_managed_broker_deployment(broker)
    if broker == BrokerGatewaySession.Broker.ZERODHA:
        return _provision_finflock_session(session_id, qch_client=qch_client, sleep=sleep)
    try:
        configured_image = configured_gateway_image()
        qch = qch_client or QCHBrokerClient()
        session = BrokerGatewaySession.objects.get(pk=session_id)
        if session.status in {session.Status.STOPPING, session.Status.DELETED}:
            return session.status
        secret = BrokerGatewaySessionSecret.objects.filter(session=session).first()
        existing = qch.find_by_name(session.child_container_name)
        if (
            existing is not None
            and secret is not None
            and session.status == session.Status.CREATING
            and session.child_container_id
            and existing.id == session.child_container_id
        ):
            raise QCHError("Previous QCH child deletion is still in progress", retryable=True)
        if existing is None:
            if secret is None:
                raise ValueError("IBKR credentials expired or were consumed; re-enter credentials to provision again")
            if secret.expires_at <= timezone.now():
                raise ValueError("Temporary IBKR credentials expired before provisioning")
            username = decrypt_secret(secret.encrypted_username)
            password = decrypt_secret(secret.encrypted_password)
            gateway_token = decrypt_secret(session.encrypted_gateway_token)
            novnc_password = decrypt_secret(session.encrypted_novnc_password)
            try:
                network = str(settings.QCH_SUBCONTAINER_NETWORK or "").strip() or None
                existing = qch.create_container(
                    name=session.child_container_name,
                    image=configured_image,
                    env=gateway_environment(session, username, password, gateway_token, novnc_password),
                    network=network,
                )
            except QCHError as exc:
                # A timed-out create can still have succeeded. Resolve the
                # expected immutable name before any retry can create again.
                if not exc.retryable:
                    raise
                existing = qch.find_by_name(session.child_container_name)
                if existing is None:
                    raise exc
        session = _adopt_container(session_id, existing)
        # Credentials are single-use only after QCH has created or confirmed
        # ownership of the expected child name.
        BrokerGatewaySessionSecret.objects.filter(session_id=session_id).delete()
        deadline = time.monotonic() + max(0, float(settings.BROKER_SESSION_START_TIMEOUT_SECONDS))
        # `existing` is the create/lookup result and goes stale the moment the
        # child starts moving. Reusing it for the whole wait hides a child that
        # exits during startup behind STARTING until the timeout expires, so
        # only the first pass trusts it and every later pass re-resolves the
        # container from QCH and lets the EXITED branch fire.
        container = existing
        while True:
            session = inspect_gateway_session(session, qch_client=qch, container=container, synchronize=False)
            if session.status not in {session.Status.STARTING} or time.monotonic() >= deadline:
                return session.status
            sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            container = None
    except QCHError as exc:
        record_provision_failure(session_id, exc, final=not exc.retryable)
        if exc.retryable:
            raise
        return BrokerGatewaySession.Status.ERROR
    except Exception as exc:
        return record_provision_failure(session_id, exc, final=True)


def _provision_finflock_session(session_id, *, qch_client=None, sleep=time.sleep):
    """Create (or adopt) the FinFlock Broker child of a Zerodha session. There are no user credentials to consume."""
    try:
        configured_image = configured_finflock_broker_image()
        qch = qch_client or QCHBrokerClient()
        session = BrokerGatewaySession.objects.get(pk=session_id)
        if session.status in {session.Status.STOPPING, session.Status.DELETED}:
            return session.status
        existing = qch.find_by_name(session.child_container_name)
        if existing is None:
            gateway_token = decrypt_secret(session.encrypted_gateway_token)
            try:
                network = str(settings.QCH_SUBCONTAINER_NETWORK or "").strip() or None
                existing = qch.create_container(
                    name=session.child_container_name,
                    image=configured_image,
                    env=finflock_environment(session, gateway_token),
                    network=network,
                )
            except QCHError as exc:
                # A timed-out create can still have succeeded: resolve the expected name before any retry.
                if not exc.retryable:
                    raise
                existing = qch.find_by_name(session.child_container_name)
                if existing is None:
                    raise exc
        session = _adopt_container(session_id, existing)
        deadline = time.monotonic() + max(0, float(settings.BROKER_SESSION_START_TIMEOUT_SECONDS))
        container = existing
        while True:
            session = inspect_gateway_session(session, qch_client=qch, container=container, synchronize=False)
            if session.status not in {session.Status.STARTING} or time.monotonic() >= deadline:
                return session.status
            sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            container = None
    except QCHError as exc:
        record_provision_failure(session_id, exc, final=not exc.retryable)
        if exc.retryable:
            raise
        return BrokerGatewaySession.Status.ERROR
    except Exception as exc:
        return record_provision_failure(session_id, exc, final=True)


def delete_session(session_id, *, qch_client=None):
    require_managed_broker_deployment(_session_broker(session_id))
    with transaction.atomic():
        session = BrokerGatewaySession.objects.select_for_update().get(pk=session_id)
        if session.status == session.Status.DELETED:
            return session, False
        session.status = session.Status.STOPPING
        session.commands_enabled = False
        session.lifecycle_version += 1
        session.save(update_fields=["status", "commands_enabled", "lifecycle_version", "updated_at"])
        session.portfolios.update(kill_switch=True)
        from apps.strategies.models import StrategyInstance
        StrategyInstance.objects.filter(portfolio__gateway_session=session, enabled=True).update(
            enabled=False, state="PAUSED", block_reason="Broker gateway session was deleted"
        )
        session.market_subscriptions.update(
            state="INACTIVE", consumer_count=0, active_provider="NONE", last_error="Broker gateway session was deleted"
        )
        BrokerAccount.objects.filter(gateway_sessions__session=session).update(is_reconciled=False)
    if session.child_container_name:
        qch = qch_client or QCHBrokerClient()
        try:
            qch.delete_container(session.child_container_name)
        except QCHError as exc:
            with transaction.atomic():
                locked = BrokerGatewaySession.objects.select_for_update().get(pk=session_id)
                locked.status = locked.Status.ERROR
                locked.last_error = str(exc)[:4000]
                locked.last_checked_at = timezone.now()
                locked.save(update_fields=["status", "last_error", "last_checked_at", "updated_at"])
            raise
    with transaction.atomic():
        session = BrokerGatewaySession.objects.select_for_update().get(pk=session_id)
        session.status = session.Status.DELETED
        session.commands_enabled = False
        session.deleted_at = session.deleted_at or timezone.now()
        session.last_checked_at = timezone.now()
        session.last_error = ""
        session.lifecycle_version += 1
        # A deleted session keeps no Kite access token.
        session.encrypted_kite_access_token = ""
        session.zerodha_token_expires_at = None
        session.save(update_fields=[
            "status", "commands_enabled", "deleted_at", "last_checked_at", "last_error",
            "lifecycle_version", "updated_at", "encrypted_kite_access_token", "zerodha_token_expires_at",
        ])
        BrokerGatewaySessionSecret.objects.filter(session=session).delete()
        BrokerSessionAccount.objects.filter(session=session).update(available=False)
    return session, True
