"""Runner configuration. Everything comes from the environment (and one env file) so the machine can change."""
from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

RUNNER_DIR = Path(__file__).resolve().parent
LOCALHOSTS = {"localhost", "127.0.0.1", "::1"}


class ConfigError(Exception):
    pass


def _int(env, name, default):
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None


def validate_backend_base(value):
    """Return the base URL without a trailing slash. A bearer token travels in every call, so no plain http."""
    value = (value or "").strip().rstrip("/")
    if not value:
        raise ConfigError("BACKEND_API_BASE is not set (include any APP_BASE_PATH prefix)")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError("BACKEND_API_BASE must be an http(s) URL")
    if parsed.scheme == "http" and parsed.hostname not in LOCALHOSTS:
        raise ConfigError("BACKEND_API_BASE must use https (plain http is allowed for localhost only)")
    return value


@dataclass(frozen=True)
class RunnerConfig:
    env_file: Path
    backend_api_base: str
    runner_token: str
    runner_id: str
    work_dir: Path
    tws_host: str
    tws_port: int
    tws_client_id: int
    tws_probe_client_id: int
    netbird_check: bool
    db_url: str
    status_db_url: str
    heartbeat_seconds: float = 10.0
    listing_seconds: float = 60.0
    probe_seconds: float = 60.0
    probe_timeout: float = 8.0
    claim_seconds: float = 3.0
    max_local_scratch_gb: float = 2.0
    stable_file_seconds: int = 120
    stability_wait_seconds: float = 300.0

    @property
    def input_dir(self):
        return self.work_dir / "input"

    @property
    def scratch_dir(self):
        return self.work_dir / "scratch"

    @property
    def quarantine_dir(self):
        return self.work_dir / "quarantine"

    @property
    def ledger_path(self):
        return self.work_dir / "ledger.jsonl"

    def secrets(self):
        """Literal values that must never appear in a log line or in anything sent to the backend."""
        values = [self.runner_token, self.db_url, self.status_db_url]
        for url in (self.db_url, self.status_db_url):
            if url:
                values.append(urlparse(url).password or "")
        for name in ("DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN", "DROPBOX_APP_KEY", "GDF_DROPBOX_SHARED_LINK"):
            values.append(os.environ.get(name, ""))
        return [v for v in values if v and len(v) >= 6]


def load_config(env_file=None, env=None, *, require_backend=True):
    """Load the env file first (the Dropbox acquirer reads os.environ directly), then validate."""
    path = Path(env_file or os.environ.get("ENV_FILE") or RUNNER_DIR / ".env").expanduser().resolve()
    os.environ["ENV_FILE"] = str(path)  # nfo_pipeline.config.database_url reads the same file
    if path.is_file():
        load_dotenv(path, override=False)
    env = os.environ if env is None else env
    base = env.get("BACKEND_API_BASE", "")
    base = validate_backend_base(base) if (require_backend or base.strip()) else ""
    token = (env.get("INGESTION_RUNNER_TOKEN") or "").strip()
    if require_backend and not token:
        raise ConfigError("INGESTION_RUNNER_TOKEN is not set")
    tws_client_id = _int(env, "TWS_CLIENT_ID", 9241)
    probe_client_id = _int(env, "TWS_PROBE_CLIENT_ID", 9242)
    if tws_client_id == probe_client_id:
        raise ConfigError("TWS_PROBE_CLIENT_ID must differ from TWS_CLIENT_ID (the ingestion client id)")
    switch = (env.get("NETBIRD_CHECK") or "on").strip().lower()
    if switch not in ("on", "off"):
        raise ConfigError("NETBIRD_CHECK must be on or off")
    db_url = (env.get("TIMESCALE_DB_URL") or "").strip()
    work = Path(env.get("RUNNER_WORK_DIR") or RUNNER_DIR / "work").expanduser().resolve()
    return RunnerConfig(
        env_file=path, backend_api_base=base, runner_token=token,
        runner_id=(env.get("RUNNER_ID") or f"{socket.gethostname()}-nfo").strip(), work_dir=work,
        tws_host=(env.get("TWS_HOST") or "127.0.0.1").strip(), tws_port=_int(env, "TWS_PORT", 7497),
        tws_client_id=tws_client_id, tws_probe_client_id=probe_client_id, netbird_check=switch == "on",
        db_url=db_url, status_db_url=(env.get("TIMESCALE_STATUS_DB_URL") or "").strip() or db_url)
