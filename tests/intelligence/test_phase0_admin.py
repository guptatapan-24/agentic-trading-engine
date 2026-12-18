"""Intelligence v2, phase 0: admin sign-in, logged chat calls without text, read-only audit."""
import json
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from apps.intelligence.knowledge.quality import audit_episodes
from apps.intelligence.llm import ChatResult, LlmError, LlmTimeout, LlmUsage
from apps.intelligence.llm.runner import run_chat, run_chat_stream
from apps.intelligence.models import LlmRunLog, TradeEpisode, TradeEpisodeLeg

pytestmark = pytest.mark.django_db
BASE = "/api/v1/intelligence/admin/"
SECRET_TEXT = "my private question"
MESSAGES = [{"role": "user", "content": SECRET_TEXT}]


@pytest.fixture(autouse=True)
def _admin(settings):
    settings.INTELLIGENCE_ADMIN_USERNAME, settings.INTELLIGENCE_ADMIN_PASSWORD = "admin", "a-real-password"
    cache.clear()
    yield
    cache.clear()


def _sign_in(client, password="a-real-password", username="admin"):
    return client.post(BASE + "sign-in/", json.dumps({"username": username, "password": password}),
                       content_type="application/json")


# ---- sign-in ---------------------------------------------------------------------------------------------------------
def test_monitor_needs_the_admin_sign_in_and_sign_out_ends_it(client):
    refused = client.get(BASE + "monitor/")
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "ADMIN_SIGN_IN_REQUIRED"
    assert _sign_in(client).json()["data"]["signed_in"] is True
    body = client.get(BASE + "monitor/").json()["data"]
    assert {"ai", "operations", "trade_data", "stored_rows"} <= set(body)
    assert client.post(BASE + "sign-out/").json()["data"]["signed_in"] is False
    assert client.get(BASE + "monitor/").status_code == 403


@pytest.mark.parametrize("username,password", [("admin", "wrong"), ("root", "a-real-password"), ("", ""), (None, None)])
def test_wrong_credentials_are_refused(client, username, password):
    assert _sign_in(client, password, username).status_code == 403
    assert client.get(BASE + "monitor/").status_code == 403


def test_attempts_are_limited(client):
    assert [_sign_in(client, "wrong").status_code for _ in range(6)] == [403] * 5 + [429]
    assert _sign_in(client).status_code == 429


def test_default_password_works_only_in_debug(client, settings):
    settings.INTELLIGENCE_ADMIN_PASSWORD, settings.DEBUG = "admin123", False
    assert client.get(BASE + "status/").json()["data"]["available"] is False
    assert _sign_in(client, "admin123").status_code == 503
    settings.DEBUG = True
    assert _sign_in(client, "admin123").status_code == 200


def test_session_expires_and_a_password_change_signs_out(client, settings, monkeypatch):
    _sign_in(client)
    import apps.intelligence.views_admin as views_admin

    real = views_admin.time.time
    with monkeypatch.context() as patch:
        patch.setattr(views_admin.time, "time", lambda: real() + 8 * 3600 + 5)
        assert client.get(BASE + "status/").json()["data"]["signed_in"] is False
    assert client.get(BASE + "status/").json()["data"]["signed_in"] is True
    settings.INTELLIGENCE_ADMIN_PASSWORD = "another-password"
    assert client.get(BASE + "monitor/").status_code == 403


def test_sign_in_is_csrf_protected_and_creates_no_user(client, django_user_model):
    assert _sign_in(Client(enforce_csrf_checks=True)).status_code == 403
    _sign_in(client)
    assert django_user_model.objects.count() == 0 and "_auth_user_id" not in client.session


def test_admin_sign_in_does_not_replace_the_terminal_login(client, settings):
    settings.API_LOGIN_REQUIRED = True
    assert _sign_in(client).status_code == 401
    assert client.get(BASE + "monitor/").status_code == 401


# ---- chat calls ------------------------------------------------------------------------------------------------------
class _Chat:
    provider = "fake"

    def __init__(self, error=None, events=()):
        self.error, self.events, self.calls = error, events, 0

    def chat(self, messages, model, tools=None):
        self.calls += 1
        if self.error:
            raise self.error
        return ChatResult(content="a private answer", usage=LlmUsage(100, 20, 5), cost_usd=Decimal("0.0042"))

    def stream(self, messages, model, tools=None):
        self.calls += 1
        yield from self.events
        if self.error:
            raise self.error


def _assert_no_text():
    for row in LlmRunLog.objects.values():
        stored = json.dumps(row, default=str)
        assert SECRET_TEXT not in stored and "a private answer" not in stored


def test_chat_is_logged_with_cost_but_without_text():
    result, row = run_chat(client=_Chat(), scope="CHAT", messages=MESSAGES, model="m")
    assert result.content == "a private answer"
    assert (row.status, row.cost_usd, row.input_tokens, row.thinking_tokens) == ("OK", Decimal("0.0042"), 100, 5)
    _assert_no_text()


@pytest.mark.parametrize("exc,status", [(LlmTimeout(SECRET_TEXT), "TIMEOUT"), (LlmError(SECRET_TEXT), "ERROR"),
                                        (RuntimeError(SECRET_TEXT), "ERROR")])
