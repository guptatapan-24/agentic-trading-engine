"""Strategy Scorecard API under /api/v1/scorecard/ (spec section 10). Envelope {ok, data, error, meta}; every POST needs
an Idempotency-Key and is audited with the caller (desk decision: no role restriction). Reads only stored data."""
from __future__ import annotations

import csv
import io
import json
from datetime import date

from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse

from apps.core.idempotency import canonical_request_hash
from apps.core.views import method_guard, response

from .models import ScCapitalHistory, ScDailyEquity, ScIdempotentRequest, ScPnlSnapshot, ScResult, ScRun, ScSettingAudit, ScTrade

MEASURE_ORDER = ["cagr", "absolute_return", "calmar", "max_drawdown", "longest_underwater", "sharpe", "sortino", "volatility",
                 "cvar_95_weekly", "profit_factor", "win_rate", "expectancy", "cost_drag"]


def _actor(request):
    u = getattr(request, "user", None)
    return u.get_username() if u is not None and u.is_authenticated else "UNKNOWN"


def _err(status, code, message):
    return response(status=status, error={"code": code, "message": message, "details": {}})


def _j(x):
    return json.loads(json.dumps(x, cls=DjangoJSONEncoder))


def _body(request):
    try:
        b = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return b if isinstance(b, dict) else None


def _idempotent(request, op, payload, handler):
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key or len(key) > 150:
        return _err(400, "IDEMPOTENCY_KEY_REQUIRED", "A valid Idempotency-Key header is required")
    digest = canonical_request_hash(op, payload)
    try:
        with transaction.atomic():
            rec = ScIdempotentRequest.objects.create(key=f"{op}:{key}", request_hash=digest)
    except IntegrityError:
        rec = ScIdempotentRequest.objects.get(key=f"{op}:{key}")
        if rec.request_hash != digest:
            return _err(409, "IDEMPOTENCY_CONFLICT", "Idempotency-Key was already used for a different request")
        if rec.status_code == 0:
            return _err(409, "REQUEST_IN_PROGRESS", "The first request with this key is still running")
        return JsonResponse(rec.response, status=rec.status_code, safe=False)
    try:
        status, data, error = handler()
    except Exception:
        ScIdempotentRequest.objects.filter(pk=rec.pk).delete()
        raise
    body = {"ok": error is None, "data": None if error else _j(data), "error": error, "meta": {}}
    ScIdempotentRequest.objects.filter(pk=rec.pk).update(status_code=status, response=body)
    return JsonResponse(body, status=status, safe=False)


# ------------------------------------------------------------------------------------------- read helpers
def _as_of(request):
    raw = request.GET.get("as_of")
    if raw:
        return date.fromisoformat(raw)
    last = ScRun.objects.filter(status="COMPLETED").order_by("-as_of").values_list("as_of", flat=True).first()
    return last


def _latest_results(as_of, mode=None, key=None):
    """Latest result per (instance, mode) for this as-of date (a partial re-run of one instance wins for it)."""
    qs = ScResult.objects.filter(run__as_of=as_of, run__status__in=["COMPLETED", "SUPERSEDED"]).select_related("run") \
        .order_by("-run__started_at")
    if mode:
        qs = qs.filter(mode=mode)
    if key:
        qs = qs.filter(instance_key=key)
    out = {}
    for r in qs:
        out.setdefault((r.instance_key, r.mode), r)
    return out


def _result_dict(r: ScResult):
    return {"instance_key": r.instance_key, "name": r.name, "kind": r.kind, "mode": r.mode, "currency": r.currency,
            "data_tier": r.data_tier, "trade_source": r.trade_source, "capital": r.capital, "period": r.period,
            "trades": r.trades, "drawdown_dates": r.drawdown_dates,
            "measures": {k: r.measures[k] for k in MEASURE_ORDER if k in r.measures}, "data_quality": r.data_quality,
            "notes": r.notes, "error": r.error or None, "run_id": r.run.run_id, "run_finished_at": r.run.finished_at}


