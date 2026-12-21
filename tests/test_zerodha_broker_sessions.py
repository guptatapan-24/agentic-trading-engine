"""Zerodha (Kite Connect) broker sessions backed by FinFlock Broker children (zerodha.md sections 4, 5.1, 5.2, 8).

No network: Kite and the child are mocked with `responses`; QCH with a fake.
"""
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
import responses
from django.utils import timezone

from apps.accounts.models import BrokerAccount
from apps.broker_gateway.client import GatewayClient
from apps.broker_gateway.crypto import decrypt_secret, encrypt_secret
from apps.broker_gateway.models import BrokerGatewaySession, BrokerGatewaySessionSecret
from apps.broker_gateway.qch import QCHContainer
from apps.broker_gateway.services import (
    container_name_for,
    finflock_environment,
    inspect_gateway_session,
    provision_session,
    synchronize_local_finflock_broker,
)
from apps.broker_gateway.sync import ensure_account, ensure_instrument, process_snapshot
from apps.broker_gateway.zerodha import (
    issue_login_state,
    next_token_expiry,
    validate_login_state,
    ZerodhaLoginError,
)


pytestmark = pytest.mark.django_db

IMAGE = "docker.io/example/finflock-broker@sha256:" + ("b" * 64)
KITE_SECRET = "kite-api-secret-never-leaves"
ACCESS_TOKEN = "kite-access-token-value"
KITE_TOKEN_URL = "https://api.kite.test/session/token"
FRONTEND = "https://finflockqfsplatform.cloud/qfsplatform/zerodha_trading_engine_frontend/broker-sessions"


@pytest.fixture(autouse=True)
def zerodha_settings(settings, monkeypatch):
    settings.BROKER_SESSION_ENCRYPTION_KEY = "zerodha-session-unit-test-key"
    settings.BROKER_SESSION_START_TIMEOUT_SECONDS = 0
    settings.BROKER_SESSION_HEALTH_TIMEOUT_SECONDS = 1
    settings.IBKR_GATEWAY_IMAGE = "docker.io/example/trading-engine-ib-gateway@sha256:" + ("a" * 64)
    settings.FINFLOCK_BROKER_IMAGE = IMAGE
    settings.FINFLOCK_BROKER_CONTAINER_PREFIX = "zerodha-finflock-broker"
    settings.FINFLOCK_BROKER_POSTGRES_HOST = ""
    settings.FINFLOCK_DEFAULT_INITIAL_CAPITAL_INR = "1000000"
    settings.QCH_SUBCONTAINER_NETWORK = "traefik"
    settings.QCH_API_HOST = "https://qch.example"
    settings.QCH_APP_ID = "app-1"
    settings.QCH_SERVICE_TOKEN = "qch-secret"
    settings.KITE_API_KEY = "kite-key"
    settings.KITE_API_SECRET = KITE_SECRET
    settings.KITE_API_ROOT = "https://api.kite.test"
    settings.KITE_LOGIN_URL = "https://kite.zerodha.com/connect/login"
    settings.ZERODHA_LOGIN_SUCCESS_REDIRECT = FRONTEND
    settings.ZERODHA_LOGIN_STATE_TTL_SECONDS = 600
    settings.ALLOW_LIVE_TRADING = False
    settings.LOCAL_FINFLOCK_BROKER_URL = ""
    settings.DEFAULT_ACCOUNT_CURRENCY = "INR"
    settings.DEFAULT_INSTRUMENT_EXCHANGE = "NSE"
    for name in ("QCH_API_HOST", "QCH_APP_ID", "QCH_SERVICE_TOKEN"):
        monkeypatch.setenv(name, getattr(settings, name))


def make_zerodha_session(mode="paper", *, status="WAITING_FOR_LOGIN", token=None, expires_in=timedelta(hours=3)):
    session = BrokerGatewaySession(
        broker=BrokerGatewaySession.Broker.ZERODHA,
        display_name="Zerodha one",
        username_hint="zerodha",
        mode=mode,
        status=status,
        initial_capital=Decimal("500000.00"),
        child_container_name="pending",
        encrypted_gateway_token=encrypt_secret("child-service-token"),
        encrypted_novnc_password=encrypt_secret("unused"),
    )
    session.child_container_name = container_name_for(session.pk, "ZERODHA")
    session.internal_base_url = f"http://{session.child_container_name}:8080/api/v1"
    if token:
        session.encrypted_kite_access_token = encrypt_secret(token)
        session.zerodha_user_id = "AB1234"
        session.zerodha_token_expires_at = timezone.now() + expires_in
    session.save()
    return session


def child_url(session, path):
    return f"{session.internal_base_url}/{path}"


def envelope(data):
    return {"ok": True, "data": data, "error": None, "meta": {}}


# --- session creation ------------------------------------------------------------------------------------------------

