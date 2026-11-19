"""Desk decision: credit exits use the existing engine's gate (expiry-day 14:45, not 15:00 the day before) and the
API contract (spec 9, 11.5 empty state)."""
import json
from datetime import datetime

import pytest

from .fakes import FakeBroker
from .test_execution import open_condor


@pytest.fixture
def opened(make_engine, paper, clock):
    e = make_engine(FakeBroker(price_iv=0.18))
    e.store.set_setting("execution_mode", "PAPER")
    e.store.set_setting("strategy_modes", {"iron_condor": "AUTO"})
    open_condor(e, e.gw, clock)
    return e


def _manage(e, bar=True):
    from apps.strategy_engine.service import _ctx
    return e.execution.manage(_ctx(e, e.last_run, e.last_ms, bar=bar))


def test_credit_position_is_not_closed_at_15_00_the_session_before_expiry(opened, clock):
    clock.now = datetime(2026, 11, 20, 15, 5)          # Friday, the session before the 23 Nov expiry
    assert _manage(opened) == []
    assert opened.store.positions(statuses=("OPEN",))


def test_credit_position_exits_on_expiry_day_at_14_45(opened, clock):
    clock.now = datetime(2026, 11, 23, 14, 40)
    assert _manage(opened) == []
    clock.now = datetime(2026, 11, 23, 14, 46)
    out = _manage(opened)
    assert out and out[0]["rule"] == "EXPIRY_DAY_TIME_EXIT"
    pos = opened.store.positions(statuses=("PENDING_EXIT",))[0]
    check = json.loads(pos["detail"])["last_exit_check"]
    assert check["profile"] == "FAVOURABLE" and check["reason"] == "EXPIRY_DAY_TIME_EXIT"


def test_thesis_break_is_information_only_for_credit(opened, clock):
    opened.last_run["regime"] = {**opened.last_run["regime"], "confirmed": "STRONG_DOWNTREND", "observed": "STRONG_DOWNTREND",
                                 "data_uncertain": False}
    clock.advance(minutes=5)
    assert _manage(opened) == []
    assert any(d["outcome"] == "THESIS_BREAK_INFO" for d in opened.store.decisions(50))


# --------------------------------------------------------------------------------------------- API
API = "/api/v1/strategy-engine/"


@pytest.fixture
def api(db, client, monkeypatch):
    from apps.strategy_engine import service
    service.reset_engine()
    monkeypatch.delenv("FINFLOCK_EXECUTION_MODE", raising=False)
    yield client
    service.reset_engine()


@pytest.mark.parametrize("path", ["status/", "regime/", "strategies/", "opportunities/", "execution/", "portfolio/",
                                  "config/", "run/", "sessions/"])
def test_read_endpoints_empty_state(api, path):
    r = api.get(API + path)
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["ok"] and body["error"] is None


def test_status_when_disconnected(api):
    d = api.get(API + "status/").json()["data"]
    assert d["ibkr"]["connected"] is False and d["execution_mode"] == "DISABLED" and d["kill_switch"] is False
    assert d["strategies_registered"] == 14


def test_controls_need_an_idempotency_key(api):
    r = api.post(API + "control/kill-switch/", data=json.dumps({"on": True}), content_type="application/json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_strategy_mode_and_audit(api):
    h = {"HTTP_IDEMPOTENCY_KEY": "k1"}
    r = api.post(API + "control/strategy/", data=json.dumps({"id": "iron_condor", "mode": "AUTO"}),
                 content_type="application/json", **h)
    assert r.status_code == 200 and r.json()["data"] == {"id": "iron_condor", "mode": "AUTO"}
    again = api.post(API + "control/strategy/", data=json.dumps({"id": "iron_condor", "mode": "AUTO"}),
                     content_type="application/json", **h)
    assert again.json() == r.json()
    other = api.post(API + "control/strategy/", data=json.dumps({"id": "iron_condor", "mode": "OFF"}),
                     content_type="application/json", **h)
    assert other.status_code == 409
    rows = api.get(API + "execution/").json()["data"]["decisions"]
    assert rows[0]["outcome"] == "STRATEGY_MODE" and rows[0]["actor"] == "UNKNOWN"


def test_live_request_stays_disabled_with_reasons(api):
    r = api.post(API + "control/execution-mode/", data=json.dumps({"mode": "LIVE"}), content_type="application/json",
                 HTTP_IDEMPOTENCY_KEY="m1")
    d = r.json()["data"]
    assert d["requested"] == "LIVE" and d["effective"] == "DISABLED" and d["problems"]


def test_flatten_requires_typed_confirmation(api):
    r = api.post(API + "control/flatten/", data=json.dumps({"confirm": "yes"}), content_type="application/json",
                 HTTP_IDEMPOTENCY_KEY="f1")
    assert r.status_code == 400 and r.json()["error"]["code"] == "CONFIRMATION_REQUIRED"


def test_pause_exits_requires_typed_confirmation(api):
    r = api.post(API + "control/pause-exits/", data=json.dumps({"on": True}), content_type="application/json",
                 HTTP_IDEMPOTENCY_KEY="p1")
    assert r.status_code == 400
