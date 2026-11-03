"""Keeps the nightly ingestion's sub-container (`kestra/prod`) alive, created through QCH like the IB Gateway children.

The Backend already holds the QCH credentials and the client, so this is how the ingestion container is "hosted as a
sub-container" without anyone touching QCH by hand. A layer on top: it never touches the trading flow, and it is a no-op
until NFO_INGEST_CONTAINER_IMAGE is set.

Rules (deliberately conservative, because the container holds the ingestion's secrets and talks to the strategy's gateway):
* creates the container ONLY when QCH lists it as absent; QCH's listing is known to flap, and `create_container` already
  resolves a name conflict by returning the existing child, so a false "absent" cannot create a duplicate;
* never replaces a healthy container by itself (a new image is rolled out with `manage.py nfo_ingestion_container recreate`);
* a container reported dead is recreated at most once per clock hour (no restart loops);
* secrets only travel in the QCH create call; they are never logged, returned or stored here.
"""
import json
import logging
import re
from datetime import datetime, timezone
from types import SimpleNamespace

from django.conf import settings

logger = logging.getLogger(__name__)

DEAD_STATES = {"EXITED", "STOPPED", "FAILED", "ERROR", "DEAD", "TERMINATED", "UNKNOWN_FAILED"}
REQUIRED_ENV = ("KESTRA_UI_PASSWORD", "SECRET_NFO_SPOT_PROXY_TOKEN", "SECRET_TIMESCALE_DB_URL")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
SPOT_PATH = "/api/v1/data-providers/nfo-ingestion/spot-bars/"


class ContainerConfigError(ValueError):
    pass


def configuration():
    """The desired container, or None while the feature is off. Raises ContainerConfigError for an unusable configuration."""
    from apps.broker_gateway.configuration import GatewayImageConfigurationError, parse_docker_hub_image_reference

    image = str(getattr(settings, "NFO_INGEST_CONTAINER_IMAGE", "") or "").strip()
    if not image:
        return None
    try:
        image = parse_docker_hub_image_reference(image)
    except GatewayImageConfigurationError:
        raise ContainerConfigError("NFO_INGEST_CONTAINER_IMAGE must be docker.io/<user>/<repo>@sha256:<digest> or a fixed non-latest tag") from None
    name = str(getattr(settings, "NFO_INGEST_CONTAINER_NAME", "finflock-nfo-ingestion") or "").strip()
    if not NAME_RE.fullmatch(name):
        raise ContainerConfigError("NFO_INGEST_CONTAINER_NAME is not a valid container name")
    try:
        raw = json.loads(getattr(settings, "NFO_INGEST_CHILD_ENV_JSON", "") or "{}")
    except ValueError:
        raise ContainerConfigError("NFO_INGEST_CHILD_ENV_JSON is not valid JSON") from None
    env = raw.get("env", raw) if isinstance(raw, dict) else None
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise ContainerConfigError("NFO_INGEST_CHILD_ENV_JSON must be a JSON object of strings (the kestra/qch-env.json format)")
    env = dict(env)
    proxy_url = str(getattr(settings, "NFO_INGEST_SPOT_PROXY_URL", "") or "").strip() or (
        f"{getattr(settings, 'PUBLIC_BASE_URL', '')}{SPOT_PATH}" if getattr(settings, "PUBLIC_BASE_URL", "") else "")
    if proxy_url:
        env.setdefault("ENV_SPOT_PROXY_URL", proxy_url)
    env.setdefault("ENV_SCHEDULE_ENABLED", "true" if getattr(settings, "NFO_INGEST_SCHEDULE_ENABLED", False) else "false")
    missing = [key for key in (*REQUIRED_ENV, "ENV_SPOT_PROXY_URL") if not env.get(key)]
    if missing:
        raise ContainerConfigError(f"The container cannot work without: {', '.join(missing)} (set NFO_INGEST_CHILD_ENV_JSON / "
                                   "NFO_INGEST_SPOT_PROXY_URL / PUBLIC_BASE_URL)")
    network = str(getattr(settings, "QCH_SUBCONTAINER_NETWORK", "") or "").strip() or None
    return SimpleNamespace(name=name, image=image, env=env, network=network)


