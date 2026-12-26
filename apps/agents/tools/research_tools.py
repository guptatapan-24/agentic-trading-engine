"""Research tools (phase 4): start a backtest of a strategy, optionally with changed parameters, over a window that
ends yesterday. It runs on the backtest worker (its own queue, lowest CPU priority) with the same charges and rules
as the Backtest tab; no trading effect. Results are read back with get_backtest."""
import hashlib
import json
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.agents import conf, engine

from . import Tool, obj, register
from .actions import INT, REASON, ActionSpec, Target, ToolError

WINDOWS = ("IN_SAMPLE", "OUT_OF_SAMPLE", "FULL")


def window_dates(window, today=None):
    """(date_from, date_to). OUT_OF_SAMPLE is the last `out_of_sample_days` before yesterday; IN_SAMPLE the rest."""
    today = today or timezone.localdate()
    end = today - timedelta(days=1)
    start = end - timedelta(days=conf.threshold("research", "lookback_days"))
    split = end - timedelta(days=conf.threshold("research", "out_of_sample_days"))
    if window == "IN_SAMPLE":
        return start, split
    if window == "OUT_OF_SAMPLE":
        return split + timedelta(days=1), end
    return start, end


def overrides_hash(overrides):
    return hashlib.sha256(json.dumps(overrides or {}, sort_keys=True, default=str).encode()).hexdigest()[:12]


class RunBacktestSpec(ActionSpec):
    def resolve(self, args):
        from apps.agents.models import AgentAction
        from apps.backtest.services import is_option_strategy
        from apps.strategies.models import StrategyInstance

        instance = StrategyInstance.objects.select_related("definition").filter(pk=args.get("strategy_instance_id")).first()
        if instance is None:
            raise ToolError("STRATEGY_NOT_FOUND")
        if not is_option_strategy(instance):
            raise ToolError("BACKTESTS_COVER_OPTION_STRATEGIES_ONLY")
        window = str(args.get("window") or "FULL").upper()
        if window not in WINDOWS:
            raise ToolError("UNKNOWN_WINDOW")
        overrides = args.get("parameter_overrides") or {}
        if not isinstance(overrides, dict):
            raise ToolError("PARAMETER_OVERRIDES_MUST_BE_AN_OBJECT")
        today = timezone.localdate()
        started = AgentAction.objects.filter(agent="research", tool="run_backtest", status__in=["EXECUTED", "VERIFIED"],
                                             created_at__date=today).count()
        if started >= conf.threshold("research", "max_runs_per_day"):
            raise ToolError("DAILY_BACKTEST_LIMIT")
        date_from, date_to = window_dates(window, today)
        label = f"backtest {instance.name} {window.lower()} {date_from}..{date_to}"
        if overrides:
            label += " with " + ", ".join(f"{k}={v}" for k, v in sorted(overrides.items()))
        return Target(key=f"backtest:{instance.pk}:{overrides_hash(overrides)}:{window}:{today}", label=label[:200],
                      portfolio_id=None, strategy_instance_id=None,  # no trading effect: never gated as LIVE
                      arguments={"strategy_instance_id": instance.pk, "parameter_overrides": overrides,
                                 "window": window, "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
                                 "tag": str(args.get("tag") or "")[:60]})

    def execute(self, action):
        from apps.backtest.services import BacktestError, create_run
        from apps.backtest.tasks import run_backtest
        from apps.strategies.models import StrategyInstance

        a = action.arguments
        instance = StrategyInstance.objects.select_related("definition", "instrument").get(pk=a["strategy_instance_id"])
        try:
            run = create_run(instance, {"date_from": a["date_from"], "date_to": a["date_to"],
                                        "parameter_overrides": a["parameter_overrides"]},
                             requested_by=f"agent-{action.agent}", idempotency_key=f"agent:{action.idempotency_key}"[:160])
        except BacktestError as exc:
            return engine.EngineCallResult(exc.status, {"ok": False, "error": {"code": exc.code, "message": exc.message}})
        if run.status == run.QUEUED:
            transaction.on_commit(lambda: run_backtest.delay(run.pk))
        return engine.EngineCallResult(202, {"ok": True, "data": {"backtest_run_id": run.pk, "status": run.status}})

    def verify(self, action):
        run_id = ((action.result or {}).get("data") or {}).get("backtest_run_id")
        return {"backtest_run_id": run_id, "as_expected": bool(run_id)}


register(Tool(
    "run_backtest", "Backtest a strategy (optionally with changed parameters) over IN_SAMPLE, OUT_OF_SAMPLE or FULL, "
    "ending yesterday. It runs in the background; read it later with get_backtest.",
    obj({"strategy_instance_id": INT, "window": {"type": "string", "enum": list(WINDOWS)},
         "parameter_overrides": {"type": "object"}, "tag": {"type": "string"}, "reason": REASON},
        ["strategy_instance_id", "window", "reason"]), "ACTION", RunBacktestSpec(), "LOW", ("research",)))
