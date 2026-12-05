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
