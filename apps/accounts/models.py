from django.conf import settings
from django.db import models


def default_account_currency():
    """New accounts default to the deployment's currency (INR for the Zerodha deployment)."""
    return str(getattr(settings, "DEFAULT_ACCOUNT_CURRENCY", "") or "INR").strip().upper()[:8]


class BrokerAccount(models.Model):
    account_id = models.CharField(max_length=64, unique=True)
    alias = models.CharField(max_length=128, blank=True)
    base_currency = models.CharField(max_length=8, default=default_account_currency)
    net_liquidation = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    available_cash = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    buying_power = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    daily_pnl = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    is_reconciled = models.BooleanField(default=False)
    kill_switch = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

