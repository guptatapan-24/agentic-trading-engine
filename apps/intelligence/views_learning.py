"""Phase 5 endpoints: learning feed, lessons, performance, calibration, digest. Staff-only read APIs."""
from apps.core.views import method_guard, response

from .api_utils import error, staff_required
from .models import CalibrationStat, LearningEvent, Lesson, LessonEvidence, PerformanceStat
from .services import digest as digest_service

MAX_LIMIT = 200
NOTE = ("n is always shown. Lessons stay hypotheses until they hold up over many trades; with few trades per strategy "
        "that takes a long time, and that is expected.")


def lesson_row(lesson, detail=False):
    total = lesson.support_n + lesson.contradict_n
    row = {
        "id": lesson.pk, "strategy_key": lesson.strategy_key, "statement": lesson.statement, "status": lesson.status,
        "predicate": lesson.predicate, "expected_effect": lesson.expected_effect, "supporting_trades": lesson.support_n,
        "contradicting_trades": lesson.contradict_n, "n": total, "forward_trades": lesson.n_forward,
        "posterior_mean": round(lesson.beta_alpha / (lesson.beta_alpha + lesson.beta_beta), 4),
        "effect_size_bps": lesson.effect_size, "effect_ci_low": lesson.effect_ci_low, "effect_ci_high": lesson.effect_ci_high,
        "supported_at": lesson.supported_at, "established_at": lesson.established_at,
        "last_matched_at": lesson.last_matched_at, "created_at": lesson.created_at,
    }
    if detail:
        row["evidence"] = [{"episode_id": e.episode_id, "verdict": e.verdict, "outcome_value": e.outcome_value,
                            "weight": e.weight, "forward": e.forward_only, "origin": e.is_origin}
                           for e in LessonEvidence.objects.filter(lesson=lesson).order_by("episode__opened_at")]
        row["note"] = ("The trade that proposed this lesson is shown with weight 0: it never counts as evidence for it. "
                       "Paper and delayed-data trades count at half weight.")
    return row


def _int(request, name, default, minimum=0, maximum=None):
    try:
        value = int(request.GET.get(name, default))
    except ValueError:
        return None
    value = max(value, minimum)
    return min(value, maximum) if maximum else value


@staff_required
def learning_feed(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    since, limit = _int(request, "since", 0), _int(request, "limit", 100, 1, MAX_LIMIT)
    if since is None or limit is None:
        return error(400, "INVALID_PAGINATION", "since and limit must be integers")
    query = LearningEvent.objects.filter(pk__gt=since)
    if request.GET.get("type"):
        query = query.filter(type=request.GET["type"])
    rows = list(query.order_by("pk")[:limit])
    data = [{"id": e.pk, "type": e.type, "episode_id": e.episode_id, "lesson_id": e.lesson_id, "payload": e.payload,
             "created_at": e.created_at} for e in rows]
    return response(data, meta={"cursor": rows[-1].pk if rows else since, "limit": limit, "note": NOTE})


@staff_required
def lessons(request, lesson_id=None):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    if lesson_id is not None:
        lesson = Lesson.objects.filter(pk=lesson_id).first()
        if lesson is None:
            return error(404, "LESSON_NOT_FOUND", "Lesson not found")
        return response(lesson_row(lesson, detail=True), meta={"note": NOTE})
    limit, offset = _int(request, "limit", 50, 1, MAX_LIMIT), _int(request, "offset", 0)
    if limit is None or offset is None:
        return error(400, "INVALID_PAGINATION", "limit and offset must be integers")
    query = Lesson.objects.all()
    for field in ("status", "strategy_key"):
        if request.GET.get(field):
            query = query.filter(**{field: request.GET[field]})
    total = query.count()
    rows = [lesson_row(l) for l in query.order_by("-created_at", "-pk")[offset:offset + limit]]
    return response(rows, meta={"limit": limit, "offset": offset, "total": total, "note": NOTE})


@staff_required
def performance(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    query = PerformanceStat.objects.all()
    for field in ("strategy_key", "currency", "instrument", "mode", "regime", "structure"):
        if request.GET.get(field):
            query = query.filter(**{field: request.GET[field]})
    if request.GET.get("strategy_version", "").isdigit():
        query = query.filter(strategy_version=int(request.GET["strategy_version"]))
    rows = [{"strategy_key": s.strategy_key, "strategy_version": s.strategy_version or None, "instrument": s.instrument,
             "regime": s.regime, "structure": s.structure, "mode": s.mode, "currency": s.currency, "n": s.n,
             "wins": s.wins, "mean_return_bps": s.mean_return_bps, "ci_low_bps": s.ci_low, "ci_high_bps": s.ci_high,
             "sum_net_pnl": str(s.sum_net_pnl), "as_of": s.as_of}
            for s in query.order_by("strategy_key", "instrument", "currency")[:500]]
    return response(rows, meta={"note": "Money is per currency and never summed across currencies. Intervals are 95% "
                                        "bootstrap; a missing interval means fewer than 2 trades.", "total": len(rows)})


@staff_required
def calibration(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    query = CalibrationStat.objects.all()
    if request.GET.get("strategy_key") is not None:
        query = query.filter(strategy_key=request.GET["strategy_key"])
    rows = [{"metric": c.metric, "strategy_key": c.strategy_key, "bin": c.bin, "n": c.n, "predicted_mean": c.predicted_mean,
             "observed_rate": c.observed_rate, "brier": c.brier, "as_of": c.as_of} for c in query.order_by("strategy_key", "bin")]
    return response(rows, meta={"note": "Calibration needs many trades. Bins with small n are shown for transparency only "
                                        "and never raise an alarm."})


@staff_required
def digest(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    days = _int(request, "days", 1, 1, 90)
    if days is None:
        return error(400, "INVALID_PARAMETER", "days must be an integer")
    data = digest_service.build_digest(days=days)
    if request.GET.get("format") == "text":
        from django.http import HttpResponse

        return HttpResponse(digest_service.to_text(data), content_type="text/plain; charset=utf-8")
    return response(data)