def test_zerodha_session_creation_takes_capital_not_credentials(client, monkeypatch, django_capture_on_commit_callbacks):
    queued = []
    monkeypatch.setattr("apps.broker_gateway.views.provision_broker_session.delay", queued.append)
    with django_capture_on_commit_callbacks(execute=True):
        result = client.post("/api/v1/broker-sessions/", data=json.dumps({
            "display_name": "Kite paper", "broker": "zerodha", "mode": "paper", "initial_capital": 250000,
        }), content_type="application/json")
    assert result.status_code == 202, result.content
    data = result.json()["data"]
    assert data["broker"] == "ZERODHA" and data["mode"] == "paper"
    assert Decimal(data["initial_capital"]) == Decimal("250000")
    assert data["needs_zerodha_login"] is True and data["zerodha_user_id"] == ""
    assert data["zerodha_token_expires_at"] is None
    assert data["needs_novnc"] is False and data["novnc_url"] is None
    session = BrokerGatewaySession.objects.get(pk=data["id"])
    assert session.child_container_name == f"zerodha-finflock-broker-{session.pk.hex}"
    assert session.market_data_type == "LIVE"
    assert not BrokerGatewaySessionSecret.objects.exists()
    assert queued == [str(session.pk)]


def test_zerodha_session_defaults_capital_and_validates_input(client, monkeypatch, settings):
    monkeypatch.setattr("apps.broker_gateway.views.provision_broker_session.delay", lambda value: None)
    ok = client.post("/api/v1/broker-sessions/", data=json.dumps({"broker": "ZERODHA", "mode": "paper"}),
                     content_type="application/json")
    assert ok.status_code == 202 and Decimal(ok.json()["data"]["initial_capital"]) == Decimal("1000000")
    for body in (
        {"broker": "ZERODHA", "mode": "paper", "username": "u", "password": "p"},
        {"broker": "ZERODHA", "mode": "paper", "initial_capital": -5},
        {"broker": "ZERODHA", "mode": "paper", "initial_capital": "abc"},
        {"broker": "ZERODHA", "mode": "demo"},
        {"broker": "ZERODHA", "mode": "live"},  # ALLOW_LIVE_TRADING=false
        {"broker": "DHAN", "mode": "paper", "username": "u", "password": "p"},
    ):
        result = client.post("/api/v1/broker-sessions/", data=json.dumps(body), content_type="application/json")
        assert result.status_code == 400, body
        assert result.json()["error"]["code"] == "BROKER_SESSION_INVALID"
    assert BrokerGatewaySession.objects.count() == 1


def test_zerodha_creation_without_finflock_image_is_a_clear_503(client, settings, monkeypatch):
    settings.FINFLOCK_BROKER_IMAGE = ""
    monkeypatch.setattr("apps.broker_gateway.views.provision_broker_session.delay", lambda value: None)
    result = client.post("/api/v1/broker-sessions/", data=json.dumps({"broker": "ZERODHA", "mode": "paper"}),
                         content_type="application/json")
    assert result.status_code == 503
    error = result.json()["error"]
    assert error["code"] == "BROKER_GATEWAY_NOT_CONFIGURED"
    assert error["details"]["missing"] == ["FINFLOCK_BROKER_IMAGE"]
    assert "FinFlock" in error["message"]
    assert BrokerGatewaySession.objects.count() == 0


def test_ibkr_session_creation_is_unchanged(client, monkeypatch, django_capture_on_commit_callbacks):
    queued = []
    monkeypatch.setattr("apps.broker_gateway.views.provision_broker_session.delay", queued.append)
    with django_capture_on_commit_callbacks(execute=True):
        result = client.post("/api/v1/broker-sessions/", data=json.dumps({
            "display_name": "IB", "username": "plain-user", "password": "plain-password", "mode": "paper",
        }), content_type="application/json")
    assert result.status_code == 202
    data = result.json()["data"]
    assert data["broker"] == "IBKR" and data["needs_zerodha_login"] is False and data["initial_capital"] is None
    session = BrokerGatewaySession.objects.get(pk=data["id"])
    assert session.child_container_name == f"trading-engine-ibkr-{session.pk.hex}"
    assert decrypt_secret(session.temporary_secret.encrypted_username) == "plain-user"
    assert len(queued) == 1
    # Without FINFLOCK_BROKER_IMAGE the IBKR path is still fully available.
    from apps.broker_gateway.configuration import managed_broker_deployment_configuration
    assert managed_broker_deployment_configuration()["available"] is True


def test_zerodha_session_rejects_credentials_endpoint(client):
    session = make_zerodha_session()
    result = client.post(f"/api/v1/broker-sessions/{session.pk}/credentials/",
                         data=json.dumps({"username": "u", "password": "p"}), content_type="application/json")
    assert result.status_code == 400


# --- provisioning ----------------------------------------------------------------------------------------------------

class FakeQCH:
    def __init__(self):
        self.created = []
        self.existing = None

    def find_by_name(self, name):
        return self.existing

    def create_container(self, **payload):
        self.created.append(payload)
        self.existing = QCHContainer("child", payload["name"], "RUNNING", {})
        return self.existing

    def delete_container(self, name):
        return True


class Answer:
    def __init__(self, body=None, status=200):
        self.body = body or {}
        self.status_code = status

    def raise_for_status(self):
        return None

    def json(self):
        return self.body


