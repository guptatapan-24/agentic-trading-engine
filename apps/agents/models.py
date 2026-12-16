"""Agent tables (`agent_*`). Agents act on PAPER portfolios only.

Agents treat the intelligence layer's `intel_*` tables as their view of the world. They keep their own state here:
who is running, what each agent has noticed (situations), every run with its tool calls, every action with its
approval trail, and the messages agents send each other. References into the engine and the intelligence layer
are soft (plain ids plus denormalised labels), so the engine's guarded deletes and the startup flush never trip
over these rows (same reasoning as R12 in CLAUDE.md).
"""
from django.db import models


class AgentState(models.Model):
    """One row per agent: on/off, its mode, its lease (only one run at a time) and its wake-up flag."""

    class Mode(models.TextChoices):
        OFF = "OFF"            # detects nothing, does nothing
        OBSERVE = "OBSERVE"    # detects and reasons, records what it would do, never acts
        PROPOSE = "PROPOSE"    # every action waits for a person (or Compliance, where allowed)
        AUTO = "AUTO"          # actions run by themselves inside the guardrails

    class Status(models.TextChoices):
        IDLE = "IDLE"
        QUEUED = "QUEUED"
        RUNNING = "RUNNING"
        STALLED = "STALLED"    # a run held the lease past its deadline: the supervisor restarts the agent
        ERROR = "ERROR"

    name = models.CharField(max_length=32, unique=True)
    mode = models.CharField(max_length=8, choices=Mode.choices, default=Mode.PROPOSE)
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
    memory = models.JSONField(default=dict)  # small cursors and cooldowns; never prompts or secrets
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agent_state"


class AgentSituation(models.Model):
    """Something an agent noticed in the intelligence data (or in a message). Re-detected every run, so its facts
    stay current; the agent reasons again only when the facts change (`facts_hash`)."""

    class Status(models.TextChoices):
        OPEN = "OPEN"
        HANDLED = "HANDLED"    # the agent acted or decided no action was needed for these facts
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
    portfolio_id = models.BigIntegerField(null=True, blank=True)
    strategy_instance_id = models.BigIntegerField(null=True, blank=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    cleared_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agent_situation"
        constraints = [models.UniqueConstraint(fields=["agent", "key"], name="agent_situation_agent_key_uniq")]
        indexes = [models.Index(fields=["agent", "status"], name="agent_situation_status_idx")]


class AgentRun(models.Model):
    """One pass of one agent: what woke it, what it looked at, every tool call, what it decided."""

    class Status(models.TextChoices):
        RUNNING = "RUNNING"
        OK = "OK"
        NO_WORK = "NO_WORK"
        FAILED = "FAILED"

    agent = models.CharField(max_length=32)
    trigger = models.CharField(max_length=24)  # SCHEDULE | EVENT | MESSAGE | MANUAL | RESTART
    trigger_detail = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.RUNNING)
    situations = models.JSONField(default=list)   # [{key, kind, severity, path: PLAYBOOK|AI|SKIPPED, ...}]
    steps = models.JSONField(default=list)        # [{situation, tool, arguments, result, at}]
    decision = models.TextField(blank=True)
    llm_calls = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    error = models.CharField(max_length=500, blank=True)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agent_run"
        indexes = [models.Index(fields=["agent", "-started_at"], name="agent_run_agent_time_idx")]


class AgentAction(models.Model):
    """A change an agent wants to make to the platform, with its full approval trail."""

    class Status(models.TextChoices):
        PROPOSED = "PROPOSED"      # waiting for a person
        REVIEW = "REVIEW"          # waiting for the Compliance agent
        APPROVED = "APPROVED"      # approved, queued to execute
        EXECUTING = "EXECUTING"
        EXECUTED = "EXECUTED"      # the engine accepted it
        VERIFIED = "VERIFIED"      # the agent re-read the engine and saw the effect
        REJECTED = "REJECTED"
        BLOCKED = "BLOCKED"        # a guardrail refused it
        FAILED = "FAILED"
        EXPIRED = "EXPIRED"
        SIMULATED = "SIMULATED"    # OBSERVE mode: recorded, never sent

    agent = models.CharField(max_length=32)
    run = models.ForeignKey(AgentRun, on_delete=models.SET_NULL, null=True, blank=True, related_name="actions")
    situation_key = models.CharField(max_length=190, blank=True)
    tool = models.CharField(max_length=48)
    arguments = models.JSONField(default=dict)
    risk_level = models.CharField(max_length=8)  # LOW | MEDIUM | HIGH | CRITICAL
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PROPOSED)
    blocked_reason = models.CharField(max_length=300, blank=True)
    portfolio_id = models.BigIntegerField(null=True, blank=True)
    strategy_instance_id = models.BigIntegerField(null=True, blank=True)
    target_label = models.CharField(max_length=200, blank=True)
    engine_status = models.PositiveIntegerField(null=True, blank=True)
    result = models.JSONField(default=dict)
    verification = models.JSONField(default=dict)
    decided_by = models.CharField(max_length=150, blank=True)  # a username, "compliance" or "auto"
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=500, blank=True)
    idempotency_key = models.CharField(max_length=190, unique=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    executed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agent_action"
        indexes = [
            models.Index(fields=["status", "created_at"], name="agent_action_status_idx"),
            models.Index(fields=["agent", "-created_at"], name="agent_action_agent_time_idx"),
        ]


class AgentMessage(models.Model):
    """Agent-to-agent message. The recipient is woken when it arrives and sees it in its next run."""

    class Status(models.TextChoices):
        NEW = "NEW"
        READ = "READ"
        DONE = "DONE"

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
        indexes = [models.Index(fields=["recipient", "status", "created_at"], name="agent_message_inbox_idx")]
