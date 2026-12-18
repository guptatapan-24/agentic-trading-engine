"""Forecasts, ideas, strategy fit and the state of the learning engine. Everything shown is after charges and labelled with
where it comes from (replays or real trades). Nothing here can start, change or stop a strategy."""
from django.utils import timezone

from apps.core.views import method_guard, response

from . import conf
from .api_utils import error, json_body, run_idempotent


def _guard(request, method="GET"):
    return method_guard(request, method) or (None if conf.predictions_enabled() else
                                             error(503, "PREDICTIONS_DISABLED", "Forecasts are switched off"))


def _horizon(request):
    from .prediction.forecasts import DAILY_HORIZON, HORIZONS

    try:
        value = int(request.GET.get("horizon") or DAILY_HORIZON)
    except ValueError:
        return None
    return value if value in HORIZONS else None


def forecast(request):
    """One strategy (`instance`), or one strategy type (`strategy`, with optional `timeframe` and `risk_profile`)."""
    invalid = _guard(request)
    if invalid:
        return invalid
    from apps.strategies.models import StrategyInstance

    from .models import StudySetup
    from .prediction import forecasts

    horizon, get = _horizon(request), request.GET.get
    if horizon is None:
        return error(400, "INVALID_HORIZON", "horizon must be 1, 5, 10 or 20 trading days")
    if get("instance"):
        instance = (StrategyInstance.objects.select_related("definition", "instrument").filter(pk=get("instance")).first()
                    if get("instance").isdigit() else None)
        if instance is None:
            return error(404, "NOT_FOUND", "This strategy does not exist")
        data = forecasts.for_instance(instance, horizon)
        data["track_record"] = forecasts.track_record(instance_id=instance.pk)
        return response(data)
    rows = StudySetup.objects.filter(active=True, strategy_key=(get("strategy") or "").upper(), timeframe=get("timeframe") or "15m")
    setup = rows.filter(risk_profile=(get("risk_profile") or "NEUTRAL").upper()).first() or rows.order_by("pk").first()
    if setup is None:
        return error(404, "NOT_FOUND", "There are no replays for this strategy type and timeframe")
    data = forecasts.for_setup(setup, horizon)
    data["track_record"] = forecasts.track_record(target="SETUP", strategy_key=setup.strategy_key)
    return response(data)


def market(request):
    invalid = _guard(request)
    if invalid:
        return invalid
    from .prediction import forecasts

    horizon = _horizon(request)
    if horizon is None:
        return error(400, "INVALID_HORIZON", "horizon must be 1, 5, 10 or 20 trading days")
    return response({**forecasts.for_market(horizon), "track_record": forecasts.track_record(target="MARKET")})


def scenarios(request, episode_id):
    """What an open option trade pays at expiry if NIFTY ends up or down by set amounts."""
    invalid = _guard(request)
    if invalid:
        return invalid
    from .models import MarketDay, TradeEpisode
    from .prediction.forecasts import open_trade_scenarios

    episode = TradeEpisode.objects.filter(pk=episode_id, status="OPEN").prefetch_related("legs").first()
    if episode is None:
        return error(404, "NOT_FOUND", "There is no open trade with this number")
    last = MarketDay.objects.filter(underlying=episode.instrument_symbol).order_by("-day").first()
    data = open_trade_scenarios(episode, last.close) if last else None
    if data is None:
        return error(409, "NOT_AVAILABLE", "This works for open NIFTY option trades whose legs expire on one day")
    return response({**data, "spot_day": last.day, "episode_id": episode.pk, "currency": episode.currency})


def fit(request):
    """How every replayed strategy type did in each kind of market."""
    invalid = _guard(request)
    if invalid:
        return invalid
    from .models import MarketDay
    from .prediction.fit import table

    latest = MarketDay.objects.order_by("-day").first()
    rows = [{"strategy_key": key, "timeframe": timeframe, "market_type": kind, **row} for (key, timeframe, kind), row in table().items()]
    return response({"market_type": latest.market_type if latest else None, "day": latest.day if latest else None, "rows": rows})


def idea_payload(idea):
    return {"id": idea.pk, "day": idea.day, "kind": idea.kind, "strategy_key": idea.strategy_key, "instance_id": idea.instance_id, "title": idea.title,
            "why": idea.why, "risk": idea.risk, "evidence": idea.evidence, "link": idea.link, "status": idea.status, "outcome": idea.outcome}


def ideas(request):
    invalid = _guard(request)
    if invalid:
        return invalid
    from .models import StrategyIdea

    return response([idea_payload(idea) for idea in StrategyIdea.objects.order_by("-day", "pk")[:50]])


def decide_idea(request, idea_id):
    """Remember what the person did with an idea. It does not touch any strategy."""
    invalid = _guard(request, "POST")
    if invalid:
        return invalid
    from .models import StrategyIdea

    payload = json_body(request)
    status = payload.get("status") if payload else None
    if status not in ("FOLLOWED", "DISMISSED"):
        return error(400, "INVALID_STATUS", "status must be FOLLOWED or DISMISSED")
    if not StrategyIdea.objects.filter(pk=idea_id).exists():
        return error(404, "NOT_FOUND", "This idea does not exist")

    def decide():
        StrategyIdea.objects.filter(pk=idea_id).update(status=status, decided_at=timezone.now())
        return 200, idea_payload(StrategyIdea.objects.get(pk=idea_id))

    return run_idempotent(request, "idea.decide", {"id": idea_id, "status": status}, decide)


def learning(request):
    """The learning engine: locked or unlocked, the five conditions, and how far the replays have come."""
    invalid = _guard(request)
    if invalid:
        return invalid
    from .prediction.learning import overview

    return response(overview())