def test_provisioning_builds_the_finflock_environment_without_secrets(monkeypatch, settings):
    settings.FINFLOCK_BROKER_POSTGRES_HOST = "zerodha-postgres"
    settings.FINFLOCK_BROKER_POSTGRES_USER = "zerodha_admin"
    settings.FINFLOCK_BROKER_POSTGRES_PASSWORD = "pg-pass"
    settings.NSE_TRADING_HOLIDAYS = ["2026-12-25", "2027-01-26"]
    session = make_zerodha_session(status="CREATING")
    session.internal_base_url = ""
    session.save()
    qch = FakeQCH()
    monkeypatch.setattr("apps.broker_gateway.services.requests.get", lambda *a, **k: Answer())
    monkeypatch.setattr("apps.broker_gateway.zerodha.requests.get",
                        lambda *a, **k: Answer({"details": {"status": "waiting_for_login"}}, 503))
    monkeypatch.setattr(GatewayClient, "health", lambda self: {"connected": False, "mode": "paper"})

    assert provision_session(session.pk, qch_client=qch) == BrokerGatewaySession.Status.WAITING_FOR_LOGIN

    created = qch.created[0]
    assert created["image"] == IMAGE and created["name"] == session.child_container_name
    env = created["env"]
    assert set(env) == {
        "DJANGO_SECRET_KEY", "GATEWAY_SERVICE_TOKEN", "BROKER_ADAPTER", "FINFLOCK_MODE", "FINFLOCK_INITIAL_CAPITAL",
        "KITE_API_KEY", "NSE_TRADING_HOLIDAYS", "PORT",
        "FINFLOCK_POSTGRES_HOST", "FINFLOCK_POSTGRES_PORT", "FINFLOCK_POSTGRES_DB", "FINFLOCK_POSTGRES_USER",
        "FINFLOCK_POSTGRES_PASSWORD", "FINFLOCK_POSTGRES_TABLE_PREFIX",
    }
    assert env["BROKER_ADAPTER"] == "finflock" and env["FINFLOCK_MODE"] == "paper"
    assert env["FINFLOCK_INITIAL_CAPITAL"] == "500000.00" and env["KITE_API_KEY"] == "kite-key"
    assert env["NSE_TRADING_HOLIDAYS"] == "2026-12-25,2027-01-26"
    assert env["GATEWAY_SERVICE_TOKEN"] == "child-service-token"
    assert env["FINFLOCK_POSTGRES_TABLE_PREFIX"] == f"ffb_{session.pk.hex[:12]}_"
    assert not any(key.startswith("POSTGRES_") for key in env)
    assert KITE_SECRET not in json.dumps(created)
    assert not any(key.startswith(("IB_", "IBC_", "NOVNC", "GATEWAY_REMOTE")) for key in env)
    session.refresh_from_db()
    assert session.internal_base_url == f"http://{session.child_container_name}:8080/api/v1"


def _platform_on_postgres(settings, host="qch-postgres"):
    settings.FINFLOCK_BROKER_POSTGRES_HOST = ""
    settings.DATABASES = {**settings.DATABASES, "default": {
        **settings.DATABASES["default"], "ENGINE": "django.db.backends.postgresql", "HOST": host, "PORT": "5432",
        "NAME": "platform_db", "USER": "platform_user", "PASSWORD": "platform-pass"}}


def test_finflock_child_defaults_to_the_platform_postgres_server(settings):
    """errorfixx.md F1/F12: with nothing configured, a redeploy still keeps the paper account."""
    from apps.broker_gateway.services import finflock_database_environment
    _platform_on_postgres(settings)
    session = make_zerodha_session()
    env = finflock_database_environment(session)
    assert env == {
        "FINFLOCK_POSTGRES_HOST": "qch-postgres", "FINFLOCK_POSTGRES_PORT": "5432",
        "FINFLOCK_POSTGRES_DB": "platform_db",
        "FINFLOCK_POSTGRES_USER": "platform_user", "FINFLOCK_POSTGRES_PASSWORD": "platform-pass",
        "FINFLOCK_POSTGRES_TABLE_PREFIX": f"ffb_{session.pk.hex[:12]}_",
    }
    # Same session, same storage: every recreation reconnects to the same account.
    assert finflock_database_environment(session) == env
    # errorfixx.md F13: another session never shares a table name with this one.
    other = finflock_database_environment(make_zerodha_session())
    assert other["FINFLOCK_POSTGRES_TABLE_PREFIX"] != env["FINFLOCK_POSTGRES_TABLE_PREFIX"]


def test_finflock_child_refuses_a_database_its_container_cannot_reach(settings):
    from apps.broker_gateway.services import FinflockDatabaseUnavailable, finflock_database_environment
    _platform_on_postgres(settings, host="localhost")
    with pytest.raises(FinflockDatabaseUnavailable):
        finflock_database_environment(make_zerodha_session())


def test_finflock_child_refuses_an_incomplete_explicit_database(settings):
    from apps.broker_gateway.services import FinflockDatabaseUnavailable, finflock_database_environment
    settings.FINFLOCK_BROKER_POSTGRES_HOST = "zerodha-postgres"
    settings.FINFLOCK_BROKER_POSTGRES_USER = ""
    with pytest.raises(FinflockDatabaseUnavailable):
        finflock_database_environment(make_zerodha_session())


def test_finflock_environment_stays_on_sqlite_without_a_postgres_host():
    session = make_zerodha_session()
    env = finflock_environment(session, "token")
    assert not any(key.startswith("POSTGRES_") for key in env)


# --- login URL and callback ------------------------------------------------------------------------------------------

