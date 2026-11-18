"""One-time: release "Iron Condor Test" (id 14), closed by hand in IBKR on 18 Nov 2026.

IBKR refused every API order on NSE from 09:26 IST, so the condor's four legs were closed in Client Portal.
The operator has no terminal on the hosted backend, so `release_manual_close` runs here, once, at deploy.

It acts only when every guard matches the case seen on 18 Nov (id 14, name, disabled, exactly these four legs
at these quantities). Anything else, including a fresh database, is a no-op. It never raises: a failure is
logged and the deploy continues. It sends nothing to the broker (see release_manual_close).
"""
import logging

from django.db import migrations

logger = logging.getLogger(__name__)

INSTANCE_ID = 14
NAME = "Iron Condor Test"
EXPECTED_LEGS = {
    "NIFTY26NOV25300PE": -65, "NIFTY26NOV25250PE": 65,
    "NIFTY26NOV25500CE": -65, "NIFTY26NOV25550CE": 65,
}


def release(apps, schema_editor):
    StrategyInstance = apps.get_model("strategies", "StrategyInstance")
    StrategyAttributedPosition = apps.get_model("strategies", "StrategyAttributedPosition")
    instance = StrategyInstance.objects.filter(pk=INSTANCE_ID, name=NAME, enabled=False).first()
    if instance is None:
        return
    legs = {
        row.instrument.symbol: int(row.quantity)
        for row in StrategyAttributedPosition.objects.filter(strategy_instance_id=INSTANCE_ID)
        .exclude(quantity=0).select_related("instrument")
    }
    if legs != EXPECTED_LEGS:
        logger.warning("release_manual_close migration skipped: legs %s do not match the 18 Nov case", legs)
        return
    try:
        from django.core.management import call_command

        call_command("release_manual_close", "--instance-id", str(INSTANCE_ID), "--confirm-broker-flat",
                     "--note", "closed by hand in IBKR Client Portal on 18 Nov 2026 (API orders on NSE refused)")
    except Exception:  # noqa: BLE001 -- a data fix must never stop the deploy
        logger.exception("release_manual_close migration failed for instance %s", INSTANCE_ID)


class Migration(migrations.Migration):
    dependencies = [("strategies", "0015_rps_observation_optional_oi_walls")]
    operations = [migrations.RunPython(release, migrations.RunPython.noop)]
