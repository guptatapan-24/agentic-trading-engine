import json

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_login_gate_on")]

STRONG = "Station-Pass-2026"


@pytest.fixture
def _login_gate_on():
    cache.clear()
    with override_settings(API_LOGIN_REQUIRED=True):
        yield
    cache.clear()


def _post(client, path, payload):
    return client.post(path, data=json.dumps(payload), content_type="application/json")


def test_anonymous_api_request_is_rejected_with_envelope(client):
    res = client.get("/api/v1/system/")
    assert res.status_code == 401
    body = res.json()
    assert body["ok"] is False and body["error"]["code"] == "AUTHENTICATION_REQUIRED"


def test_slashless_api_path_is_also_gated(client):
    assert client.get("/api/v1/system").status_code == 401


def test_health_and_root_paths_stay_open(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/v1/auth/session/").status_code == 200


def test_session_status_reports_anonymous(client):
    data = client.get("/api/v1/auth/session/").json()["data"]
    assert data == {"is_authenticated": False, "is_admin": False, "username": ""}


def test_signup_logs_in_and_opens_the_api(client):
    res = _post(client, "/api/v1/auth/signup/", {"username": "trader1", "email": "t@example.com", "password": STRONG})
    assert res.status_code == 201
    assert res.json()["data"]["is_authenticated"] is True
    assert client.get("/api/v1/system/").status_code == 200
    assert get_user_model().objects.get(username="trader1").is_staff is False


def test_non_staff_user_can_log_in_and_log_out(client):
    get_user_model().objects.create_user(username="desk", password=STRONG)
    res = _post(client, "/api/v1/auth/session/", {"username": "desk", "password": STRONG})
    assert res.status_code == 200 and res.json()["data"]["username"] == "desk"
    assert client.get("/api/v1/system/").status_code == 200
    assert client.delete("/api/v1/auth/session/").status_code == 200
    assert client.get("/api/v1/system/").status_code == 401


def test_wrong_password_is_rejected(client):
    get_user_model().objects.create_user(username="desk", password=STRONG)
    res = _post(client, "/api/v1/auth/session/", {"username": "desk", "password": "nope"})
    assert res.status_code == 401 and res.json()["error"]["code"] == "AUTHENTICATION_FAILED"


def test_inactive_user_cannot_log_in(client):
    get_user_model().objects.create_user(username="gone", password=STRONG, is_active=False)
    assert _post(client, "/api/v1/auth/session/", {"username": "gone", "password": STRONG}).status_code == 401


def test_duplicate_username_is_case_insensitive(client):
    get_user_model().objects.create_user(username="Desk", password=STRONG)
    res = _post(client, "/api/v1/auth/signup/", {"username": "desk", "password": STRONG})
    assert res.status_code == 409 and res.json()["error"]["code"] == "USERNAME_TAKEN"


@pytest.mark.parametrize("payload, field", [
    ({"username": "ab", "password": STRONG}, "username"),
    ({"username": "bad name!", "password": STRONG}, "username"),
    ({"username": "trader2", "password": "short"}, "password"),
    ({"username": "trader2", "password": "12345678901"}, "password"),
    ({"username": "trader2", "password": STRONG, "email": "not-an-email"}, "email"),
])
def test_signup_validation_errors(client, payload, field):
    res = _post(client, "/api/v1/auth/signup/", payload)
    assert res.status_code == 400
    assert field in res.json()["error"]["details"]
    assert not get_user_model().objects.filter(username=payload["username"]).exists()


def test_signup_requires_post(client):
    assert client.get("/api/v1/auth/signup/").status_code == 405


@override_settings(AUTH_LOGIN_RATE_PER_MINUTE=3)
def test_login_attempts_are_throttled(client):
    codes = [_post(client, "/api/v1/auth/session/", {"username": "x", "password": "y"}).status_code for _ in range(5)]
    assert codes[:3] == [401, 401, 401] and codes[-1] == 429


def test_preflight_options_is_not_blocked(client):
    res = client.options("/api/v1/orders/")
    assert res.status_code != 401


@override_settings(API_LOGIN_REQUIRED=False)
def test_gate_switch_off_restores_open_api(client):
    assert client.get("/api/v1/system/").status_code == 200
