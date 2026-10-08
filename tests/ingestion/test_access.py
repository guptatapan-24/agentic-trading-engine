"""Feature flag, operator staff auth and runner token auth."""
import pytest
from django.test import Client

from apps.audit.models import AuditEvent
from apps.ingestion.models import IngestionRun
from tests.ingestion.helpers import BASE, TOKEN, auth, heartbeat, post, start_run

OPERATOR_GETS = ["status/", "runs/", "runs/1/"]
RUNNER_POSTS = ["runner/heartbeat/", "runner/claim/", "runner/runs/1/events/", "runner/runs/1/complete/"]



@pytest.mark.parametrize("path", OPERATOR_GETS)
def test_disabled_operator_endpoints_return_503(db, settings, staff_client, path):
    settings.INGESTION_ENABLED = False
    response = staff_client.get(BASE + path)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "INGESTION_DISABLED"


def test_disabled_operator_post_returns_503_even_unauthenticated(db, settings, anon_client):
    settings.INGESTION_ENABLED = False
    response = post(anon_client, "runs/", {}, HTTP_IDEMPOTENCY_KEY="k")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "INGESTION_DISABLED"


@pytest.mark.parametrize("path", RUNNER_POSTS)
def test_disabled_runner_endpoints_return_503(db, settings, runner_client, path):
    settings.INGESTION_ENABLED = False
    response = post(runner_client, path, {"runner_id": "r"}, **auth())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "INGESTION_DISABLED"


@pytest.mark.parametrize("path", OPERATOR_GETS)
def test_operator_get_requires_login(db, anon_client, path):
    assert anon_client.get(BASE + path).status_code == 401


@pytest.mark.parametrize("path", OPERATOR_GETS)
def test_operator_get_rejects_non_staff(db, plain_user_client, path):
    response = plain_user_client.get(BASE + path)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ADMIN_REQUIRED"


def test_operator_post_requires_staff(db, anon_client, plain_user_client):
    assert start_run(anon_client).status_code == 401
    assert start_run(plain_user_client).status_code == 403
    assert IngestionRun.objects.count() == 0


def test_operator_post_enforces_csrf_like_other_staff_endpoints(db, django_user_model):
    user = django_user_model.objects.create_user("csrf", password="pw", is_staff=True)
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    assert start_run(client).status_code == 403


def test_runner_post_needs_no_csrf_but_needs_the_token(db):
    client = Client(enforce_csrf_checks=True)
    assert heartbeat(client).status_code == 200
    assert post(client, "runner/heartbeat/", {"runner_id": "r"}).status_code == 401


@pytest.mark.parametrize("header", [{}, {"HTTP_AUTHORIZATION": "Bearer wrong"}, {"HTTP_AUTHORIZATION": TOKEN},
                                    {"HTTP_AUTHORIZATION": "Basic " + TOKEN}, {"HTTP_AUTHORIZATION": "Bearer "}])
@pytest.mark.parametrize("path", RUNNER_POSTS)
def test_runner_endpoints_reject_bad_tokens(db, runner_client, path, header):
    response = post(runner_client, path, {"runner_id": "r"}, **header)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "RUNNER_UNAUTHORIZED"


@pytest.mark.parametrize("sent", ["", "Bearer ", "Bearer  ", "Bearer null"])
@pytest.mark.parametrize("path", RUNNER_POSTS)
def test_empty_configured_token_rejects_everything(db, settings, runner_client, path, sent):
    settings.INGESTION_RUNNER_TOKEN = ""
    response = post(runner_client, path, {"runner_id": "r"}, HTTP_AUTHORIZATION=sent)
    assert response.status_code == 401


def test_staff_session_cannot_call_runner_endpoints(staff_client):
    assert post(staff_client, "runner/heartbeat/", {"runner_id": "r"}).status_code == 401


def test_runner_token_cannot_call_operator_endpoints(db, runner_client):
    assert runner_client.get(BASE + "status/", **auth()).status_code == 401


def test_token_is_never_returned_or_stored(db, staff_client, runner_client, caplog):
    heartbeat(runner_client)
    body = staff_client.get(BASE + "status/").content.decode()
    assert TOKEN not in body
    start_run(staff_client)
    assert TOKEN not in str(list(AuditEvent.objects.values_list("data", flat=True)))
    assert TOKEN not in caplog.text


def test_flag_defaults_to_off_in_settings_source():
    import pathlib
    source = (pathlib.Path(__file__).resolve().parents[2] / "config" / "settings.py").read_text(encoding="utf-8")
    assert 'os.getenv("INGESTION_ENABLED", "false")' in source


def test_open_mode_lets_anyone_use_the_operator_endpoints_but_not_the_runner_ones(db, settings, anon_client, runner_client):
    settings.INGESTION_REQUIRE_STAFF = False
    heartbeat(runner_client)
    assert anon_client.get(BASE + "status/").status_code == 200
    assert anon_client.get(BASE + "runs/").status_code == 200
    started = start_run(anon_client)
    assert started.status_code == 202 and started.json()["data"]["run"]["requested_by"] == "operator"
    # runner endpoints still need the bearer token, and the feature flag still applies
    assert post(anon_client, "runner/heartbeat/", {"runner_id": "x"}).status_code == 401
    settings.INGESTION_ENABLED = False
    assert anon_client.get(BASE + "status/").status_code == 503


def test_staff_is_required_by_default_in_code():
    import pathlib
    source = (pathlib.Path(__file__).resolve().parents[2] / "config" / "settings.py").read_text(encoding="utf-8")
    assert 'os.getenv("INGESTION_REQUIRE_STAFF", "true")' in source
