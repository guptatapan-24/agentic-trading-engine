"""DjangoStore: the engine store over the se_* tables (implements core.store_base.EngineStore)."""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.db.models import Sum

from .core.calendar import IST
from .core.models import jsonable
from .core.store_base import EngineStore
from .models import (Decision, EngineAlert, EngineFill, EngineOrder, EnginePosition, EngineSetting, EvaluationRun,
                     RegimeLog)

# Handed to the core as JSON strings, like the reference store. Order `detail` is plain text.
POSITION_JSON = ("legs", "exit_plan", "detail")
ORDER_JSON = ("legs",)
DT_FIELDS = ("ts", "opened_at", "closed_at", "updated_at", "mark_ts")
RUNS_KEPT = 500


def aware(dt):
    if dt is None or not isinstance(dt, datetime):
        return dt
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt


def naive(dt):
    if dt is None or not isinstance(dt, datetime):
        return dt
    return dt.astimezone(IST).replace(tzinfo=None) if dt.tzinfo else dt


def _to_db(fields: dict, json_fields=POSITION_JSON) -> dict:
    out = {}
    for k, v in fields.items():
        if k in json_fields and isinstance(v, str):
            v = json.loads(v) if v else None
        elif k in DT_FIELDS:
            v = aware(v)
        out[k] = v
    return out


def _row(obj, names, json_fields=POSITION_JSON) -> dict:
    d = {}
    for n in names:
        v = getattr(obj, n)
        if n in json_fields:
            v = json.dumps(v) if v is not None else None
        elif n in DT_FIELDS:
            v = naive(v)
        d[n] = v
    return d


POSITION_FIELDS = [f.name for f in EnginePosition._meta.fields if f.name != "id"]
ORDER_FIELDS = [f.name for f in EngineOrder._meta.fields if f.name != "id"]
FILL_FIELDS = [f.name for f in EngineFill._meta.fields if f.name != "id"]


