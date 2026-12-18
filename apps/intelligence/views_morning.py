"""The morning insight and the Insights screen. Read only; everything is advice for people."""
from django.core.cache import cache

from apps.core.views import method_guard, response

from . import conf
from .api_utils import error


def _guard(request, enabled, code, text):
    return method_guard(request, "GET") or (None if enabled() else error(503, code, text))


def morning(request):
    """The newest morning insight. `is_today` is false on weekends and before 08:30 IST; `available` is false when none was ever made."""
    invalid = _guard(request, conf.morning_enabled, "MORNING_DISABLED", "The morning insight is switched off")
    if invalid:
        return invalid
    from .models import MorningInsight
    from .services.morning import payload

    row = MorningInsight.objects.order_by("-day").first()
    return response({"available": True, **payload(row)} if row else {"available": False})


def insights(request):
    """The Insights screen: the same facts as the morning insight, as they are now, with our record and the learning progress."""
    invalid = _guard(request, conf.predictions_enabled, "PREDICTIONS_DISABLED", "Insights are switched off")
    if invalid:
        return invalid
    from .models import MorningInsight, StrategyIdea
    from .prediction.forecasts import preferred_method, track_record
    from .prediction.learning import progress
    from .services import morning as service
    from .views_predictions import idea_payload

    content = cache.get("intel:insights")
    if content is None:
        content = service.build()
        cache.set("intel:insights", content, 120)
    row = MorningInsight.objects.filter(day=content["day"]).first()
    ideas = StrategyIdea.objects.order_by("-day", "pk")
    newest = ideas.values_list("day", flat=True).first()
    text = content["text"]
    if row and service._digest(row.content) == service._digest(content):
        text = row.text   # the AI wording still says the same as the current facts
    return response({**content, "text": text, "attention": service.attention(checks=(row.content.get("checks") if row else None)), "house_rules": service._house_rules(),
                     "ideas": [idea_payload(i) for i in ideas.filter(day=newest)] if newest else [],
                     "track_record": {"strategies": track_record(), "market": track_record(target="MARKET"), "ideas": _scoreboard()},
                     "learning": {**progress(), "method": preferred_method()}})


def _scoreboard():
    from .prediction.ideas import scoreboard

    return scoreboard()
