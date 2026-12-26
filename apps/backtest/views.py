"""Backtest API under /api/v1/backtest/. Envelope {ok, data, error, meta}; the POST needs an Idempotency-Key.

GET  instances/<id>/runs/            the strategy's backtest runs, newest first (limit/offset)
POST instances/<id>/runs/            queue a run {date_from, date_to, starting_capital?, cost_multiplier?}
GET  instances/<id>/defaults/        what the form needs: history range, default capital, version, option support
GET  runs/<run_id>/                  one run with its summary, assumptions and warnings
GET  runs/<run_id>/trades/           its trades
GET  runs/<run_id>/equity/           its daily equity
GET  instances/<id>/nightly/         the strategy's nightly replay checks, newest first (limit/offset)
GET  runs/<run_id>/live-comparison/  live or paper entries over the run's dates, paired with the backtest's
"""

from __future__ import annotations

import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction

from apps.core.views import method_guard, response
from apps.market_data.remote_features import RemoteFeatureUnavailable, remote_features_enabled
from apps.strategies.models import StrategyInstance

from .models import BacktestEquityPoint, BacktestRun, BacktestTrade, NightlyReplayCheck
from .services import BacktestError, create_run, default_capital, is_option_strategy


def _j(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


def _err(status, code, message):
    return response(status=status, error={"code": code, "message": message, "details": {}})


def _page(request, default=20, maximum=200):
    try:
        limit = max(1, min(int(request.GET.get("limit", default)), maximum))
        offset = max(0, int(request.GET.get("offset", 0)))
    except ValueError:
        limit, offset = default, 0
    return limit, offset


def _instance(instance_id):
    return StrategyInstance.objects.select_related("definition", "instrument", "portfolio__account").filter(
        pk=instance_id).first()


def _actor(request):
    user = getattr(request, "user", None)
    return user.get_username() if user is not None and user.is_authenticated else "UNKNOWN"


RUN_FIELDS = ("id", "kind", "status", "instance_id", "instance_name", "strategy_key", "symbol", "timeframe",
              "version_number", "date_from", "date_to", "cost_multiplier", "starting_capital", "progress",
              "sessions_total", "sessions_done", "error", "requested_by", "created_at", "started_at", "finished_at")


def _run_row(run, *, full=False):
    row = {field: getattr(run, field) for field in RUN_FIELDS}
    row["headline"] = {key: (run.summary or {}).get(key) for key in (
        "trades", "win_rate", "net_pnl", "return_pct", "max_drawdown", "charges")}
    if full:
        row.update(summary=run.summary, assumptions=run.assumptions, warnings=run.warnings, parameters=run.parameters)
    return _j(row)


def instance_runs(request, instance_id):
    invalid = method_guard(request, "GET", "POST")
    if invalid:
        return invalid
    instance = _instance(instance_id)
    if instance is None:
        return _err(404, "STRATEGY_INSTANCE_NOT_FOUND", "Strategy instance not found")
    if request.method == "GET":
        limit, offset = _page(request)
        runs = BacktestRun.objects.filter(instance_id=instance.pk, kind=BacktestRun.KIND_MANUAL)
        total = runs.count()
        return response([_run_row(run) for run in runs[offset:offset + limit]],
                        meta={"total": total, "limit": limit, "offset": offset})
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key or len(key) > 150:
        return _err(400, "IDEMPOTENCY_KEY_REQUIRED", "A valid Idempotency-Key header is required")
    try:
        payload = json.loads(request.body or b"{}")
    except ValueError:
        return _err(400, "INVALID_JSON", "The body must be a JSON object")
    if not isinstance(payload, dict):
        return _err(400, "INVALID_JSON", "The body must be a JSON object")
    try:
        run = create_run(instance, payload, requested_by=_actor(request), idempotency_key=f"backtest:{key}")
    except BacktestError as exc:
        return _err(exc.status, exc.code, exc.message)
    if run.status == BacktestRun.QUEUED:
        from .tasks import run_backtest
        transaction.on_commit(lambda: run_backtest.delay(run.pk))
    return response(_run_row(run, full=True), status=202)


def instance_defaults(request, instance_id):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    instance = _instance(instance_id)
    if instance is None:
        return _err(404, "STRATEGY_INSTANCE_NOT_FOUND", "Strategy instance not found")
    supported = is_option_strategy(instance)
    data = {
        "supported": supported, "strategy_key": instance.definition.key, "timeframe": instance.timeframe,
        "version": instance.version, "default_capital": str(default_capital(instance)),
        "history_from": None, "history_to": None, "history_available": False,
        "parameters": instance.parameters,
    }
    if supported and remote_features_enabled():
        from .replay.data import TimescaleReader
        reader = TimescaleReader()
        try:
            first, last = reader.history_bounds()
            data.update(history_from=first, history_to=last, history_available=bool(first))
        except RemoteFeatureUnavailable as exc:
            data["history_error"] = str(exc)
        finally:
            reader.close()
    return response(_j(data))


def run_detail(request, run_id):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    run = BacktestRun.objects.filter(pk=run_id).first()
    if run is None:
        return _err(404, "BACKTEST_RUN_NOT_FOUND", "Backtest run not found")
    return response(_run_row(run, full=True))


def run_trades(request, run_id):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    if not BacktestRun.objects.filter(pk=run_id).exists():
        return _err(404, "BACKTEST_RUN_NOT_FOUND", "Backtest run not found")
    limit, offset = _page(request, default=500, maximum=2000)
    trades = BacktestTrade.objects.filter(run_id=run_id)
    total = trades.count()
    rows = list(trades.values(
        "sequence", "structure", "expiry", "opened_at", "closed_at", "exit_reason", "lots", "entry", "exit", "legs",
        "entry_credit", "max_loss", "gross_pnl", "charges", "net_pnl", "margin",
    )[offset:offset + limit])
    return response(_j(rows), meta={"total": total, "limit": limit, "offset": offset})


def run_equity(request, run_id):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    if not BacktestRun.objects.filter(pk=run_id).exists():
        return _err(404, "BACKTEST_RUN_NOT_FOUND", "Backtest run not found")
    rows = list(BacktestEquityPoint.objects.filter(run_id=run_id).values(
        "session_date", "equity", "realised_net", "open_pnl", "charges", "margin_blocked", "deposit_needed"))
    return response(_j(rows))


def instance_nightly(request, instance_id):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    limit, offset = _page(request, default=14, maximum=120)
    checks = NightlyReplayCheck.objects.filter(instance_id=instance_id)
    total = checks.count()
    rows = list(checks.values("id", "session_date", "status", "checks", "mismatches", "counts", "detail",
                              "updated_at")[offset:offset + limit])
    return response(_j(rows), meta={"total": total, "limit": limit, "offset": offset})


def run_live_comparison(request, run_id):
    """What the strategy really did (live or paper) over this run's dates, paired with the backtest's trades."""
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    run = BacktestRun.objects.filter(pk=run_id).first()
    if run is None:
        return _err(404, "BACKTEST_RUN_NOT_FOUND", "Backtest run not found")
    if run.status != BacktestRun.DONE:
        return _err(409, "BACKTEST_NOT_FINISHED", "The run has not finished yet")
    from .live import compare
    return response(_j(compare(run)))
