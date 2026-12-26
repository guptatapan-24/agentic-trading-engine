"""Create and execute backtest runs. Reads strategy rows, never writes them."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.market_data.remote_features import RemoteFeatureUnavailable, remote_features_enabled, remote_symbol
from apps.strategies.framework import current_version
from apps.strategies.models import StrategyInstance
from apps.strategies.plugins.registry import get_plugin

from .models import BacktestEquityPoint, BacktestRun, BacktestTrade
from .replay.data import TimescaleReader, lot_size_for
from .replay.margin import MarginTape
from .replay.charges import DatedCharges
from .replay.runner import ReplayConfig, assumptions, replay, summarise

LOG = logging.getLogger("backtest")
MAX_SPAN_DAYS = 731


class BacktestError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def is_option_strategy(instance) -> bool:
    return bool(getattr(get_plugin(instance.definition), "requires_option_context", False))


def default_capital(instance) -> Decimal:
    account = getattr(instance.portfolio, "account", None)
    return Decimal(str(getattr(account, "net_liquidation", 0) or 0))


def _decimal(value, name, *, low, high):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise BacktestError("INVALID_INPUT", f"{name} must be a number")
    if not (low <= number <= high):
        raise BacktestError("INVALID_INPUT", f"{name} must be between {low} and {high}")
    return number


def create_run(instance: StrategyInstance, payload: dict, *, requested_by="UNKNOWN", idempotency_key=None):
    """Validate a request and store a QUEUED run frozen to the strategy's current version and parameters."""
    if not getattr(settings, "BACKTEST_ENABLED", True):
        raise BacktestError("BACKTEST_DISABLED", "Backtests are switched off on this server", 503)
    if not is_option_strategy(instance):
        raise BacktestError("UNSUPPORTED_STRATEGY", "Backtests are available for option strategies only")
    if not remote_features_enabled():
        raise BacktestError("HISTORY_UNAVAILABLE", "No historical market-data database is configured", 503)
    try:
        date_from = date.fromisoformat(str(payload.get("date_from")))
        date_to = date.fromisoformat(str(payload.get("date_to")))
    except ValueError:
        raise BacktestError("INVALID_INPUT", "date_from and date_to must be ISO dates (YYYY-MM-DD)")
    if date_from > date_to:
        raise BacktestError("INVALID_INPUT", "date_from must not be after date_to")
    if (date_to - date_from).days > MAX_SPAN_DAYS:
        raise BacktestError("INVALID_INPUT", "A backtest can cover at most two years")
    if date_to >= timezone.localdate():
        raise BacktestError("INVALID_INPUT", "date_to must be a completed session (yesterday or earlier)")
    symbol = remote_symbol(instance.instrument)
    if not lot_size_for(symbol, date_to):
        # Without a lot size every option row is dropped and the run would report "no trades" instead of the reason.
        raise BacktestError("UNSUPPORTED_SYMBOL", f"Backtests do not have the lot size of {symbol} yet")
    capital = _decimal(payload.get("starting_capital") or default_capital(instance), "starting_capital",
                       low=Decimal("1000"), high=Decimal("1000000000"))
    cost_multiplier = _decimal(payload.get("cost_multiplier", 1), "cost_multiplier", low=Decimal("0"), high=Decimal("5"))
    version = current_version(instance)
    snapshot = version.configuration_snapshot or {}
    parameters = dict(snapshot.get("parameters") or instance.parameters or {})
    overrides = payload.get("parameter_overrides") or {}
    if overrides:
        # "What if" runs (the Research agent tests a suggested parameter): the strategy's own validation decides.
        if not isinstance(overrides, dict) or len(overrides) > 10:
            raise BacktestError("INVALID_INPUT", "parameter_overrides must be an object with at most 10 keys")
        from apps.strategies.plugins import get_plugin

        parameters.update(overrides)
        try:
            get_plugin(instance.definition).validate_configuration(parameters, instance.target_configuration)
        except ValueError as exc:
            raise BacktestError("INVALID_INPUT", f"parameter_overrides: {exc}"[:300])
    try:
        with transaction.atomic():
            return BacktestRun.objects.create(
                kind=BacktestRun.KIND_MANUAL, instance_id=instance.pk, instance_name=instance.name,
                strategy_key=instance.definition.key, symbol=symbol,
                timeframe=snapshot.get("timeframe") or instance.timeframe,
                version_id=version.pk, version_number=version.version,
                parameters=parameters,
                date_from=date_from, date_to=date_to, cost_multiplier=cost_multiplier, starting_capital=capital,
                requested_by=requested_by, idempotency_key=idempotency_key,
            )
    except IntegrityError:
        existing = BacktestRun.objects.filter(idempotency_key=idempotency_key).first()
        if existing is None or existing.instance_id != instance.pk or existing.date_from != date_from \
                or existing.date_to != date_to:
            raise BacktestError("IDEMPOTENCY_CONFLICT", "Idempotency-Key was already used for a different request", 409)
        return existing


def config_for(run: BacktestRun) -> ReplayConfig:
    return ReplayConfig(
        symbol=run.symbol, definition_key=run.strategy_key, parameters=run.parameters, timeframe=run.timeframe,
        capital=Decimal(run.starting_capital), cost_multiplier=Decimal(run.cost_multiplier),
        half_spread=Decimal(str(getattr(settings, "BACKTEST_HALF_SPREAD", "0.25"))),
        thin_volume=int(getattr(settings, "BACKTEST_THIN_VOLUME", 1000)),
    )


