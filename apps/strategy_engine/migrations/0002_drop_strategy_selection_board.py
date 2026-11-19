"""Removes the retired Strategy Selection board's tables (ss_run, ss_candidate, ss_chain_capture) and its migration
history. Approved by the desk on 2026-11-19 (no export needed). The board's code was removed in the same change; its
source stays recoverable from git tag `pre-strategy-engine-removal`.
"""
from django.db import migrations

DROP = [
    "DROP TABLE IF EXISTS ss_chain_capture",
    "DROP TABLE IF EXISTS ss_candidate",
    "DROP TABLE IF EXISTS ss_run",
    "DELETE FROM django_migrations WHERE app = 'strategy_selection'",
    "DELETE FROM auth_permission WHERE content_type_id IN "
    "(SELECT id FROM django_content_type WHERE app_label = 'strategy_selection')",
    "DELETE FROM django_content_type WHERE app_label = 'strategy_selection'",
]


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for sql in DROP:
            cursor.execute(sql)


class Migration(migrations.Migration):
    dependencies = [
        ("strategy_engine", "0001_initial"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
