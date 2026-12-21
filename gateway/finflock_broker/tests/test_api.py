import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from django.test import Client

from gateway_service.kite_token import load_credential
from gateway_service.models import GatewayCommand, GatewaySession, KiteCredential, PaperAccount

pytestmark = pytest.mark.django_db
AUTH = {"HTTP_AUTHORIZATION": "Bearer test-token"}
TOKEN = "kite-access-token-abcdef123456"


def post(client, path, body, key=None, **headers):
    extra = {**AUTH, **headers}
    if key:
        extra["HTTP_IDEMPOTENCY_KEY"] = key
    return client.post(f"/api/v1/{path}", data=json.dumps(body), content_type="application/json", **extra)


def token_body(**overrides):
    expires = (datetime.now(timezone.utc) + timedelta(hours=10)).isoformat()
    return {"api_key": "kiteapikey1", "access_token": TOKEN, "user_id": "AB1234", "expires_at": expires, **overrides}


@pytest.fixture
def client():
    return Client()


def test_public_health_and_auth(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/v1/health/").status_code == 401
    assert client.get("/api/v1/health/", HTTP_AUTHORIZATION="Bearer wrong").status_code == 401
    body = client.get("/api/v1/health/", **AUTH).json()
    assert body["ok"] and body["data"]["mode"] == "paper" and body["data"]["connected"] is False


def test_kite_token_requires_auth_and_is_stored_encrypted(client):
    assert client.post("/api/v1/session/kite-token/", data=json.dumps(token_body()),
                       content_type="application/json").status_code == 401
    response = post(client, "session/kite-token/", token_body())
    assert response.status_code == 200, response.content
    data = response.json()["data"]
    assert data == {"connected": False, "user_id": "AB1234", "expires_at": data["expires_at"], "token_version": 1}
    assert TOKEN not in response.content.decode()
    stored = KiteCredential.objects.get(pk=1)
    assert TOKEN not in stored.encrypted_access_token
    assert load_credential().access_token == TOKEN and TOKEN not in repr(load_credential())
    # A retried push of the same token is a no-op; a new token bumps the version (the worker reconnects).
    assert post(client, "session/kite-token/", token_body()).json()["data"]["token_version"] == 1
    assert post(client, "session/kite-token/", token_body(access_token="another-token-123456")).json()["data"]["token_version"] == 2


def test_kite_token_validation(client):
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    assert post(client, "session/kite-token/", token_body(expires_at=past)).status_code == 400
    assert post(client, "session/kite-token/", token_body(access_token="")).status_code == 400
    assert post(client, "session/kite-token/", token_body(user_id="bad id!")).status_code == 400
    # Without expires_at the token lives until the next 06:00 IST.
    data = post(client, "session/kite-token/", token_body(expires_at=None)).json()["data"]
    assert datetime.fromisoformat(data["expires_at"]) > datetime.now(timezone.utc)


def test_kite_token_for_another_user_is_refused(client):
    PaperAccount.objects.create(account_id="FFP-AB1234", user_id="AB1234", initial_capital=1, cash=1)
    response = post(client, "session/kite-token/", token_body(user_id="ZZ9999"))
    assert response.status_code == 409 and response.json()["error"]["code"] == "KITE_USER_MISMATCH"


def test_readyz_waits_for_login(client, settings):
    settings.BROKER_ADAPTER = "finflock"
    response = client.get("/readyz")
    assert response.status_code == 503 and response.json()["error"]["details"]["status"] == "waiting_for_login"
    post(client, "session/kite-token/", token_body())
    assert client.get("/readyz").json()["error"]["details"]["status"] == "broker_connecting"
    GatewaySession.objects.create(pk=1, state="CONNECTED", reconciled=True, mode="paper", token_version=1)
    assert client.get("/readyz").status_code == 200
    health = client.get("/api/v1/health/", **AUTH).json()["data"]
    assert health["connected"] is True and health["kite_login"]["valid"] is True
    # An expired token means waiting for login again.
    KiteCredential.objects.filter(pk=1).update(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert client.get("/readyz").json()["error"]["details"]["status"] == "waiting_for_login"
    assert client.get("/api/v1/health/", **AUTH).json()["data"]["connected"] is False


def test_combo_orders_are_rejected(client):
    response = post(client, "options/combo-orders/", {"internal_id": "c1"}, key="k-combo")
    assert response.status_code == 400 and response.json()["error"]["code"] == "COMBO_NOT_SUPPORTED"
    assert not GatewayCommand.objects.exists()


def test_order_command_idempotency(client):
    body = {"internal_id": "o-1", "account": "FFP-AB1234", "conid": 123, "side": "BUY", "quantity": "75",
            "order_type": "LMT", "limit_price": "100", "time_in_force": "DAY"}
    assert post(client, "orders/", body).json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    first = post(client, "orders/", body, key="session:x:o-1")
    second = post(client, "orders/", body, key="session:x:o-1")
    assert first.status_code == second.status_code == 202
    assert first.json()["data"]["command_id"] == second.json()["data"]["command_id"]
    conflict = post(client, "orders/", {**body, "quantity": "150"}, key="session:x:o-1")
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    detail = client.get(f"/api/v1/commands/{first.json()['data']['command_id']}/", **AUTH).json()["data"]
    assert detail["status"] == "PENDING" and detail["command_type"] == "PLACE_ORDER"
    state = client.get("/api/v1/orders/o-1/state/", **AUTH).json()["data"]
    assert state["commands"][0]["command_type"] == "PLACE_ORDER" and state["non_submission_established"] is False


def test_events_and_ack(client):
    from gateway_service.services import persist_event
    persist_event("a", "snapshot.accounts", {"value": []})
    persist_event("b", "market.raw", {"x": 1})
    rows = client.get("/api/v1/events/?after=0", **AUTH).json()
    assert [r["event_type"] for r in rows["data"]] == ["snapshot.accounts", "market.raw"]
    assert rows["meta"]["next_sequence"] == rows["data"][-1]["id"]
    ack = post(client, "events/ack/", {"sequence": rows["meta"]["next_sequence"]}, key="ack-1").json()["data"]
    assert ack["acknowledged"] == 2


def test_option_quotes_mode_must_match(client):
    body = {"mode": "live", "contracts": [{"conid": 1, "asset_class": "OPT"}]}
    assert post(client, "options/quotes/", body, key="q1").status_code == 400
    assert post(client, "options/quotes/", {**body, "mode": "paper"}, key="q2").status_code == 202


def test_finflock_account_endpoints(client, make_executor, market):
    assert client.get("/api/v1/finflock/account/", **AUTH).json()["error"]["code"] == "ACCOUNT_NOT_READY"
    make_executor()
    view = client.get("/api/v1/finflock/account/", **AUTH).json()["data"]
    for key in ("account_id", "mode", "currency", "initial_capital", "cash", "available_funds", "margin_used",
                "realised_pnl", "unrealised_pnl", "charges_today", "charges_total", "net_liquidation", "positions",
                "recent_fills", "ledger"):
        assert key in view, key
    assert view["account_id"] == "FFP-AB1234" and view["currency"] == "INR" and view["cash"] == "1000000.00"
    first = post(client, "finflock/capital/", {"amount": "50000"}, key="cap-1")
    again = post(client, "finflock/capital/", {"amount": "50000"}, key="cap-1")
    assert first.status_code == again.status_code == 200
    assert PaperAccount.objects.get().cash == D("1050000")  # applied once
    assert post(client, "finflock/capital/", {"amount": "1"}, key="cap-1").status_code == 409
    assert post(client, "finflock/reset/", {"initial_capital": "300000"}).json()["data"]["cash"] == "300000.00"
    assert post(client, "finflock/capital/", {}).status_code == 400


def test_finflock_reset_refused_with_open_orders(client, make_executor, market):
    from .conftest import INFY, order
    ex = make_executor()
    market.set_quote(INFY, 1500, bids=[(1499.5, 100)], asks=[(1500, 100)])
    ex.place(order(INFY, "BUY", 5, "LMT", limit=1400))
    response = post(client, "finflock/reset/", {"initial_capital": "300000"})
    assert response.status_code == 409 and response.json()["error"]["code"] == "FFP_ORDERS_OPEN"


def test_paper_only_endpoints_in_live_mode(client, settings):
    settings.FINFLOCK_MODE = "live"
    assert client.get("/api/v1/finflock/account/", **AUTH).json()["error"]["code"] == "PAPER_ONLY"


def test_health_and_diagnostics_report_the_holiday_list(client, monkeypatch):
    monkeypatch.setenv("NSE_TRADING_HOLIDAYS", "2026-12-25,2027-01-26")
    for path in ("health/", "diagnostics/"):
        data = client.get(f"/api/v1/{path}", **AUTH).json()["data"]
        assert data["holidays"] == ["2026-12-25", "2027-01-26"]
