import uuid

from django.db import models

from .modes import normalize_trading_mode

MONEY = {"max_digits": 20, "decimal_places": 4}
QTY = {"max_digits": 20, "decimal_places": 4}


# --- Generic gateway contract (same tables as the IBKR gateway) ------------
class GatewaySession(models.Model):
    state = models.CharField(max_length=32, default="DISCONNECTED")
    mode = models.CharField(max_length=8, choices=[("paper", "Paper"), ("live", "Live")], default="paper")
    reconciled = models.BooleanField(default=False)
    connection_owner = models.CharField(max_length=128, blank=True)
    connection_generation = models.UUIDField(default=uuid.uuid4)
    #: The KiteCredential.version the worker is connected with (0 = none).
    token_version = models.PositiveIntegerField(default=0)
    last_callback_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(mode__in=["paper", "live"]),
                                              name="gateway_session_valid_mode")]

    def save(self, *args, **kwargs):
        self.mode = normalize_trading_mode(self.mode)
        return super().save(*args, **kwargs)


class GatewayCommand(models.Model):
    STATUSES = [(value, value) for value in ["PENDING", "PROCESSING", "COMPLETED", "FAILED", "UNKNOWN"]]
    command_type = models.CharField(max_length=32)
    idempotency_key = models.CharField(max_length=255, unique=True)
    request_hash = models.CharField(max_length=64, default="", db_index=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=24, choices=STATUSES, default="PENDING")
    result = models.JSONField(default=dict)
    last_error = models.CharField(max_length=1000, blank=True)
    retryable = models.BooleanField(default=False)
    claimed_by = models.CharField(max_length=128, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status", "lease_expires_at", "id"], name="gateway_cmd_claim_idx")]


class GatewayCommandAttempt(models.Model):
    command = models.ForeignKey(GatewayCommand, on_delete=models.PROTECT, related_name="attempt_history")
    attempt_number = models.PositiveIntegerField()
    claimed_by = models.CharField(max_length=128)
    submission_state = models.CharField(max_length=32, default="CLAIMED")
    broker_result = models.JSONField(default=dict)
    error = models.CharField(max_length=1000, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["command", "attempt_number"], name="unique_gateway_command_attempt")]


class GatewayEvent(models.Model):
    event_key = models.CharField(max_length=160, unique=True)
    event_type = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    acknowledged = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["acknowledged", "created_at"], name="gateway_event_ack_idx")]


class GatewayOrderReference(models.Model):
    internal_id = models.CharField(max_length=64, unique=True)
    broker_order_id = models.CharField(max_length=64, blank=True)
    permanent_id = models.CharField(max_length=64, blank=True)
    last_status = models.CharField(max_length=32, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class GatewayHealthSnapshot(models.Model):
    connected = models.BooleanField(default=False)
    reconciled = models.BooleanField(default=False)
    broker_time = models.DateTimeField(null=True, blank=True)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["-created_at"], name="gateway_health_time_idx")]


# --- FinFlock: Kite login ----------------------------------------------------
class KiteCredential(models.Model):
    """The single Kite login of this child (pk=1). The access token is Fernet-encrypted at rest."""
    api_key = models.CharField(max_length=64)
    encrypted_access_token = models.TextField()
    user_id = models.CharField(max_length=32)
    expires_at = models.DateTimeField()
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)


