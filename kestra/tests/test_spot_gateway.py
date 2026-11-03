"""Spot adapter guardrails. No network: the relay is a fake HTTP session and time is injected."""
import sys
import threading
import time as real_time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import spot_gateway as sg  # noqa: E402

IST = sg.IST
SESSION = date(2026, 11, 2)
NIGHT = datetime(2026, 11, 3, 22, 0, tzinfo=IST)
STRATEGY_HOURS = datetime(2026, 11, 3, 11, 0, tzinfo=IST)
TOKEN = "TOP-SECRET-TOKEN-VALUE"


def reply_body(underlying="NIFTY", session=SESSION, n=375, **override):
    conid, symbol = sg.INDEXES[underlying]
    start = datetime(session.year, session.month, session.day, 9, 15, tzinfo=IST).astimezone(timezone.utc)
    bars = [{"observed_at": (start + timedelta(minutes=i)).isoformat(), "open": "100", "high": "102", "low": "99", "close": "101", "volume": "0"}
            for i in range(n)]
    data = {"underlying": underlying, "session_date": session.isoformat(), "conid": conid, "symbol": symbol, "bar_count": n, "bars": bars}
    data.update(override)
    return {"ok": True, "data": data, "error": None, "meta": {}}


def error_body(code, message="nope"):
    return {"ok": False, "data": None, "error": {"code": code, "message": message, "details": {}}, "meta": {}}


class Reply:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class FakeHttp:
    """`script` maps underlying -> list of replies (consumed in order) or a callable(body) -> Reply."""

    def __init__(self, script=None, default=None):
        self.script, self.default, self.calls, self.active, self.peak = script or {}, default, [], 0, 0
        self._guard = threading.Lock()

    def post(self, url, json=None, headers=None, timeout=None):
        with self._guard:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            real_time.sleep(0.005)
            self.calls.append({"url": url, "body": json, "headers": headers, "timeout": timeout})
            queue = self.script.get(json["underlying"])
            if callable(queue):
                return queue(json)
            if queue:
                return queue.pop(0)
            return self.default(json) if self.default else Reply(200, reply_body(json["underlying"], date.fromisoformat(json["session_date"])))
        finally:
            with self._guard:
                self.active -= 1


class Clock:
    def __init__(self, now=NIGHT):
        self.now = now

    def __call__(self):
        return self.now


def make(http=None, clock=None, sleeps=None, logs=None, **kw):
    sleeps = [] if sleeps is None else sleeps
    logs = [] if logs is None else logs
    defaults = dict(url="https://backend.example/relay/", token=TOKEN, run_id="run-test-0001", spacing=7.0, retry_wait=60.0, min_bars=300,
                    clock=clock or Clock(), sleep=sleeps.append, http=http or FakeHttp(), log=logs.append)
    defaults.update(kw)
    return sg.GatewaySpotClient(**defaults), sleeps, logs


# ---- validation: fail closed ----------------------------------------------------------------

def check(body, underlying="NIFTY", session=SESSION, min_bars=300):
    return sg.validate_bars(underlying, session, body["data"], min_bars)


def test_good_reply_parses():
    bars = check(reply_body())
    assert len(bars) == 375 and bars[0]["observed_at"].astimezone(IST).strftime("%H:%M") == "09:15"


@pytest.mark.parametrize("override,what", [
    ({"conid": 56994300}, "different contract"), ({"symbol": "BANKNIFTY"}, "different contract"),
    ({"underlying": "BANKNIFTY"}, "different contract"), ({"session_date": "2026-10-30"}, "different session date"),
    ({"bars": []}, "no bars"),
])
def test_wrong_or_empty_replies_are_refused(override, what):
    with pytest.raises(sg.SpotDataInvalid, match=what):
        check(reply_body(**override))


def test_a_bar_on_another_date_is_refused():
    body = reply_body()
    body["data"]["bars"][10]["observed_at"] = datetime(2026, 11, 1, 9, 30, tzinfo=IST).isoformat()
    with pytest.raises(sg.SpotDataInvalid, match="outside session date"):
        check(body)


def test_too_few_bars_is_refused():
    with pytest.raises(sg.SpotDataInvalid, match="only 120 bars"):
        check(reply_body(n=120))


