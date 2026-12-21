"""O4: scorecard calendar close is 15:30; the data migration fixes synced 15:40 rows only."""
import importlib
from datetime import date, time

import pytest
from django.apps import apps as django_apps

from apps.scorecard.models import NseTradingDay


def test_rule_close_is_1530():
    from apps.scorecard.calendar_service import rule_close
    assert rule_close(date(2026, 12, 22)) == time(15, 30)
    assert rule_close(date(2026, 8, 3)) == time(15, 30)


@pytest.mark.django_db
def test_data_migration_changes_rule_rows_only():
    mig = importlib.import_module("apps.scorecard.migrations.0006_session_close_1530")
    rows = {
        "rule": ("rule", date(2026, 12, 22)),
        "manual": ("MANUAL", date(2026, 12, 23)),
        "ibkr": ("rule + IBKR hours", date(2026, 12, 28)),
        "old": ("rule", date(2026, 7, 30)),
    }
    for k, (src, d) in rows.items():
        NseTradingDay.objects.create(date=d, is_trading_day=True, session_close=time(15, 40), source=src)
    mig.fix_close(django_apps, None)
    got = {k: NseTradingDay.objects.get(date=d).session_close for k, (s, d) in rows.items()}
    assert got["rule"] == time(15, 30)
    assert got["manual"] == time(15, 40)
    assert got["ibkr"] == time(15, 40)
    assert got["old"] == time(15, 40)   # before 3 Aug: not part of this change