def test_login_url_carries_a_signed_state_for_the_session(client):
    session = make_zerodha_session()
    result = client.get(f"/api/v1/broker-sessions/{session.pk}/zerodha/login-url/")
    assert result.status_code == 200
    login_url = result.json()["data"]["login_url"]
    parts = urlsplit(login_url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://kite.zerodha.com/connect/login"
    query = parse_qs(parts.query)
    assert query["v"] == ["3"] and query["api_key"] == ["kite-key"]
    state = parse_qs(query["redirect_params"][0])["state"][0]
    assert validate_login_state(state) == session.pk
    assert KITE_SECRET not in login_url


def test_login_url_refuses_ibkr_sessions_and_missing_api_key(client, settings):
    ibkr = BrokerGatewaySession.objects.create(
        display_name="IB", username_hint="x", mode="paper", child_container_name="trading-engine-ibkr-x",
        encrypted_gateway_token=encrypt_secret("t"), encrypted_novnc_password=encrypt_secret("v"),
    )
    assert client.get(f"/api/v1/broker-sessions/{ibkr.pk}/zerodha/login-url/").status_code == 400
    settings.KITE_API_KEY = ""
    session = make_zerodha_session()
    result = client.get(f"/api/v1/broker-sessions/{session.pk}/zerodha/login-url/")
    assert result.status_code == 503 and result.json()["error"]["code"] == "KITE_NOT_CONFIGURED"


def test_login_state_rejects_tampering_and_expiry():
    session_id = uuid.uuid4()
    state, expires_at = issue_login_state(session_id, now=1_000_000, ttl_seconds=600)
    assert expires_at == 1_000_600
    assert validate_login_state(state, now=1_000_100) == session_id
    with pytest.raises(ZerodhaLoginError) as expired:
        validate_login_state(state, now=1_000_601)
    assert expired.value.code == "STATE_EXPIRED"
    version, hex_id, expiry, signature = state.split(".")
    for forged in (
        f"{version}.{uuid.uuid4().hex}.{expiry}.{signature}",
        f"{version}.{hex_id}.{int(expiry) + 3600}.{signature}",
        f"{version}.{hex_id}.{expiry}.{signature[:-2]}AA",
        "garbage",
        "",
    ):
        with pytest.raises(ZerodhaLoginError) as bad:
            validate_login_state(forged, now=1_000_100)
        assert bad.value.code == "INVALID_STATE"


def _redirect_params(result):
    assert result.status_code == 302
    location = result["Location"]
    assert location.startswith(FRONTEND + "?")
    return {key: value[0] for key, value in parse_qs(urlsplit(location).query).items()}


@responses.activate
def test_callback_exchanges_the_token_stores_it_encrypted_and_pushes_it(client, settings):
    settings.API_LOGIN_REQUIRED = True  # the callback is reachable without a Backend login
    session = make_zerodha_session()
    responses.post(KITE_TOKEN_URL, json={"status": "success", "data": {
        "user_id": "AB1234", "access_token": ACCESS_TOKEN, "public_token": "p", "user_name": "Someone",
    }})
    responses.post(child_url(session, "session/kite-token/"), json=envelope({"connected": True}))
    state, _ = issue_login_state(session.pk)

    result = client.get("/api/v1/broker/zerodha/callback/", {
        "request_token": "req-token-1", "status": "success", "action": "login", "type": "login", "state": state,
    })

    assert _redirect_params(result) == {"zerodha_login": "ok", "session": str(session.pk)}
    exchange = responses.calls[0].request
    assert exchange.headers["X-Kite-Version"] == "3"
    form = parse_qs(exchange.body)
    assert form["api_key"] == ["kite-key"] and form["request_token"] == ["req-token-1"]
    assert form["checksum"] == [hashlib.sha256(f"kite-key{'req-token-1'}{KITE_SECRET}".encode()).hexdigest()]
    session.refresh_from_db()
    assert session.zerodha_user_id == "AB1234"
    assert ACCESS_TOKEN not in session.encrypted_kite_access_token
    assert decrypt_secret(session.encrypted_kite_access_token) == ACCESS_TOKEN
    expiry_ist = session.zerodha_token_expires_at.astimezone(ZoneInfo("Asia/Kolkata"))
    assert (expiry_ist.hour, expiry_ist.minute) == (6, 0) and session.zerodha_token_expires_at > timezone.now()
    push = responses.calls[1].request
    assert push.headers["Authorization"] == "Bearer child-service-token"
    assert push.headers["Idempotency-Key"].startswith(f"session:{session.pk}:kite-token:")
    pushed = json.loads(push.body)
    assert pushed["access_token"] == ACCESS_TOKEN and pushed["api_key"] == "kite-key"
    assert pushed["user_id"] == "AB1234" and pushed["expires_at"]
    assert KITE_SECRET not in push.body.decode() if isinstance(push.body, bytes) else KITE_SECRET not in push.body
    detail = client.get(f"/api/v1/broker-sessions/{session.pk}/")
    assert detail.status_code == 401  # the rest of the API still needs a login
    settings.API_LOGIN_REQUIRED = False
    body = client.get(f"/api/v1/broker-sessions/{session.pk}/").content.decode()
    assert ACCESS_TOKEN not in body and "encrypted_kite" not in body
    data = json.loads(body)["data"]
    assert data["needs_zerodha_login"] is False and data["zerodha_user_id"] == "AB1234"


@responses.activate
def test_callback_rejects_bad_and_expired_state_without_calling_kite(client, monkeypatch):
    session = make_zerodha_session()
    params = _redirect_params(client.get("/api/v1/broker/zerodha/callback/", {
        "request_token": "r", "status": "success", "state": "z1.forged.1.sig",
    }))
    assert params == {"zerodha_login": "error", "reason": "INVALID_STATE"}
    expired, _ = issue_login_state(session.pk, now=1_000_000)
    params = _redirect_params(client.get("/api/v1/broker/zerodha/callback/", {
        "request_token": "r", "status": "success", "state": expired,
    }))
    assert params == {"zerodha_login": "error", "reason": "STATE_EXPIRED"}
    assert len(responses.calls) == 0
    session.refresh_from_db()
    assert session.encrypted_kite_access_token == ""


@responses.activate
def test_callback_with_failed_login_or_kite_error_stores_nothing(client):
    session = make_zerodha_session()
    state, _ = issue_login_state(session.pk)
    params = _redirect_params(client.get("/api/v1/broker/zerodha/callback/", {"status": "cancelled", "state": state}))
    assert params == {"zerodha_login": "error", "session": str(session.pk), "reason": "LOGIN_NOT_COMPLETED"}
    assert len(responses.calls) == 0

    responses.post(KITE_TOKEN_URL, status=403, json={
        "status": "error", "message": "Token is invalid or has expired.", "error_type": "TokenException",
    })
    params = _redirect_params(client.get("/api/v1/broker/zerodha/callback/", {
        "request_token": "stale", "status": "success", "state": state,
    }))
    assert params == {"zerodha_login": "error", "session": str(session.pk), "reason": "KITE_TOKEN_EXCHANGE_FAILED"}
    session.refresh_from_db()
    assert session.encrypted_kite_access_token == "" and session.zerodha_user_id == ""


@responses.activate
def test_callback_without_a_frontend_redirect_answers_in_the_envelope(client, settings):
    settings.ZERODHA_LOGIN_SUCCESS_REDIRECT = ""
    result = client.get("/api/v1/broker/zerodha/callback/", {"status": "success", "state": "bad"})
    assert result.status_code == 400 and result.json()["error"]["code"] == "INVALID_STATE"


def test_token_expiry_is_the_next_0600_ist():
    ist = ZoneInfo("Asia/Kolkata")
    before = datetime(2026, 12, 1, 5, 0, tzinfo=ist)
    after = datetime(2026, 12, 1, 9, 30, tzinfo=ist)
    assert next_token_expiry(before) == datetime(2026, 12, 1, 6, 0, tzinfo=ist)
    assert next_token_expiry(after) == datetime(2026, 12, 2, 6, 0, tzinfo=ist)
    assert next_token_expiry(after.astimezone(dt_timezone.utc)) == datetime(2026, 12, 2, 6, 0, tzinfo=ist)


# --- token re-push on child restart ----------------------------------------------------------------------------------

def _inspectable(monkeypatch, health):
    monkeypatch.setattr("apps.broker_gateway.services.requests.get", lambda *a, **k: Answer())
    monkeypatch.setattr("apps.broker_gateway.zerodha.requests.get",
                        lambda *a, **k: Answer({"details": {"status": "waiting_for_login"}}, 503))
    monkeypatch.setattr(GatewayClient, "health", lambda self: health)


def test_a_restarted_child_gets_the_stored_token_again(monkeypatch):
    session = make_zerodha_session(status="CONNECTED", token=ACCESS_TOKEN)
    pushed = []
    monkeypatch.setattr(GatewayClient, "push_kite_token", lambda self, payload, key: pushed.append(payload) or {"connected": True})
    _inspectable(monkeypatch, {"connected": False, "mode": "paper"})
    container = QCHContainer("child", session.child_container_name, "RUNNING", {})

    result = inspect_gateway_session(session, qch_client=FakeQCH(), container=container)

    assert result.status == BrokerGatewaySession.Status.STARTING and result.commands_enabled is False
    assert pushed and pushed[0]["access_token"] == ACCESS_TOKEN and pushed[0]["user_id"] == "AB1234"


def test_without_a_valid_token_the_session_waits_for_login_and_nothing_is_pushed(monkeypatch):
    session = make_zerodha_session(status="CONNECTED", token=ACCESS_TOKEN, expires_in=timedelta(seconds=-1))
    monkeypatch.setattr(GatewayClient, "push_kite_token",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("an expired token must not be pushed")))
    _inspectable(monkeypatch, {"connected": False, "mode": "paper"})
    container = QCHContainer("child", session.child_container_name, "RUNNING", {})
    result = inspect_gateway_session(session, qch_client=FakeQCH(), container=container)
    assert result.status == BrokerGatewaySession.Status.WAITING_FOR_LOGIN
    assert result.needs_zerodha_login is True


