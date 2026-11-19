"""Strategy Engine persistence (se_* tables), matching the reference SCHEMA plus the fields the fixes need.

All timestamps are stored timezone-aware (USE_TZ=True) and converted to naive IST by the store, which is the clock
the engine core works in. No foreign keys into engine tables.
"""
from django.db import models


class EngineSetting(models.Model):
    key = models.CharField(max_length=80, unique=True)
    value = models.JSONField(null=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=120, blank=True)

    class Meta:
        db_table = "se_settings"


class RegimeLog(models.Model):
    ts = models.DateTimeField()
    observed = models.CharField(max_length=32)
    confirmed = models.CharField(max_length=32)
    confidence = models.FloatField(null=True)
    vol_state = models.CharField(max_length=24, blank=True)
    counted = models.BooleanField(default=False)          # Q5: counts toward hysteresis
    trigger = models.CharField(max_length=24, blank=True)
    payload = models.JSONField()

    class Meta:
        db_table = "se_regime_log"
        indexes = [models.Index(fields=["counted", "-id"], name="se_regime_counted_idx")]


class EvaluationRun(models.Model):
    run_id = models.CharField(max_length=32, unique=True)
    ts = models.DateTimeField(db_index=True)
    trigger = models.CharField(max_length=24, blank=True)
    regime = models.CharField(max_length=32, blank=True)
    data_status = models.CharField(max_length=16)
    n_candidates = models.IntegerField(default=0)
    n_eligible = models.IntegerField(default=0)
    payload = models.JSONField()

    class Meta:
        db_table = "se_evaluation_runs"


class Decision(models.Model):
    ts = models.DateTimeField(db_index=True)
    run_id = models.CharField(max_length=32, blank=True, null=True)
    strategy = models.CharField(max_length=40, blank=True, null=True)
    candidate_id = models.CharField(max_length=120, blank=True, null=True)
    stage = models.CharField(max_length=32)
    outcome = models.CharField(max_length=40)
    reason = models.TextField(blank=True)
    actor = models.CharField(max_length=120, blank=True)
    payload = models.JSONField(null=True)

    class Meta:
        db_table = "se_decisions"
        indexes = [models.Index(fields=["run_id"], name="se_decisions_run_idx"),
                   models.Index(fields=["outcome", "-id"], name="se_decisions_outcome_idx")]


class EngineOrder(models.Model):
    order_ref = models.CharField(max_length=64, unique=True)
    ts = models.DateTimeField()
    strategy = models.CharField(max_length=40)
    candidate_id = models.CharField(max_length=120, blank=True, null=True)
    purpose = models.CharField(max_length=8)                # ENTRY / EXIT
    mode = models.CharField(max_length=8)                   # PAPER / LIVE
    status = models.CharField(max_length=20)
    order_type = models.CharField(max_length=8, default="LMT")
    ib_order_id = models.CharField(max_length=40, blank=True, null=True)
    perm_id = models.CharField(max_length=40, blank=True, null=True)
    limit_price = models.FloatField(null=True)
    quantity = models.FloatField(null=True)
    filled = models.FloatField(default=0)
    avg_fill_price = models.FloatField(null=True)
    legs = models.JSONField()
    detail = models.TextField(blank=True, null=True)
    updated_at = models.DateTimeField()

    class Meta:
        db_table = "se_orders"
        indexes = [models.Index(fields=["status"], name="se_orders_status_idx")]


class EngineFill(models.Model):
    exec_id = models.CharField(max_length=80, unique=True)
    order_ref = models.CharField(max_length=64, db_index=True, blank=True, null=True)
    ts = models.DateTimeField()
    symbol = models.CharField(max_length=60, blank=True)
    con_id = models.CharField(max_length=24, blank=True)
    side = models.CharField(max_length=8, blank=True)
    quantity = models.FloatField(null=True)
    price = models.FloatField(null=True)
    commission = models.FloatField(null=True)
    payload = models.JSONField(null=True)

    class Meta:
        db_table = "se_fills"


class EnginePosition(models.Model):
    position_id = models.CharField(max_length=40, unique=True)
    parent_id = models.CharField(max_length=40, blank=True, null=True)
    strategy = models.CharField(max_length=40)
    mode = models.CharField(max_length=8, blank=True)
    opened_at = models.DateTimeField()
    status = models.CharField(max_length=20)
    entry_order_ref = models.CharField(max_length=64, blank=True, null=True, db_index=True)
    exit_order_ref = models.CharField(max_length=64, blank=True, null=True, db_index=True)
    exit_rule = models.CharField(max_length=60, blank=True, null=True)
    legs = models.JSONField()
    entry_net = models.FloatField(null=True)
    quantity = models.FloatField(null=True)
    multiplier = models.FloatField(null=True)
    exit_plan = models.JSONField()
    max_loss = models.FloatField(null=True)
    closed_at = models.DateTimeField(null=True)
    gross_pnl = models.FloatField(null=True)
    realised_pnl = models.FloatField(null=True)
    unrealised_pnl = models.FloatField(null=True)
    mark_ts = models.DateTimeField(null=True)
    detail = models.JSONField(null=True)

    class Meta:
        db_table = "se_positions"
        indexes = [models.Index(fields=["status", "strategy"], name="se_positions_status_idx")]


class EngineAlert(models.Model):
    key = models.CharField(max_length=120, unique=True)
    level = models.CharField(max_length=8)                  # RED / AMBER
    message = models.TextField()
    position_id = models.CharField(max_length=40, blank=True, null=True)
    active = models.BooleanField(default=True)
    first_at = models.DateTimeField()
    last_at = models.DateTimeField()
    count = models.IntegerField(default=1)

    class Meta:
        db_table = "se_alerts"


class EngineIdempotentRequest(models.Model):
    key = models.CharField(max_length=200, unique=True)
    request_hash = models.CharField(max_length=64)
    status_code = models.IntegerField(default=0)
    response = models.JSONField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "se_idempotent_requests"
