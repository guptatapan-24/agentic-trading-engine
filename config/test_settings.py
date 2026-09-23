from .settings import *  # noqa: F403,F401


DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}
APP_BASE_PATH = ""
FORCE_SCRIPT_NAME = None
PUBLIC_BASE_URL = ""
KAFKA_ENABLED = False
EXECUTION_ACTIVATION_PREFLIGHT_ENABLED = False
EXECUTION_REGISTER_ADV_INPUT = False
EXECUTION_ADV_TIMEFRAME = "1d"
BROKER_SESSION_ENCRYPTION_KEY = "backend-test-encryption-key"
# Heartbeat write coalescing keeps its "when did I last write" state in the
# process, not the database. Tests roll the database back between cases but the
# process survives, so a throttled second case would find no row. 0 disables it.
EXECUTION_WORKER_HEARTBEAT_WRITE_INTERVAL_SECONDS = 0