def execute_run(run_id: int):
    """Run one QUEUED backtest to the end. Safe to call twice: only a QUEUED run is claimed."""
    claimed = BacktestRun.objects.filter(pk=run_id, status=BacktestRun.QUEUED).update(
        status=BacktestRun.RUNNING, started_at=timezone.now(), error="",
    )
    if not claimed:
        return "SKIPPED"
    run = BacktestRun.objects.get(pk=run_id)
    config = config_for(run)
    reader = None
    try:
        reader = TimescaleReader()
        sessions = reader.completed_sessions(run.date_from, run.date_to)
        BacktestRun.objects.filter(pk=run.pk).update(sessions_total=len(sessions), assumptions=assumptions(config))

        def progress(done, total):
            BacktestRun.objects.filter(pk=run.pk).update(sessions_done=done, progress=int(done * 100 / max(total, 1)))

        tape = MarginTape(config.symbol, charges=DatedCharges(cost_multiplier=config.cost_multiplier))
        strategy, equity = replay(config, reader, sessions, on_session=progress, margin_tape=tape)
        summary = summarise(strategy, equity, config.capital)
        warnings = [{"code": code, "count": count} for code, count in sorted(strategy.warnings.items())]
        margin = {"trades": {}, "equity": {}}
        try:
            margin = tape.report(strategy, equity, capital=config.capital, lots=config.parameters.get("lots", 1))
            summary["capital"] = margin["summary"]
        except Exception as exc:  # noqa: BLE001 - the capital report never fails the run (report only)
            LOG.warning("backtest run %s: capital needed not computed: %s", run.pk, exc)
            warnings.append({"code": "MARGIN_NOT_COMPUTED", "count": 1, "detail": str(exc)[:500]})
        if not sessions:
            warnings.append({"code": "NO_COMPLETED_SESSIONS",
                             "count": 0, "detail": "No completed ingestion batch in the chosen dates"})
        with transaction.atomic():
            BacktestTrade.objects.filter(run=run).delete()
            BacktestEquityPoint.objects.filter(run=run).delete()
            BacktestTrade.objects.bulk_create([BacktestTrade(
                run=run, sequence=trade["sequence"], structure=trade["structure"],
                expiry=date.fromisoformat(trade["expiry"]), opened_at=trade["opened_at"], closed_at=trade["closed_at"],
                exit_reason=trade["exit_reason"], lots=int(Decimal(trade["lots"])),
                entry={**trade["entry"], "exit_detail": trade["exit_detail"], "why": entry_why(trade["entry"])},
                exit=trade.get("exit") or {}, legs=trade["legs"],
                entry_credit=Decimal(trade["entry_credit"]),
                max_loss=_money_or_none(trade.get("max_loss")),
                gross_pnl=Decimal(trade["gross_pnl"]), charges=Decimal(trade["charges"]),
                net_pnl=Decimal(trade["net_pnl"]), margin=margin["trades"].get(trade["sequence"], {}),
            ) for trade in strategy.trades])
            BacktestEquityPoint.objects.bulk_create([BacktestEquityPoint(
                run=run, session_date=date.fromisoformat(point["session_date"]), equity=Decimal(point["equity"]),
                realised_net=Decimal(point["realised_net"]), open_pnl=Decimal(point["open_pnl"]),
                charges=Decimal(point["charges"]),
                **{key: Decimal(value) for key, value in margin["equity"].get(point["session_date"], {}).items()},
            ) for point in equity])
            BacktestRun.objects.filter(pk=run.pk).update(
                status=BacktestRun.DONE, progress=100, summary=summary, warnings=warnings,
                finished_at=timezone.now(),
            )
        return "DONE"
    except RemoteFeatureUnavailable as exc:
        _fail(run, f"Historical data is unavailable: {exc}")
    except Exception as exc:  # noqa: BLE001 - a failed backtest is recorded, never retried in a loop
        LOG.exception("backtest run %s failed", run.pk)
        _fail(run, f"{type(exc).__name__}: {exc}")
    finally:
        if reader is not None:
            reader.close()
    return "FAILED"


WHY_KEYS = ("pop_percent", "tqs", "tqs_factor_coverage", "decision_band", "net_expected_pnl", "expected_pnl",
            "max_profit", "max_loss", "entry_cashflow", "round_trip_cost", "risk_adjusted_return", "breakeven_lower",
            "breakeven_upper", "upper_breach", "lower_breach", "implied_volatility", "iv_rank", "expected_move")


def entry_why(entry: dict) -> dict:
    """The few numbers that explain an entry: the RPS gate and the selected structure's ranking figures."""
    rps = entry.get("rps") or {}
    selected = entry.get("selected") or {}
    return {
        "rps_score": entry.get("entry_score"),
        "rps_components": rps.get("component_scores"),
        "spot": entry.get("spot"),
        "atr_support": rps.get("atr_support"), "atr_resistance": rps.get("atr_resistance"),
        **{key: selected.get(key) for key in WHY_KEYS if selected.get(key) is not None},
    }


def _fail(run, message):
    BacktestRun.objects.filter(pk=run.pk).update(status=BacktestRun.FAILED, error=message[:2000],
                                                 finished_at=timezone.now())


def _money_or_none(value):
    try:
        return None if value in (None, "", "None") else Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def recover_stale_runs(older_than=timedelta(hours=6)):
    """A worker restart leaves a RUNNING run behind; mark it failed so the screen does not spin forever."""
    cutoff = timezone.now() - older_than
    return BacktestRun.objects.filter(status=BacktestRun.RUNNING, started_at__lt=cutoff).update(
        status=BacktestRun.FAILED, error="The backtest worker stopped before the run finished", finished_at=timezone.now(),
    )
