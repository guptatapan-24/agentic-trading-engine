"""Strategy Selection API (/api/v1/strategy-selection/...). Envelope {ok,data,error,meta}; upper-snake error codes;
POST evaluate requires an Idempotency-Key (the key is part of the run key, so a replay returns the same run).
Read endpoints are open like the rest of the engine API; nothing here can place or change an order."""
from __future__ import annotations

import json
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from apps.core.views import method_guard, response

from . import services
from .models import SelectionRun, ShadowCandidate
from .registry import STAGES, Config, ConfigRejected, rules_version


def _error(status, code, message, details=None):
    return response(status=status, error={"code": code, "message": message, "details": details or {}})


def _body(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _summary(run):
    return {"run_id": run.pk, "run_key": run.run_key, "portfolio_id": run.portfolio_id, "trigger": run.trigger,
            "status": run.status, "decision_slot": run.decision_slot, "rollout_stage": run.rollout_stage,
            "run_mode": run.run_mode, "underlying": run.underlying, "provenance": run.provenance, "regime": run.regime,
            "candidate_count": run.candidate_count, "selected_count": run.selected_count, "error": run.error,
            "created_at": run.created_at, "completed_at": run.completed_at, "as_of": run.as_of,
            "rules_version": run.rules_version}


def meta(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    cfg = Config()
    return response({
        "enabled": services.enabled(), "rules_version": rules_version(), "rollout_stages": list(STAGES),
        "rollout_stage_default": cfg.rollout_stage, "run_modes": ["SHADOW"], "handoff": "DISABLED (shadow only)",
        "decision_times": cfg.value("regime.decision_times"), "market_zone": "Asia/Kolkata",
        "gating_presets": {
            "engine": {"breach_measure": "itm_expiry", "probability.volatility_source": "realised_vol",
                       "probability.breach_volatility_source": "atm_iv", "economics.cost_model": "per_leg_statutory"},
            "analyst": {"breach_measure": "touch", "probability.volatility_source": "atm_iv",
                        "probability.breach_volatility_source": "same_as_ev", "economics.cost_model": "per_leg_statutory"},
        },
        "parameters": cfg.parameters(),
    })


def runs(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    portfolio_id = _int(request.GET.get("portfolio_id"))
    limit = max(1, min(_int(request.GET.get("limit"), 20), 100))
    offset = max(0, _int(request.GET.get("offset"), 0))
    qs = SelectionRun.objects.all()
    if portfolio_id is not None:
        qs = qs.filter(portfolio_id=portfolio_id)
    total = qs.count()
    rows = [_summary(r) for r in qs.order_by("-created_at")[offset:offset + limit]]
    return response(rows, meta={"total": total, "limit": limit, "offset": offset})


def run_detail(request, run_id):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    run = SelectionRun.objects.filter(pk=run_id).first()
    if run is None:
        return _error(404, "NOT_FOUND", "Run not found")
    return response({**_summary(run), "payload": run.payload})


def latest(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    portfolio_id = _int(request.GET.get("portfolio_id"))
    if portfolio_id is None:
        return _error(400, "PORTFOLIO_REQUIRED", "portfolio_id is required")
    run = SelectionRun.objects.filter(portfolio_id=portfolio_id, status=SelectionRun.Status.COMPLETED) \
        .exclude(payload={}).order_by("-created_at").first()
    pending = SelectionRun.objects.filter(portfolio_id=portfolio_id, status__in=[
        SelectionRun.Status.QUEUED, SelectionRun.Status.RUNNING]).order_by("-created_at").first()
    return response({"run": None if run is None else {**_summary(run), "payload": run.payload},
                     "pending": None if pending is None else _summary(pending)})


def evaluate(request):
    """Queue a live evaluation for a portfolio (one option-chain snapshot per priced expiry)."""
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    if not services.enabled():
        return _error(409, "FEATURE_DISABLED", "Strategy Selection is disabled (STRATEGY_SELECTION_ENABLED=false)")
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key or len(key) > 100:
        return _error(400, "IDEMPOTENCY_KEY_REQUIRED", "A valid Idempotency-Key header is required")
    body = _body(request)
    if body is None:
        return _error(400, "INVALID_JSON", "Body must be a JSON object")
    portfolio_id = _int(body.get("portfolio_id"))
    if portfolio_id is None:
        return _error(400, "PORTFOLIO_REQUIRED", "portfolio_id is required")
    stage = _int(body.get("rollout_stage"), Config().rollout_stage)
    overrides = body.get("overrides") or {}
    try:
        Config(rollout_stage=stage, overrides=overrides)
    except ConfigRejected as exc:
        return _error(422, exc.code, str(exc))
    run_key = f"manual:{portfolio_id}:{key}"
    existing = SelectionRun.objects.filter(run_key=run_key).first()
    if existing:
        return response(_summary(existing), status=202, meta={"replayed": True})
    gap = int(getattr(settings, "STRATEGY_SELECTION_MANUAL_MIN_SECONDS", 60))
    recent = SelectionRun.objects.filter(portfolio_id=portfolio_id, trigger=SelectionRun.Trigger.MANUAL,
                                         created_at__gte=timezone.now() - timedelta(seconds=gap)) \
        .exclude(status=SelectionRun.Status.FAILED).order_by("-created_at").first()
    if recent:
        return _error(429, "RATE_LIMITED", f"A live evaluation for this portfolio ran less than {gap} s ago; "
                      "use re-evaluate to change settings on the same inputs", {"run_id": recent.pk})
    run = SelectionRun.objects.create(run_key=run_key, portfolio_id=portfolio_id, trigger=SelectionRun.Trigger.MANUAL,
                                      rollout_stage=stage, overrides=overrides,
                                      requested_by=str(body.get("requested_by") or "")[:128])
    from .tasks import execute_selection_run

    try:
        execute_selection_run.apply_async((run.pk,), retry=False, ignore_result=True)
    except Exception as exc:
        SelectionRun.objects.filter(pk=run.pk).update(status=SelectionRun.Status.FAILED,
                                                      error=f"WORKER_UNAVAILABLE: {exc}")
        return _error(503, "WORKER_UNAVAILABLE", "The strategy_selection worker queue is unreachable")
    return response(_summary(run), status=202)


def reevaluate(request, run_id):
    """Same frozen inputs, other stage / gating basis / test values. No gateway call; not stored."""
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request)
    if body is None:
        return _error(400, "INVALID_JSON", "Body must be a JSON object")
    run = SelectionRun.objects.filter(pk=run_id).first()
    if run is None:
        return _error(404, "NOT_FOUND", "Run not found")
    try:
        payload = services.reevaluate(run, rollout_stage=_int(body.get("rollout_stage"), run.rollout_stage),
                                      overrides=body.get("overrides") or {})
    except ConfigRejected as exc:
        return _error(422, exc.code, str(exc))
    except services.SelectionError as exc:
        return _error(exc.status, exc.code, str(exc))
    return response({**_summary(run), "payload": payload}, meta={"reevaluated": True})


def shadow(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    portfolio_id = _int(request.GET.get("portfolio_id"))
    limit = max(1, min(_int(request.GET.get("limit"), 200), 1000))
    offset = max(0, _int(request.GET.get("offset"), 0))
    qs = ShadowCandidate.objects.select_related("run").order_by("-run__created_at", "candidate_id")
    if portfolio_id is not None:
        qs = qs.filter(run__portfolio_id=portfolio_id)
    if request.GET.get("run_id"):
        qs = qs.filter(run_id=_int(request.GET.get("run_id")))
    total = qs.count()
    rows = list(qs[offset:offset + limit])
    data = [{"run_id": r.run_id, "run_created_at": r.run.created_at, "trigger": r.run.trigger,
             "decision_slot": r.run.decision_slot, "regime": r.run.regime, "candidate_id": r.candidate_id,
             "instance_id": r.instance_id, "instance_name": r.instance_name, "structure": r.structure, "method": r.method,
             "expiry": r.expiry, "trading_dte": r.trading_dte, "decision": r.decision, "rank": r.rank,
             "engine_would_accept": r.engine_would_accept, "shadow_flags": r.shadow_flags, "reason": r.reason,
             "predicted_pop": r.predicted_pop, "predicted_net_ev": r.predicted_net_ev, "credit_exec": r.credit_exec,
             "units": r.units, "executed": False, "outcome_status": r.outcome_status,
             "settlement_price": r.settlement_price, "settlement_basis": r.settlement_basis,
             "outcome_net_pnl": r.outcome_net_pnl, "metrics": r.metrics} for r in rows]
    summary_qs = ShadowCandidate.objects.filter(outcome_status=ShadowCandidate.Outcome.SETTLED)
    if portfolio_id is not None:
        summary_qs = summary_qs.filter(run__portfolio_id=portfolio_id)
    return response({"rows": data, "total": total, "limit": limit, "offset": offset,
                     "summary": services.shadow_summary(summary_qs.only("decision", "outcome_status", "outcome_net_pnl")),
                     "note": "Shadow records are never executed. Outcomes use the underlying's close on expiry; "
                             "they are not evidence of profitability."},
                    meta={"total": total, "limit": limit, "offset": offset})
