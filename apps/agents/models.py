"""Agent tables (`agent_*`).

Agents read the engine and the intelligence layer and act only through the engine's own views (see `engine.py`).
They keep their own state here: who is running (state), what each agent noticed (situations), every run with its
tool calls (task runs), every action with its approval trail and its measured outcome (actions), the messages agents
send each other, and the Coordinator's daily report.

These rows are the agents' memory. The model remembers nothing between runs: each run, `memory.py` reads the rows
that matter for the situation and puts a short summary of them in the prompt.

References into the engine and the intelligence layer are soft (plain ids plus labels), so the engine's guarded
deletes and the startup flush never trip over these rows.
"""
from django.db import models


class AgentState(models.Model):
    """One row per agent: its mode, its lease (one run at a time), its wake-up flag and small cursors."""

    class Mode(models.TextChoices):
        OFF = "OFF"            # does nothing
        OBSERVE = "OBSERVE"    # detects and decides, records what it would do, never acts
        PROPOSE = "PROPOSE"    # every action waits for a person
        AUTO = "AUTO"          # LOW and MEDIUM risk actions run; HIGH waits for a person; CRITICAL is never automatic

    class Status(models.TextChoices):
        IDLE = "IDLE"
        QUEUED = "QUEUED"
        RUNNING = "RUNNING"
        STALLED = "STALLED"    # a run held the lease past its deadline; the supervisor restarts the agent
        ERROR = "ERROR"
        BRAKED = "BRAKED"      # too many failed actions in an hour; a person must switch it back on

    name = models.CharField(max_length=32, unique=True)
    mode = models.CharField(max_length=8, choices=Mode.choices, default=Mode.OBSERVE)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.IDLE)
    wake_requested = models.BooleanField(default=False)
    wake_reason = models.CharField(max_length=200, blank=True)
    lease_owner = models.CharField(max_length=64, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_finished_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True)
    run_count = models.PositiveIntegerField(default=0)
    restart_count = models.PositiveIntegerField(default=0)
    memory = models.JSONField(default=dict)  # small cursors (e.g. scheduled jobs done today); never prompts or secrets
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agent_state"


class AgentSituation(models.Model):
    """Something an agent noticed. Re-detected every run so its facts stay current; the agent decides again only when
    the facts change (`facts_hash`)."""

    class Status(models.TextChoices):
        OPEN = "OPEN"
        HANDLED = "HANDLED"    # the agent acted, or decided nothing was needed, for these facts
        WAITING = "WAITING"    # an action is waiting for approval
        CLEARED = "CLEARED"    # the condition is gone

    agent = models.CharField(max_length=32)
    key = models.CharField(max_length=190)
    kind = models.CharField(max_length=48)
    severity = models.CharField(max_length=8, default="MEDIUM")  # LOW | MEDIUM | HIGH | CRITICAL
    title = models.CharField(max_length=300)
    facts = models.JSONField(default=dict)
    facts_hash = models.CharField(max_length=64)
    handled_hash = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.OPEN)
    needs_person = models.BooleanField(default=False)  # only a person can fix it (shown under "Needs a person")
    portfolio_id = models.BigIntegerField(null=True, blank=True)
    strategy_instance_id = models.BigIntegerField(null=True, blank=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    cleared_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agent_situation"
        constraints = [models.UniqueConstraint(fields=["agent", "key"], name="agent_situation_agent_key_uniq")]
        indexes = [
            models.Index(fields=["agent", "status"], name="agent_situation_status_idx"),
            models.Index(fields=["strategy_instance_id", "-last_seen"], name="agent_situation_strategy_idx"),
        ]


class AgentTaskRun(models.Model):
    """One pass of one agent: what woke it, what it looked at, every tool call, what it decided.

    Named AgentTaskRun (table `agent_task_run`) because the intelligence layer already has `AgentRun`
    (`intel_agent_run`) for the Knowledge Keeper."""

    class Status(models.TextChoices):
        RUNNING = "RUNNING"
        OK = "OK"
        NO_WORK = "NO_WORK"
        FAILED = "FAILED"

    agent = models.CharField(max_length=32)
    trigger = models.CharField(max_length=24)  # SCHEDULE | EVENT | MESSAGE | MANUAL | RESTART
    trigger_detail = models.CharField(max_length=200, blank=True)
    market_phase = models.CharField(max_length=12, blank=True)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.RUNNING)
    situations = models.JSONField(default=list)   # [{key, kind, severity, path: PLAYBOOK|RULES|AI|SKIPPED, ...}]
    steps = models.JSONField(default=list)        # [{situation, tool, arguments, result}]
    decision = models.TextField(blank=True)
    llm_calls = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    error = models.CharField(max_length=500, blank=True)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agent_task_run"
        indexes = [models.Index(fields=["agent", "-started_at"], name="agent_task_run_time_idx")]


