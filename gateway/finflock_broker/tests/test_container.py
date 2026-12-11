import pytest
from pathlib import Path

from runtime_config import validate

ROOT = Path(__file__).resolve().parent.parent


def test_shell_scripts_use_lf():
    assert b"\r" not in (ROOT / "entrypoint.sh").read_bytes()


def test_image_is_lean():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "python:3.12-slim" in dockerfile
    for forbidden in ("xvfb", "x11vnc", "novnc", "ibgateway", "IBC", "default-jre"):
        assert forbidden not in dockerfile
    supervisor = (ROOT / "supervisord.conf").read_text()
    assert set(line.split(":")[1].rstrip("]") for line in supervisor.splitlines()
               if line.startswith("[program:")) == {"web", "broker", "nginx"}
    assert "ib_async" not in (ROOT / "requirements.txt").read_text()


def test_runtime_config_validation():
    good = {"DJANGO_SECRET_KEY": "a-real-secret-value", "GATEWAY_SERVICE_TOKEN": "a-real-token", "FINFLOCK_MODE": "paper"}
    assert validate(good) == ([], [])
    assert validate({}) == (["DJANGO_SECRET_KEY", "GATEWAY_SERVICE_TOKEN"], [])
    _, invalid = validate({**good, "FINFLOCK_MODE": "demo", "GATEWAY_SERVICE_TOKEN": "change-me",
                           "NSE_TRADING_HOLIDAYS": "2026-13-40", "FINFLOCK_EQUITY_PRODUCT": "NRML"})
    assert set(invalid) == {"FINFLOCK_MODE", "GATEWAY_SERVICE_TOKEN", "NSE_TRADING_HOLIDAYS", "FINFLOCK_EQUITY_PRODUCT"}


def test_live_executor_is_gated():
    import pytest
    from broker.finflock.live import KiteLiveExecutor
    with pytest.raises(NotImplementedError, match="phase 4"):
        KiteLiveExecutor().place(None)


