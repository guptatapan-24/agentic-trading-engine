"""Strategy Engine API under /api/v1/strategy-engine/ (reference section 17b, terminal conventions).

Envelope {ok, data, error, meta}; every state-changing call needs an Idempotency-Key and is written to the decision
log with the caller's username when the request is authenticated (else "UNKNOWN"). Desk decision 2026-11-19: no
role restriction, everyone can use every control. Work that needs IBKR (evaluate, cycle, cancel-all, flatten,
connect) runs in the engine worker; the endpoint returns 202 and the board refreshes from the stored state.
Read endpoints only read the database (the latest stored run), so they work while the worker is busy.
"""
from __future__ import annotations

import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.http import JsonResponse

from apps.core.idempotency import canonical_request_hash
from apps.core.views import method_guard, response

from .models import EngineIdempotentRequest
from .store import DjangoStore

STRATEGY_MODES = ("OFF", "SHADOW", "AUTO")
EXEC_MODES = ("DISABLED", "PAPER", "LIVE")


def _actor(request):
    user = getattr(request, "user", None)
    return user.get_username() if user is not None and user.is_authenticated else "UNKNOWN"


def _err(status, code, message, details=None):
    return response(status=status, error={"code": code, "message": message, "details": details or {}})


def _body(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _jsonable(x):
    from .core.models import jsonable
    return json.loads(json.dumps(jsonable(x), cls=DjangoJSONEncoder))


def _idempotent(request, operation, payload, handler):
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key or len(key) > 150:
        return _err(400, "IDEMPOTENCY_KEY_REQUIRED", "A valid Idempotency-Key header is required")
    scoped = f"{operation}:{key}"
    digest = canonical_request_hash(operation, payload)
    try:
        with transaction.atomic():
            record = EngineIdempotentRequest.objects.create(key=scoped, request_hash=digest)
    except IntegrityError:
        record = EngineIdempotentRequest.objects.get(key=scoped)
        if record.request_hash != digest:
            return _err(409, "IDEMPOTENCY_CONFLICT", "Idempotency-Key was already used for a different request")
        if record.status_code == 0:
            return _err(409, "REQUEST_IN_PROGRESS", "The first request with this key is still running")
        return JsonResponse(record.response, status=record.status_code, safe=False)
    try:
        status, data, error = handler()
    except Exception:
        EngineIdempotentRequest.objects.filter(pk=record.pk).delete()
        raise
    body = {"ok": error is None, "data": None if error else _jsonable(data), "error": error, "meta": {}}
    EngineIdempotentRequest.objects.filter(pk=record.pk).update(status_code=status, response=body)
    return JsonResponse(body, status=status, safe=False)


def _engine_light():
    """Mode / gate computation without touching IBKR market data (status only reads the gateway session row)."""
    from .service import engine
    return engine()


# ---------------------------------------------------------------------------------------------- reads
def status(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .core.calendar import now_ist
    from .core.engine import ENGINE_VERSION
    from .core.strategies import STRATEGIES
    store = DjangoStore()
    e = _engine_light()
    mode, why = e.execution.mode()
    ibkr = e.gw.status()
    run = store.latest_run() or {}
    cfg = e.config()
    gates = (run.get("execution") or {}).get("entry_gates")
    data = {
        "engine_version": ENGINE_VERSION, "now": now_ist(), "ibkr": ibkr, "execution_mode": mode,
        "execution_mode_problems": why, "requested_mode": e.execution.requested_mode(),
        "requested_mode_source": "environment FINFLOCK_EXECUTION_MODE" if __import__("os").environ.get("FINFLOCK_EXECUTION_MODE") else "board",
        "kill_switch": bool(store.get_setting("kill_switch", False)), "pause_exits": bool(store.get_setting("pause_exits", False)),
        "entry_gates": gates if gates is not None else ["No evaluation yet"],
        "scheduler": {"running": bool(store.get_setting("scheduler_on", True)),
                      "last_cycle": store.get_setting("scheduler_last_cycle"),
                      "last_monitor": store.get_setting("scheduler_last_monitor"),
                      "last_error": store.get_setting("scheduler_last_error")},
        "paper_lifecycle_verified": store.get_setting("paper_lifecycle_verified"),
        "last_run": None if not run else {"run_id": run.get("run_id"), "as_of": run.get("as_of"), "trigger": run.get("trigger")},
        "strategies_registered": len(STRATEGIES), "rollout_stage": cfg.rollout_stage,
        "sources": {"scores": "Options Lab functions in-process", "events": "Terminal event calendar (Intelligence context)"},
        "alerts": store.alerts(),
        "data_policy": "No sample or fallback data. Disconnected = nothing evaluated.",
    }
    return response(_jsonable(data))


def regime(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .core.strategies import FAMILIES, STRATEGY_MATRIX
    from .core.regime import REGIMES
    store = DjangoStore()
    hist = store.regime_history(200)
    transitions = []
    for a, b in zip(hist, hist[1:]):
        if a["confirmed"] != b["confirmed"]:
            transitions.append({"ts": a["ts"], "from": b["confirmed"], "to": a["confirmed"]})
    cur = (store.latest_run() or {}).get("regime")
    return response(_jsonable({
        "current": cur, "history": hist, "transitions": transitions[:30], "regimes": REGIMES, "families": FAMILIES,
        "hysteresis_rule": "A new regime must be observed on 2 consecutive scheduled in-session evaluations, at least one "
                           "cycle apart, before it replaces the confirmed one. Manual and after-hours evaluations are "
                           "logged but never confirm a change. A regime caused by missing or stale data (UNCERTAIN) "
                           "applies immediately.",
        "matrix": {sid: {"name": m["name"], "family": m["family"], "suitable": m["suitable"],
                         "conditional": m.get("conditional", []), "unsuitable": m["unsuitable"]} for sid, m in STRATEGY_MATRIX.items()}}))


def strategies(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .core.risk import STAGES
    from .core.strategies import FAMILIES, STRATEGIES
    store = DjangoStore()
    e = _engine_light()
    cfg = e.config()
    last = (store.latest_run() or {}).get("strategies", {})
    out = []
    for s in STRATEGIES:
        d = s.describe(cfg)
        r = last.get(s.sid, {})
        stages = [STAGES.index(o["stage"]) for o in r.get("opportunities", []) if o.get("stage") in STAGES]
        d.update({"mode": e.strategy_mode(s.sid),
                  "last": {k: r.get(k) for k in ("regime_fit", "signal", "explanation", "missing_inputs", "peer_only")},
                  "n_opportunities": len(r.get("opportunities", [])),
                  "best_stage": STAGES[max(stages)] if stages else None,
                  "signal_checks": r.get("signal_checks", []),
                  "positions": [{k: p[k] for k in ("position_id", "status", "opened_at", "closed_at", "realised_pnl", "mode")}
                                for p in store.positions(strategy=s.sid, limit=20)]})
        out.append(d)
    return response(_jsonable({"families": FAMILIES, "strategies": out}))


def opportunities(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    last = DjangoStore().latest_run() or {}
    rows = [o for r in last.get("strategies", {}).values() for o in r.get("opportunities", [])]
    return response(_jsonable({"run_id": last.get("run_id"), "as_of": last.get("as_of"), "opportunities": rows,
                               "execution_queue": last.get("execution_queue", []),
                               "entry_gates": (last.get("execution") or {}).get("entry_gates", [])}))


def execution(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    store = DjangoStore()
    outcome = request.GET.get("outcome") or None
    return response(_jsonable({"orders": store.orders(limit=200), "decisions": store.decisions(400, outcome=outcome),
                               "fills": store.fills(limit=200), "alerts": store.alerts(active_only=False)}))


def portfolio(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    store = DjangoStore()
    run = store.latest_run() or {}
    pos = store.positions(limit=300)
    by = {}
    for p in pos:
        if p["status"] == "CLOSED" and p.get("realised_pnl") is not None:
            k = (p["strategy"], p["mode"])
            b = by.setdefault(k, {"strategy": p["strategy"], "mode": p["mode"], "trades": 0, "wins": 0, "net_pnl": 0.0})
            b["trades"] += 1
            b["wins"] += 1 if p["realised_pnl"] > 0 else 0
            b["net_pnl"] += p["realised_pnl"]
    broker_positions = None
    try:
        broker_positions = _engine_light().gw.positions() if (run.get("connected")) else []
    except Exception as ex:
        broker_positions = {"error": str(ex)}
    return response(_jsonable({"account": run.get("account"), "account_as_of": run.get("as_of"),
                               "broker_positions": broker_positions, "engine_positions": pos,
                               "performance": list(by.values()),
                               "note": "Performance is from orders this engine placed (PAPER or LIVE, labelled). "
                                       "Backtest results are not imported."}))


def config_view(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    e = _engine_light()
    cfg = e.config()
    return response(_jsonable({"version": cfg.version, "rollout_stage": cfg.rollout_stage, "parameters": cfg.describe(),
                               "profiles": cfg.registry["profiles"], "strategy_profiles":
                               {k: v["value"] for k, v in cfg.registry["strategy_profiles"].items() if isinstance(v, dict)}}))


def run(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    return response(_jsonable(DjangoStore().latest_run()))


def sessions(request):
    """IBKR gateway sessions the engine can use (for Connect IBKR)."""
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from apps.broker_gateway.models import BrokerGatewaySession
    store = DjangoStore()
    rows = [{"id": str(s.pk), "name": s.display_name, "mode": s.mode, "status": s.status,
             "commands_enabled": s.commands_enabled, "market_data_type": s.market_data_type}
            for s in BrokerGatewaySession.objects.filter(deleted_at__isnull=True).order_by("-updated_at")]
    return response({"sessions": rows, "selected": store.get_setting("gateway_session_id")})


# ---------------------------------------------------------------------------------------------- controls
def _post(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid, None
    body = _body(request)
    if body is None:
        return _err(400, "INVALID_JSON", "Body must be a JSON object"), None
    return None, body


def _enqueue(action, actor):
    from .tasks import manual
    res = manual.apply_async((action, actor), retry=False)
    return str(res.id)


def evaluate(request):
    invalid, body = _post(request)
    if invalid:
        return invalid
    actor = _actor(request)
    return _idempotent(request, "se-evaluate", body, lambda: (202, {"queued": "evaluate", "task_id": _enqueue("evaluate", actor)}, None))


def cycle(request):
    invalid, body = _post(request)
    if invalid:
        return invalid
    actor = _actor(request)
    return _idempotent(request, "se-cycle", body, lambda: (202, {"queued": "cycle", "task_id": _enqueue("cycle", actor)}, None))


def ibkr_connect(request):
    invalid, body = _post(request)
    if invalid:
        return invalid
    actor, store = _actor(request), DjangoStore()

    def handle():
        sid = body.get("session_id")
        if sid:
            from apps.broker_gateway.models import BrokerGatewaySession
            if not BrokerGatewaySession.objects.filter(pk=sid, deleted_at__isnull=True).exists():
                return 404, None, {"code": "SESSION_NOT_FOUND", "message": "Unknown gateway session", "details": {}}
            store.set_setting("gateway_session_id", sid, actor)
            store.log_decision(None, None, None, "CONTROL", "IBKR_SESSION", f"Gateway session {sid} selected", actor=actor)
        return 202, {"queued": "connect", "task_id": _enqueue("connect", actor)}, None
    return _idempotent(request, "se-connect", body, handle)


def _setting_control(request, op, validate, apply):
    invalid, body = _post(request)
    if invalid:
        return invalid
    actor, store = _actor(request), DjangoStore()

    def handle():
        problem = validate(body)
        if problem:
            return 400, None, {"code": "INVALID_REQUEST", "message": problem, "details": {}}
        return 200, apply(body, store, actor), None
    return _idempotent(request, op, body, handle)


def kill_switch(request):
    def apply(b, store, actor):
        on = bool(b.get("on"))
        store.set_setting("kill_switch", on, actor)
        store.log_decision(None, None, None, "CONTROL", "KILL_SWITCH", f"set to {on}", actor=actor)
        return {"kill_switch": on}
    return _setting_control(request, "se-kill-switch", lambda b: None if isinstance(b.get("on"), bool) else "on must be true/false", apply)


def pause_exits(request):
    def validate(b):
        if not isinstance(b.get("on"), bool):
            return "on must be true/false"
        if b["on"] and b.get("confirm") != "PAUSE EXITS":
            return 'Send {"on": true, "confirm": "PAUSE EXITS"}: open positions will not be closed automatically'
        return None

    def apply(b, store, actor):
        store.set_setting("pause_exits", b["on"], actor)
        store.log_decision(None, None, None, "CONTROL", "PAUSE_EXITS", f"set to {b['on']}", actor=actor)
        return {"pause_exits": b["on"]}
    return _setting_control(request, "se-pause-exits", validate, apply)


def strategy_mode(request):
    from .core.strategies import STRATEGY_BY_ID

    def validate(b):
        if b.get("id") not in STRATEGY_BY_ID or str(b.get("mode", "")).upper() not in STRATEGY_MODES:
            return "id must be a registered strategy and mode OFF / SHADOW / AUTO"
        return None

    def apply(b, store, actor):
        modes = store.get_setting("strategy_modes", {}) or {}
        modes[b["id"]] = str(b["mode"]).upper()
        store.set_setting("strategy_modes", modes, actor)
        store.log_decision(None, b["id"], None, "CONTROL", "STRATEGY_MODE", modes[b["id"]], actor=actor)
        return {"id": b["id"], "mode": modes[b["id"]]}
    return _setting_control(request, "se-strategy-mode", validate, apply)


def execution_mode(request):
    import os

    def validate(b):
        if str(b.get("mode", "")).upper() not in EXEC_MODES:
            return "mode must be DISABLED / PAPER / LIVE"
        if os.environ.get("FINFLOCK_EXECUTION_MODE"):
            return "FINFLOCK_EXECUTION_MODE is set in the environment and takes precedence"
        return None

    def apply(b, store, actor):
        mode = str(b["mode"]).upper()
        store.set_setting("execution_mode", mode, actor)
        store.log_decision(None, None, None, "CONTROL", "EXECUTION_MODE", f"requested {mode}", actor=actor)
        eff, why = _engine_light().execution.mode()
        return {"requested": mode, "effective": eff, "problems": why}
    return _setting_control(request, "se-execution-mode", validate, apply)


def rollout_stage(request):
    def apply(b, store, actor):
        store.set_setting("rollout_stage", int(b["stage"]), actor)
        store.log_decision(None, None, None, "CONTROL", "ROLLOUT_STAGE", str(b["stage"]), actor=actor)
        return {"stage": int(b["stage"])}
    return _setting_control(request, "se-rollout-stage",
                            lambda b: None if b.get("stage") in (0, 1, 2, 3) else "stage must be 0-3", apply)


def scheduler(request):
    def apply(b, store, actor):
        store.set_setting("scheduler_on", bool(b["on"]), actor)
        store.log_decision(None, None, None, "CONTROL", "SCHEDULER", f"set to {bool(b['on'])}", actor=actor)
        return {"running": bool(b["on"])}
    return _setting_control(request, "se-scheduler", lambda b: None if isinstance(b.get("on"), bool) else "on must be true/false", apply)


def cancel_all(request):
    invalid, body = _post(request)
    if invalid:
        return invalid
    actor = _actor(request)
    return _idempotent(request, "se-cancel-all", body, lambda: (202, {"queued": "cancel_all", "task_id": _enqueue("cancel_all", actor)}, None))


def flatten(request):
    invalid, body = _post(request)
    if invalid:
        return invalid
    if body.get("confirm") != "FLATTEN":
        return _err(400, "CONFIRMATION_REQUIRED", 'Send {"confirm": "FLATTEN"} to close every open engine position')
    actor = _actor(request)
    return _idempotent(request, "se-flatten", body, lambda: (202, {"queued": "flatten", "task_id": _enqueue("flatten", actor)}, None))