def test_a_live_zerodha_child_never_waits_for_2fa(monkeypatch, settings):
    session = make_zerodha_session("live")
    _inspectable(monkeypatch, {"connected": False, "mode": "live"})
    container = QCHContainer("child", session.child_container_name, "RUNNING", {})
    result = inspect_gateway_session(session, qch_client=FakeQCH(), container=container)
    assert result.status == BrokerGatewaySession.Status.WAITING_FOR_LOGIN


@responses.activate
def test_the_static_local_finflock_broker_is_a_zerodha_paper_session(settings, monkeypatch):
    settings.LOCAL_FINFLOCK_BROKER_URL = "http://finflock-broker:8080/api/v1"
    settings.LOCAL_FINFLOCK_BROKER_SERVICE_TOKEN = "local-token"
    settings.LOCAL_FINFLOCK_BROKER_CONTAINER_NAME = "finflock-broker"
    responses.get("http://finflock-broker:8080/api/v1/health/", json=envelope({"connected": False, "mode": "paper"}))
    responses.get("http://finflock-broker:8080/readyz", status=503,
                  json={"ok": False, "details": {"status": "waiting_for_login"}})
    session = synchronize_local_finflock_broker()
    assert session.broker == "ZERODHA" and session.mode == "paper"
    assert session.status == BrokerGatewaySession.Status.WAITING_FOR_LOGIN
    assert session.initial_capital == Decimal("1000000")
    assert decrypt_secret(session.encrypted_gateway_token) == "local-token"
    assert synchronize_local_finflock_broker().pk == session.pk
    settings.ALLOW_LIVE_TRADING = True
    with pytest.raises(ValueError):
        synchronize_local_finflock_broker()


