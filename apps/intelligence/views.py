from django.conf import settings

from apps.core.views import method_guard, response

from . import conf
from .api_utils import staff_required
from .guard import intel_row_counts
from .llm.circuit import gemini_breaker
from .llm.runner import spent_today_usd


@staff_required
def health(request):
    """Intelligence health. Deliberately NOT part of execution readiness (R2)."""
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    provider = conf.provider()
    return response({
        "enabled": conf.enabled(),
        "provider": provider,
        "models": {"review_configured": bool(conf.model_for("review")),
                   "deep_configured": bool(conf.model_for("deep"))},
        "api_key_configured": bool(getattr(settings, "GEMINI_API_KEY", "")) if provider == "gemini" else None,
        "prices_configured": bool(str(getattr(settings, "INTELLIGENCE_PRICE_OUTPUT_PER_MTOK_USD", "0") or "0") != "0"),
        "budget": {"daily_usd": str(conf.daily_budget_usd()), "spent_today_usd": str(spent_today_usd())},
        "circuit_breaker": gemini_breaker.state,
        "limits": {"max_input_tokens": conf.max_input_tokens(), "max_output_tokens": conf.max_output_tokens()},
        "rows": intel_row_counts(),
    })
