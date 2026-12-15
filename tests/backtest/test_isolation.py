"""A backtest stays out of trading's way: refusals are explicit, connections are closed, the worker is its own."""

import configparser
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.backtest import nightly, services, views
from apps.backtest.models import NightlyReplayCheck

ROOT = Path(__file__).resolve().parents[2]
PAYLOAD = {"date_from": "2026-11-16", "date_to": "2026-11-17", "starting_capital": 500000}


@pytest.fixture
def option_strategy(monkeypatch):
    monkeypatch.setattr(services, "is_option_strategy", lambda instance: True)
    monkeypatch.setattr(services, "remote_features_enabled", lambda: True)
    return SimpleNamespace(instrument=None)


def test_the_switch_refuses_new_runs(settings, option_strategy):
    settings.BACKTEST_ENABLED = False
    with pytest.raises(services.BacktestError) as error:
        services.create_run(option_strategy, PAYLOAD)
    assert (error.value.code, error.value.status) == ("BACKTEST_DISABLED", 503)


def test_a_symbol_without_a_lot_size_is_refused_not_run_empty(monkeypatch, option_strategy):
    monkeypatch.setattr(services, "remote_symbol", lambda instrument: "BANKNIFTY")
    with pytest.raises(services.BacktestError) as error:
        services.create_run(option_strategy, PAYLOAD)
    assert error.value.code == "UNSUPPORTED_SYMBOL"


@pytest.mark.django_db
def test_nightly_skips_a_symbol_without_a_lot_size(monkeypatch):
    monkeypatch.setattr(nightly, "live_runs", lambda *args: [(None, None)])
    monkeypatch.setattr(nightly, "remote_symbol", lambda instrument: "BANKNIFTY")
    instance = SimpleNamespace(pk=7, name="x", definition=SimpleNamespace(key="IRON_CONDOR"), instrument=None)
    assert nightly.check_instance(instance, date(2026, 11, 16), None).status == NightlyReplayCheck.SKIPPED


@pytest.mark.parametrize("fails", [False, True])
def test_defaults_closes_its_market_data_connection(monkeypatch, rf, fails):
    closed = []

    class Reader:
        def history_bounds(self):
            if fails:
                raise views.RemoteFeatureUnavailable("down")
            return date(2025, 9, 3), date(2026, 12, 11)

        def close(self):
            closed.append(True)

    instance = SimpleNamespace(definition=SimpleNamespace(key="IRON_CONDOR"), timeframe="5m", version=1, parameters={},
                               portfolio=SimpleNamespace(account=None))
    monkeypatch.setattr(views, "_instance", lambda pk: instance)
    monkeypatch.setattr(views, "is_option_strategy", lambda item: True)
    monkeypatch.setattr(views, "remote_features_enabled", lambda: True)
    monkeypatch.setattr("apps.backtest.replay.data.TimescaleReader", Reader)
    assert views.instance_defaults(rf.get("/"), 1).status_code == 200
    assert closed == [True]


def test_only_the_backtest_worker_takes_backtest_jobs():
    from apps.execution.readiness import REQUIRED_WORKER_ROLES

    parser = configparser.RawConfigParser(inline_comment_prefixes=None)
    parser.read(ROOT / "supervisord.conf", encoding="utf-8")
    commands = {name: parser[name]["command"] for name in parser.sections() if name.startswith("program:")}
    takes = [name for name, command in commands.items() if "backtest" in command.partition("--queues=")[2].split(" ")[0].split(",")]
    assert takes == ["program:celery-backtest"]
    assert "--queues=backtest " in commands[takes[0]] and commands[takes[0]].startswith("nice -n 19 ")
    assert not [role for role in REQUIRED_WORKER_ROLES if "backtest" in role]