# --- FinFlock proxies ------------------------------------------------------------------------------------------------

@responses.activate
def test_finflock_account_proxy(client):
    session = make_zerodha_session()
    account = {"account_id": "FFP-AB1234", "mode": "paper", "currency": "INR", "cash": "1000000.00"}
    responses.get(child_url(session, "finflock/account/"), json=envelope(account))
    result = client.get(f"/api/v1/broker-sessions/{session.pk}/finflock/account/")
    assert result.status_code == 200 and result.json()["data"] == account
    assert responses.calls[0].request.headers["Authorization"] == "Bearer child-service-token"


@responses.activate
def test_finflock_reset_and_capital_need_an_idempotency_key_and_forward_it(client):
    session = make_zerodha_session()
    url = f"/api/v1/broker-sessions/{session.pk}/finflock/"
    missing = client.post(url + "reset/", data=json.dumps({"initial_capital": 200000}), content_type="application/json")
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    responses.post(child_url(session, "finflock/reset/"), json=envelope({"initial_capital": "200000.00"}))
    reset = client.post(url + "reset/", data=json.dumps({"initial_capital": 200000}), content_type="application/json",
                        HTTP_IDEMPOTENCY_KEY="reset-1")
    assert reset.status_code == 200
    request = responses.calls[-1].request
    assert json.loads(request.body) == {"initial_capital": "200000.00"}
    assert request.headers["Idempotency-Key"] == f"session:{session.pk}:finflock-reset:reset-1"
    session.refresh_from_db()
    assert session.initial_capital == Decimal("200000.00")

    responses.post(child_url(session, "finflock/capital/"), json=envelope({"cash": "150000.00"}))
    withdraw = client.post(url + "capital/", data=json.dumps({"amount": "-50000"}), content_type="application/json",
                           HTTP_IDEMPOTENCY_KEY="cap-1")
    assert withdraw.status_code == 200
    assert json.loads(responses.calls[-1].request.body) == {"amount": "-50000.00"}

    zero = client.post(url + "capital/", data=json.dumps({"amount": 0}), content_type="application/json",
                       HTTP_IDEMPOTENCY_KEY="cap-2")
    assert zero.status_code == 400


@responses.activate
def test_finflock_child_refusal_is_passed_through(client):
    session = make_zerodha_session()
    responses.post(child_url(session, "finflock/reset/"), status=409, json={
        "ok": False, "data": None, "meta": {},
        "error": {"code": "OPEN_ORDERS", "message": "Cancel open orders first", "details": {}},
    })
    result = client.post(f"/api/v1/broker-sessions/{session.pk}/finflock/reset/", data=json.dumps({}),
                         content_type="application/json", HTTP_IDEMPOTENCY_KEY="r")
    assert result.status_code == 409 and result.json()["error"]["code"] == "OPEN_ORDERS"


def test_finflock_changes_are_paper_only_and_zerodha_only(client, settings):
    live = make_zerodha_session("live")
    result = client.post(f"/api/v1/broker-sessions/{live.pk}/finflock/capital/", data=json.dumps({"amount": 1}),
                         content_type="application/json", HTTP_IDEMPOTENCY_KEY="k")
    assert result.status_code == 400
    ibkr = BrokerGatewaySession.objects.create(
        display_name="IB", username_hint="x", mode="paper", child_container_name="trading-engine-ibkr-y",
        encrypted_gateway_token=encrypt_secret("t"), encrypted_novnc_password=encrypt_secret("v"),
    )
    assert client.get(f"/api/v1/broker-sessions/{ibkr.pk}/finflock/account/").status_code == 400
    assert client.get(f"/api/v1/broker-sessions/{uuid.uuid4()}/finflock/account/").status_code == 404


# --- sync ------------------------------------------------------------------------------------------------------------

def test_new_accounts_and_instruments_use_broker_aware_aliases_and_inr_defaults():
    paper = make_zerodha_session()
    account, portfolio = ensure_account("FFP-AB1234", paper)
    assert account.alias == "FinFlock Paper FFP-AB1234" and account.base_currency == "INR"
    live = make_zerodha_session("live")
    live.child_container_name = container_name_for(uuid.uuid4(), "ZERODHA")
    live.save()
    assert ensure_account("AB1234", live)[0].alias == "Zerodha AB1234"
    ibkr = BrokerGatewaySession.objects.create(
        display_name="IB", username_hint="x", mode="paper", child_container_name="trading-engine-ibkr-z",
        encrypted_gateway_token=encrypt_secret("t"), encrypted_novnc_password=encrypt_secret("v"),
    )
    assert ensure_account("DU123", ibkr)[0].alias == "IBKR DU123"
    assert BrokerAccount.objects.create(account_id="plain").base_currency == "INR"
    instrument = ensure_instrument({"symbol": "RELIANCE", "asset_class": "STK"})
    assert instrument.exchange == "NSE" and instrument.currency == "INR"
    explicit = ensure_instrument({"symbol": "AAPL", "asset_class": "STK", "exchange": "SMART", "currency": "USD"})
    assert explicit.exchange == "SMART" and explicit.currency == "USD"