class AgentAction(models.Model):
    """A change an agent wants to make, with its approval trail and, later, its measured outcome."""

    class Status(models.TextChoices):
        PROPOSED = "PROPOSED"      # waiting for a person
        APPROVED = "APPROVED"      # approved, about to execute
        EXECUTING = "EXECUTING"
        EXECUTED = "EXECUTED"      # the engine accepted it
        VERIFIED = "VERIFIED"      # the agent re-read the engine and saw the effect
        REJECTED = "REJECTED"
        BLOCKED = "BLOCKED"        # a guard rule refused it
        FAILED = "FAILED"
        EXPIRED = "EXPIRED"
        SIMULATED = "SIMULATED"    # OBSERVE mode: recorded, never sent

    class Outcome(models.TextChoices):
        PENDING = "PENDING"        # not measured yet
        HELPED = "HELPED"
        NO_EFFECT = "NO_EFFECT"
        HURT = "HURT"
        TOO_EARLY = "TOO_EARLY"    # measured, but the evidence is not there yet
        NOT_APPLICABLE = "N/A"     # never executed (blocked, rejected, simulated, expired)

    agent = models.CharField(max_length=32)
    run = models.ForeignKey(AgentTaskRun, on_delete=models.SET_NULL, null=True, blank=True, related_name="actions")
    situation_key = models.CharField(max_length=190, blank=True)
    tool = models.CharField(max_length=48)
    arguments = models.JSONField(default=dict)
    risk_level = models.CharField(max_length=8)  # LOW | MEDIUM | HIGH | CRITICAL
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PROPOSED)
    blocked_reason = models.CharField(max_length=300, blank=True)
    portfolio_id = models.BigIntegerField(null=True, blank=True)
    strategy_instance_id = models.BigIntegerField(null=True, blank=True)
    target_key = models.CharField(max_length=190, blank=True)  # stable id of the target, e.g. "order:ABC123"
    target_label = models.CharField(max_length=200, blank=True)
    engine_status = models.PositiveIntegerField(null=True, blank=True)
    result = models.JSONField(default=dict)
    verification = models.JSONField(default=dict)
    decided_by = models.CharField(max_length=150, blank=True)  # a username or "auto"
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=500, blank=True)
    idempotency_key = models.CharField(max_length=190, unique=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    executed_at = models.DateTimeField(null=True, blank=True)
    # Outcome memory: measured by code some time after the action (outcomes.py), never judged by the model.
    outcome = models.CharField(max_length=10, choices=Outcome.choices, default=Outcome.PENDING)
    outcome_detail = models.JSONField(default=dict)
    outcome_due_at = models.DateTimeField(null=True, blank=True)
    outcome_checked_at = models.DateTimeField(null=True, blank=True)
    outcome_set_by = models.CharField(max_length=150, blank=True)  # "code" or the username who re-labelled it

    class Meta:
        db_table = "agent_action"
        indexes = [
            models.Index(fields=["status", "created_at"], name="agent_action_status_idx"),
            models.Index(fields=["agent", "-created_at"], name="agent_action_agent_time_idx"),
            models.Index(fields=["target_key", "-created_at"], name="agent_action_target_idx"),
            models.Index(fields=["strategy_instance_id", "-created_at"], name="agent_action_strategy_idx"),
            models.Index(fields=["outcome", "outcome_due_at"], name="agent_action_outcome_due_idx"),
        ]


class AgentMessage(models.Model):
    """Agent-to-agent message. The recipient is woken when it arrives and sees it as a situation in its next run."""

    class Status(models.TextChoices):
        NEW = "NEW"
        READ = "READ"

    sender = models.CharField(max_length=32)
    recipient = models.CharField(max_length=32)  # an agent name, or "*" for every agent
    topic = models.CharField(max_length=48)
    body = models.JSONField(default=dict)
    text = models.CharField(max_length=500, blank=True)
    priority = models.CharField(max_length=8, default="NORMAL")  # NORMAL | HIGH
    correlation_id = models.CharField(max_length=190, blank=True)
    status = models.CharField(max_length=4, choices=Status.choices, default=Status.NEW)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agent_message"
        indexes = [
            models.Index(fields=["recipient", "status", "created_at"], name="agent_message_inbox_idx"),
            models.Index(fields=["correlation_id"], name="agent_message_corr_idx"),
        ]


class AgentDailyReport(models.Model):
    """What the agents did on one trading day, written by the Coordinator after the close."""

    report_date = models.DateField(unique=True)
    content = models.JSONField(default=dict)
    text = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agent_daily_report"
