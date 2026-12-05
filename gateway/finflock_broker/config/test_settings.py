import os
import tempfile

os.environ["DJANGO_SECRET_KEY"] = "finflock-unit-test-django-secret"
os.environ["GATEWAY_SERVICE_TOKEN"] = "test-token"
os.environ["BROKER_ADAPTER"] = "mock"
os.environ["FINFLOCK_MODE"] = "paper"
os.environ["FINFLOCK_TOKEN_CONNECT_WAIT_SECONDS"] = "0"
os.environ["GATEWAY_READINESS_PORT_CHECKS"] = "false"
os.environ.setdefault("FINFLOCK_CACHE_DIR", tempfile.mkdtemp(prefix="finflock-test-cache-"))
os.environ.pop("FINFLOCK_POSTGRES_HOST", None)

from .settings import *  # noqa: F403,E402