def test_platform_injected_postgres_is_ignored(monkeypatch, capsys):
    """The hosting platform injects POSTGRES_* (the app's shared database, which holds the IB Gateway child's
    same-named tables) into every sub-container. Only FINFLOCK_POSTGRES_* may move the broker off SQLite."""
    import ensure_database
    for key, value in {"POSTGRES_HOST": "qch-postgres", "POSTGRES_DB": "shared", "POSTGRES_USER": "u",
                       "POSTGRES_PASSWORD": "p"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("FINFLOCK_POSTGRES_HOST", raising=False)
    ensure_database.ensure_database()
    assert "using SQLite" in capsys.readouterr().out
    settings_source = (Path(__file__).resolve().parents[1] / "config" / "settings.py").read_text(encoding="utf-8")
    assert 'os.getenv("FINFLOCK_POSTGRES_HOST"' in settings_source
    assert 'os.getenv("POSTGRES_HOST"' not in settings_source


# --- durable paper account (errorfixx.md F1, F13): prefixed tables in the platform's own database ------------------

def _postgres_env(monkeypatch, prefix="ffb_0123456789ab_"):
    for key, value in {"FINFLOCK_POSTGRES_HOST": "pg", "FINFLOCK_POSTGRES_DB": "platform",
                       "FINFLOCK_POSTGRES_USER": "u", "FINFLOCK_POSTGRES_PASSWORD": "p",
                       "FINFLOCK_POSTGRES_TABLE_PREFIX": prefix}.items():
        monkeypatch.setenv(key, value)


def test_nothing_is_created_only_the_platform_database_is_checked(monkeypatch):
    """The platform refuses CREATE DATABASE and CREATE SCHEMA (qfs_guard.no_new_schema): never issue either."""
    import ensure_database
    _postgres_env(monkeypatch)
    queries = []

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def execute(self, query, params=()): queries.append(query)
        def fetchone(self): return ("public",)

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def cursor(self): return Cursor()

    seen = {}
    monkeypatch.setattr("psycopg.connect", lambda **kw: seen.update(kw) or Connection())
    monkeypatch.setattr(ensure_database.socket, "getaddrinfo", lambda *a: [])
    assert ensure_database.ensure_database() == {"db": "platform", "schema": "public", "prefix": "ffb_0123456789ab_"}
    assert seen["dbname"] == "platform"
    assert not any("CREATE" in str(query).upper() for query in queries)


@pytest.mark.parametrize("prefix", ["", "ffb_abc", "Ffb_abc_", "ffb-abc_", "1ffb_", "f" * 30 + "_", "ffb_a;b_"])
def test_a_bad_table_prefix_stops_the_container(monkeypatch, prefix):
    import ensure_database
    _postgres_env(monkeypatch, prefix)
    with pytest.raises(RuntimeError, match="FINFLOCK_POSTGRES_TABLE_PREFIX"):
        ensure_database.ensure_database()


def test_prefix_renames_tables_indexes_constraints_and_the_migration_recorder():
    """Every name PostgreSQL scopes to the schema carries the session prefix, so this session can share the
    platform's schema with the Backend, the IB Gateway child (same app label) and other Zerodha sessions."""
    from django.apps.registry import Apps
    from django.db import models
    from django.db.models.signals import class_prepared
    from config import table_prefix

    table_prefix.install("ffb_0123456789ab_")
    try:
        isolated = Apps(["gateway_service"])

        class Probe(models.Model):
            name = models.CharField(max_length=10)

            class Meta:
                app_label = "gateway_service"
                apps = isolated
                indexes = [models.Index(fields=["name"], name="probe_name_idx")]
                constraints = [models.UniqueConstraint(fields=["name"], name="probe_name_unique")]

        assert Probe._meta.db_table == "ffb_0123456789ab_gateway_service_probe"
        assert [index.name for index in Probe._meta.indexes] == ["ffb_0123456789ab_probe_name_idx"]
        assert [item.name for item in Probe._meta.constraints] == ["ffb_0123456789ab_probe_name_unique"]
        table_prefix._rename(Probe)  # a second signal never stacks the prefix
        assert Probe._meta.db_table == "ffb_0123456789ab_gateway_service_probe"
    finally:
        class_prepared.disconnect(dispatch_uid="finflock_table_prefix")
        table_prefix._prefix = ""


def test_entrypoint_stops_on_a_database_failure_and_never_falls_back():
    source = (Path(__file__).resolve().parents[1] / "entrypoint.sh").read_text(encoding="utf-8")
    assert "set -eu" in source and "python ensure_database.py" in source
    settings_source = (Path(__file__).resolve().parents[1] / "config" / "settings.py").read_text(encoding="utf-8")
    assert 'required_environment("FINFLOCK_POSTGRES_TABLE_PREFIX")' in settings_source


def test_migration_added_indexes_and_constraints_get_the_prefix_too():
    """AddIndex and AddConstraint carry their own objects (0001 adds paper_order_working_idx and
    paper_position_unique that way): the schema editor prefixes a copy and never changes the migration's object."""
    from django.db import models
    from config import table_prefix
    from config.prefixed_postgresql.base import DatabaseSchemaEditor, DatabaseWrapper

    assert DatabaseWrapper.SchemaEditorClass is DatabaseSchemaEditor
    index = models.Index(fields=["status"], name="paper_order_working_idx")
    table_prefix._prefix = "ffb_0123456789ab_"
    try:
        copy = table_prefix.prefixed(index)
        assert copy.name == "ffb_0123456789ab_paper_order_working_idx"
        assert index.name == "paper_order_working_idx"
        assert table_prefix.prefixed(copy) is copy
    finally:
        table_prefix._prefix = ""
    for method in ("add_index", "remove_index", "rename_index", "add_constraint", "remove_constraint"):
        assert method in DatabaseSchemaEditor.__dict__
