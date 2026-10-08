import pytest
from django.test import Client

from tests.ingestion.helpers import TOKEN


@pytest.fixture(autouse=True)
def ingestion_enabled(settings):
    settings.INGESTION_ENABLED = True
    settings.INGESTION_RUNNER_TOKEN = TOKEN
    settings.INGESTION_REQUIRE_STAFF = True
    settings.INGESTION_HEARTBEAT_MAX_AGE_SECONDS = 30
    settings.INGESTION_LEASE_SECONDS = 120
    settings.INGESTION_MAX_ATTEMPTS = 3
    settings.INGESTION_PENDING_TIMEOUT_SECONDS = 600


@pytest.fixture
def staff_client(db, django_user_model):
    user = django_user_model.objects.create_user("operator", password="pw", is_staff=True)
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def plain_user_client(db, django_user_model):
    user = django_user_model.objects.create_user("viewer", password="pw", is_staff=False)
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def anon_client():
    return Client()


@pytest.fixture
def runner_client():
    return Client()
