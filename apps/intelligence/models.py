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
