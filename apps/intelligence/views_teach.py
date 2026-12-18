"""Teach, "This is wrong" and heads-up messages for the Assistant. Open to everyone (owner decision); state-changing calls need
an Idempotency-Key. Teach saves only after the person confirmed; "This is wrong" keeps that one answer because they asked."""
from datetime import timedelta

from django.utils import timezone

from apps.core.views import method_guard, response

from . import conf
from .api_utils import error, json_body, run_idempotent
from .services.evidence import sanitize_text, sanitize_tree


class TeachError(Exception):
    """A refusal that run_idempotent stores and replays like an answer."""
    status, code = 400, "INVALID_TEACH"


def _guard(request, method):
    return method_guard(request, method) or (None if conf.chat_enabled() else error(503, "ASSISTANT_DISABLED", "The Assistant is switched off"))


def _author(request):
    user = getattr(request, "user", None)
    return user.get_username() if user is not None and user.is_authenticated else "UNKNOWN"


def teach(request):
    """GET: everything taught (newest first). POST {text, kind, strategy_key?, instance_id?}: save after Confirm."""
    from .models import OperatorRule
    from .services import teach as service

    if request.method == "GET":
        invalid = _guard(request, "GET")
        if invalid:
            return invalid
        rows = OperatorRule.objects.order_by("status", "-created_at")[:200]
        return response([service.payload(rule) for rule in rows])
    invalid = _guard(request, "POST")
    if invalid:
        return invalid
    body = json_body(request)
    if body is None:
        return error(400, "INVALID_JSON", "Send a JSON object")
    instance_id = body.get("instance_id") if isinstance(body.get("instance_id"), int) else None
    data = {"text": str(body.get("text") or ""), "kind": str(body.get("kind") or ""), "strategy_key": str(body.get("strategy_key") or ""),
            "instance_id": instance_id}

    def save():
        try:
            rule = service.save(data["text"], data["kind"], strategy_key=data["strategy_key"], instance_id=instance_id, author=_author(request))
        except ValueError as exc:
            raise TeachError(str(exc)) from exc
        return 201, service.payload(rule)

    return run_idempotent(request, "assistant.teach", data, save)


def teach_preview(request):
    """POST {text}: what the system understood. Nothing is saved."""
    invalid = _guard(request, "POST")
    if invalid:
        return invalid
    from .services import teach as service

    body = json_body(request) or {}
    try:
        return response(service.understand(body.get("text")))
    except ValueError as exc:
        return error(400, "INVALID_TEACH", str(exc))


def teach_change(request, rule_id):
    """POST {text} to edit, or {retire: true, reason} to retire. Retired items stay listed."""
    invalid = _guard(request, "POST")
    if invalid:
        return invalid
    from .models import OperatorRule
    from .services import teach as service

    body = json_body(request)
    if body is None:
        return error(400, "INVALID_JSON", "Send a JSON object")
    if not OperatorRule.objects.filter(pk=rule_id).exists():
        return error(404, "NOT_FOUND", "This item does not exist")
    data = {"id": rule_id, "text": str(body.get("text") or ""), "retire": bool(body.get("retire")), "reason": str(body.get("reason") or "")}

    def change():
        rule = OperatorRule.objects.get(pk=rule_id)
        try:
            if data["retire"]:
                service.retire(rule, data["reason"])
            else:
                service.edit(rule, data["text"])
        except ValueError as exc:
            raise TeachError(str(exc)) from exc
        return 200, service.payload(rule)

    return run_idempotent(request, "assistant.teach.change", data, change)


def report(request):
    """POST {question, answer, note, page}: "This is wrong". Keeps only this one answer, so the cause can be fixed."""
    invalid = _guard(request, "POST")
    if invalid:
        return invalid
    from .models import AnswerReport

    body = json_body(request)
    if body is None or not str(body.get("question") or "").strip():
        return error(400, "INVALID_REPORT", "Send the question and the answer")
    answer = body.get("answer") if isinstance(body.get("answer"), dict) else {}
    keep = {k: answer.get(k) for k in ("answer", "blocks", "missing", "open", "ai", "sources") if k in answer}
    data = {"question": sanitize_text(body.get("question"), 1000), "answer": sanitize_tree(keep, 1000), "note": sanitize_text(body.get("note"), 1000),
            "page": sanitize_text(body.get("page"), 200)}

    def save():
        row = AnswerReport.objects.create(author=_author(request), **data)
        return 201, {"id": row.pk, "status": row.status}

    return run_idempotent(request, "assistant.report", data, save)


def heads_up(request):
    """Things worth knowing without asking: serious live alerts of open trades, a missing Zerodha login during market hours,
    strategies that stopped with a problem. Each has a stable id, so the browser shows it once."""
    invalid = _guard(request, "GET")
    if invalid:
        return invalid
    from .assistant import facts
    from .models import LiveAlert
    from .prediction.forecasts import is_trading_day

    now, items = timezone.now(), []
    for alert in LiveAlert.objects.filter(severity="HIGH", acknowledged_at__isnull=True, last_seen__gte=now - timedelta(minutes=30)).select_related("episode").order_by("-last_seen")[:5]:
        items.append({"id": f"alert:{alert.pk}:{alert.occurrences}", "level": "SERIOUS", "at": alert.last_seen,
                      "text": f"{sanitize_text(alert.episode.instance_name, 80)}: {sanitize_text(alert.text, 300)}",
                      "link": f"/intelligence/episodes/{alert.episode_id}/report", "ask": f"Explain the alert on trade {alert.episode_id}",
                      "context": {"trade": alert.episode_id}})
    local, day = now.astimezone(facts.IST), facts.today(now)
    if is_trading_day(day) and (9, 0) <= (local.hour, local.minute) < (15, 30):
        if any(c["broker"] == "Zerodha" and c["login_needed"] for c in facts.broker(now)["data"]["connections"]):
            items.append({"id": f"login:{day}", "level": "SERIOUS", "at": now, "text": "Today's Zerodha login is missing, so strategies cannot trade.",
                          "link": "/broker-sessions", "ask": "Why can't the strategies trade today?", "context": {}})
    for strategy in facts.strategies(now)["data"]["strategies"]:
        if strategy["on"] and strategy["trouble"]:
            items.append({"id": f"trouble:{strategy['id']}:{strategy['state']}", "level": "SERIOUS", "at": now,
                          "text": f"{strategy['name']} stopped: {strategy['problem'] or strategy['state']}", "link": strategy["link"],
                          "ask": f"Why did {strategy['name']} stop?", "context": {"strategy": strategy["id"]}})
    return response(items[:8])
