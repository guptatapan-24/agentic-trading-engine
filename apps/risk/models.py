from decimal import Decimal

from django.conf import settings
from django.db import models


# Pre-trade defaults by account currency. The USD values are the original IBKR ones. The INR values fit NIFTY option
# structures through Zerodha: an order may carry up to Rs 50,00,000 of notional (an option short is measured by its
# strike-width collateral, about 65 x 1,000 per lot for a 1,000-point spread), a flat Rs 20 brokerage per executed
# order, and a 0.15% variable estimate covering STT 0.1% on option sell premium, NSE transaction charges 0.03503%,
# GST 18% on those, SEBI fees and stamp duty 0.003% (zerodha.md section 6). Each can be overridden by a setting.
PRETRADE_DEFAULTS = {
    "USD": {"maximum_order_notional": "100000", "estimated_commission_rate": "0.0005", "estimated_fixed_fee": "1"},
    "INR": {"maximum_order_notional": "5000000", "estimated_commission_rate": "0.0015", "estimated_fixed_fee": "20"},
}
PRETRADE_SETTING_NAMES = {
    "maximum_order_notional": "PRETRADE_DEFAULT_MAX_ORDER_NOTIONAL",
    "estimated_commission_rate": "PRETRADE_DEFAULT_COMMISSION_RATE",
    "estimated_fixed_fee": "PRETRADE_DEFAULT_FIXED_FEE",
}


def pretrade_default(field, currency=None):
    configured = getattr(settings, PRETRADE_SETTING_NAMES[field], None)
    if configured not in (None, ""):
        return Decimal(str(configured))
    currency = str(currency or getattr(settings, "DEFAULT_ACCOUNT_CURRENCY", "INR") or "INR").strip().upper()
    return Decimal(PRETRADE_DEFAULTS.get(currency, PRETRADE_DEFAULTS["USD"])[field])


def default_maximum_order_notional():
    return pretrade_default("maximum_order_notional")


def default_estimated_commission_rate():
    return pretrade_default("estimated_commission_rate")


def default_estimated_fixed_fee():
    return pretrade_default("estimated_fixed_fee")

class KillSwitch(models.Model):
    scope = models.CharField(max_length=32)
    scope_id = models.CharField(max_length=64, blank=True)
    enabled = models.BooleanField(default=False)
    reason = models.CharField(max_length=255, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["scope", "scope_id"], name="unique_kill_switch")]

class RiskCheckResult(models.Model):
    DECISIONS = [(x, x) for x in ["APPROVED", "RESIZED", "HELD", "REJECTED"]]
    order_intent = models.ForeignKey("oms.OrderIntent", on_delete=models.PROTECT, related_name="risk_checks")
    check_name = models.CharField(max_length=64)
    decision = models.CharField(max_length=16, choices=DECISIONS)
    reason = models.CharField(max_length=255)
    requested_quantity = models.DecimalField(max_digits=24, decimal_places=8)
    approved_quantity = models.DecimalField(max_digits=24, decimal_places=8)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class PreTradeRiskPolicy(models.Model):
    portfolio = models.OneToOneField(
        "portfolios.TradingPortfolio", on_delete=models.PROTECT, related_name="pre_trade_risk_policy"
    )
    maximum_order_quantity = models.DecimalField(max_digits=24, decimal_places=8, default="100000000")
    maximum_order_notional = models.DecimalField(max_digits=24, decimal_places=8, default=default_maximum_order_notional)
    estimated_commission_rate = models.DecimalField(
        max_digits=12, decimal_places=10, default=default_estimated_commission_rate)
    estimated_fixed_fee = models.DecimalField(max_digits=24, decimal_places=8, default=default_estimated_fixed_fee)
    enabled = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)


class CapitalReservation(models.Model):
    STATUSES = [(value, value) for value in ["ACTIVE", "CONSUMED", "RELEASED"]]
    account = models.ForeignKey("accounts.BrokerAccount", on_delete=models.PROTECT, related_name="capital_reservations")
    portfolio = models.ForeignKey("portfolios.TradingPortfolio", on_delete=models.PROTECT, related_name="capital_reservations")
    order_intent = models.OneToOneField(
        "oms.OrderIntent", on_delete=models.PROTECT, null=True, blank=True, related_name="capital_reservation"
    )
    reference_type = models.CharField(max_length=32)
    reference_id = models.CharField(max_length=64)
    amount = models.DecimalField(max_digits=24, decimal_places=8)
    estimated_fees = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    status = models.CharField(max_length=16, choices=STATUSES, default="ACTIVE")
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["account", "status"], name="capital_res_account_idx")]


def pretrade_defaults_for(portfolio):
    """Creation defaults of a portfolio's PreTradeRiskPolicy, in its broker account's currency."""
    currency = getattr(getattr(portfolio, "account", None), "base_currency", None)
    return {field: pretrade_default(field, currency) for field in PRETRADE_SETTING_NAMES}
