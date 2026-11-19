"""Unified evaluation pipeline: data -> regime -> 14 strategies -> risk -> stages -> ranking (reference 15)."""
# Ported from the analysts' reference implementation finflock_strategy_engine.py (Strategy Engine v2.0.0).
# Quant logic is copied unchanged; every deliberate change is listed in docs/strategy-engine/QUANT_CHANGES.md.
from __future__ import annotations

import json
import logging
from dataclasses import asdict
import os
import threading
import uuid
from typing import Optional

from .broker import BrokerGateway
from .calendar import now_ist
from .config import Config, load_registry
from .data_hub import DataHub, MarketState
from .models import jsonable
from .regime import MarketRegimeEngine
from .risk import RiskManager, stage_of
from .sources import EventSource, ScoreSource
from .strategies import SELECTOR_PEERS, STRATEGIES, STRATEGY_BY_ID, EvalContext, Strategy, regime_fit

ENGINE_VERSION = "2.0.0"
LOG = logging.getLogger("strategy_engine")


class Engine:
    """Owns configuration, data, regime, strategies, risk, execution and the audit trail."""

    def __init__(self, store, gateway: Optional[BrokerGateway], scores: ScoreSource, events: EventSource,
                 desk_settings_path: Optional[str] = None, profiles: Optional[dict] = None, exit_gate=None):
        self.store, self.gw, self.scores, self.events = store, gateway, scores, events
        self.registry = load_registry(profiles)
        self.desk_settings_path = desk_settings_path
        self.exit_gate = exit_gate
        if desk_settings_path:
            apply_desk_settings(self.registry, desk_settings_path)
        self.last_run: Optional[dict] = None
        self.last_ms: Optional[MarketState] = None
        self._lock = threading.RLock()
        from .execution import ExecutionEngine
        self.execution = ExecutionEngine(self)
        self.last_ctx = None

    def config(self) -> Config:
        stage = self.store.get_setting("rollout_stage", self.registry.get("rollout_stage_default", 1))
        # Q1: lot size and strike step are per run and come only from IBKR (set by the board pipeline); the registry's
        # documented 65 / 50 are never used as a fallback.
        cfg = Config(self.registry, rollout_stage=stage, run_mode="SHADOW", overrides=self.store.get_setting("overrides", {}) or {})
        cfg.registry["lot_size"]["value"] = None
        cfg.registry["lot_size"]["source"] = "IBKR contract details (per evaluation; no fallback)"
        cfg.registry["strike_step"]["value"] = None
        cfg.registry["strike_step"]["source"] = "IBKR option chain (per evaluation; no fallback)"
        return cfg

    def strategy_mode(self, sid) -> str:
        return (self.store.get_setting("strategy_modes", {}) or {}).get(sid, "SHADOW")

    def budget(self, ms: MarketState, cfg: Config) -> Optional[float]:
        nlv = (ms.account or {}).get("NetLiquidation")
        return None if nlv is None else min(nlv, cfg.value("capital.policy_capital_inr"))

    def open_positions(self):
        return self.store.positions(statuses=("OPEN", "PENDING_ENTRY", "PENDING_EXIT"))

    def day_pnl(self):
        """Q11: realised P&L of positions closed today plus the latest mark of every open engine position.
        None when an open position has no mark yet (the R6 check then reports UNAVAILABLE and blocks)."""
        realised = self.store.realised_pnl_on(now_ist().date())
        unreal = 0.0
        for p in self.store.positions(statuses=("OPEN", "PENDING_EXIT")):
            if p.get("unrealised_pnl") is None:
                return None
            unreal += p["unrealised_pnl"]
        return realised + unreal

    def evaluate(self, trigger="scheduled") -> dict:
        with self._lock:
            cfg = self.config()
            tw = cfg.value("strategies.fixed_weight_rebalance.target_weights") or {}
            ms = DataHub(self.gw, cfg.registry, self.scores, self.events).collect(with_options=True, stock_symbols=list(tw))
            self.last_ms = ms
            reng = MarketRegimeEngine(cfg, self.store, trigger)
            regime = reng.assess(ms)
            regime["legacy_dict"] = reng.legacy_regime_dict(regime, ms)
            run_id = "RUN-" + uuid.uuid4().hex[:10].upper()
            open_pos = self.open_positions()
            ctx = EvalContext(cfg, ms, regime, self.store, self.scores, self.budget(ms, cfg), open_pos, run_id)
            gates = self.execution.entry_gates(ms, cfg)
            results, raw = {}, {}
            order = [s for s in STRATEGIES if s.sid != "rps_auto_selector"] + [STRATEGY_BY_ID["rps_auto_selector"]]
            selector_on = self.strategy_mode("rps_auto_selector") != "OFF"
            for s in order:
                if s.sid == "rps_auto_selector":
                    ctx.peer_results = raw
                # Q7: the selector's peers are always evaluated for the selector's benefit; an OFF peer is never executed.
                peer_only = selector_on and s.sid in SELECTOR_PEERS and self.strategy_mode(s.sid) == "OFF"
                raw[s.sid], results[s.sid] = self._evaluate_strategy(s, ctx, open_pos, gates, peer_only=peer_only)
            ranked = []
            for sid, r in results.items():
                ranked += [o for o in r["opportunities"] if o["stage"] == "EXECUTION_ELIGIBLE"]
            ranked.sort(key=lambda o: (-o["regime_fit_score"], -(o["rank_key"] if o["rank_key"] is not None else -1e9),
                                       0 if o["strategy"] == "rps_auto_selector" else 1))
            # Q8: one leg set is queued once per cycle. Ties go to the RPS selector (desk decision recorded in
            # QUANT_CHANGES.md); the duplicate is kept on the board with the reason.
            seen, deduped = {}, []
            for o in ranked:
                key = tuple(sorted(f"{l.get('con_id')}:{l['side']}" for l in o["legs"]))
                if key in seen:
                    o["stage"] = "APPROVED_FOR_REVIEW"
                    o["blockers"] = o.get("blockers", []) + [f"Same legs already queued by {seen[key]} this cycle"]
                    continue
                seen[key] = o["candidate_id"]
                deduped.append(o)
            ranked = deduped
            for i, o in enumerate(ranked, 1):
                o["exec_rank"] = i
            payload = {"run_id": run_id, "trigger": trigger, "as_of": ms.as_of, "engine_version": ENGINE_VERSION,
                       "connected": ms.connected, "spot": ms.spot, "spot_ts": ms.spot_ts, "inputs": {k: asdict(v) for k, v in ms.inputs.items()},
                       "account": ms.account, "regime": {k: v for k, v in regime.items() if k != "legacy_dict"},
                       "config": {"version": cfg.version, "rollout_stage": cfg.rollout_stage},
                       "execution": {"mode": self.execution.mode()[0], "entry_gates": gates},
                       "strategies": results, "execution_queue": [o["candidate_id"] for o in ranked],
                       "budget_nlv": ctx.budget_nlv, "lot_size": ms.lot_size(), "order_lot": ms.order_lot()}
            payload = jsonable(payload)
            n_c = sum(len(r["opportunities"]) for r in results.values())
            self.store.save_run(run_id, ms.as_of, regime["confirmed"], "CONNECTED" if ms.connected else "DISCONNECTED",
                                n_c, len(ranked), payload, trigger)
            self.last_run = payload
            self.last_ctx = ctx
            return payload

    def _evaluate_strategy(self, s: Strategy, ctx: EvalContext, open_pos, gates, peer_only=False):
        cfg, sid = ctx.cfg, s.sid
        fit = regime_fit(sid, ctx.regime["confirmed"])
        mode = self.strategy_mode(sid)
        missing = s.missing_inputs(ctx.ms)
        base = {"id": sid, "name": s.name, "family": s.family, "mode": mode, "regime_fit": fit, "missing_inputs": missing,
                "signal": False, "signal_checks": [], "opportunities": [], "explanation": ""}
        raw = {"opportunities": []}
        if mode == "OFF" and not peer_only:
            base["explanation"] = "Strategy disabled"
            self.store.log_decision(ctx.run_id, sid, None, "SUITABILITY", "DISABLED", "Strategy mode OFF")
            return raw, base
        if not ctx.ms.connected:
            base["explanation"] = "IBKR disconnected: not evaluated"
            return raw, base
        if fit["fit"] == "UNSUITABLE":
            base["explanation"] = fit["reason"]
            self.store.log_decision(ctx.run_id, sid, None, "SUITABILITY", "UNSUITABLE", fit["reason"])
            return raw, base
        if missing and sid != "fixed_weight_rebalance":
            base["explanation"] = "Unavailable: " + "; ".join(missing)
            self.store.log_decision(ctx.run_id, sid, None, "DATA", "UNAVAILABLE", base["explanation"])
            return raw, base
        try:
            r = s.evaluate(ctx)
        except Exception as e:  # a strategy failure must never stop the others
            LOG.exception("strategy %s failed", sid)
            base["explanation"] = f"Evaluation error: {type(e).__name__}: {e}"
            self.store.log_decision(ctx.run_id, sid, None, "SIGNAL", "ERROR", base["explanation"])
            return raw, base
        raw = r
        base.update({"signal": r["signal"], "signal_checks": [c.to_dict() for c in r["signal_checks"]],
                     "explanation": (("Strategy OFF: evaluated only as an input to the RPS Auto Selector; never executed. ")
                                     if peer_only else "") + r["explanation"], "peer_only": peer_only})
        rm = RiskManager(cfg)
        dp = self.day_pnl()
        out = []
        for o in r["opportunities"]:
            risk = rm.check(o, ctx, open_pos, dp)
            stage, blockers = stage_of(o, fit, risk, mode, gates)
            o.stage = stage
            d = o.to_dict()
            d.update({"stage": stage, "blockers": blockers, "risk_checks": [c.to_dict() for c in risk], "regime_fit": fit["fit"],
                      "regime_fit_score": fit["score"], "mode": mode})
            out.append(d)
            self.store.log_decision(ctx.run_id, sid, o.candidate_id, stage, "PASS" if stage in ("APPROVED_FOR_REVIEW", "EXECUTION_ELIGIBLE") else "STOP",
                                    "; ".join(blockers) or "All conditions met", {"net_ev": o.net_ev, "max_loss": o.max_loss})
        within = sorted(out, key=lambda x: -(x["rank_key"] if x["rank_key"] is not None else -1e9))
        for i, d in enumerate([x for x in within if x["stage"] in ("APPROVED_FOR_REVIEW", "EXECUTION_ELIGIBLE")], 1):
            d["rank"] = i
            d["rank_reason"] = ("Highest" if i == 1 else f"#{i}") + " net EV per rupee of maximum loss within the strategy" \
                if d["rank_key"] is not None else "No model EV (futures / allocation): ordered by regime fit only"
        base["opportunities"] = within
        if not r["signal"]:
            self.store.log_decision(ctx.run_id, sid, None, "SIGNAL", "NO_SIGNAL", r["explanation"])
        return raw, base


def apply_desk_settings(registry: dict, path: str):
    """Desk-owned values (e.g. the fixed-weight target portfolio) from a JSON file {"param.path": value}.
    Recorded with status DESK_SETTING so the board shows they came from the desk, not from the proposal."""
    with open(path, encoding="utf-8") as f:
        settings = json.load(f)
    for p, v in settings.items():
        node = registry
        for part in p.split("."):
            node = node[part]
        node["value"] = v
        node["status"] = "DESK_SETTING"
        node["source"] = f"Desk settings file {os.path.basename(path)}"