def test_chat_failure_never_raises_or_stores_the_message(exc, status):
    result, row = run_chat(client=_Chat(exc), scope="CHAT", messages=MESSAGES, model="m")
    assert result is None and row.status == status
    _assert_no_text()


def test_chat_respects_the_daily_budget(settings):
    settings.INTELLIGENCE_DAILY_BUDGET_USD = "0.001"
    client = _Chat()
    run_chat(client=client, scope="CHAT", messages=MESSAGES, model="m")
    result, row = run_chat(client=client, scope="CHAT", messages=MESSAGES, model="m")
    assert result is None and row.status == "BUDGET" and client.calls == 1
    events = list(run_chat_stream(client=client, scope="CHAT", messages=MESSAGES, model="m"))
    assert [e["type"] for e in events] == ["error"] and client.calls == 1


TEXT, DONE = {"type": "text", "text": "a private answer"}, {"type": "done", "usage": LlmUsage(10, 2, 0)}


def test_stream_is_logged_once_on_success_failure_and_early_stop():
    def stream(client):
        return run_chat_stream(client=client, scope="CHAT", messages=MESSAGES, model="m")

    assert [e["type"] for e in stream(_Chat(events=[TEXT, DONE]))] == ["text", "done"]
    assert [e["type"] for e in stream(_Chat(LlmTimeout("x"), [TEXT]))] == ["text", "error"]
    abandoned = stream(_Chat(events=[TEXT, DONE]))
    next(abandoned)
    abandoned.close()
    rows = list(LlmRunLog.objects.order_by("pk").values_list("status", "validation_errors"))
    assert rows == [("OK", []), ("TIMEOUT", ["TIMEOUT"]), ("ERROR", ["STOPPED_EARLY"])]
    _assert_no_text()


# ---- audit -----------------------------------------------------------------------------------------------------------
def _episode(key, **extra):
    now = timezone.now()
    values = dict(strategy_key="IRON_CONDOR", instance_id=1, instance_name="SECRET-NAME", instrument_symbol="NIFTY",
                  asset_family="OPTION", execution_mode="PAPER", currency="INR", direction="NET_CREDIT", status="CLOSED",
                  opened_at=now - timedelta(days=2), closed_at=now, gross_pnl=100, commissions=10, net_pnl=90,
                  first_fill_execution_id=key, idempotency_key=key)
    return TradeEpisode.objects.create(**{**values, **extra})


def _leg(episode, entry=65, exit_=65, expiration=None):
    return TradeEpisodeLeg.objects.create(episode=episode, instrument_id=1, symbol="L", entry_side="SELL",
                                          entry_quantity=entry, exit_quantity=exit_, expiration=expiration)


def test_audit_finds_each_kind_of_problem():
    good = _episode("good")
    _leg(good)
    broken = _episode("broken", net_pnl=500, commissions=0, closed_at=None)
    _leg(broken, exit_=0)
    stuck = _episode("stuck", status="OPEN", closed_at=None)
    _leg(stuck, exit_=0, expiration=date(2026, 1, 1))
    twin = _episode("twin", first_fill_execution_id="good")
    report = audit_episodes(date(2026, 12, 17))
    found = {p["code"]: p["episode_ids"] for p in report["problems"]}
    assert report["checked"] == 4 and report["with_serious_problem"] == 4
    assert found["NET_MISMATCH"] == found["NO_CLOSE_TIME"] == found["ZERO_CHARGES"] == found["LEGS_NOT_FLAT"] == [broken.pk]
    assert found["PAST_EXPIRY_STILL_OPEN"] == [stuck.pk]
    assert found["DUPLICATE_FIRST_FILL"] == [good.pk, twin.pk] and found["NO_LEGS"] == [twin.pk]


def test_a_real_engine_trade_passes_the_serious_checks():
    """The checks must agree with how the engine itself builds a trade."""
    from apps.intelligence.services.episodes import build_or_update_episodes
    from tests.intelligence import helpers as h

    pf, instrument = h.portfolio(), h.aapl()
    instance = h.stock_strategy(pf, instrument)
    h.fill(pf, instrument, "BUY", 50, "200.05", "b", instance=instance, when=h.at(3))
    h.fill(pf, instrument, "SELL", 50, "210", "s", instance=instance, when=h.at(1))
    build_or_update_episodes(instance.pk)
    report = audit_episodes(date.today())
    assert report["checked"] == 1 and report["with_serious_problem"] == 0, report


def test_audit_command_changes_nothing_and_prints_no_private_text():
    _leg(_episode("one"))
    run_chat(client=_Chat(), scope="CHAT", messages=MESSAGES, model="m")
    before = list(TradeEpisode.objects.values()), list(LlmRunLog.objects.values())
    out = StringIO()
    call_command("audit_intelligence", stdout=out)
    report = json.loads(out.getvalue())
    assert report["ai_usage"]["by_model"][0]["cost_usd"] == "0.004200" and report["ai_usage"]["by_day"][0]["requests"] == 1
    assert "SECRET-NAME" not in out.getvalue() and SECRET_TEXT not in out.getvalue()
    assert before == (list(TradeEpisode.objects.values()), list(LlmRunLog.objects.values()))