def test_option_order_command_events_are_handled_like_place_order(monkeypatch):
    completed, failed = [], []
    monkeypatch.setattr("apps.execution.dispatch.record_gateway_command_completed",
                        lambda payload, session: completed.append(payload))
    monkeypatch.setattr("apps.broker_gateway.sync.record_gateway_command_failure",
                        lambda payload, session: failed.append(payload))
    process_snapshot({"event_type": "command.place_option_order.completed",
                      "payload": {"command_id": 7, "command_type": "PLACE_OPTION_ORDER"}})
    process_snapshot({"event_type": "command.failed",
                      "payload": {"command_id": 8, "command_type": "PLACE_OPTION_ORDER", "error": "x"}})
    assert [item["command_id"] for item in completed] == [7]
    assert [item["command_id"] for item in failed] == [8]


@responses.activate
def test_a_child_bound_to_another_kite_user_refuses_the_token_and_it_is_not_kept(client):
    session = make_zerodha_session()
    responses.post(KITE_TOKEN_URL, json={"status": "success", "data": {"user_id": "ZZ9999", "access_token": ACCESS_TOKEN}})
    responses.post(child_url(session, "session/kite-token/"), status=409, json={
        "ok": False, "data": None, "meta": {},
        "error": {"code": "KITE_USER_MISMATCH", "message": "This account belongs to AB1234", "details": {}},
    })
    state, _ = issue_login_state(session.pk)
    params = _redirect_params(client.get("/api/v1/broker/zerodha/callback/", {
        "request_token": "r", "status": "success", "state": state,
    }))
    assert params == {"zerodha_login": "error", "session": str(session.pk), "reason": "KITE_USER_MISMATCH"}
    session.refresh_from_db()
    assert session.encrypted_kite_access_token == "" and session.needs_zerodha_login is True


@responses.activate
def test_finflock_409s_pass_through_unchanged(client):
    session = make_zerodha_session()
    responses.get(child_url(session, "finflock/account/"), status=409, json={
        "ok": False, "data": None, "meta": {},
        "error": {"code": "ACCOUNT_NOT_READY", "message": "Log in with Zerodha first", "details": {"x": 1}},
    })
    result = client.get(f"/api/v1/broker-sessions/{session.pk}/finflock/account/")
    assert result.status_code == 409
    assert result.json()["error"] == {"code": "ACCOUNT_NOT_READY", "message": "Log in with Zerodha first", "details": {"x": 1}}


# --- a child container removed by QCH (for example on an app redeploy) ------------------------------------------------

def _unreachable(*args, **kwargs):
    import requests

    raise requests.ConnectionError("no such host")


def test_monitor_recreates_a_missing_zerodha_child_once_per_cooldown(monkeypatch, django_capture_on_commit_callbacks):
    from apps.broker_gateway.tasks import monitor_broker_sessions

    session = make_zerodha_session(status="CONNECTED", token=ACCESS_TOKEN)
    session.provisioned_at = timezone.now() - timedelta(hours=4)
    session.last_qch_state = {"id": "old", "name": session.child_container_name, "status": "RUNNING"}
    session.save(update_fields=["provisioned_at", "last_qch_state"])
    monkeypatch.setattr("apps.broker_gateway.services.requests.get", _unreachable)
    monkeypatch.setattr("apps.broker_gateway.services.QCHBrokerClient", lambda: FakeQCH())
    queued = []
    monkeypatch.setattr("apps.broker_gateway.tasks.provision_broker_session.delay", queued.append)

    with django_capture_on_commit_callbacks(execute=True):
        first = monitor_broker_sessions()
    session.refresh_from_db()
    assert first[str(session.pk)] == BrokerGatewaySession.Status.STARTING
    assert queued == [str(session.pk)]
    assert session.last_qch_state["status"] == "MISSING"
    assert "recreate_requested_at" in session.last_qch_state
    assert session.commands_enabled is False

    # The next tick, while the recreation is still in flight, neither queues another one nor drops STARTING.
    with django_capture_on_commit_callbacks(execute=True):
        second = monitor_broker_sessions()
    session.refresh_from_db()
    assert second[str(session.pk)] == BrokerGatewaySession.Status.STARTING
    assert queued == [str(session.pk)]

    # Once the cooldown has passed, a session still missing its child is recreated again.
    state = dict(session.last_qch_state)
    state["recreate_requested_at"] = (timezone.now() - timedelta(minutes=10)).isoformat()
    session.status = BrokerGatewaySession.Status.ERROR
    session.last_qch_state = state
    session.save(update_fields=["status", "last_qch_state"])
    with django_capture_on_commit_callbacks(execute=True):
        monitor_broker_sessions()
    assert queued == [str(session.pk), str(session.pk)]


