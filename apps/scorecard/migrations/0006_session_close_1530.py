from datetime import date, time

from django.db import migrations


def fix_close(apps, schema_editor):
    """NSE closes at 15:30. Fix rows the old 15:40 rule wrote. Only rows whose source is exactly 'rule':
    never MANUAL edits, never rows whose close came from IBKR hours (the next sync rewrites those)."""
    apps.get_model("scorecard", "NseTradingDay").objects.filter(
        source="rule", session_close=time(15, 40), date__gte=date(2026, 8, 3)).update(session_close=time(15, 30))


class Migration(migrations.Migration):

    dependencies = [
        ('scorecard', '0005_peer_refresh'),
    ]

    operations = [
        migrations.RunPython(fix_close, migrations.RunPython.noop),
    ]
