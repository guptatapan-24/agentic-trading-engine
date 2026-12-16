"""Typed access to AGENTS_* settings."""
import json
import logging
from decimal import Decimal

from django.conf import settings

logger = logging.getLogger(__name__)

AGENT_NAMES = ("execution", "risk", "strategy", "rebalance", "compliance", "coordinator")
MODES = ("OFF", "OBSERVE", "PROPOSE", "AUTO")


def _get(name, default):
    return getattr(settings, name, default)


def _json(name):
    raw = _get(name, "") or ""
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if str(raw).strip() else {}
        return value if isinstance(value, dict) else {}
    except ValueError:
        logger.warning("agents: %s is not valid JSON; ignoring it", name)
        return {}


def enabled():
    return bool(_get("AGENTS_ENABLED", False))


def llm_enabled():
    """Agents reason with the model only when the intelligence LLM is configured; otherwise playbooks only."""
    return bool(_get("AGENTS_LLM_ENABLED", True))


def default_mode():
    value = str(_get("AGENTS_DEFAULT_MODE", "PROPOSE") or "PROPOSE").upper()
    return value if value in MODES else "PROPOSE"


def initial_mode(agent):
    value = str(_json("AGENTS_MODES").get(agent, default_mode())).upper()
    return value if value in MODES else default_mode()


def interval_seconds(agent):
    defaults = {"execution": 20, "risk": 20, "strategy": 300, "rebalance": 900, "compliance": 120, "coordinator": 60}
    override = _json("AGENTS_INTERVALS").get(agent)
    try:
        return max(5, int(override)) if override is not None else defaults.get(agent, 60)
    except (TypeError, ValueError):
        return defaults.get(agent, 60)


def lease_seconds():
    return int(_get("AGENTS_LEASE_SECONDS", 240))


def max_steps():
    return int(_get("AGENTS_MAX_STEPS", 6))


def max_situations_per_run():
    return int(_get("AGENTS_MAX_SITUATIONS_PER_RUN", 3))


def max_actions_per_hour(agent):
    return int(_json("AGENTS_ACTIONS_PER_HOUR").get(agent, _get("AGENTS_MAX_ACTIONS_PER_HOUR", 20)))


def max_order_notional():
    return Decimal(str(_get("AGENTS_MAX_ORDER_NOTIONAL", "200000") or "0"))


def max_daily_orders():
    return int(_get("AGENTS_MAX_DAILY_ORDERS", 30))


def trading_portfolio_ids():
    raw = str(_get("AGENTS_TRADING_PORTFOLIO_IDS", "") or "")
    return {int(part) for part in raw.split(",") if part.strip().isdigit()}


def action_ttl_minutes():
    return int(_get("AGENTS_ACTION_TTL_MINUTES", 30))


def thresholds(agent):
    return _json(f"AGENTS_{agent.upper()}_THRESHOLDS")


def threshold(agent, key, default):
    value = thresholds(agent).get(key, default)
    try:
        return type(default)(value)
    except (TypeError, ValueError):
        return default


def daily_budget_usd():
    return Decimal(str(_get("AGENTS_DAILY_BUDGET_USD", "0") or "0"))


def compliance_reviews_high_risk():
    """When true, HIGH risk actions of agents in AUTO mode go to the Compliance agent instead of a person."""
    return bool(_get("AGENTS_COMPLIANCE_APPROVES_HIGH", True))
