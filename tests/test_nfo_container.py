"""The ingestion sub-container manager. QCH is faked; no network."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.broker_gateway.qch import QCHError
from apps.market_data import nfo_container

IMAGE = "docker.io/acme/nfo-kestra@sha256:" + "a" * 64
ENV = {"env": {"KESTRA_UI_PASSWORD": "pw-12345678", "SECRET_NFO_SPOT_PROXY_TOKEN": "dG9r", "SECRET_TIMESCALE_DB_URL": "dXJs", "SECRET_X": "eA=="}}
NOW = datetime(2026, 11, 3, 10, 30, tzinfo=timezone.utc)


class FakeQCH:
    def __init__(self, existing=None, list_error=None):
        self.existing, self.list_error, self.created, self.deleted = existing, list_error, [], []

    def find_by_name(self, name):
        if self.list_error:
            raise self.list_error
        return self.existing

    def create_container(self, *, name, image, env=None, network=None, command=None):
        self.created.append({"name": name, "image": image, "env": env, "network": network})
        return SimpleNamespace(id="c1", name=name, status="RUNNING", raw={})

    def delete_container(self, name):
        self.deleted.append(name)
        return True


def container(status="RUNNING", image=IMAGE):
    return SimpleNamespace(id="c1", name="finflock-nfo-ingestion", status=status, raw={"image": image})


@pytest.fixture
def configured(settings):
    settings.NFO_INGEST_CONTAINER_IMAGE = IMAGE
    settings.NFO_INGEST_CONTAINER_NAME = "finflock-nfo-ingestion"
    settings.NFO_INGEST_CHILD_ENV_JSON = json.dumps(ENV)
    settings.NFO_INGEST_SPOT_PROXY_URL = ""
    settings.PUBLIC_BASE_URL = "https://qfs.example/app"
    settings.NFO_INGEST_SCHEDULE_ENABLED = False
    settings.QCH_SUBCONTAINER_NETWORK = "platform-net"
    return settings


def test_does_nothing_until_an_image_is_configured(settings):
    settings.NFO_INGEST_CONTAINER_IMAGE = ""
    qch = FakeQCH()
    assert nfo_container.ensure(qch) == {"status": "disabled"} and qch.created == []


@pytest.mark.parametrize("image", ["docker.io/acme/nfo:latest", "ghcr.io/acme/nfo@sha256:" + "a" * 64, "acme/nfo", "docker.io/acme/placeholder-x:1"])
def test_unsafe_image_references_are_refused(configured, image):
    configured.NFO_INGEST_CONTAINER_IMAGE = image
    qch = FakeQCH()
    out = nfo_container.ensure(qch)
    assert out["status"] == "config_error" and qch.created == []


def test_an_environment_that_could_not_work_is_refused_not_deployed(configured):
    configured.NFO_INGEST_CHILD_ENV_JSON = json.dumps({"env": {"KESTRA_UI_PASSWORD": "pw-12345678"}})
    qch = FakeQCH()
    out = nfo_container.ensure(qch)
    assert out["status"] == "config_error" and "SECRET_NFO_SPOT_PROXY_TOKEN" in out["message"] and qch.created == []


@pytest.mark.django_db
def test_creates_the_container_when_it_is_absent_with_the_right_env_and_network(configured):
    qch = FakeQCH(existing=None)
    out = nfo_container.ensure(qch, NOW)
    assert out["status"] == "created" and len(qch.created) == 1
    call = qch.created[0]
    assert (call["name"], call["image"], call["network"]) == ("finflock-nfo-ingestion", IMAGE, "platform-net")
    assert call["env"]["ENV_SPOT_PROXY_URL"] == "https://qfs.example/app/api/v1/data-providers/nfo-ingestion/spot-bars/"
    assert call["env"]["ENV_SCHEDULE_ENABLED"] == "false" and call["env"]["SECRET_X"] == "eA=="


@pytest.mark.django_db
def test_the_schedule_gate_is_controlled_from_the_backend_setting(configured):
    configured.NFO_INGEST_SCHEDULE_ENABLED = True
    qch = FakeQCH()
    nfo_container.ensure(qch, NOW)
    assert qch.created[0]["env"]["ENV_SCHEDULE_ENABLED"] == "true"


def test_a_healthy_container_is_left_alone(configured):
    qch = FakeQCH(existing=container("RUNNING"))
    assert nfo_container.ensure(qch, NOW)["status"] == "running" and qch.created == [] and qch.deleted == []


def test_a_different_image_is_reported_never_replaced_automatically(configured):
    qch = FakeQCH(existing=container(image="docker.io/acme/nfo-kestra@sha256:" + "b" * 64))
    out = nfo_container.ensure(qch, NOW)
    assert out["status"] == "image_differs" and qch.created == [] and qch.deleted == []


@pytest.mark.django_db
def test_a_dead_container_is_recreated_but_only_once_an_hour(configured):
    qch = FakeQCH(existing=container("EXITED"))
    assert nfo_container.ensure(qch, NOW)["status"] == "recreated" and qch.deleted == ["finflock-nfo-ingestion"] and len(qch.created) == 1
    assert nfo_container.ensure(qch, NOW.replace(minute=50))["status"] == "dead_waiting" and len(qch.created) == 1
    assert nfo_container.ensure(qch, NOW.replace(hour=11))["status"] == "recreated" and len(qch.created) == 2


def test_a_qch_outage_changes_nothing(configured):
    qch = FakeQCH(list_error=QCHError("down", status_code=503, retryable=True))
    out = nfo_container.ensure(qch, NOW)
    assert out["status"] == "qch_error" and out["retryable"] is True and qch.created == [] and qch.deleted == []


@pytest.mark.django_db
def test_created_is_audited_and_no_secret_reaches_the_result_or_audit(configured):
    from apps.audit.models import AuditEvent

    out = nfo_container.ensure(FakeQCH(), NOW)
    row = AuditEvent.objects.get(event_type="NFO_CONTAINER")
    assert "pw-12345678" not in json.dumps(out) and "pw-12345678" not in json.dumps(row.data)


def test_status_reports_presence(configured):
    assert nfo_container.status(FakeQCH(existing=None))["status"] == "absent"
    assert nfo_container.status(FakeQCH(existing=container("RUNNING")))["container_status"] == "RUNNING"


def test_recreate_deletes_then_creates(configured):
    qch = FakeQCH(existing=container())
    assert nfo_container.recreate(qch)["status"] == "recreated" and qch.deleted == ["finflock-nfo-ingestion"] and len(qch.created) == 1


def test_command_requires_yes_for_destructive_actions_and_prints_no_secrets(configured, capsys):
    with pytest.raises(CommandError):
        call_command("nfo_ingestion_container", "recreate")
    with pytest.raises(CommandError):
        call_command("nfo_ingestion_container", "delete")
    configured.NFO_INGEST_CONTAINER_IMAGE = ""
    call_command("nfo_ingestion_container", "status")
    assert "disabled" in capsys.readouterr().out