@pytest.mark.parametrize("patch", [{"open": "0"}, {"low": "105"}, {"close": "abc"}, {"high": "-1"}])
def test_bad_prices_are_refused(patch):
    body = reply_body()
    body["data"]["bars"][5].update(patch)
    with pytest.raises(sg.SpotDataInvalid):
        check(body)


def test_timestamp_without_zone_is_refused():
    body = reply_body()
    body["data"]["bars"][0]["observed_at"] = "2026-11-02T09:15:00"
    with pytest.raises(sg.SpotDataInvalid, match="no time zone"):
        check(body)


def test_frame_matches_what_the_pipelines_own_client_returns():
    frame = sg.to_frame("NIFTY", check(reply_body()))
    assert list(frame.columns) == ["observed_at", "underlying", "open", "high", "low", "close", "volume", "ibkr_con_id"]
    assert str(frame.observed_at.dt.tz) == "Asia/Kolkata" and frame.observed_at.iloc[0].strftime("%H:%M:%S") == "09:15:00"
    assert frame.observed_at.is_unique and set(frame.ibkr_con_id) == {51497778} and frame.open.dtype == float


# ---- guardrails ----------------------------------------------------------------------------------

def test_never_sends_during_strategy_hours():
    http = FakeHttp()
    client, _, _ = make(http=http, clock=Clock(STRATEGY_HOURS))
    with pytest.raises(sg.OutsideWindow):
        client.historical_index("NIFTY", SESSION)
    with pytest.raises(sg.OutsideWindow):
        client.connect_ready("h", 1, 1, 1)
    assert http.calls == []


@pytest.mark.parametrize("hour,minute,allowed", [(16, 29, False), (16, 30, True), (23, 59, True), (0, 5, True), (8, 29, True), (8, 30, False)])
def test_window_edges(hour, minute, allowed):
    assert sg.in_window(datetime(2026, 11, 3, hour, minute, tzinfo=IST)) is allowed


def test_window_is_checked_before_every_request_not_only_once():
    clock = Clock()
    http = FakeHttp()
    client, _, _ = make(http=http, clock=clock)
    client.historical_index("NIFTY", SESSION)
    clock.now = STRATEGY_HOURS   # the night overran into the morning
    with pytest.raises(sg.OutsideWindow):
        client.historical_index("BANKNIFTY", SESSION)
    assert len(http.calls) == 1


def test_five_threads_are_served_strictly_one_at_a_time_and_spaced():
    http = FakeHttp()
    client, sleeps, _ = make(http=http)
    threads = [threading.Thread(target=client.historical_index, args=(name, SESSION)) for name in sg.INDEXES]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert http.peak == 1 and len(http.calls) == 5
    assert len(sleeps) == 4 and all(6.0 < s <= 7.0 for s in sleeps)    # spacing between requests, none before the first
    assert {c["body"]["underlying"] for c in http.calls} == set(sg.INDEXES)


def test_prefetch_goes_nifty_first_and_caches_so_the_pipeline_never_asks_twice():
    http = FakeHttp()
    client, _, _ = make(http=http)
    client.prefetch(SESSION)
    assert [c["body"]["underlying"] for c in http.calls] == list(sg.CANARY_FIRST) and client.requests_sent == 5
    for name in sg.INDEXES:
        assert len(client.historical_index(name, SESSION)) == 375
    assert len(http.calls) == 5


def test_canary_failure_stops_everything_after_the_first_request():
    http = FakeHttp({"NIFTY": [Reply(502, error_body("WRONG_CONTRACT"))]})
    client, _, _ = make(http=http)
    with pytest.raises(sg.SpotDataInvalid):
        client.prefetch(SESSION)
    assert len(http.calls) == 1


def test_one_retry_after_60_seconds_then_success():
    http = FakeHttp({"NIFTY": [Reply(504, error_body("GATEWAY_TIMEOUT")), Reply(200, reply_body())]})
    client, sleeps, logs = make(http=http)
    assert len(client.historical_index("NIFTY", SESSION)) == 375
    assert 60.0 in sleeps and [c["body"]["attempt"] for c in http.calls] == [1, 2]
    assert any("retrying once in 60s" in line for line in logs)


