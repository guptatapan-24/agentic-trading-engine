"""Phase 1 tables. Every table is intel_* and only references other intel_ rows with PROTECT (R12)."""
from django.db import models


class PromptTemplate(models.Model):
    name = models.CharField(max_length=64)
    version = models.PositiveIntegerField()
    system_prompt = models.TextField()
    output_schema = models.JSONField(default=dict)
    active = models.BooleanField(default=False)
    notes = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "intel_prompt_template"
        constraints = [
            models.UniqueConstraint(fields=["name", "version"], name="intel_prompt_name_version_uniq"),
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(active=True), name="intel_prompt_one_active_per_name"
            ),
        ]

    def __str__(self):
        return f"{self.name} v{self.version}"


class LlmRunLog(models.Model):
    class Status(models.TextChoices):
        OK = "OK"
        SCHEMA_INVALID = "SCHEMA_INVALID"
        GROUNDING_FAILED = "GROUNDING_FAILED"
        ERROR = "ERROR"
        TIMEOUT = "TIMEOUT"
        BUDGET = "BUDGET"
        CIRCUIT_OPEN = "CIRCUIT_OPEN"

    scope = models.CharField(max_length=32)
    provider = models.CharField(max_length=16)
    model = models.CharField(max_length=96, blank=True)
    prompt_template = models.ForeignKey(
        PromptTemplate, on_delete=models.PROTECT, null=True, blank=True, related_name="runs"
    )
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    thinking_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    latency_ms = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices)
    raw_response = models.TextField(blank=True)
    parsed_output = models.JSONField(null=True, blank=True)
    validation_errors = models.JSONField(default=list)
    evidence_hash = models.CharField(max_length=64, blank=True)
    idempotency_key = models.CharField(max_length=190, unique=True)
    episode_id = models.BigIntegerField(null=True, blank=True)  # soft reference (Phase 2+)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "intel_llm_run_log"
        indexes = [
            models.Index(fields=["scope", "created_at"], name="intel_llm_scope_time_idx"),
            models.Index(fields=["status", "created_at"], name="intel_llm_status_time_idx"),
        ]


class IntelCursor(models.Model):
    """High-water mark for sweeps (fill sweep in Phase 2, others later)."""

    name = models.CharField(max_length=64, unique=True)
    last_id = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "intel_cursor"


# ---------------------------------------------------------------------------------------------------
# Phase 2: trade episodes. References into the engine are soft (R12): plain ids or DO_NOTHING FKs with
# db_constraint=False, plus denormalised identity columns so a row stays readable after a strategy delete
# or a database flush resets engine ids.
# ---------------------------------------------------------------------------------------------------
def _soft_fk(model):
    return models.ForeignKey(model, on_delete=models.DO_NOTHING, db_constraint=False, null=True,
                             blank=True, related_name="+")


