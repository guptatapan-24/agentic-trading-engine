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


# --- durable paper account (errorfixx.md F1): sticky database choice -------------------------------------------------

class _FakeServer:
    """Databases and schemas of a PostgreSQL server, and whether this user may CREATE DATABASE."""

    def __init__(self, databases=(), schemas=(), can_create=True):
        self.databases, self.schemas, self.can_create = set(databases), set(schemas), can_create
        self.created = []

    def connect(self, cfg, dbname):
        server = self

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, query, params=()):
                from psycopg.errors import InsufficientPrivilege
                text = query if isinstance(query, str) else query.as_string(None)
                self.row = None
                if "FROM pg_database" in text:
                    self.row = (1,) if params[0] in server.databases else None
                elif "information_schema.schemata" in text:
                    self.row = (1,) if (dbname, params[0]) in server.schemas else None
                elif text.startswith("CREATE DATABASE"):
                    if not server.can_create:
                        raise InsufficientPrivilege("permission denied to create database")
                    name = text.split('"')[1]
                    server.databases.add(name);server.created.append(("db", name))
                elif text.startswith("CREATE SCHEMA"):
                    name = text.split('"')[1]
                    server.schemas.add((dbname, name));server.created.append(("schema", dbname, name))

            def fetchone(self):
                return self.row

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return Cursor()

        return Connection()


def _cfg():
    return {"host": "pg", "port": 5432, "user": "u", "password": "p", "name": "zfb_abc",
            "fallback": "platform", "maintenance": "platform"}


@pytest.fixture
def server(monkeypatch):
    import ensure_database
    holder = {}

    def install(**kwargs):
        holder["server"] = _FakeServer(**kwargs)
        monkeypatch.setattr(ensure_database, "_connect", holder["server"].connect)
        return holder["server"]
    return install


def test_existing_database_is_reused_never_recreated(server):
    import ensure_database
    fake = server(databases={"zfb_abc", "platform"})
    assert ensure_database.resolve(_cfg()) == {"db": "zfb_abc", "schema": ""}
    assert fake.created == []


def test_first_start_creates_the_dedicated_database(server):
    import ensure_database
    fake = server(databases={"platform"})
    assert ensure_database.resolve(_cfg()) == {"db": "zfb_abc", "schema": ""}
    assert fake.created == [("db", "zfb_abc")]


def test_without_create_database_a_schema_in_the_platform_database_is_used(server):
    import ensure_database
    fake = server(databases={"platform"}, can_create=False)
    assert ensure_database.resolve(_cfg()) == {"db": "platform", "schema": "zfb_abc"}
    assert fake.created == [("schema", "platform", "zfb_abc")]


def test_a_schema_chosen_earlier_stays_chosen_when_create_database_is_allowed_later(server):
    """Switching storage would show a fresh account: the earlier choice always wins."""
    import ensure_database
    fake = server(databases={"platform"}, schemas={("platform", "zfb_abc")}, can_create=True)
    assert ensure_database.resolve(_cfg()) == {"db": "platform", "schema": "zfb_abc"}
    assert fake.created == []


def test_no_durable_storage_refuses_to_start(server):
    import ensure_database
    server(databases={"platform"}, can_create=False)
    with pytest.raises(RuntimeError, match="nowhere durable"):
        ensure_database.resolve({**_cfg(), "fallback": ""})


def test_choice_is_written_for_the_entrypoint(server, monkeypatch, tmp_path):
    import ensure_database
    server(databases={"platform"}, can_create=False)
    for key, value in {"FINFLOCK_POSTGRES_HOST": "pg", "FINFLOCK_POSTGRES_DB": "zfb_abc",
                       "FINFLOCK_POSTGRES_USER": "u", "FINFLOCK_POSTGRES_PASSWORD": "p",
                       "FINFLOCK_POSTGRES_FALLBACK_DB": "platform"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ensure_database.socket, "getaddrinfo", lambda *a: [])
    target = tmp_path / "db.env"
    ensure_database.ensure_database(str(target))
    text = target.read_text()
    assert "export FINFLOCK_POSTGRES_DB=platform" in text and "export FINFLOCK_POSTGRES_SCHEMA=zfb_abc" in text


def test_entrypoint_stops_on_a_database_failure_and_never_falls_back():
    source = (Path(__file__).resolve().parents[1] / "entrypoint.sh").read_text(encoding="utf-8")
    assert "set -eu" in source and "ensure_database.py --env-file" in source
    settings_source = (Path(__file__).resolve().parents[1] / "config" / "settings.py").read_text(encoding="utf-8")
    assert "search_path=" in settings_source
