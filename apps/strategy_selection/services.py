"""Run orchestration, shadow log and outcome settlement for the Strategy Selection board.

A run = live inputs from the engine (sources.py) -> pure pipeline -> stored board payload + frozen inputs +
one ShadowCandidate row per candidate. Never writes to an engine table.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import pipeline, snapshot, sources
from .models import SelectionRun, ShadowCandidate
from .registry import Config, rules_version

logger = logging.getLogger(__name__)


class SelectionError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def enabled() -> bool:
    return bool(getattr(settings, "STRATEGY_SELECTION_ENABLED", False))


def lead_instance(instances):
    """The instance whose chain parameters (strike count, trading class, zone) drive the market snapshot."""
    return next((i for i in instances if i.enabled), instances[0])


def execute_run(run: SelectionRun, now=None) -> SelectionRun:
    now = now or timezone.now()
    SelectionRun.objects.filter(pk=run.pk).update(status=SelectionRun.Status.RUNNING, started_at=now)
    try:
        cfg = Config(rollout_stage=run.rollout_stage, overrides=run.overrides)
        engine_instances = [i for i in sources.option_instances(run.portfolio_id)
                            if run.underlying in ("", i.instrument.symbol)]
        if not engine_instances:
            raise SelectionError(409, "NO_OPTION_INSTANCES", "This portfolio has no option instance the board covers")
        lead = lead_instance(engine_instances)
        views = [sources.instance_view(i, now) for i in engine_instances if i.instrument_id == lead.instrument_id]
        market = sources.market_inputs(lead, cfg, now=now)
        market.extra["uncovered_instances"] = sources.uncovered_instances(run.portfolio_id)
        payload = pipeline.evaluate(market, views, cfg)
        payload["market"]["uncovered_instances"] = pipeline.clean(market.extra["uncovered_instances"])
        _store(run, payload, snapshot.freeze(market, views), market)
    except SelectionError as exc:
        SelectionRun.objects.filter(pk=run.pk).update(status=SelectionRun.Status.FAILED, error=f"{exc.code}: {exc}",
                                                      completed_at=timezone.now())
    except Exception as exc:  # fail open: a board failure never propagates beyond its own worker
        logger.exception("strategy_selection: run %s failed", run.pk)
        SelectionRun.objects.filter(pk=run.pk).update(status=SelectionRun.Status.FAILED, error=str(exc)[:2000],
                                                      completed_at=timezone.now())
    run.refresh_from_db()
    return run


def _store(run, payload, frozen, market):
    payload["run"] = {"run_id": run.pk, "run_key": run.run_key, "trigger": run.trigger,
                      "decision_slot": run.decision_slot, "evaluated_at": timezone.now().isoformat()}
    cands = payload["candidates"]
    with transaction.atomic():
        ShadowCandidate.objects.filter(run=run).delete()
        ShadowCandidate.objects.bulk_create([ShadowCandidate(
            run=run, candidate_id=c["candidate_id"], instance_id=c["instance_id"], instance_name=c["instance_name"],
            structure=c["structure"], method=c["method"], expiry=c["expiry"], trading_dte=c["trading_dte"],
            decision=c["decision"], rank=c["rank"], engine_would_accept=c["engine"].get("engine_would_accept"),
            legs=c["legs"], metrics=_shadow_metrics(c["metrics"]),
            shadow_flags=[x["label"] for x in payload["decisions"][c["candidate_id"]]["shadow_flags"]],
            reason=c["reason"][:4000], units=c["metrics"].get("units"), credit_exec=c["metrics"].get("credit_exec"),
            round_trip_cost=c["metrics"].get("round_trip_cost"), predicted_pop=c["metrics"].get("pop"),
            predicted_net_ev=c["metrics"].get("net_ev_inr"),
            outcome_status=ShadowCandidate.Outcome.PENDING if c["legs"] and c["metrics"].get("credit_exec") is not None
            else ShadowCandidate.Outcome.UNAVAILABLE,
        ) for c in cands])
        SelectionRun.objects.filter(pk=run.pk).update(
            status=SelectionRun.Status.COMPLETED, payload=payload, inputs=frozen, completed_at=timezone.now(),
            as_of=market.as_of, provenance=market.provenance, underlying=market.underlying,
            instrument_id=market.instrument_id,
            regime=payload["regime"]["regime"], candidate_count=len(cands), rules_version=rules_version(),
            selected_count=sum(1 for c in cands if c["decision"] == "SELECTED"))


def _shadow_metrics(mt):
    keys = ("credit_exec", "credit_inr", "max_loss_inr", "net_ev_inr", "pop", "pop_net_of_cost", "breach_max_side",
            "breach_either", "tqs", "tqs_coverage", "net_ev_to_max_loss", "credit_to_width", "credit_to_cost",
            "round_trip_cost", "cost_statutory", "cost_engine_flat", "ev_by_basis", "units", "lot_size", "lots")
    return {k: mt.get(k) for k in keys}


def reevaluate(run: SelectionRun, *, rollout_stage, overrides) -> dict:
    """Same frozen inputs, different board settings. Not stored: the shadow log keeps the scheduled defaults."""
    if run.status != SelectionRun.Status.COMPLETED or not run.inputs:
        raise SelectionError(409, "RUN_NOT_COMPLETED", "Only a completed run can be re-evaluated")
    cfg = Config(rollout_stage=rollout_stage, overrides=overrides)
    market, views = snapshot.thaw(run.inputs)
    payload = pipeline.evaluate(market, views, cfg)
    payload["market"]["uncovered_instances"] = run.payload.get("market", {}).get("uncovered_instances", [])
    payload["run"] = {"run_id": run.pk, "run_key": run.run_key, "trigger": run.trigger, "decision_slot": run.decision_slot,
                      "evaluated_at": timezone.now().isoformat(), "reevaluated": True}
    return payload


def shadow_summary(rows):
    """Accepted (SELECTED/ELIGIBLE) vs rejected, on settled outcomes only. n is always reported."""
    groups = defaultdict(list)
    for row in rows:
        if row.outcome_status != ShadowCandidate.Outcome.SETTLED or row.outcome_net_pnl is None:
            continue
        groups["accepted" if row.decision in ("SELECTED", "ELIGIBLE") else row.decision.lower()].append(row.outcome_net_pnl)
    return {name: {"n": len(values), "avg_net_pnl": round(sum(values) / len(values), 2),
                   "pct_profitable": round(100 * sum(1 for v in values if v > 0) / len(values), 1)}
            for name, values in groups.items() if values}


def settlement_price(instrument_id, expiry):
    """The underlying's daily close on expiry day (proxy for the official settlement; I7)."""
    from apps.market_streams.models import MarketBar

    row = MarketBar.objects.filter(instrument_id=instrument_id, interval="1d", is_final=True,
                                   window_end__date=expiry).order_by("-version").values("close").first()
    if row:
        return float(row["close"]), "IBKR daily close on expiry (proxy for official settlement)"
    return None, ""