class TradeEpisode(models.Model):
    class Status(models.TextChoices):
        OPEN = "OPEN"
        CLOSED = "CLOSED"
        EXPIRED = "EXPIRED"

    # identity (denormalised)
    strategy_key = models.CharField(max_length=64)
    instance_id = models.BigIntegerField(db_index=True)
    instance_name = models.CharField(max_length=128)
    strategy_version = models.PositiveIntegerField(default=0)
    portfolio_id = models.BigIntegerField(null=True, blank=True)
    instrument_id = models.BigIntegerField(null=True, blank=True)
    instrument_symbol = models.CharField(max_length=64)
    asset_family = models.CharField(max_length=8)  # STOCK | OPTION
    execution_mode = models.CharField(max_length=16)  # PAPER | LIVE (engine style)
    currency = models.CharField(max_length=8)
    direction = models.CharField(max_length=16)  # LONG | SHORT | NET_CREDIT | NET_DEBIT
    # soft references
    strategy_instance = _soft_fk("strategies.StrategyInstance")
    strategy_version_ref = _soft_fk("strategies.StrategyVersion")
    entry_run = _soft_fk("strategies.StrategyRun")
    option_selection_snapshot = _soft_fk("strategies.OptionSelectionSnapshot")
    run_config_snapshot_id = models.BigIntegerField(null=True, blank=True)  # Phase 4
    # lifecycle
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.OPEN)
    opened_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    # money (realised to date while OPEN)
    gross_pnl = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    commissions = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    net_pnl = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    pnl_basis = models.CharField(max_length=24, default="FILLS")  # FILLS | ESTIMATED_AT_EXPIRY
    return_on_risk = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    hold_seconds = models.BigIntegerField(null=True, blank=True)
    exit_reason = models.CharField(max_length=24, blank=True)
    exit_subtype = models.CharField(max_length=64, blank=True)
    data_quality_flags = models.JSONField(default=list)
    first_fill_execution_id = models.CharField(max_length=140)
    last_fill_execution_id = models.CharField(max_length=140, blank=True)
    fill_count = models.PositiveIntegerField(default=0)
    fills_fingerprint = models.CharField(max_length=64, blank=True)
    metrics_version_built = models.CharField(max_length=16, blank=True)
    idempotency_key = models.CharField(max_length=255, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "intel_trade_episode"
        indexes = [
            models.Index(fields=["instance_id", "opened_at"], name="intel_ep_instance_open_idx"),
            models.Index(fields=["status", "closed_at"], name="intel_ep_status_close_idx"),
            models.Index(fields=["currency", "closed_at"], name="intel_ep_currency_close_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=~models.Q(currency=""), name="intel_ep_currency_nonempty"),
            models.CheckConstraint(
                condition=models.Q(closed_at__isnull=True) | models.Q(closed_at__gte=models.F("opened_at")),
                name="intel_ep_closed_after_open"),
        ]


class TradeEpisodeLeg(models.Model):
    episode = models.ForeignKey(TradeEpisode, on_delete=models.PROTECT, related_name="legs")
    instrument_id = models.BigIntegerField()
    symbol = models.CharField(max_length=64)
    role = models.CharField(max_length=32, blank=True)
    right = models.CharField(max_length=1, blank=True)
    strike = models.DecimalField(max_digits=24, decimal_places=8, null=True, blank=True)
    expiration = models.DateField(null=True, blank=True)
    multiplier = models.DecimalField(max_digits=20, decimal_places=8, default=1)
    entry_side = models.CharField(max_length=4)
    entry_quantity = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    entry_avg_price = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    exit_quantity = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    exit_avg_price = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    realized_pnl = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    commission = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    entry_reference_price = models.DecimalField(max_digits=24, decimal_places=8, null=True, blank=True)
    exit_reference_price = models.DecimalField(max_digits=24, decimal_places=8, null=True, blank=True)
    entry_slippage_bps = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    exit_slippage_bps = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    first_fill_at = models.DateTimeField(null=True, blank=True)
    last_fill_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "intel_trade_episode_leg"
        constraints = [models.UniqueConstraint(fields=["episode", "instrument_id"], name="intel_leg_episode_instr_uniq")]


class EpisodeMetrics(models.Model):
    episode = models.OneToOneField(TradeEpisode, on_delete=models.PROTECT, related_name="metrics_row")
    metrics = models.JSONField(default=dict)
    metrics_version = models.CharField(max_length=16)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "intel_episode_metrics"
        indexes = [models.Index(fields=["metrics_version"], name="intel_metrics_version_idx")]


class EpisodeEvidenceSnapshot(models.Model):
    """Frozen at episode close; immutable (the engine's own evidence may be compacted or flushed)."""

    episode = models.OneToOneField(TradeEpisode, on_delete=models.PROTECT, related_name="evidence_snapshot")
    pack = models.JSONField(default=dict)
    evidence_hash = models.CharField(max_length=64)
    builder_version = models.CharField(max_length=16)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "intel_episode_evidence_snapshot"

    def save(self, *args, **kwargs):
        if self.pk and EpisodeEvidenceSnapshot.objects.filter(pk=self.pk).exists():
            from django.core.exceptions import ValidationError

            raise ValidationError("EpisodeEvidenceSnapshot records are immutable")
        return super().save(*args, **kwargs)


# ---------------------------------------------------------------------------------------------------
# Phase 3: reviews, mistakes, suggestions. Only intel_ -> intel_ references use PROTECT.
# ---------------------------------------------------------------------------------------------------
MISTAKE_CATEGORIES = [
    "ENTRY_TIMING", "EXIT_TIMING", "SIZING", "PARAMETER_MISFIT", "REGIME_MISMATCH", "EXECUTION_SLIPPAGE",
    "COST_DRAG", "RULE_VIOLATION", "MODEL_MISCALIBRATION", "DATA_QUALITY", "MANUAL_INTERVENTION", "NONE",
]


class TradeReview(models.Model):
    class Scope(models.TextChoices):
        TRADE = "TRADE"
        WEEKLY = "WEEKLY"
        STRATEGY = "STRATEGY"

    scope = models.CharField(max_length=10, choices=Scope.choices, default=Scope.TRADE)
    episode = models.ForeignKey(TradeEpisode, on_delete=models.PROTECT, null=True, blank=True, related_name="reviews")
    # identity (denormalised)
    strategy_key = models.CharField(max_length=64)
    instance_id = models.BigIntegerField(db_index=True)
    instance_name = models.CharField(max_length=128)
    instrument_symbol = models.CharField(max_length=64)
    currency = models.CharField(max_length=8)
    execution_mode = models.CharField(max_length=16)
    verdict = models.CharField(max_length=400, blank=True)
    process_grade = models.CharField(max_length=1, blank=True)  # A-F, blank when not graded (fallback)
    outcome_class = models.CharField(max_length=32, default="INCONCLUSIVE")
    summary = models.TextField(blank=True)
    confidence = models.DecimalField(max_digits=5, decimal_places=4, null=True, blank=True)
    is_fallback = models.BooleanField(default=False)
    strengths = models.JSONField(default=list)
    open_questions = models.JSONField(default=list)
    lesson_proposals = models.JSONField(default=list)  # stored raw; ignored until Phase 5
    rejected_items = models.JSONField(default=list)  # LLM items dropped by grounding, with reasons
    llm_run = models.ForeignKey(LlmRunLog, on_delete=models.PROTECT, null=True, blank=True, related_name="reviews")
    prompt_version = models.CharField(max_length=32, blank=True)
    model = models.CharField(max_length=96, blank=True)
    evidence_hash = models.CharField(max_length=64, blank=True)
    net_pnl_at_review = models.DecimalField(max_digits=24, decimal_places=8, null=True, blank=True)
    sample_n = models.PositiveIntegerField(default=0)  # closed episodes of this instance and currency
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "intel_trade_review"
        constraints = [
            models.UniqueConstraint(
                fields=["episode", "evidence_hash", "prompt_version", "model"], name="intel_review_once_per_input"),
        ]
        indexes = [models.Index(fields=["instance_id", "-created_at"], name="intel_review_instance_idx")]


class MistakeFinding(models.Model):
    class Source(models.TextChoices):
        RULE = "RULE"
        LLM = "LLM"

    review = models.ForeignKey(TradeReview, on_delete=models.PROTECT, related_name="mistakes")
    category = models.CharField(max_length=24)
    severity = models.CharField(max_length=8)
    description = models.TextField()
    evidence_refs = models.JSONField(default=list)
    source = models.CharField(max_length=4, choices=Source.choices)
    rule_id = models.CharField(max_length=48, blank=True)
    is_defect = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "intel_mistake_finding"
        indexes = [models.Index(fields=["category", "created_at"], name="intel_mistake_cat_idx")]


class Suggestion(models.Model):
    class Status(models.TextChoices):
        PROPOSED = "PROPOSED"
        ACKNOWLEDGED = "ACKNOWLEDGED"
        ACCEPTED = "ACCEPTED"
        REJECTED = "REJECTED"
        APPLIED = "APPLIED"
        EXPIRED = "EXPIRED"
        SUPERSEDED = "SUPERSEDED"

    review = models.ForeignKey(TradeReview, on_delete=models.PROTECT, related_name="suggestions")
    strategy_key = models.CharField(max_length=64)
    instance_id = models.BigIntegerField(db_index=True)
    instance_name = models.CharField(max_length=128)
    kind = models.CharField(max_length=10)  # PARAMETER SIZING RISK PROCESS DATA CODE
    parameter_key = models.CharField(max_length=96, blank=True)
    current_value = models.JSONField(null=True, blank=True)
    proposed_value = models.JSONField(null=True, blank=True)
    rationale = models.TextField(blank=True)
    expected_effect = models.TextField(blank=True)
    risk_of_change = models.TextField(blank=True)
    confidence = models.DecimalField(max_digits=5, decimal_places=4, null=True, blank=True)
    evidence_needed = models.TextField(blank=True)
    evidence_refs = models.JSONField(default=list)
    is_hypothesis = models.BooleanField(default=True)
    status = models.CharField(max_length=14, choices=Status.choices, default=Status.PROPOSED)
    decided_by = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.CharField(max_length=500, blank=True)
    applied_version_id = models.BigIntegerField(null=True, blank=True)  # soft ref to StrategyVersion
    idempotency_key = models.CharField(max_length=190, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "intel_suggestion"
        indexes = [models.Index(fields=["instance_id", "status"], name="intel_sugg_instance_status_idx")]


class ReviewFeedback(models.Model):
    review = models.ForeignKey(TradeReview, on_delete=models.PROTECT, related_name="feedback")
    rating = models.SmallIntegerField()  # -1 wrong, 0 neutral, 1 useful
    comment = models.CharField(max_length=500, blank=True)
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "intel_review_feedback"


class IdempotentRequest(models.Model):
    """Replay record for state-changing intelligence endpoints (R4, R7): same key + same request replays
    the stored response; same key + different request is a 409."""

    key = models.CharField(max_length=190, unique=True)
    request_hash = models.CharField(max_length=64)
    status_code = models.PositiveSmallIntegerField(default=0)
    response = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "intel_idempotent_request"


# ---------------------------------------------------------------------------------------------------
# Phase 4: parameter capture, live monitor, alerts
# ---------------------------------------------------------------------------------------------------
class RunConfigSnapshot(models.Model):
    """What a strategy version was run with, beyond StrategyVersion.configuration_snapshot (which already holds the
    parameters): data-source flags, regime at activation, advisory shown, operator intent note."""

    strategy_key = models.CharField(max_length=64)
    instance_id = models.BigIntegerField(db_index=True)
    instance_name = models.CharField(max_length=128)
    strategy_version = models.PositiveIntegerField()
    strategy_version_ref = _soft_fk("strategies.StrategyVersion")
    parameter_hash = models.CharField(max_length=64, blank=True)
    execution_mode = models.CharField(max_length=16, blank=True)
    data_source_flags = models.JSONField(default=dict)
    regime_at_activation = models.JSONField(default=dict)
    advisory_shown = models.JSONField(null=True, blank=True)  # filled in Phase 6
    intent_note = models.CharField(max_length=500, blank=True)  # untrusted operator text (R8)
    activation_log = models.JSONField(default=list)
    idempotency_key = models.CharField(max_length=190, unique=True)
    captured_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "intel_run_config_snapshot"
        indexes = [models.Index(fields=["instance_id", "strategy_version"], name="intel_runcfg_instance_idx")]


class EpisodeLiveSnapshot(models.Model):
    episode = models.ForeignKey(TradeEpisode, on_delete=models.PROTECT, related_name="live_snapshots")
    observed_at = models.DateTimeField()
    quote_freshness = models.CharField(max_length=12)  # FRESH | STALE | UNAVAILABLE
    marks = models.JSONField(default=dict)
    mark_pnl = models.DecimalField(max_digits=24, decimal_places=8, null=True, blank=True)
    pnl_bps = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    pct_of_max_loss = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    pct_of_max_profit = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    mae_bps_so_far = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    mfe_bps_so_far = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    distances = models.JSONField(default=dict)
    flags = models.JSONField(default=list)
    material = models.BooleanField(default=False)

    class Meta:
        db_table = "intel_episode_live_snapshot"
        indexes = [models.Index(fields=["episode", "-observed_at"], name="intel_live_episode_time_idx")]


class LiveAlert(models.Model):
    """Templated text only: no model writes an alert."""

    episode = models.ForeignKey(TradeEpisode, on_delete=models.PROTECT, related_name="alerts")
    rule_id = models.CharField(max_length=48)
    severity = models.CharField(max_length=8)  # LOW | MEDIUM | HIGH
    text = models.CharField(max_length=400)
    dedupe_key = models.CharField(max_length=120)
    details = models.JSONField(default=dict)
    occurrences = models.PositiveIntegerField(default=1)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    acknowledged_by = models.CharField(max_length=150, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "intel_live_alert"
        constraints = [models.UniqueConstraint(fields=["episode", "dedupe_key"], name="intel_alert_episode_dedupe_uniq")]
        indexes = [models.Index(fields=["severity", "last_seen"], name="intel_alert_severity_idx")]