class DjangoStore(EngineStore):
    # settings -------------------------------------------------------------------------------------------------
    def get_setting(self, key, default=None):
        row = EngineSetting.objects.filter(key=key).values_list("value", flat=True).first()
        return default if row is None else row

    def set_setting(self, key, value, actor=None):
        EngineSetting.objects.update_or_create(key=key, defaults={"value": jsonable(value), "updated_by": actor or ""})

    # audit ----------------------------------------------------------------------------------------------------
    def log_decision(self, run_id, strategy, candidate_id, stage, outcome, reason, payload=None, actor=None):
        Decision.objects.create(ts=aware(datetime.now(IST).replace(tzinfo=None)), run_id=run_id, strategy=strategy,
                                candidate_id=candidate_id, stage=stage, outcome=outcome, reason=reason or "",
                                actor=actor or "", payload=None if payload is None else jsonable(payload))

    def decisions(self, limit=400, outcome=None):
        qs = Decision.objects.order_by("-id")
        if outcome:
            qs = qs.filter(outcome=outcome)
        return [{"ts": naive(d["ts"]), **{k: v for k, v in d.items() if k != "ts"}} for d in
                qs.values("ts", "run_id", "strategy", "candidate_id", "stage", "outcome", "reason", "actor")[:limit]]

    # regime ---------------------------------------------------------------------------------------------------
    def regime_latest(self):
        r = RegimeLog.objects.order_by("-id").values("ts", "observed", "confirmed").first()
        return None if r is None else {**r, "ts": naive(r["ts"])}

    def regime_counted(self, n):
        return [{**r, "ts": naive(r["ts"])} for r in
                RegimeLog.objects.filter(counted=True).order_by("-id").values("ts", "observed", "confirmed")[:n]]

    def regime_insert(self, ts, observed, confirmed, confidence, vol_state, counted, trigger, payload):
        RegimeLog.objects.create(ts=aware(ts), observed=observed, confirmed=confirmed, confidence=confidence,
                                 vol_state=vol_state or "", counted=bool(counted), trigger=trigger or "", payload=payload)

    def regime_history(self, limit=200):
        return [{**r, "ts": naive(r["ts"])} for r in RegimeLog.objects.order_by("-id").values(
            "ts", "observed", "confirmed", "confidence", "vol_state", "counted", "trigger")[:limit]]

    # runs -----------------------------------------------------------------------------------------------------
    def save_run(self, run_id, ts, regime, data_status, n_candidates, n_eligible, payload, trigger):
        with transaction.atomic():
            EvaluationRun.objects.create(run_id=run_id, ts=aware(ts), regime=regime or "", data_status=data_status,
                                         n_candidates=n_candidates, n_eligible=n_eligible, payload=payload,
                                         trigger=trigger or "")
            keep = list(EvaluationRun.objects.order_by("-ts").values_list("id", flat=True)[:RUNS_KEPT])
            EvaluationRun.objects.exclude(id__in=keep).delete()

    def latest_run(self):
        r = EvaluationRun.objects.order_by("-ts").values_list("payload", flat=True).first()
        return r

    # positions ------------------------------------------------------------------------------------------------
    def positions(self, statuses=None, strategy=None, limit=None):
        qs = EnginePosition.objects.order_by("-opened_at")
        if statuses:
            qs = qs.filter(status__in=list(statuses))
        if strategy:
            qs = qs.filter(strategy=strategy)
        if limit:
            qs = qs[:limit]
        return [_row(p, POSITION_FIELDS) for p in qs]

    def position(self, position_id):
        p = EnginePosition.objects.filter(position_id=position_id).first()
        return None if p is None else _row(p, POSITION_FIELDS)

    def position_by_order(self, order_ref, purpose):
        f = {"entry_order_ref": order_ref} if purpose == "ENTRY" else {"exit_order_ref": order_ref}
        p = EnginePosition.objects.filter(**f).order_by("-id").first()
        return None if p is None else _row(p, POSITION_FIELDS)

    def insert_position(self, row):
        EnginePosition.objects.create(**_to_db({k: v for k, v in row.items() if k in POSITION_FIELDS}))

    def update_position(self, position_id, **fields):
        EnginePosition.objects.filter(position_id=position_id).update(**_to_db(fields))

    def last_close(self, strategy, losses_only=False):
        qs = EnginePosition.objects.filter(strategy=strategy, closed_at__isnull=False, status="CLOSED")
        if losses_only:
            qs = qs.filter(realised_pnl__lt=0)
        return naive(qs.order_by("-closed_at").values_list("closed_at", flat=True).first())

    def realised_pnl_on(self, day: date):
        start = datetime.combine(day, time(0, 0), IST)
        r = EnginePosition.objects.filter(status="CLOSED", closed_at__gte=start, closed_at__lt=start + timedelta(days=1)) \
            .aggregate(s=Sum("realised_pnl"))["s"]
        return float(r or 0.0)

    # orders ---------------------------------------------------------------------------------------------------
    def order(self, order_ref):
        o = EngineOrder.objects.filter(order_ref=order_ref).first()
        return None if o is None else _row(o, ORDER_FIELDS, ORDER_JSON)

    def orders(self, statuses=None, limit=200, purpose=None):
        qs = EngineOrder.objects.order_by("-ts")
        if statuses:
            qs = qs.filter(status__in=list(statuses))
        if purpose:
            qs = qs.filter(purpose=purpose)
        if limit:
            qs = qs[:limit]
        return [_row(o, ORDER_FIELDS, ORDER_JSON) for o in qs]

    def insert_order(self, row):
        EngineOrder.objects.create(**_to_db({k: v for k, v in row.items() if k in ORDER_FIELDS}, ORDER_JSON))

    def update_order(self, order_ref, **fields):
        EngineOrder.objects.filter(order_ref=order_ref).update(**_to_db(fields, ORDER_JSON))

    def count_orders_with_prefix(self, prefix):
        return EngineOrder.objects.filter(order_ref__startswith=prefix).count()

    # fills ----------------------------------------------------------------------------------------------------
    def upsert_fill(self, row):
        defaults = {"order_ref": row.get("order_ref"), "ts": aware(row.get("ts")), "symbol": row.get("symbol") or "",
                    "con_id": str(row.get("con_id") or ""), "side": row.get("side") or "",
                    "quantity": row.get("shares", row.get("quantity")), "price": row.get("price"),
                    "commission": row.get("commission"), "payload": jsonable(row)}
        obj, created = EngineFill.objects.get_or_create(exec_id=row["exec_id"], defaults=defaults)
        if not created and row.get("commission") is not None and row.get("commission") != obj.commission:
            EngineFill.objects.filter(pk=obj.pk).update(commission=row["commission"])

    def fills(self, order_refs=None, limit=200):
        qs = EngineFill.objects.order_by("-ts")
        if order_refs is not None:
            qs = qs.filter(order_ref__in=list(order_refs))
        if limit:
            qs = qs[:limit]
        return [_row(f, FILL_FIELDS, ()) for f in qs]

    # alerts ---------------------------------------------------------------------------------------------------
    def raise_alert(self, key, level, message, position_id=None):
        now = datetime.now(IST)
        obj = EngineAlert.objects.filter(key=key).first()
        if obj is None:
            EngineAlert.objects.create(key=key, level=level, message=message, position_id=position_id, first_at=now,
                                       last_at=now)
        else:
            EngineAlert.objects.filter(pk=obj.pk).update(level=level, message=message, active=True, last_at=now,
                                                         count=obj.count + 1 if obj.active else 1,
                                                         first_at=obj.first_at if obj.active else now)

    def clear_alert(self, key):
        EngineAlert.objects.filter(key=key, active=True).update(active=False)

    def alerts(self, active_only=True):
        qs = EngineAlert.objects.order_by("-last_at")
        if active_only:
            qs = qs.filter(active=True)
        return [{"key": a.key, "level": a.level, "message": a.message, "position_id": a.position_id,
                 "first_at": naive(a.first_at), "last_at": naive(a.last_at), "count": a.count, "active": a.active}
                for a in qs[:100]]
