import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from gateway_service.modes import normalize_trading_mode

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)


def required_environment(name):
    value = os.getenv(name, "")
    if not value.strip():
        raise ImproperlyConfigured(f"{name} is required")
    return value


SECRET_KEY = required_environment("DJANGO_SECRET_KEY")
DEBUG = False
ALLOWED_HOSTS = ["*"]
USE_X_FORWARDED_HOST = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
INSTALLED_APPS = ["django.contrib.contenttypes", "gateway_service"]
MIDDLEWARE = ["django.middleware.security.SecurityMiddleware", "django.middleware.common.CommonMiddleware"]
ROOT_URLCONF = "config.urls"
TEMPLATES = []
WSGI_APPLICATION = "config.wsgi.application"
# One database per broker session: Postgres when FINFLOCK_POSTGRES_HOST is set, SQLite otherwise (local runs,
# tests). Only the FINFLOCK_POSTGRES_* names the Backend sends are read: the hosting platform injects its own
# POSTGRES_* into every sub-container, which points at the app's shared database, where the IB Gateway child's
# tables (same app label, older schema) already sit.
if os.getenv("FINFLOCK_POSTGRES_HOST", "").strip():
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": os.environ["FINFLOCK_POSTGRES_HOST"].strip(),
        "PORT": os.getenv("FINFLOCK_POSTGRES_PORT", "5432"),
        "NAME": required_environment("FINFLOCK_POSTGRES_DB"),
        "USER": required_environment("FINFLOCK_POSTGRES_USER"),
        "PASSWORD": required_environment("FINFLOCK_POSTGRES_PASSWORD"),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {"connect_timeout": 10},
    }}
    # The platform allows neither CREATE DATABASE nor CREATE SCHEMA, so this session's tables share the platform's
    # database with the Backend's and the IB Gateway child's; a per-session table prefix keeps them apart
    # (config/table_prefix.py, errorfixx.md F13).
    DATABASES["default"]["ENGINE"] = "config.prefixed_postgresql"
    from config import table_prefix
    table_prefix.install(required_environment("FINFLOCK_POSTGRES_TABLE_PREFIX").strip())
    # Explicit index names gain the prefix and so exceed Django's portable 30-character limit; PostgreSQL allows 63.
    SILENCED_SYSTEM_CHECKS = ["models.E034"]
else:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.getenv("GATEWAY_DB_PATH", str(BASE_DIR / "finflock.sqlite3")),
        "CONN_MAX_AGE": 60,
        "OPTIONS": {"timeout": 20},
    }}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "UTC"

GATEWAY_SERVICE_TOKEN = required_environment("GATEWAY_SERVICE_TOKEN")
FINFLOCK_MODE = normalize_trading_mode(os.getenv("FINFLOCK_MODE", "paper"))
BROKER_ADAPTER = os.getenv("BROKER_ADAPTER", "finflock").strip()
if BROKER_ADAPTER not in {"finflock", "mock"}:
    raise ImproperlyConfigured("BROKER_ADAPTER must be exactly finflock or mock")
FINFLOCK_CACHE_DIR = Path(os.getenv("FINFLOCK_CACHE_DIR", "/data/kite"))
# Synthetic Kite market (broker/finflock/simulator.py) for testing without Zerodha. PAPER only.
FINFLOCK_KITE_SIMULATOR = os.getenv("FINFLOCK_KITE_SIMULATOR", "false").strip().lower() in {"1", "true", "yes", "on"}
if FINFLOCK_KITE_SIMULATOR and FINFLOCK_MODE != "paper":
    raise ImproperlyConfigured("FINFLOCK_KITE_SIMULATOR is allowed only with FINFLOCK_MODE=paper")
if FINFLOCK_KITE_SIMULATOR and not (BASE_DIR / "broker" / "finflock" / "simulator.py").is_file():
    raise ImproperlyConfigured("FINFLOCK_KITE_SIMULATOR needs broker/finflock/simulator.py, which the image leaves out: mount it (docker-compose.sim.yml)")
FINFLOCK_RISK_FREE_RATE = float(os.getenv("FINFLOCK_RISK_FREE_RATE", "0.065"))
# How long POST session/kite-token/ waits for the worker to reconnect before answering.
FINFLOCK_TOKEN_CONNECT_WAIT_SECONDS = max(0.0, float(os.getenv("FINFLOCK_TOKEN_CONNECT_WAIT_SECONDS", "5")))
# Port checks in /readyz (gunicorn 8001, nginx 8080). Off only in unit tests.
GATEWAY_READINESS_PORT_CHECKS = os.getenv("GATEWAY_READINESS_PORT_CHECKS", "true").strip().lower() in {"1", "true", "yes", "on"}

BROKER_REFRESH_SECONDS = max(2, int(os.getenv("BROKER_REFRESH_SECONDS", "5")))
GATEWAY_EVENT_RETENTION_DAYS = int(os.getenv("GATEWAY_EVENT_RETENTION_DAYS", "7"))
GATEWAY_HEALTH_RETENTION_DAYS = int(os.getenv("GATEWAY_HEALTH_RETENTION_DAYS", "7"))
# Acknowledged snapshot.* events (one of each per refresh, ~112k rows a day) are kept this long; the newest of each
# type is always kept. Other acknowledged events keep GATEWAY_EVENT_RETENTION_DAYS.
GATEWAY_SNAPSHOT_RETENTION_HOURS = max(1, int(os.getenv("GATEWAY_SNAPSHOT_RETENTION_HOURS", "6")))
# Compaction runs inside the broker worker loop, so it stays small (GATEWAY_COMPACTION_BATCH_SIZE) and frequent:
# 1000 rows every 5 minutes is ~288k a day, well above what the refresh writes.
GATEWAY_COMPACTION_SECONDS = max(300, int(os.getenv("GATEWAY_COMPACTION_SECONDS", "300")))
GATEWAY_COMPACTION_BATCH_SIZE = int(os.getenv("GATEWAY_COMPACTION_BATCH_SIZE", "1000"))
GATEWAY_CONTRACT_SEARCH_MAX_RESULTS = max(1, min(50, int(os.getenv("GATEWAY_CONTRACT_SEARCH_MAX_RESULTS", "12"))))
GATEWAY_DATA_COMMAND_MAX_AGE_SECONDS = max(0, float(os.getenv("GATEWAY_DATA_COMMAND_MAX_AGE_SECONDS", "50")))
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"stderr": {"class": "logging.StreamHandler"}},
    "loggers": {
        "django.request": {"handlers": ["stderr"], "level": "ERROR", "propagate": False},
        "gateway_service.timing": {"handlers": ["stderr"], "level": "INFO", "propagate": False},
    },
    "root": {"handlers": ["stderr"], "level": "WARNING"},
}
