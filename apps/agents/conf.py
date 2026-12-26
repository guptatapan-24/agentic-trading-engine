"""Typed access to AGENTS_* settings. Every number here is a starting value, meant to be tuned in the paper weeks."""
import json
import logging
from decimal import Decimal

from django.conf import settings

logger = logging.getLogger(__name__)

AGENT_NAMES = ("coordinator", "operations", "execution", "risk", "strategy_manager", "trader", "research")
MODES = ("OFF", "OBSERVE", "PROPOSE", "AUTO")
RISK_LEVELS = ("LOW", "MEDIUM", "HIGH", "CRITICAL")

# Seconds between scheduled runs, by market phase (clock.py). None: no timer in that phase (events and messages still
# wake the agent). Execution additionally runs only while orders are working (ExecutionAgent.has_work).
DEFAULT_INTERVALS = {
    "coordinator": {"PRE_OPEN": 60, "SESSION": 60, "POST_CLOSE": 300, "NIGHT": 900},
    "operations": {"PRE_OPEN": 60, "SESSION": 60, "POST_CLOSE": 300, "NIGHT": 300},
    "execution": {"PRE_OPEN": None, "SESSION": 20, "POST_CLOSE": None, "NIGHT": None},
    # Risk: only while trades are open or alerts wait (RiskAgent.has_work); live-monitor alerts also wake it.
    "risk": {"PRE_OPEN": 60, "SESSION": 30, "POST_CLOSE": 300, "NIGHT": None},
    "strategy_manager": {"PRE_OPEN": 300, "SESSION": 300, "POST_CLOSE": 900, "NIGHT": 1800},
    # Trader: its own book in the session only; requests from other agents wake it at any time.
    "trader": {"PRE_OPEN": None, "SESSION": 60, "POST_CLOSE": None, "NIGHT": None},
    # Research: backtests run on the backtest worker; it starts and reads them, mostly outside the session.
    "research": {"PRE_OPEN": None, "SESSION": 1800, "POST_CLOSE": 600, "NIGHT": 600},
}

DEFAULT_THRESHOLDS = {
    "coordinator": {
        "incident_window_minutes": 15,
        "approval_waiting_minutes": 10,
        "pre_open_check": "08:45",
        "close_check": "15:35",
        "daily_report": "16:30",
    },
    "operations": {
        "login_reminder_at": "08:30",
        "login_page_at": "09:05",
        "broker_blocked_minutes": 10,
        "recon_break_minutes": 15,
        "token_push_cooldown_minutes": 5,
    },
    "execution": {
        "reprice_after_seconds": 60,
        "max_reprice_steps": 3,
        "max_slippage_bps": 50,
        "manual_order_stuck_seconds": 300,
        "reject_window_minutes": 30,
        "rejects_to_escalate": 3,
        "expiry_warning_at": "15:00",
    },
    "risk": {
        "flatten_at_loss_pct": 90.0,        # open loss as % of the trade's max loss: flatten playbook
        "daily_loss_pct": 2.0,              # today's loss as % of the account's net liquidation: pause + kill switch
        "event_hours_ahead": 3,             # high-impact calendar events this close with option trades open
        "alert_severity": "HIGH",           # live alerts the model reviews (MEDIUM ones stay on the Live page)
    },
    "strategy_manager": {
        "edge_min_trades": 30,              # closed trades before an edge-decay alarm is acted on
        "suggestion_min_confidence": 0.5,   # parameter suggestions sent to Research
    },
    "trader": {
        "max_order_notional": 50000.0,      # per order, in the portfolio's currency
        "max_open_positions": 3,            # own book
        "stop_loss_pct": 3.0,               # own book: close a position this far below its average price
        "max_hold_days": 10,                # own book: close a position held this long
        "own_book_from": "09:45",           # no new own-book trades before this time
        "own_book_until": "14:30",          # ... or after it
    },
    "research": {
        "lookback_days": 180,               # backtest window ending yesterday
        "out_of_sample_days": 60,           # the last part of the window, judged separately
        "min_trades": 15,                   # per window
        "max_runs_per_day": 8,
    },
}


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
    """When off, agents use playbooks and rules only; situations that need judgment wait."""
    return bool(_get("AGENTS_LLM_ENABLED", True))


