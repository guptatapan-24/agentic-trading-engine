"""Database connections are not kept open between requests unless DB_CONN_MAX_AGE asks for it."""
import importlib

import pytest


@pytest.fixture(autouse=True)
def restore_settings_module():
    yield
    import config.settings as settings_module

    importlib.reload(settings_module)


def _reload_settings(monkeypatch, value=None):
    if value is None:
        monkeypatch.delenv("DB_CONN_MAX_AGE", raising=False)
    else:
        monkeypatch.setenv("DB_CONN_MAX_AGE", value)
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@db.example:5432/app")
    import config.settings as settings_module

    return importlib.reload(settings_module)


def test_persistent_connections_are_off_by_default(monkeypatch):
    settings = _reload_settings(monkeypatch)

    assert settings.DATABASES["default"]["CONN_MAX_AGE"] == 0
    assert settings.DATABASES["default"]["CONN_HEALTH_CHECKS"] is False


def test_persistent_connections_can_be_enabled(monkeypatch):
    settings = _reload_settings(monkeypatch, "30")

    assert settings.DATABASES["default"]["CONN_MAX_AGE"] == 30
    assert settings.DATABASES["default"]["CONN_HEALTH_CHECKS"] is True
