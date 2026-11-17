"""Strategy Selection storage (tables ss_*). Soft references only into engine tables (plain ids plus
denormalised names), so the engine's guarded strategy delete and the startup flush are never affected."""
from django.db import models


class SelectionRun(models.Model):
    class Trigger(models.TextChoices):
        SCHEDULED = "SCHEDULED"
        MANUAL = "MANUAL"

    class Status(models.TextChoices):
        QUEUED = "QUEUED"
        RUNNING = "RUNNING"
        COMPLETED = "COMPLETED"
        FAILED = "FAILED"

    run_key = models.CharField(max_length=160, unique=True)
    portfolio_id = models.BigIntegerField(db_index=True)
    trigger = models.CharField(max_length=12, choices=Trigger.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED)
    decision_slot = models.CharField(max_length=8, blank=True)
    rollout_stage = models.PositiveSmallIntegerField(default=1)
    run_mode = models.CharField(max_length=16, default="SHADOW")
    overrides = models.JSONField(default=dict)
    rules_version = models.CharField(max_length=64, blank=True)
    underlying = models.CharField(max_length=32, blank=True)
    instrument_id = models.BigIntegerField(null=True, blank=True)  # soft reference to the underlying
    provenance = models.CharField(max_length=16, blank=True)
    regime = models.CharField(max_length=16, blank=True)
    candidate_count = models.PositiveIntegerField(default=0)
    selected_count = models.PositiveIntegerField(default=0)
    payload = models.JSONField(default=dict)
    inputs = models.JSONField(default=dict)  # frozen MarketInputs + InstanceViews (snapshot.py)
    error = models.TextField(blank=True)
    requested_by = models.CharField(max_length=128, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    as_of = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ss_run"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["portfolio_id", "-created_at"], name="ss_run_portfolio_idx")]


class ShadowCandidate(models.Model):
    """One row per candidate per run, accepted or rejected, for later validation (plan s12 step 2)."""

    class Outcome(models.TextChoices):
        PENDING = "PENDING"
        SETTLED = "SETTLED"
        UNAVAILABLE = "UNAVAILABLE"

    run = models.ForeignKey(SelectionRun, on_delete=models.CASCADE, related_name="candidates")
    candidate_id = models.CharField(max_length=160)
    instance_id = models.BigIntegerField(db_index=True)
    instance_name = models.CharField(max_length=128)
    structure = models.CharField(max_length=32)
    method = models.CharField(max_length=24)
    expiry = models.DateField(null=True, blank=True)
    trading_dte = models.IntegerField(null=True, blank=True)
    decision = models.CharField(max_length=16)
    rank = models.IntegerField(null=True, blank=True)
    engine_would_accept = models.BooleanField(null=True)
    legs = models.JSONField(default=list)
    metrics = models.JSONField(default=dict)
    shadow_flags = models.JSONField(default=list)
    reason = models.TextField(blank=True)
    units = models.IntegerField(null=True, blank=True)
    credit_exec = models.FloatField(null=True, blank=True)
    round_trip_cost = models.FloatField(null=True, blank=True)
    predicted_pop = models.FloatField(null=True, blank=True)
    predicted_net_ev = models.FloatField(null=True, blank=True)
    outcome_status = models.CharField(max_length=12, choices=Outcome.choices, default=Outcome.PENDING)
    settlement_price = models.FloatField(null=True, blank=True)
    settlement_basis = models.CharField(max_length=64, blank=True)
    outcome_net_pnl = models.FloatField(null=True, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ss_candidate"
        constraints = [models.UniqueConstraint(fields=["run", "candidate_id"], name="ss_candidate_run_uniq")]
        indexes = [models.Index(fields=["outcome_status", "expiry"], name="ss_candidate_outcome_idx")]


class ChainCapture(models.Model):
    """The latest option chain a strategy fetched, per gateway session, underlying and expiry.

    Written by the engine's chain client (`IBKROptionChainClient.chain`) only while the board is on and its
    chain source is STRATEGIES, inside its own savepoint so a failed write can never affect the strategy. The
    board reads these rows instead of asking IBKR itself: only strategies request market data. One row per key
    (latest wins), so the table stays small; rows past expiry are pruned.
    """

    gateway_session_id = models.CharField(max_length=64)  # soft reference (BrokerGatewaySession UUID)
    instrument_id = models.BigIntegerField()  # soft reference to the underlying
    expiry = models.DateField()
    captured_at = models.DateTimeField()
    observed_at = models.DateTimeField()
    spot = models.DecimalField(max_digits=24, decimal_places=8)
    strike_count = models.PositiveIntegerField(default=0)
    rows = models.JSONField(default=list)  # snapshot.encode(engine chain rows), chain_definition trimmed
    source_instance_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        db_table = "ss_chain_capture"
        constraints = [models.UniqueConstraint(fields=["gateway_session_id", "instrument_id", "expiry"],
                                               name="ss_chain_capture_key")]
        indexes = [models.Index(fields=["gateway_session_id", "instrument_id", "-captured_at"],
                                name="ss_chain_capture_recent_idx")]
