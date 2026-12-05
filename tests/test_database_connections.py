"""Only the web process uses a capped connection pool; workers keep their persistent connection."""
import configparser
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def restore_settings_module():
    yield
    import config.settings as settings_module

    importlib.reload(settings_module)


def _reload_settings(monkeypatch, pool_max=None):
    if pool_max is None:
        monkeypatch.delenv("DB_POOL_MAX_SIZE", raising=False)
    else:
        monkeypatch.setenv("DB_POOL_MAX_SIZE", pool_max)
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@db.example:5432/app")
    import config.settings as settings_module

    return importlib.reload(settings_module)


def test_workers_keep_persistent_connections_without_a_pool(monkeypatch):
    db = _reload_settings(monkeypatch).DATABASES["default"]

    assert db["CONN_MAX_AGE"] == 60
    assert "pool" not in db.get("OPTIONS", {})


def test_web_pool_is_capped_and_not_persistent(monkeypatch):
    db = _reload_settings(monkeypatch, "5").DATABASES["default"]

    assert db["CONN_MAX_AGE"] == 0
    assert db["OPTIONS"]["pool"]["max_size"] == 5
    assert db["OPTIONS"]["pool"]["min_size"] == 1


def _programs():
    parser = configparser.RawConfigParser(inline_comment_prefixes=None)
    parser.read(ROOT / "supervisord.conf", encoding="utf-8")
    return {s.split(":", 1)[1]: parser[s] for s in parser.sections() if s.startswith("program:")}


def test_only_the_web_program_turns_the_pool_on():
    programs = _programs()

    assert 'DB_POOL_MAX_SIZE="5"' in programs["web"].get("environment", "")
    assert [name for name, p in programs.items() if "DB_POOL_MAX_SIZE" in p.get("environment", "")] == ["web"]


def test_pool_library_is_installed_with_psycopg():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")

    assert "psycopg[binary,pool]==" in requirements
