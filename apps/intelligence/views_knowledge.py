"""Read-only lookups in the knowledge base (cards and trades)."""
from datetime import date

from apps.core.views import method_guard, response

from . import conf
from .api_utils import error
from .services.market_day import PLAIN

MODES = {"PAPER", "LIVE"}


def _guard(request):
    return method_guard(request, "GET") or (None if conf.knowledge_enabled() else
                                            error(503, "KNOWLEDGE_DISABLED", "The knowledge base is switched off"))


def search(request):
    invalid = _guard(request)
    if invalid:
        return invalid
    from .knowledge.search import find

    question = (request.GET.get("q") or "").strip()
    if not question or len(question) > 500:
        return error(400, "INVALID_QUERY", "q must be between 1 and 500 characters")
    return response([{"key": c.key, "shelf": c.shelf, "title": c.title, "summary": c.summary, "body": c.body, "link": c.link,
                      "source": c.source, "as_of": c.as_of, "score": score} for c, score in find(question)])


def trades(request):
    invalid = _guard(request)
    if invalid:
        return invalid
    from .knowledge import trades as lookup

    get = request.GET.get
    try:
        filters = {"strategy_key": (get("strategy") or "").upper() or None, "instance_id": int(get("instance")) if get("instance") else None,
                   "instrument": get("instrument") or None, "currency": (get("currency") or "").upper() or None,
                   "closed_from": date.fromisoformat(get("from")) if get("from") else None,
                   "closed_to": date.fromisoformat(get("to")) if get("to") else None}
        limit, offset = min(int(get("limit") or 50), lookup.MAX_LINES), max(int(get("offset") or 0), 0)
    except ValueError:
        return error(400, "INVALID_FILTER", "A filter has an invalid value")
    for name, allowed in (("mode", MODES), ("result", {"WIN", "LOSS"}), ("market_type", set(PLAIN))):
        value = (get(name) or "").upper()
        if value and value not in allowed:
            return error(400, "INVALID_FILTER", f"{name} must be one of {', '.join(sorted(allowed))}")
        filters[name] = value or None
    found = lookup.search(**filters)
    problems = lookup.problems_of(found)
    return response({"totals": lookup.totals(found, problems), "trades": lookup.lines(found[offset:], limit, problems)},
                    meta={"total": len(found), "limit": limit, "offset": offset})