def test_second_failure_stops_and_nothing_more_is_sent():
    http = FakeHttp({"NIFTY": [Reply(503, error_body("GATEWAY_UNAVAILABLE")), Reply(503, error_body("GATEWAY_UNAVAILABLE"))]})
    client, _, _ = make(http=http)
    with pytest.raises(sg.SpotUnavailable):
        client.historical_index("NIFTY", SESSION)
    before = len(http.calls)
    assert before == 2
    with pytest.raises(sg.SpotUnavailable):
        client.historical_index("BANKNIFTY", SESSION)
    assert len(http.calls) == before   # halted: no request after the failure


@pytest.mark.parametrize("status,code", [(429, "DAILY_LIMIT"), (401, "UNAUTHORIZED"), (503, "NFO_SPOT_DISABLED"),
                                         (400, "INVALID_REQUEST"), (503, "GATEWAY_MODE_MISMATCH")])
def test_non_retryable_errors_are_not_retried(status, code):
    http = FakeHttp({"NIFTY": [Reply(status, error_body(code)), Reply(200, reply_body())]})
    client, sleeps, _ = make(http=http)
    with pytest.raises(sg.SpotUnavailable):
        client.historical_index("NIFTY", SESSION)
    assert len(http.calls) == 1 and 60.0 not in sleeps


def test_relay_reporting_outside_window_is_never_retried():
    http = FakeHttp({"NIFTY": [Reply(403, error_body("OUTSIDE_WINDOW"))]})
    client, sleeps, _ = make(http=http)
    with pytest.raises(sg.OutsideWindow):
        client.historical_index("NIFTY", SESSION)
    assert len(http.calls) == 1 and 60.0 not in sleeps


def test_network_error_is_retried_once():
    import requests

    state = {"n": 0}

    def flaky(body):
        state["n"] += 1
        if state["n"] == 1:
            raise requests.ConnectionError("boom")
        return Reply(200, reply_body())

    client, sleeps, _ = make(http=FakeHttp(default=flaky))
    assert len(client.historical_index("NIFTY", SESSION)) == 375 and 60.0 in sleeps


def test_each_request_has_its_own_timeout():
    http = FakeHttp()
    client, _, _ = make(http=http, request_timeout=33.0)
    client.historical_index("NIFTY", SESSION)
    assert http.calls[0]["timeout"] == (10, 33.0)


def test_request_body_names_only_index_date_run_and_attempt():
    http = FakeHttp()
    client, _, _ = make(http=http)
    client.historical_index("FINNIFTY", SESSION)
    assert http.calls[0]["body"] == {"underlying": "FINNIFTY", "session_date": "2026-11-02", "run_id": "run-test-0001", "attempt": 1}


# ---- secrets -----------------------------------------------------------------------------------------

def test_token_is_only_in_the_authorization_header_never_in_logs_or_errors():
    http = FakeHttp({"NIFTY": [Reply(503, error_body("GATEWAY_UNAVAILABLE", f"bad Bearer {TOKEN}")), Reply(503, error_body("GATEWAY_UNAVAILABLE"))]})
    client, _, logs = make(http=http)
    with pytest.raises(sg.SpotUnavailable) as info:
        client.historical_index("NIFTY", SESSION)
    assert http.calls[0]["headers"] == {"Authorization": f"Bearer {TOKEN}"}
    assert TOKEN not in str(info.value) and TOKEN not in repr(info.value) and not any(TOKEN in line for line in logs)
    assert any("[REDACTED]" in line for line in logs)   # the echoed token in the first reply was scrubbed in the retry log


def test_missing_configuration_fails_immediately():
    with pytest.raises(sg.SpotUnavailable):
        sg.GatewaySpotClient(url="", token="x", run_id="r")
    with pytest.raises(sg.SpotUnavailable):
        sg.GatewaySpotClient(url="u", token="", run_id="r")


def test_adapter_has_no_order_or_subscription_methods():
    client, _, _ = make()
    assert sg.audit_gateway_adapter(client) == 1
    client.placeOrder = lambda: None
    with pytest.raises(sg.SpotError):
        sg.audit_gateway_adapter(client)


def test_resolve_index_matches_the_pipelines_pinned_identities():
    client, _, _ = make()
    assert client.resolve_index("FINNIFTY")["con_id"] == 468436436 and client.resolve_index("NIFTY")["symbol"] == "NIFTY50"
