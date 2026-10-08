"""State for the daily NFO data-ingestion job.

The backend only records what the separate runner process reports. It never reaches the remote database, TWS,
NetBird or Dropbox, and nothing in here feeds execution readiness.
"""
from django.db import models
from django.db.models import Q
from django.utils import timezone

STATUS_CHOICES = [(x, x) for x in (
    "PENDING", "CLAIMED", "PREFLIGHT", "DOWNLOADING", "INGESTING", "VERIFYING",
    "COMPLETED", "NOTHING_TO_DO", "FAILED", "UNCERTAIN")]
# A run holds the single "active" slot while it is in any of these.
NON_TERMINAL = ("PENDING", "CLAIMED", "PREFLIGHT", "DOWNLOADING", "INGESTING", "VERIFYING")
# Held by a runner. Before data is promoted a lost runner is safe to retry; afterwards it is not.
RUNNING = ("CLAIMED", "PREFLIGHT", "DOWNLOADING", "INGESTING", "VERIFYING")
SAFE_TO_RESTART = ("CLAIMED", "PREFLIGHT", "DOWNLOADING")
UNSAFE_TO_RESTART = ("INGESTING", "VERIFYING")
STAGE_ORDER = {"CLAIMED": 0, "PREFLIGHT": 1, "DOWNLOADING": 2, "INGESTING": 3, "VERIFYING": 4}
OUTCOMES = ("COMPLETED", "NOTHING_TO_DO", "FAILED", "UNCERTAIN")
ERROR_CODES = (
    "DB_UNREACHABLE", "NETBIRD_DOWN", "TWS_UNAVAILABLE", "DROPBOX_FAILED", "NO_DATA", "DOWNLOAD_FAILED",
    "VALIDATION_FAILED", "DISK_SPACE", "INGESTION_FAILED", "VERIFICATION_FAILED", "STABILITY_WINDOW",
    "RUNNER_PREFLIGHT_FAILED", "RUNNER_LOST", "RUNNER_OFFLINE", "RUNNER_MISMATCH")
CHECK_NAMES = ("netbird", "tws", "dropbox", "disk")


class IngestionRun(models.Model):
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    # Mirrors "status is not terminal". The partial unique constraint below lets only one such run exist.
    is_active = models.BooleanField(default=True)
    idempotency_key = models.CharField(max_length=150, unique=True)
    request_hash = models.CharField(max_length=64)
    requested_by = models.CharField(max_length=150)
    claimed_by = models.CharField(max_length=128, blank=True, default="")
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    progress = models.JSONField(default=dict, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    error_code = models.CharField(max_length=40, blank=True, default="")
    message = models.TextField(blank=True, default="")
    late_completion = models.BooleanField(default=False)
    queued_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-id"]
        constraints = [models.UniqueConstraint(
            fields=["is_active"], condition=Q(is_active=True), name="ingestion_single_active_run")]

    def save(self, *args, **kwargs):
        self.is_active = self.status in NON_TERMINAL
        super().save(*args, **kwargs)


class IngestionRunEvent(models.Model):
    run = models.ForeignKey(IngestionRun, on_delete=models.CASCADE, related_name="events")
    seq = models.PositiveIntegerField()
    level = models.CharField(max_length=8, default="INFO")
    step = models.CharField(max_length=64, blank=True, default="")
    message = models.TextField(blank=True, default="")
    data = models.JSONField(default=dict, blank=True)
    ts = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["seq"]
        constraints = [models.UniqueConstraint(fields=["run", "seq"], name="ingestion_event_seq_unique")]


class IngestionRunnerStatus(models.Model):
    """Singleton (pk=1): the latest heartbeat from the runner."""

    runner_id = models.CharField(max_length=128, blank=True, default="")
    version = models.CharField(max_length=64, blank=True, default="")
    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    busy = models.BooleanField(default=False)
    run_id = models.IntegerField(null=True, blank=True)
    checks = models.JSONField(default=dict, blank=True)
    latest_db_date = models.DateField(null=True, blank=True)
    pending_dates = models.JSONField(default=list, blank=True)
    dropbox_newest_date = models.DateField(null=True, blank=True)

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]