def test_monitor_does_not_recreate_when_auto_recreate_is_off(monkeypatch, settings, django_capture_on_commit_callbacks):
    from apps.broker_gateway.tasks import monitor_broker_sessions

    settings.BROKER_SESSION_AUTO_RECREATE = False
    session = make_zerodha_session(status="CONNECTED", token=ACCESS_TOKEN)
    monkeypatch.setattr("apps.broker_gateway.services.requests.get", _unreachable)
    monkeypatch.setattr("apps.broker_gateway.services.QCHBrokerClient", lambda: FakeQCH())
    queued = []
    monkeypatch.setattr("apps.broker_gateway.tasks.provision_broker_session.delay", queued.append)

    with django_capture_on_commit_callbacks(execute=True):
        monitor_broker_sessions()

    session.refresh_from_db()
    assert session.status == BrokerGatewaySession.Status.ERROR
    assert session.last_qch_state["status"] == "MISSING"
    assert queued == []


def test_recreated_zerodha_child_is_provisioned_and_gets_the_stored_kite_token(monkeypatch):
    session = make_zerodha_session(status="STARTING", token=ACCESS_TOKEN)
    session.provisioned_at = timezone.now() - timedelta(hours=4)
    session.last_qch_state = {"name": session.child_container_name, "status": "MISSING",
                              "recreate_requested_at": timezone.now().isoformat()}
    session.save(update_fields=["provisioned_at", "last_qch_state"])
    qch = FakeQCH()
    pushed = []
    monkeypatch.setattr("apps.broker_gateway.services.requests.get", lambda *a, **k: Answer())
    monkeypatch.setattr(GatewayClient, "health", lambda self: {"connected": False, "mode": "paper"})
    monkeypatch.setattr("apps.broker_gateway.zerodha.child_waiting_for_login", lambda session, state: True)
    monkeypatch.setattr("apps.broker_gateway.zerodha.try_push_kite_token",
                        lambda session, client=None: pushed.append(session.pk) or True)

    assert provision_session(session.pk, qch_client=qch) == BrokerGatewaySession.Status.STARTING

    session.refresh_from_db()
    assert [item["name"] for item in qch.created] == [session.child_container_name]
    assert session.last_qch_state["status"] == "RUNNING"
    assert pushed == [session.pk]


def test_reconnect_of_a_zerodha_session_whose_child_is_gone_recreates_it(client, monkeypatch,
                                                                         django_capture_on_commit_callbacks):
    session = make_zerodha_session(status="CONNECTED", token=ACCESS_TOKEN)
    session.provisioned_at = timezone.now()
    session.save(update_fields=["provisioned_at"])
    monkeypatch.setattr("apps.broker_gateway.services.requests.get", _unreachable)
    monkeypatch.setattr("apps.broker_gateway.services.QCHBrokerClient", lambda: FakeQCH())
    monkeypatch.setattr(GatewayClient, "reconnect", lambda self: pytest.fail("reconnect sent to a missing child"))
    queued = []
    monkeypatch.setattr("apps.broker_gateway.tasks.provision_broker_session.delay", queued.append)

    with django_capture_on_commit_callbacks(execute=True):
        answer = client.post(f"/api/v1/broker-sessions/{session.pk}/reconnect/", data="{}",
                             content_type="application/json")

    assert answer.status_code == 202
    assert answer.json()["data"]["recreating_container"] is True
    assert queued == [str(session.pk)]
    session.refresh_from_db()
    assert session.status == BrokerGatewaySession.Status.STARTING


# --- O12: a child with an out-of-date holiday list ------------------------------------------------------------------

def _holiday_warnings(session):
    session.refresh_from_db()
    return [w["code"] for w in session.last_gateway_state.get("warnings", [])]


def test_a_child_with_a_different_holiday_list_is_flagged(monkeypatch, settings):
    settings.NSE_TRADING_HOLIDAYS = ["2026-12-25", "2027-01-26"]
    session = make_zerodha_session(status="CONNECTED", token=ACCESS_TOKEN)
    _inspectable(monkeypatch, {"connected": True, "mode": "paper", "holidays": ["2026-11-10", "2026-11-24"]})
    monkeypatch.setattr("apps.broker_gateway.services.synchronize_accounts", lambda *a, **k: None)
    monkeypatch.setattr("apps.broker_gateway.sync.sync_events", lambda *a, **k: None)
    container = QCHContainer("child", session.child_container_name, "RUNNING", {})
    inspect_gateway_session(session, qch_client=FakeQCH(), container=container)
    assert _holiday_warnings(session) == ["BROKER_HOLIDAYS_OUT_OF_DATE"]
    message = session.last_gateway_state["warnings"][0]["message"]
    assert "Recreate this broker session outside market hours" in message and "log in to Zerodha again" in message


def test_a_child_with_the_same_holiday_list_is_not_flagged(monkeypatch, settings):
    settings.NSE_TRADING_HOLIDAYS = ["2026-12-25", "2027-01-26"]
    session = make_zerodha_session(status="CONNECTED", token=ACCESS_TOKEN)
    _inspectable(monkeypatch, {"connected": True, "mode": "paper", "holidays": ["2027-01-26", "2026-12-25"]})
    monkeypatch.setattr("apps.broker_gateway.services.synchronize_accounts", lambda *a, **k: None)
    monkeypatch.setattr("apps.broker_gateway.sync.sync_events", lambda *a, **k: None)
    container = QCHContainer("child", session.child_container_name, "RUNNING", {})
    inspect_gateway_session(session, qch_client=FakeQCH(), container=container)
    assert _holiday_warnings(session) == []
