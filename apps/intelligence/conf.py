"""Typed access to INTELLIGENCE_* settings so callers never touch os.environ."""
from decimal import Decimal

from django.conf import settings


def enabled():
    return bool(getattr(settings, "INTELLIGENCE_ENABLED", False))


def provider():
    return str(getattr(settings, "INTELLIGENCE_LLM_PROVIDER", "fake") or "fake").strip().lower()


def model_for(tier):
    """tier is 'review' or 'deep'. Model ids come from env only; no code defaults (R11)."""
    name = "INTELLIGENCE_MODEL_REVIEW" if tier == "review" else "INTELLIGENCE_MODEL_DEEP"
    return str(getattr(settings, name, "") or "").strip()


def daily_budget_usd():
    return Decimal(str(getattr(settings, "INTELLIGENCE_DAILY_BUDGET_USD", "0") or "0"))


def max_input_tokens():
    return int(getattr(settings, "INTELLIGENCE_MAX_INPUT_TOKENS", 24000))


def max_output_tokens():
    return int(getattr(settings, "INTELLIGENCE_MAX_OUTPUT_TOKENS", 4096))


def reviews_enabled():
    """LLM post-trade reviews. Separate from `enabled()` so episodes can run alone (Phase 2) before any LLM call."""
    return enabled() and bool(getattr(settings, "INTELLIGENCE_REVIEWS_ENABLED", False))


def rereview_pnl_delta_pct():
    return float(getattr(settings, "INTELLIGENCE_REREVIEW_PNL_DELTA_PCT", 20))