# --- FinFlock: paper account -------------------------------------------------
class PaperAccount(models.Model):
    account_id = models.CharField(max_length=64, unique=True)
    user_id = models.CharField(max_length=32)
    currency = models.CharField(max_length=8, default="INR")
    initial_capital = models.DecimalField(**MONEY)
    cash = models.DecimalField(**MONEY)
    realised_pnl = models.DecimalField(default=0, **MONEY)
    charges_total = models.DecimalField(default=0, **MONEY)
    #: Risk margin held by open positions (F&O SPAN + exposure, MIS value / leverage).
    position_margin = models.DecimalField(default=0, **MONEY)
    margin_source = models.CharField(max_length=16, default="")
    #: Parts of position_margin at the last refresh: source, span, exposure, additional, mis, total, at.
    margin_breakdown = models.JSONField(default=dict, blank=True)
    trading_day = models.DateField(null=True, blank=True)
    day_start_net_liquidation = models.DecimalField(default=0, **MONEY)
    day_realised_pnl = models.DecimalField(default=0, **MONEY)
    day_charges = models.DecimalField(default=0, **MONEY)
    last_square_off_day = models.DateField(null=True, blank=True)
    last_close_day = models.DateField(null=True, blank=True)
    next_order_number = models.PositiveBigIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class PaperOrder(models.Model):
    WORKING = ("PendingSubmit", "PreSubmitted", "Submitted")
    account = models.ForeignKey(PaperAccount, on_delete=models.PROTECT, related_name="orders")
    internal_id = models.CharField(max_length=64, unique=True)
    broker_order_id = models.CharField(max_length=32, unique=True)
    origin = models.CharField(max_length=16, default="API")  # API, SQUARE_OFF, EXPIRY
    conid = models.BigIntegerField()
    token = models.BigIntegerField(default=0)
    contract = models.JSONField(default=dict)
    product = models.CharField(max_length=8)
    side = models.CharField(max_length=4)
    quantity = models.DecimalField(**QTY)
    filled_quantity = models.DecimalField(default=0, **QTY)
    average_fill_price = models.DecimalField(default=0, **MONEY)
    order_type = models.CharField(max_length=8)  # engine words: MKT LMT STP STP_LMT
    kite_order_type = models.CharField(max_length=8)  # MARKET LIMIT SL SL-M
    limit_price = models.DecimalField(null=True, blank=True, **MONEY)
    requested_limit_price = models.DecimalField(null=True, blank=True, **MONEY)
    stop_price = models.DecimalField(null=True, blank=True, **MONEY)
    time_in_force = models.CharField(max_length=8, default="DAY")
    status = models.CharField(max_length=24, db_index=True)
    arrived = models.BooleanField(default=False)
    triggered = models.BooleanField(default=False)
    immediate_or_cancel = models.BooleanField(default=False)
    eligible_at = models.DateTimeField()
    blocked_amount = models.DecimalField(default=0, **MONEY)
    brokerage_charged = models.DecimalField(default=0, **MONEY)
    last_quote_sequence = models.BigIntegerField(default=0)
    error_code = models.CharField(max_length=64, blank=True)
    error_message = models.CharField(max_length=500, blank=True)
    operator_requested = models.BooleanField(default=False)
    trade_log = models.JSONField(default=list)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["status", "token"], name="paper_order_working_idx")]


class PaperFill(models.Model):
    account = models.ForeignKey(PaperAccount, on_delete=models.PROTECT, related_name="fills")
    order = models.ForeignKey(PaperOrder, on_delete=models.PROTECT, related_name="fills")
    execution_id = models.CharField(max_length=64, unique=True)
    kind = models.CharField(max_length=12, default="TRADE")  # TRADE, SQUARE_OFF, EXPIRY
    conid = models.BigIntegerField()
    contract = models.JSONField(default=dict)
    side = models.CharField(max_length=4)  # BOT / SLD
    quantity = models.DecimalField(**QTY)
    price = models.DecimalField(**MONEY)
    charges = models.JSONField(default=dict)
    commission = models.DecimalField(**MONEY)
    realised_pnl = models.DecimalField(default=0, **MONEY)
    executed_at = models.DateTimeField(db_index=True)


class PaperPosition(models.Model):
    account = models.ForeignKey(PaperAccount, on_delete=models.PROTECT, related_name="positions")
    conid = models.BigIntegerField()
    product = models.CharField(max_length=8)
    token = models.BigIntegerField(default=0)
    contract = models.JSONField(default=dict)
    kind = models.CharField(max_length=4)  # EQ FUT OPT
    expiry = models.DateField(null=True, blank=True)
    quantity = models.DecimalField(default=0, **QTY)
    average_price = models.DecimalField(default=0, **MONEY)
    realised_pnl = models.DecimalField(default=0, **MONEY)
    last_price = models.DecimalField(default=0, **MONEY)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account", "conid", "product"], name="paper_position_unique")]


class LedgerEntry(models.Model):
    account = models.ForeignKey(PaperAccount, on_delete=models.PROTECT, related_name="ledger")
    kind = models.CharField(max_length=16)
    amount = models.DecimalField(**MONEY)
    balance_after = models.DecimalField(**MONEY)
    reference = models.CharField(max_length=96, blank=True)
    description = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(db_index=True)


class MarginDriftSample(models.Model):
    """One Kite basket-margin answer next to the margin model's figure for the same basket (margin plan M4).

    gap = model - Kite (SPAN + exposure + additional); gap_pct is that as % of Kite, null when Kite's figure is 0.
    exposure_bases: per short option order, exposure / (rate x quantity), the price Kite used as the exposure base
    (settles margin plan D1: previous close or spot). Kept 90 days."""
    created_at = models.DateTimeField(db_index=True)
    context = models.CharField(max_length=16)  # margin (paper funds check / position margin) or basket (endpoint)
    legs = models.JSONField(default=list)
    market = models.JSONField(default=list)
    kite_span = models.DecimalField(null=True, **MONEY)
    kite_exposure = models.DecimalField(null=True, **MONEY)
    kite_additional = models.DecimalField(null=True, **MONEY)
    kite_total = models.DecimalField(**MONEY)
    model_span = models.DecimalField(null=True, **MONEY)
    model_exposure = models.DecimalField(null=True, **MONEY)
    model_additional = models.DecimalField(null=True, **MONEY)
    model_total = models.DecimalField(**MONEY)
    gap = models.DecimalField(**MONEY)
    gap_pct = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    exposure_bases = models.JSONField(default=list)
    kite_orders = models.JSONField(default=list)