def summary(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .calendar_service import Calendar
    from .instances import all_instances, get_settings
    from .recorder import now_ist
    as_of = _as_of(request)
    mode = (request.GET.get("mode") or "PAPER").upper()
    results = _latest_results(as_of, mode) if as_of else {}
    rows = []
    for inst in all_instances():
        r = results.get((inst.key, mode))
        if r is None and mode not in inst.modes:
            continue
        rows.append({"instance_key": inst.key, "name": inst.name, "kind": inst.kind, "source": inst.source, "mode": mode,
                     "currency": inst.currency, "started_at": inst.started_at, "status": inst.status,
                     "result": None if r is None else _result_dict(r)})
    last = ScRun.objects.order_by("-started_at").first()
    cal = Calendar()
    missing_capital = sum(1 for x in rows if x["result"] and any(m.get("status") == "Capital not configured"
                                                                 for m in x["result"]["measures"].values()))
    banners = []
    if last and last.status == "FAILED":
        banners.append({"level": "RED", "text": f"Last scorecard run failed: {last.error}"})
    for x in rows:
        dq = (x["result"] or {}).get("data_quality") or {}
        if dq.get("reconciliation") and not dq["reconciliation"].get("ok"):
            banners.append({"level": "RED", "text": f"{x['name']}: unreconciled realised P&L"})
        if dq.get("close_snapshot_missing"):
            banners.append({"level": "RED", "text": f"{x['name']}: close snapshot missing for {as_of}"})
    if cal.next_year_missing(now_ist().date()):
        banners.append({"level": "RED", "text": "Next year's NSE holiday calendar is missing"})
    if missing_capital:
        banners.append({"level": "AMBER", "text": f"Capital not configured for {missing_capital} instance(s)"})
    return response(_j({"as_of": as_of, "mode": mode, "settings": get_settings(), "rows": rows, "banners": banners,
                        "last_run": None if last is None else {"run_id": last.run_id, "as_of": last.as_of, "status": last.status,
                                                               "started_at": last.started_at, "finished_at": last.finished_at,
                                                               "trigger": last.trigger, "error": last.error}}))


def instance(request, key):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .instances import capital_series
    as_of = _as_of(request)
    mode = (request.GET.get("mode") or "PAPER").upper()
    r = _latest_results(as_of, mode, key).get((key, mode)) if as_of else None
    data = {"as_of": as_of, "mode": mode, "result": None if r is None else _result_dict(r), "equity": [], "trades": [],
            "history": [], "capital_history": [{"effective_from": e, "capital": c, "source": s} for e, c, s in capital_series(key)]}
    if r is not None:
        data["equity"] = list(ScDailyEquity.objects.filter(run=r.run, instance_key=key, mode=mode).order_by("date").values(
            "date", "pnl", "capital", "equity", "nav", "daily_return", "carried_forward", "mark_source"))
        data["trades"] = list(ScTrade.objects.filter(run=r.run, instance_key=key, mode=mode).order_by("entry_time").values(
            "position_id", "entry_time", "exit_time", "structure", "legs", "status", "pnl_gross", "fees", "pnl_net", "days_held",
            "credit", "exit_reason", "unrealised_at_last_mark", "source", "note"))
    seen = set()
    for h in ScResult.objects.filter(instance_key=key, mode=mode, run__status__in=["COMPLETED", "SUPERSEDED"], error="") \
            .select_related("run").order_by("-run__as_of", "-run__started_at")[:400]:
        if h.run.as_of in seen:
            continue
        seen.add(h.run.as_of)
        data["history"].append({"as_of": h.run.as_of, "run_id": h.run.run_id,
                                "values": {k: (h.measures.get(k) or {}).get("value") for k in MEASURE_ORDER}})
    return response(_j(data))


def _rows_response(request, rows, name):
    if request.GET.get("format") == "csv":
        buf = io.StringIO()
        if rows:
            w = csv.DictWriter(buf, fieldnames=list(rows[0]))
            w.writeheader()
            for x in rows:
                w.writerow({k: json.dumps(v, cls=DjangoJSONEncoder) if isinstance(v, (list, dict)) else v for k, v in x.items()})
        resp = HttpResponse(buf.getvalue(), content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="{name}.csv"'
        return resp
    return response(_j(rows))


def instance_trades(request, key):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    as_of, mode = _as_of(request), (request.GET.get("mode") or "PAPER").upper()
    r = _latest_results(as_of, mode, key).get((key, mode)) if as_of else None
    rows = [] if r is None else list(ScTrade.objects.filter(run=r.run, instance_key=key, mode=mode).order_by("entry_time").values())
    return _rows_response(request, rows, f"{key.replace(':', '_')}_trades_{as_of}")


def instance_equity(request, key):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    as_of, mode = _as_of(request), (request.GET.get("mode") or "PAPER").upper()
    r = _latest_results(as_of, mode, key).get((key, mode)) if as_of else None
    rows = [] if r is None else list(ScDailyEquity.objects.filter(run=r.run, instance_key=key, mode=mode).order_by("date").values(
        "date", "pnl", "capital", "equity", "nav", "daily_return", "carried_forward", "mark_source"))
    return _rows_response(request, rows, f"{key.replace(':', '_')}_equity_{as_of}")


def today(request):
    """Intraday running P&L per instance from the latest snapshot today: labelled not scored."""
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .recorder import now_ist
    d = now_ist().date()
    latest = {}
    for s in ScPnlSnapshot.objects.filter(session_date=d).order_by("ts"):
        latest[(s.instance_key, s.mode)] = s
    rows = [{"instance_key": k, "mode": m, "ts": s.ts, "running_pnl": s.running_pnl, "realised_net": s.realised_net,
             "unrealised": s.unrealised, "open_positions": s.open_positions, "mark_quality": s.mark_quality,
             "currency": s.currency} for (k, m), s in latest.items()]
    return response(_j({"date": d, "label": "Intraday, not scored", "rows": rows}))


def runs(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    return response(_j(list(ScRun.objects.order_by("-started_at").values("run_id", "as_of", "trigger", "status", "started_at",
                                                                          "finished_at", "error", "actor")[:100])))


def settings_view(request):
    from .instances import DEFAULT_SETTINGS, get_settings, set_setting
    if request.method == "GET":
        audit = list(ScSettingAudit.objects.order_by("-at").values("key", "old_value", "new_value", "actor", "at")[:50])
        return response(_j({"settings": get_settings(), "defaults": DEFAULT_SETTINGS, "audit": audit}))
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request)
    if body is None:
        return _err(400, "INVALID_JSON", "Body must be a JSON object")
    actor = _actor(request)

    def handle():
        unknown = [k for k in body if k not in DEFAULT_SETTINGS]
        if unknown:
            return 400, None, {"code": "UNKNOWN_SETTING", "message": f"Unknown settings: {', '.join(unknown)}", "details": {}}
        for k, v in body.items():
            set_setting(k, v, actor)
        return 200, get_settings(), None
    return _idempotent(request, "sc-settings", body, handle)


def capital(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request) or {}
    actor = _actor(request)

    def handle():
        from .instances import all_instances, set_capital
        inst = next((i for i in all_instances() if i.key == body.get("instance_key")), None)
        if inst is None:
            return 404, None, {"code": "INSTANCE_NOT_FOUND", "message": "Unknown instance", "details": {}}
        try:
            eff = date.fromisoformat(str(body.get("effective_from")))
            set_capital(inst.key, body.get("capital"), eff, actor, inst.currency)
        except (TypeError, ValueError) as e:
            return 400, None, {"code": "INVALID_CAPITAL", "message": str(e), "details": {}}
        return 200, {"instance_key": inst.key, "capital": body.get("capital"), "effective_from": str(eff)}, None
    return _idempotent(request, "sc-capital", body, handle)


def calendar(request):
    from .models import NseTradingDay
    if request.method == "GET":
        year = int(request.GET.get("year") or date.today().year)
        rows = list(NseTradingDay.objects.filter(date__year=year).order_by("date").values(
            "date", "is_trading_day", "session_open", "session_close", "kind", "name", "source", "conflict", "updated_by"))
        return response(_j({"year": year, "rows": rows}))
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request) or {}
    actor = _actor(request)

    def handle():
        from datetime import time
        try:
            d = date.fromisoformat(str(body["date"]))
            trading = bool(body["is_trading_day"])
            close = time.fromisoformat(body["session_close"]) if body.get("session_close") else None
        except (KeyError, ValueError) as e:
            return 400, None, {"code": "INVALID_DAY", "message": str(e), "details": {}}
        NseTradingDay.objects.update_or_create(date=d, defaults={
            "is_trading_day": trading, "kind": "NORMAL" if trading else "HOLIDAY", "name": str(body.get("name") or "")[:160],
            "session_open": time(9, 15) if trading else None, "session_close": close if trading else None,
            "source": "MANUAL", "conflict": "", "updated_by": actor})
        return 200, {"date": str(d), "is_trading_day": trading}, None
    return _idempotent(request, "sc-calendar", body, handle)


def run_now(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request) or {}
    actor = _actor(request)

    def handle():
        from .tasks import manual_run
        if body.get("as_of"):
            try:
                date.fromisoformat(body["as_of"])
            except ValueError:
                return 400, None, {"code": "INVALID_DATE", "message": "as_of must be YYYY-MM-DD", "details": {}}
        res = manual_run.apply_async((body.get("as_of"), body.get("instance"), actor), retry=False)
        return 202, {"queued": True, "task_id": str(res.id)}, None
    return _idempotent(request, "sc-run", body, handle)


def scorecard_json(request):
    """The analyst notebook's output schema (schema_version 1.0) from stored results; example_data is always false."""
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .core.metrics import SCHEMA_VERSION
    from .instances import get_settings
    as_of = _as_of(request)
    st = get_settings()
    strategies = []
    for (key, mode), r in sorted((_latest_results(as_of) if as_of else {}).items()):
        strategies.append({"strategy": key, "name": r.name, "mode": mode, "data_tier": r.data_tier,
                           "trade_source": r.trade_source, "capital": r.capital, "period": r.period, "trades": r.trades,
                           "drawdown_dates": r.drawdown_dates, "data_quality": r.data_quality,
                           "measures": {k: {f: v for f, v in m.items() if f != "rule"} for k, m in r.measures.items()},
                           "notes": r.notes, "error": r.error or None})
    run = ScRun.objects.filter(as_of=as_of, status="COMPLETED").order_by("-finished_at").first() if as_of else None
    return JsonResponse(_j({"schema_version": SCHEMA_VERSION, "generated_at": run.finished_at if run else None, "as_of": as_of,
                            "risk_free": (st.get("risk_free") or {}).get("INR"), "example_data": False,
                            "thresholds": {"min_days_cagr": st["min_days_cagr"], "min_days_any": st["min_days_any"],
                                           "min_daily_returns": st["min_returns"], "min_weekly_returns_tail": st["min_weeks_tail"],
                                           "min_closed_trades": st["min_trades"]},
                            "strategies": strategies}))


# ------------------------------------------------------------------------------------------- Weekly CAGR
# docs/scorecard/WEEKLY_CAGR_ALPHA.md: weekly CAGR, NIFTY 50 comparison and alpha, from the stored scorecard results.
def benchmark_summary(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .benchmark import benchmark_status, instance_report, report_context
    from .calendar_service import Calendar
    from .instances import all_instances, get_settings
    from .passive import indices_summary
    from .peer_refresh import last_refresh
    as_of = _as_of(request)
    mode = (request.GET.get("mode") or "PAPER").upper()
    results = _latest_results(as_of, mode) if as_of else {}
    cal, st = Calendar(), get_settings()
    ctx = report_context()
    rows = []
    for inst in all_instances():
        r = results.get((inst.key, mode))
        if r is None and mode not in inst.modes:
            continue
        base = {"instance_key": inst.key, "name": inst.name, "kind": inst.kind, "mode": mode, "currency": inst.currency,
                "source": inst.source, "status_text": inst.status}
        if r is None:
            rows.append({**base, "report": None})
            continue
        try:
            rows.append({**base, "report": instance_report(r, inst, cal, st, ctx=ctx)})
        except Exception as e:                                    # one strategy failing never hides the others
            rows.append({**base, "report": {"status": "Not computed", "notes": [f"{type(e).__name__}: {e}"]}})
    return response(_j({"as_of": as_of, "mode": mode, "benchmark": benchmark_status(), "rows": rows,
                        "risk_free": (st.get("risk_free") or {}),
                        "thresholds": {k: st[k] for k in ("min_days_cagr", "min_days_any", "min_returns")},
                        "benchmarks": indices_summary((st.get("risk_free") or {}).get("INR"), ctx["indices"]),
                        "peers": ctx["peers"], "peer_refresh": last_refresh(), "context": CONTEXT}))


def benchmark_instance(request, key):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .benchmark import benchmark_status, instance_report
    from .instances import all_instances
    as_of = _as_of(request)
    mode = (request.GET.get("mode") or "PAPER").upper()
    r = _latest_results(as_of, mode, key).get((key, mode)) if as_of else None
    inst = next((i for i in all_instances() if i.key == key), None)
    if inst is None and r is None:
        return _err(404, "INSTANCE_NOT_FOUND", "Unknown strategy")
    return response(_j({"as_of": as_of, "mode": mode, "benchmark": benchmark_status(),
                        "report": None if r is None else instance_report(r, inst, full=True)}))


def benchmark_sync(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request) or {}

    def handle():
        from .tasks import benchmark_sync as task
        res = task.apply_async(retry=False)
        return 202, {"queued": True, "task_id": str(res.id)}, None
    return _idempotent(request, "sc-benchmark-sync", body, handle)


# docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8: peers (entered by staff), NIFTY TRI (file import), passive indices.
def benchmark_peers(request):
    from .peers import peer_rows, update_peer
    from .recorder import now_ist
    if request.method == "GET":
        return response(_j({"peers": peer_rows(now_ist().date())}))
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request)
    if body is None:
        return _err(400, "INVALID_JSON", "Body must be a JSON object")
    actor = _actor(request)

    def handle():
        try:
            return 200, update_peer(body, actor), None
        except (TypeError, ValueError) as e:
            return 400, None, {"code": "INVALID_PEER", "message": str(e), "details": {}}
    return _idempotent(request, "sc-peer", body, handle)


#: the notebook's context line for the page (SEBI study of individual equity-derivatives traders, Aug 2026)
CONTEXT = {"sebi_fy26_individual_fo_loss_share": 0.877,
           "note": "SEBI FY26 study: 87.7% of individual equity-derivatives traders made net losses (90.9% in FY25).",
           "source_url": "https://www.sebi.gov.in/sebi_data/attachdocs/aug-2026/1787233601328.pdf"}


def benchmark_peers_refresh(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request) or {}

    def handle():
        from .tasks import benchmark_refresh as task
        res = task.apply_async(kwargs={"force": True}, retry=False)
        return 202, {"queued": True, "task_id": str(res.id)}, None
    return _idempotent(request, "sc-peer-refresh", body, handle)


def benchmark_peers_history(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .models import ScPeerHistory
    qs = ScPeerHistory.objects.order_by("-checked", "-id")
    pid = request.GET.get("peer_id")
    if pid:
        qs = qs.filter(peer_id=pid)
    return response(_j({"history": list(qs.values("peer_id", "checked", "field", "value", "source")[:2000])}))


def benchmark_peers_series(request):
    from .peer_refresh import import_series, series_rows
    if request.method == "GET":
        pid = request.GET.get("peer_id") or ""
        return response(_j({"peer_id": pid, "series": series_rows(pid)}))
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request)
    if body is None or not isinstance(body.get("csv"), str) or not body.get("peer_id"):
        return _err(400, "INVALID_JSON", "Body must be {\"peer_id\": ..., \"csv\": \"date,nav|ret ...\"}")
    actor = _actor(request)

    def handle():
        try:
            return 200, import_series(str(body["peer_id"]), body["csv"], source=f"file import by {actor}"), None
        except ValueError as e:
            return 400, None, {"code": "INVALID_SERIES", "message": str(e), "details": {}}
    import hashlib
    return _idempotent(request, "sc-peer-series", {"peer_id": body["peer_id"],
                                                   "csv_sha256": hashlib.sha256(body["csv"].encode()).hexdigest()}, handle)


def benchmark_tri(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request)
    if body is None or not isinstance(body.get("csv"), str):
        return _err(400, "INVALID_JSON", "Body must be {\"csv\": \"<niftyindices.com TRI export>\"}")
    actor = _actor(request)

    def handle():
        from .passive import import_tri
        try:
            return 200, import_tri(body["csv"], actor), None
        except ValueError as e:
            return 400, None, {"code": "INVALID_TRI_FILE", "message": str(e), "details": {}}
    import hashlib
    return _idempotent(request, "sc-tri", {"csv_sha256": hashlib.sha256(body["csv"].encode()).hexdigest()}, handle)


def benchmark_indices(request):
    invalid = method_guard(request, "GET")
    if invalid:
        return invalid
    from .core.passive_index import STRUCTURES
    from .instances import get_settings
    from .passive import index_trades, indices_summary
    data = indices_summary((get_settings().get("risk_free") or {}).get("INR"))
    key = request.GET.get("key")
    if key:
        if key not in STRUCTURES:
            return _err(404, "INDEX_NOT_FOUND", "Unknown index")
        data["trades"] = index_trades(key)
    return response(_j(data))


def benchmark_indices_sync(request):
    invalid = method_guard(request, "POST")
    if invalid:
        return invalid
    body = _body(request) or {}

    def handle():
        from .tasks import passive_index_sync as task
        res = task.apply_async(kwargs={"force": True}, retry=False)
        return 202, {"queued": True, "task_id": str(res.id)}, None
    return _idempotent(request, "sc-index-sync", body, handle)
