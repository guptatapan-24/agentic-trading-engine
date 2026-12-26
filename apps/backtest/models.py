"""Backtest runs, their trades and equity, and the nightly replay checks.

These tables are written only by the backtest worker. Strategy rows are referenced softly (plain ids plus
denormalised identity columns), so the engine's guarded strategy delete never trips over a backtest row.
"""

from django.db import models


class BacktestRun(models.Model):
    KIND_MANUAL = "MANUAL"
    KIND_NIGHTLY = "NIGHTLY"
    KINDS = [(KIND_MANUAL, "Manual"), (KIND_NIGHTLY, "Nightly replay")]

    QUEUED, RUNNING, DONE, FAILED = "QUEUED", "RUNNING", "DONE", "FAILED"
    STATUSES = [(QUEUED, "Queued"), (RUNNING, "Running"), (DONE, "Done"), (FAILED, "Failed")]

    kind = models.CharField(max_length=16, choices=KINDS, default=KIND_MANUAL)
    status = models.CharField(max_length=16, choices=STATUSES, default=QUEUED)
    instance_id = models.BigIntegerField(db_index=True)
    instance_name = models.CharField(max_length=128)
    strategy_key = models.CharField(max_length=64)
    symbol = models.CharField(max_length=32)
    timeframe = models.CharField(max_length=16)
    version_id = models.BigIntegerField()
    version_number = models.PositiveIntegerField()
    parameters = models.JSONField(default=dict)
    date_from = models.DateField()
    date_to = models.DateField()
    cost_multiplier = models.DecimalField(max_digits=6, decimal_places=2, default=1)
    starting_capital = models.DecimalField(max_digits=20, decimal_places=2)
    progress = models.PositiveSmallIntegerField(default=0)
    sessions_total = models.PositiveIntegerField(default=0)
    sessions_done = models.PositiveIntegerField(default=0)
    summary = models.JSONField(default=dict)
    assumptions = models.JSONField(default=dict)
    warnings = models.JSONField(default=list)
    error = models.TextField(blank=True)
    requested_by = models.CharField(max_length=150, default="UNKNOWN")
    idempotency_key = models.CharField(max_length=160, null=True, blank=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "backtest_run"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["instance_id", "-created_at"], name="backtest_run_instance_idx")]


class BacktestTrade(models.Model):
    """One option structure from entry to final exit."""

    run = models.ForeignKey(BacktestRun, on_delete=models.CASCADE, related_name="trades")
    sequence = models.PositiveIntegerField()
    structure = models.CharField(max_length=64)
    expiry = models.DateField()
    opened_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    exit_reason = models.CharField(max_length=255, blank=True)
    lots = models.PositiveIntegerField(default=1)
    entry = models.JSONField(default=dict)
    exit = models.JSONField(default=dict)   # why it closed: rule, its numbers at that bar, spot
    legs = models.JSONField(default=list)
    entry_credit = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    max_loss = models.DecimalField(max_digits=20, decimal_places=2, null=True, blank=True)
    gross_pnl = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    charges = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    net_pnl = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    # Margin at entry and the peak while open, from the margin model (report only; empty when it was not computed).
    margin = models.JSONField(default=dict)

    class Meta:
        db_table = "backtest_trade"
        ordering = ["run", "sequence"]
        constraints = [models.UniqueConstraint(fields=["run", "sequence"], name="unique_backtest_trade_sequence")]


class BacktestEquityPoint(models.Model):
    run = models.ForeignKey(BacktestRun, on_delete=models.CASCADE, related_name="equity")
    session_date = models.DateField()
    equity = models.DecimalField(max_digits=20, decimal_places=2)
    realised_net = models.DecimalField(max_digits=20, decimal_places=2)
    open_pnl = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    charges = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    # The session's highest blocked margin and deposit needed (null when the margin was not computed).
    margin_blocked = models.DecimalField(max_digits=20, decimal_places=2, null=True, blank=True)
    deposit_needed = models.DecimalField(max_digits=20, decimal_places=2, null=True, blank=True)

    class Meta:
        db_table = "backtest_equity_point"
        ordering = ["run", "session_date"]
        constraints = [models.UniqueConstraint(fields=["run", "session_date"], name="unique_backtest_equity_day")]


class NightlyReplayCheck(models.Model):
    PASS, MISMATCH, NO_LIVE_DATA, SKIPPED, FAILED = "PASS", "MISMATCH", "NO_LIVE_DATA", "SKIPPED", "FAILED"
    STATUSES = [(PASS, "Pass"), (MISMATCH, "Mismatch"), (NO_LIVE_DATA, "No live data"), (SKIPPED, "Skipped"),
                (FAILED, "Failed")]

    instance_id = models.BigIntegerField(db_index=True)
    instance_name = models.CharField(max_length=128)
    strategy_key = models.CharField(max_length=64)
    session_date = models.DateField()
    status = models.CharField(max_length=16, choices=STATUSES)
    checks = models.JSONField(default=list)
    mismatches = models.JSONField(default=list)
    counts = models.JSONField(default=dict)
    detail = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "backtest_nightly_check"
        ordering = ["-session_date", "instance_id"]
        constraints = [models.UniqueConstraint(fields=["instance_id", "session_date"], name="unique_nightly_check")]