def settle_outcomes(today=None) -> int:
    from .probability import np, settlement_loss

    today = today or timezone.localdate()
    pending = ShadowCandidate.objects.filter(outcome_status=ShadowCandidate.Outcome.PENDING, expiry__lt=today) \
        .select_related("run")[:2000]
    settled = 0
    cache = {}
    for row in pending:
        instrument_id = row.run.instrument_id
        key = (instrument_id, row.expiry)
        if key not in cache:
            cache[key] = settlement_price(instrument_id, row.expiry) if instrument_id else (None, "")
        price, basis = cache[key]
        if price is None:
            if row.expiry < today - timedelta(days=10):
                row.outcome_status = ShadowCandidate.Outcome.UNAVAILABLE
                row.save(update_fields=["outcome_status"])
            continue
        legs =[(l["right"], float(l["strike"]), l["side"]) for l in row.legs]
        loss = float(settlement_loss(np.array([price]), legs)[0])
        row.outcome_net_pnl = round((row.credit_exec - loss) * (row.units or 0) - (row.round_trip_cost or 0), 2)
        row.settlement_price, row.settlement_basis = price, basis
        row.outcome_status, row.settled_at = ShadowCandidate.Outcome.SETTLED, timezone.now()
        row.save(update_fields=["outcome_net_pnl", "settlement_price", "settlement_basis", "outcome_status", "settled_at"])
        settled += 1
    return settled


def prune(now=None) -> dict:
    """Payloads and frozen inputs are large: keep them STRATEGY_SELECTION_PAYLOAD_DAYS; keep the shadow rows
    STRATEGY_SELECTION_RETENTION_DAYS (approved: 180) for validation."""
    now = now or timezone.now()
    payload_days = int(getattr(settings, "STRATEGY_SELECTION_PAYLOAD_DAYS", 30))
    keep_days = int(getattr(settings, "STRATEGY_SELECTION_RETENTION_DAYS", 180))
    slimmed = SelectionRun.objects.filter(created_at__lt=now - timedelta(days=payload_days)).exclude(inputs={}) \
        .update(payload={}, inputs={})
    deleted, _ = SelectionRun.objects.filter(created_at__lt=now - timedelta(days=keep_days)).delete()
    from .capture import prune_captures

    captures = prune_captures(now.date())
    return {"slimmed": slimmed, "deleted": deleted, "chain_captures": captures}
