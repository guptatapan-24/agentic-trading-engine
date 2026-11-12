"""Operator-started NFO ingestion (System page buttons) and the status fields behind them."""
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from apps.audit.models import AuditEvent
from apps.market_data import ingestion_control as control
from apps.market_data.ingestion_status import ingestion_status, missing_sessions

IST = ZoneInfo("Asia/Kolkata")
EVENING = datetime(2026, 11, 12, 18, 0, tzinfo=IST)     # Thursday, inside the 16:30-08:30 window
MARKET_HOURS = datetime(2026, 11, 12, 11, 0, tzinfo=IST)


class State:
    def __init__(self, running=False, broken=False):
        self.running, self.broken = running, broken

    def is_running(self):
        if self.broken:
            raise ConnectionError("redis down")
        return self.running


def start(**kwargs):
    spawned = []
    kwargs.setdefault("now", EVENING)
    kwargs.setdefault("state", State())
    result = control.start_manual_run(spawn=lambda arguments: spawned.append(arguments) or 4321, **kwargs)
    return result, spawned


def test_catch_up_runs_the_nightly_logic_now():
    result, spawned = start()
    assert spawned == [["--catch-up"]] and result == {"started": True, "pid": 4321, "session": None, "mode": "catch_up",
                                                      "dry_run": False}


def test_a_specific_weekday_session_can_be_ingested():
    result, spawned = start(session="2026-11-09")
    assert spawned == [["--session", "2026-11-09"]] and result["session"] == "2026-11-09"


@pytest.mark.parametrize("session,code", [("2026-11-08", "WEEKEND_SESSION"), ("09-11-2026", "INVALID_SESSION"),
                                          ("2026-11-13", "FUTURE_SESSION")])
def test_bad_sessions_are_refused_before_anything_starts(session, code):
    with pytest.raises(control.ManualRunRefused) as info:
        start(session=session)
    assert info.value.code == code and info.value.status == 400


def test_market_hours_are_refused_but_a_dry_run_is_allowed():
    with pytest.raises(control.ManualRunRefused) as info:
        start(now=MARKET_HOURS)
    assert info.value.code == "OUTSIDE_WINDOW"
    result, spawned = start(now=MARKET_HOURS, dry_run=True)
    assert spawned == [["--catch-up", "--dry-run"]] and result["dry_run"]


def test_never_starts_while_another_run_is_active_or_the_state_is_unreadable():
    with pytest.raises(control.ManualRunRefused) as info:
        start(state=State(running=True))
    assert info.value.code == "RUN_ACTIVE"
    with pytest.raises(control.ManualRunRefused) as info:
        start(state=State(broken=True))
    assert info.value.code == "STATE_UNAVAILABLE" and info.value.status == 503


def test_missing_sessions_are_the_weekdays_behind():
    assert missing_sessions(date(2026, 11, 6), date(2026, 11, 11)) == ["2026-11-09", "2026-11-10", "2026-11-11"]
    assert missing_sessions(date(2026, 11, 6), date(2026, 11, 11), {date(2026, 11, 10)}) == ["2026-11-09", "2026-11-11"]
    assert missing_sessions(date(2026, 11, 11), date(2026, 11, 11)) == []


def test_status_lists_what_is_behind_and_the_manual_controls(settings):
    settings.REMOTE_FEATURE_DB_URL = "postgresql://u:p@h/db"
    latest = (date(2026, 11, 6), 329991, datetime(2026, 11, 6, 22, 4, tzinfo=IST), "2026-11-06.zip")
    status = ingestion_status(now=datetime(2026, 11, 12, 9, 15, tzinfo=IST), reader=lambda url, profile: (latest, []),
                              controls=lambda now: {"run_active": False, "window_open": False, "window": "16:30-08:30 IST"})
    assert status["state"] == "BEHIND"
    assert status["missing_sessions"] == ["2026-11-09", "2026-11-10", "2026-11-11"]
    assert status["manual"]["window_open"] is False


@pytest.mark.django_db
def test_endpoint_starts_a_run_once_and_audits_who_asked(client, monkeypatch):
    calls = []
    monkeypatch.setattr(control, "_spawn", lambda arguments: calls.append(arguments) or 99)
    monkeypatch.setattr(control, "window_open", lambda now: True)
    monkeypatch.setattr(control, "run_active", lambda state=None: False)
    body = json.dumps({"session": "2026-11-09"})
    reply = client.post("/api/v1/data-providers/nfo-ingestion/run/", body, content_type="application/json",
                        HTTP_IDEMPOTENCY_KEY="key-1")
    assert reply.status_code == 202 and reply.json()["data"]["session"] == "2026-11-09"
    assert calls == [["--session", "2026-11-09"]]
    assert AuditEvent.objects.filter(event_type="NFO_INGEST_MANUAL_STARTED").count() == 1
    again = client.post("/api/v1/data-providers/nfo-ingestion/run/", body, content_type="application/json",
                        HTTP_IDEMPOTENCY_KEY="key-1")
    assert again.status_code == 409 and calls == [["--session", "2026-11-09"]]


@pytest.mark.django_db
def test_endpoint_reports_a_refusal_as_an_error_with_its_reason(client, monkeypatch):
    monkeypatch.setattr(control, "window_open", lambda now: False)
    reply = client.post("/api/v1/data-providers/nfo-ingestion/run/", "{}", content_type="application/json",
                        HTTP_IDEMPOTENCY_KEY="key-2")
    assert reply.status_code == 409 and reply.json()["error"]["code"] == "OUTSIDE_WINDOW"