def _audit(key, name, data):
    from apps.audit.models import AuditEvent

    return AuditEvent.objects.get_or_create(
        idempotency_key=key,
        defaults={"event_type": "NFO_CONTAINER", "actor": "system", "aggregate_type": "nfo_ingestion", "aggregate_id": name, "data": data},
    )


def _create(qch, cfg):
    container = qch.create_container(name=cfg.name, image=cfg.image, env=cfg.env, network=cfg.network)
    return container


def ensure(qch_client=None, now=None):
    """Idempotent. Returns a small status dict that never contains secrets."""
    from apps.broker_gateway.qch import QCHBrokerClient, QCHError

    try:
        cfg = configuration()
    except ContainerConfigError as exc:
        logger.warning("nfo_container stage=config_error error=%s", exc)
        return {"status": "config_error", "message": str(exc)}
    if cfg is None:
        return {"status": "disabled"}
    now = now or datetime.now(timezone.utc)
    try:
        qch = qch_client or QCHBrokerClient()
        existing = qch.find_by_name(cfg.name)
        if existing is None:
            created = _create(qch, cfg)
            try:
                _audit(f"nfo-container-created:{cfg.name}:{now:%Y%m%d%H%M%S}", cfg.name, {"status": created.status})
            except Exception:  # noqa: BLE001 - the container exists; a failed audit row must not turn that into an error
                logger.warning("nfo_container stage=audit_failed name=%s", cfg.name)
            logger.warning("nfo_container stage=created name=%s status=%s", cfg.name, created.status)
            return {"status": "created", "name": cfg.name, "container_status": created.status}
        if existing.status in DEAD_STATES:
            claim, fresh = _audit(f"nfo-container-recreate:{cfg.name}:{now:%Y%m%d%H}", cfg.name, {"from": existing.status})
            if not fresh:
                return {"status": "dead_waiting", "name": cfg.name, "container_status": existing.status}
            qch.delete_container(cfg.name)
            created = _create(qch, cfg)
            logger.warning("nfo_container stage=recreated name=%s was=%s", cfg.name, existing.status)
            return {"status": "recreated", "name": cfg.name, "container_status": created.status}
        running_image = str((existing.raw or {}).get("image") or "")
        if running_image and running_image != cfg.image:
            logger.warning("nfo_container stage=image_differs name=%s (use `manage.py nfo_ingestion_container recreate` to roll out)", cfg.name)
            return {"status": "image_differs", "name": cfg.name, "container_status": existing.status}
        return {"status": "running", "name": cfg.name, "container_status": existing.status}
    except QCHError as exc:
        logger.warning("nfo_container stage=qch_error retryable=%s http=%s", exc.retryable, exc.status_code)
        return {"status": "qch_error", "message": "QCH did not answer; nothing was changed", "retryable": exc.retryable}


def recreate(qch_client=None):
    """Deliberate roll-out (new image or changed env): delete, then create. Operator action, not automatic."""
    from apps.broker_gateway.qch import QCHBrokerClient

    cfg = configuration()
    if cfg is None:
        raise ContainerConfigError("NFO_INGEST_CONTAINER_IMAGE is not set")
    qch = qch_client or QCHBrokerClient()
    qch.delete_container(cfg.name)
    created = _create(qch, cfg)
    return {"status": "recreated", "name": cfg.name, "container_status": created.status}


def status(qch_client=None):
    from apps.broker_gateway.qch import QCHBrokerClient

    cfg = configuration()
    if cfg is None:
        return {"status": "disabled"}
    existing = (qch_client or QCHBrokerClient()).find_by_name(cfg.name)
    return {"status": "absent"} if existing is None else {"status": "present", "name": cfg.name, "container_status": existing.status}
