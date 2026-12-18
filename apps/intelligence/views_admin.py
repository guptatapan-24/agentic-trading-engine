"""Monitoring area inside the Intelligence pages.

This sign-in is separate from the terminal login: it only marks the current session, creates no user, and grants nothing
but read access to the monitoring data below. It must never be used to authorise a trading or configuration change.
"""
import time

from django.conf import settings
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.csrf import ensure_csrf_cookie

from apps.core.throttling import throttle_response
from apps.core.views import method_guard, response

from . import conf
from .api_utils import error, json_body

SESSION_KEY = "intelligence_admin"
DEFAULT_PASSWORD = "admin123"


def _credentials():
    """(username, password), or None when sign-in is switched off. The default password only works in DEBUG."""
    username = str(getattr(settings, "INTELLIGENCE_ADMIN_USERNAME", "") or "")
    password = str(getattr(settings, "INTELLIGENCE_ADMIN_PASSWORD", "") or "")
    if not username or not password or (password == DEFAULT_PASSWORD and not settings.DEBUG):
        return None
    return username, password


def _fingerprint(credentials):
    """Ties a session to the current name and password, so changing either signs everyone out."""
    return salted_hmac("intelligence.admin", "\0".join(credentials)).hexdigest()


def admin_until(request):
    """Unix time the admin session ends, or None when not signed in as admin."""
    credentials, mark = _credentials(), request.session.get(SESSION_KEY)
    if not credentials or not isinstance(mark, dict):
        return None
    if not constant_time_compare(str(mark.get("fingerprint", "")), _fingerprint(credentials)):
        return None
    until = mark.get("until")
    return until if isinstance(until, int) and until > time.time() else None


def _status(request):
    until = admin_until(request)
    return {"available": _credentials() is not None, "signed_in": until is not None, "expires_at": until}


@ensure_csrf_cookie
def status(request):
    return method_guard(request, "GET") or response(_status(request))


def sign_in(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    limited = throttle_response(request, "intelligence_admin_sign_in", limit=conf.admin_sign_in_limit())
    if limited:
        return limited
    credentials = _credentials()
    if credentials is None:
        return error(503, "ADMIN_NOT_CONFIGURED", "Admin sign-in is not set up on this server")
    payload = json_body(request)
    if payload is None:
        return error(400, "INVALID_JSON", "A JSON object is required")
    name_ok = constant_time_compare(str(payload.get("username", "")), credentials[0])
    password_ok = constant_time_compare(str(payload.get("password", "")), credentials[1])
    if not (name_ok and password_ok):
        return error(403, "ADMIN_SIGN_IN_FAILED", "The admin name or password is wrong")
    request.session.cycle_key()
    request.session[SESSION_KEY] = {"until": int(time.time()) + conf.admin_session_seconds(),
                                    "fingerprint": _fingerprint(credentials)}
    return response(_status(request))


def sign_out(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    request.session.pop(SESSION_KEY, None)
    return response(_status(request))


def monitor(request):
    """Read-only overview: AI usage and cost, system state, and trade data quality."""
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    if admin_until(request) is None:
        # 403, not 401: a 401 would make the frontend think the terminal login has ended.
        return error(403, "ADMIN_SIGN_IN_REQUIRED", "Sign in as admin to see this page")
    from django.utils import timezone

    from .guard import intel_row_counts
    from .knowledge.keeper import overview as knowledge_overview
    from .knowledge.quality import audit_episodes
    from .llm.circuit import breaker_for
    from .services.ai_usage import usage_summary
    from .services.ops import health_extras

    provider = conf.provider()
    return response({
        "generated_at": timezone.now(), "enabled": conf.enabled(),
        "ai": {"provider": provider, "connection": breaker_for(provider).state,
               "models": {tier: conf.model_for(tier) for tier in ("review", "deep", "fast")},
               "usage": usage_summary()},
        "operations": health_extras(),
        "trade_data": audit_episodes(timezone.localdate()),
        "knowledge": knowledge_overview(),
        "predictions": _predictions(),
        "data": _data_health(),
        "stored_rows": intel_row_counts(),
    })


def _assistant():
    """Taught items and "This is wrong" reports, for the people who look after the Assistant."""
    from .models import AnswerReport, OperatorRule

    return {"enabled": conf.chat_enabled(), "taught": OperatorRule.objects.filter(status="ACTIVE").count(),
            "reports_open": AnswerReport.objects.filter(status="OPEN").count(),
            "reports": [{"id": r.pk, "question": r.question[:200], "answer": str((r.answer or {}).get("answer", ""))[:300], "note": r.note[:300],
                         "page": r.page, "at": r.created_at, "status": r.status} for r in AnswerReport.objects.order_by("-created_at")[:10]]}


def _predictions():
    """The learning engine, our forecast record, the ideas and the last morning insight."""
    from django.db.models import Count

    from .models import MorningInsight, StrategyIdea
    from .prediction.learning import overview

    from .prediction.ideas import scoreboard

    morning = MorningInsight.objects.order_by("-day").first()
    return {"enabled": conf.predictions_enabled(), "learning": overview(), "idea_scoreboard": scoreboard(), "assistant": _assistant(),
            "ideas": {row["status"]: row["n"] for row in StrategyIdea.objects.order_by().values("status").annotate(n=Count("pk"))},
            "morning": {"enabled": conf.morning_enabled(), "day": morning.day if morning else None, "built_at": morning.built_at if morning else None,
                        "ai_sentences": morning.ai_sentences if morning else None}}


def _data_health():
    """Did last night's option data arrive, and do the news and calendar sources answer? A failure here is itself the answer."""
    from .assistant.facts import data_status
    from .services.daily_brief import source_states

    try:
        options = data_status()["data"]
    except Exception as exc:
        options = {"state": "UNAVAILABLE", "message": type(exc).__name__, "missing_sessions": []}
    return {"options": options, "sources": [{k: s[k] for k in ("name", "state", "last_success", "items_total")} for s in source_states()]}


def restore_card(request, card_id):
    """Undo an archiving by the Knowledge Keeper. The only change the monitoring page can make."""
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    if admin_until(request) is None:
        return error(403, "ADMIN_SIGN_IN_REQUIRED", "Sign in as admin to do this")
    from .api_utils import run_idempotent
    from .models import KnowledgeCard

    if not KnowledgeCard.objects.filter(pk=card_id).exists():
        return error(404, "NOT_FOUND", "This card does not exist")

    def restore():
        KnowledgeCard.objects.filter(pk=card_id).update(status="ACTIVE", archived_reason="", archived_at=None, keep=True)
        return 200, {"id": card_id, "status": "ACTIVE"}

    return run_idempotent(request, "knowledge.restore", {"id": card_id}, restore)