def default_mode():
    value = str(_get("AGENTS_DEFAULT_MODE", "OBSERVE") or "OBSERVE").upper()
    return value if value in MODES else "OBSERVE"


def initial_mode(agent):
    value = str(_json("AGENTS_MODES").get(agent, default_mode())).upper()
    return value if value in MODES else default_mode()


def interval_seconds(agent, phase):
    override = _json("AGENTS_INTERVALS").get(agent)
    if isinstance(override, dict) and phase in override:
        value = override[phase]
    else:
        value = DEFAULT_INTERVALS.get(agent, {}).get(phase, 60)
    if value is None:
        return None
    try:
        return max(5, int(value))
    except (TypeError, ValueError):
        return DEFAULT_INTERVALS.get(agent, {}).get(phase, 60)


def lease_seconds():
    return int(_get("AGENTS_LEASE_SECONDS", 240))


def max_steps():
    return int(_get("AGENTS_MAX_STEPS", 6))


def max_situations_per_run():
    return int(_get("AGENTS_MAX_SITUATIONS_PER_RUN", 3))


def max_actions_per_hour(agent):
    return int(_json("AGENTS_ACTIONS_PER_HOUR").get(agent, _get("AGENTS_MAX_ACTIONS_PER_HOUR", 30)))


def brake_failures_per_hour():
    return int(_get("AGENTS_BRAKE_FAILURES_PER_HOUR", 3))


def action_ttl_minutes():
    return int(_get("AGENTS_ACTION_TTL_MINUTES", 30))


def threshold(agent, key, default=None):
    configured = _json(f"AGENTS_{agent.upper()}_THRESHOLDS")
    fallback = DEFAULT_THRESHOLDS.get(agent, {}).get(key, default)
    value = configured.get(key, fallback)
    if fallback is None:
        return value
    try:
        return type(fallback)(value)
    except (TypeError, ValueError):
        return fallback


def daily_budget_usd():
    """The agents' own share of the shared intelligence budget. 0 = only the shared budget applies."""
    return Decimal(str(_get("AGENTS_DAILY_BUDGET_USD", "0") or "0"))


def live_agents():
    """Agents allowed to act on LIVE portfolios. LIVE also needs ALLOW_LIVE_TRADING. Empty by default."""
    raw = str(_get("AGENTS_LIVE_AGENTS", "") or "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def approver_group():
    return str(_get("AGENTS_APPROVER_GROUP", "agent-approvers") or "agent-approvers")


def approver_usernames():
    """Usernames that may change modes and approve agent actions (AGENTS_APPROVER_USERNAMES, comma list), for
    deployments without a terminal to run agents_grant_approver. Case-insensitive; the agents' own service users
    (agent-...) never count."""
    raw = str(_get("AGENTS_APPROVER_USERNAMES", "") or "")
    return {part.strip().lower() for part in raw.split(",") if part.strip() and not part.strip().lower().startswith("agent-")}


def memory_token_budget():
    return int(_get("AGENTS_MEMORY_TOKENS", 4000))


def auto_high_tools(agent):
    """HIGH-risk tools an agent may run without a person in AUTO, e.g. AGENTS_AUTO_HIGH_RISK='{"risk":
    ["flatten_strategy"]}' so the max-loss playbook does not wait. Empty by default: HIGH waits for a person."""
    value = _json("AGENTS_AUTO_HIGH_RISK").get(agent) or []
    return {str(v) for v in value} if isinstance(value, (list, tuple)) else set()


def trader_portfolios():
    """Paper portfolios reserved for the Trader's own book (AGENTS_TRADER_PORTFOLIO_IDS). Empty: no own book."""
    raw = str(_get("AGENTS_TRADER_PORTFOLIO_IDS", "") or "")
    return {int(part) for part in raw.split(",") if part.strip().isdigit()}
