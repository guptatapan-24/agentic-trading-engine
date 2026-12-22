"""O3: operator alerts. Computed from the database only; no gateway call."""
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from apps.broker_gateway.crypto import encrypt_secret
from apps.broker_gateway.models import BrokerGatewaySession
from apps.market_streams.models import MarketDataSubscription
from apps.portfolios.models import PortfolioPosition
from apps.strategies.models import StrategyAttributedPosition
from tests.test_target_coordination import make_instrument, make_portfolio, make_strategy

pytestmark = pytest.mark.django_db

IST = ZoneInfo("Asia/Kolkata")
# Tuesday 22 Dec 2026: a trading day.
IN_SESSION = datetime(2026, 12, 22, 10, 0, tzinfo=IST)
AFTER_HOURS = datetime(2026, 12, 22, 20, 0, tzinfo=IST)


def _codes(now=IN_SESSION):
    from apps.core.operator_alerts import compute_alerts
    return {a["code"]: a for a in compute_alerts(now=now)}


def _session(status="CONNECTED", warnings=None):
    s = BrokerGatewaySession(
        broker="ZERODHA", display_name="Zerodha", username_hint="z", mode="paper", status=status,
        child_container_name="pending", encrypted_gateway_token=encrypt_secret("t"),
        encrypted_novnc_password=encrypt_secret("v"), commands_enabled=status == "CONNECTED",
        last_gateway_state={"connected": status == "CONNECTED", **({"warnings": warnings} if warnings else {})},
    )
    s.child_container_name = f"zerodha-{s.pk}"
    s.save()
    return s


def _book(session, *, enabled=True, state="LONG", attributed=0, position=0, name="Alerts"):
    portfolio = make_portfolio(name)
    portfolio.gateway_session = session
    portfolio.save(update_fields=["gateway_session"])
    instrument = make_instrument(name.upper())
    instance = make_strategy(portfolio, instrument, name.lower(), enabled=enabled, state=state)[0]
    if attributed:
        StrategyAttributedPosition.objects.create(
            strategy_instance=instance, instrument=instrument, portfolio=portfolio, quantity=Decimal(attributed))
    if position:
        PortfolioPosition.objects.create(portfolio=portfolio, instrument=instrument, quantity=Decimal(position))
    return portfolio, instance, instrument


def test_no_alerts_when_everything_is_fine():
    _book(_session("CONNECTED"))
    assert _codes() == {}


def test_login_required_with_an_enabled_strategy():
    _book(_session("WAITING_FOR_LOGIN"), enabled=True, state="FLAT")
    alert = _codes()["BROKER_LOGIN_REQUIRED"]
    assert alert["severity"] == "CRITICAL"
    assert "1 strategies" in alert["detail"] and "Log in to Zerodha" in alert["detail"]


def test_login_required_with_an_open_position_only():
    _book(_session("DISCONNECTED"), enabled=False, state="DISABLED", position=65)
    assert "1 open positions" in _codes()["BROKER_LOGIN_REQUIRED"]["detail"]


def test_login_not_required_when_nothing_is_running_or_held():
    _book(_session("WAITING_FOR_LOGIN"), enabled=False, state="DISABLED")
    assert "BROKER_LOGIN_REQUIRED" not in _codes()


def test_login_alert_ignores_deleted_and_ibkr_sessions():
    s = _session("WAITING_FOR_LOGIN")
    _book(s)
    BrokerGatewaySession.objects.filter(pk=s.pk).update(deleted_at=IN_SESSION)
    assert "BROKER_LOGIN_REQUIRED" not in _codes()
    BrokerGatewaySession.objects.filter(pk=s.pk).update(deleted_at=None, broker="IBKR")
    assert "BROKER_LOGIN_REQUIRED" not in _codes()


def _subscription(instrument, session, last_event, **kw):
    return MarketDataSubscription.objects.create(
        instrument=instrument, gateway_session=session, conid=1, timeframe="1m", state="ACTIVE", consumer_count=1,
        active_provider="KITE", primary_provider="KITE", last_primary_event_at=last_event, **kw)


def test_market_data_stalled_in_session(settings):
    settings.MARKET_DATA_STALL_SECONDS = 180
    s = _session("CONNECTED")
    _, _, instrument = _book(s)
    _subscription(instrument, s, IN_SESSION - timedelta(seconds=600))
    alert = _codes()["MARKET_DATA_STALLED"]
    assert alert["severity"] == "CRITICAL"


def test_market_data_fresh_is_not_stalled(settings):
    settings.MARKET_DATA_STALL_SECONDS = 180
    s = _session("CONNECTED")
    _, _, instrument = _book(s)
    _subscription(instrument, s, IN_SESSION - timedelta(seconds=30))
    assert "MARKET_DATA_STALLED" not in _codes()


def test_market_data_stall_not_shown_outside_the_session(settings):
    settings.MARKET_DATA_STALL_SECONDS = 180
    s = _session("CONNECTED")
    _, _, instrument = _book(s)
    _subscription(instrument, s, AFTER_HOURS - timedelta(hours=4))
    assert "MARKET_DATA_STALLED" not in _codes(AFTER_HOURS)
    # Before 09:20 the first bars are not due yet.
    assert "MARKET_DATA_STALLED" not in _codes(datetime(2026, 12, 22, 9, 10, tzinfo=IST))


def test_market_data_stall_not_shown_on_a_holiday(settings):
    settings.MARKET_DATA_STALL_SECONDS = 180
    settings.NSE_TRADING_HOLIDAYS = ["2026-12-25"]
    s = _session("CONNECTED")
    _, _, instrument = _book(s)
    holiday = datetime(2026, 12, 25, 10, 0, tzinfo=IST)
    _subscription(instrument, s, holiday - timedelta(hours=20))
    assert "MARKET_DATA_STALLED" not in _codes(holiday)


def test_market_data_stall_needs_every_subscription_to_be_old(settings):
    """One quiet strike must not raise the alarm; the whole feed being silent does."""
    settings.MARKET_DATA_STALL_SECONDS = 180
    s = _session("CONNECTED")
    _, _, instrument = _book(s)
    quiet = make_instrument("QUIET")
    _subscription(instrument, s, IN_SESSION - timedelta(seconds=20))
    _subscription(quiet, s, IN_SESSION - timedelta(seconds=900))
    assert "MARKET_DATA_STALLED" not in _codes()


def test_market_data_stall_ignores_subscriptions_without_consumers_or_other_providers(settings):
    settings.MARKET_DATA_STALL_SECONDS = 180
    s = _session("CONNECTED")
    _, _, instrument = _book(s)
    _subscription(instrument, s, IN_SESSION - timedelta(hours=2)).__class__.objects.update(consumer_count=0)
    assert "MARKET_DATA_STALLED" not in _codes()


@pytest.mark.parametrize("state", ["ERROR", "BLOCKED", "PAUSED"])
def test_held_strategy_not_managed(state):
    _book(_session("CONNECTED"), enabled=False, state=state, attributed=50)
    alert = _codes()["HELD_STRATEGY_NOT_MANAGED"]
    assert alert["severity"] == "CRITICAL" and "1" in alert["detail"]


def test_a_flat_or_healthy_instance_is_not_a_held_strategy_alert():
    _book(_session("CONNECTED"), enabled=False, state="ERROR", attributed=0)
    _book(_session("CONNECTED"), state="LONG", attributed=50, name="Healthy")
    assert "HELD_STRATEGY_NOT_MANAGED" not in _codes()


def _engine_position(status="OPEN"):
    from apps.strategy_engine.models import EnginePosition
    EnginePosition.objects.create(position_id="P1", strategy="iron_butterfly", opened_at=IN_SESSION, status=status,
                                  legs=[], exit_plan={})


def _engine_disconnected_alert(active=True):
    from apps.strategy_engine.models import EngineAlert
    EngineAlert.objects.create(key="engine:disconnected", level="RED", message="x", active=active,
                               first_at=IN_SESSION, last_at=IN_SESSION)


def test_board_engine_disconnected_with_positions():
    _engine_position("OPEN")
    _engine_disconnected_alert()
    alert = _codes()["BOARD_ENGINE_DISCONNECTED_WITH_POSITIONS"]
    assert alert["severity"] == "CRITICAL"


def test_board_engine_disconnected_without_positions_or_after_reconnect():
    _engine_disconnected_alert()
    assert "BOARD_ENGINE_DISCONNECTED_WITH_POSITIONS" not in _codes()
    _engine_position("OPEN")
    from apps.strategy_engine.models import EngineAlert
    EngineAlert.objects.update(active=False)
    assert "BOARD_ENGINE_DISCONNECTED_WITH_POSITIONS" not in _codes()


def test_broker_holidays_out_of_date_is_a_warning():
    _book(_session("CONNECTED", warnings=[{"code": "BROKER_HOLIDAYS_OUT_OF_DATE", "message": "differs"}]))
    alert = _codes()["BROKER_HOLIDAYS_OUT_OF_DATE"]
    assert alert["severity"] == "WARNING"
    assert "Recreate this broker session" in alert["detail"]


def test_endpoint_envelope_and_no_gateway_call(client, monkeypatch):
    """The endpoint reads the database only: any gateway/HTTP access fails the test."""
    import requests

    from apps.broker_gateway import client as gateway_client

    def boom(*args, **kwargs):
        raise AssertionError("operator-alerts must not call the gateway")

    monkeypatch.setattr(gateway_client.GatewayClient, "for_portfolio", boom)
    monkeypatch.setattr(gateway_client.GatewayClient, "__init__", boom)
    monkeypatch.setattr(requests.sessions.Session, "request", boom)
    _book(_session("WAITING_FOR_LOGIN"))
    result = client.get("/api/v1/system/operator-alerts/")
    body = result.json()
    assert result.status_code == 200 and body["ok"] is True
    assert [a["code"] for a in body["data"]] == ["BROKER_LOGIN_REQUIRED"]
    assert set(body["data"][0]) == {"code", "severity", "title", "detail", "since", "links"}
    assert body["meta"]["count"] == 1


def test_endpoint_requires_login_and_is_get_only(client, settings):
    assert client.post("/api/v1/system/operator-alerts/").status_code == 405
    settings.API_LOGIN_REQUIRED = True
    assert client.get("/api/v1/system/operator-alerts/").status_code == 401


def _refused(instance, *, retryable=True, reason="Execution readiness preflight failed: MARKET_DATA_STALE"):
    from apps.strategies.models import StrategyAction
    type(instance).objects.filter(pk=instance.pk).update(enabled=False, state="BLOCKED", block_reason=reason)
    StrategyAction.objects.create(strategy_instance=instance, action="enable", idempotency_key=f"k-{instance.pk}",
                                  request_hash="h", status="FAILED", retryable=retryable, last_error=reason,
                                  completed_at=IN_SESSION)


def test_a_strategy_refused_at_enable_for_a_reason_that_can_clear_raises_an_alert():
    """F5 (KITE_SIMULATOR_PLAN.md): nothing retries a refused enable, so a person must enable it again."""
    _, instance, _ = _book(_session("CONNECTED"), enabled=True, state="ACTIVATING")
    _refused(instance)
    alert = _codes(AFTER_HOURS)["STRATEGY_ENABLE_REFUSED"]
    assert alert["severity"] == "WARNING"
    assert instance.name in alert["detail"] and "MARKET_DATA_STALE" in alert["detail"]


def test_no_enable_refused_alert_for_a_permanent_refusal_or_once_running():
    s = _session("CONNECTED")
    _, permanent, _ = _book(s, name="Permanent")
    _refused(permanent, retryable=False, reason="Instrument does not have a qualified broker contract")
    _, recovered, _ = _book(s, name="Recovered")
    _refused(recovered)
    type(recovered).objects.filter(pk=recovered.pk).update(enabled=True, state="FLAT", block_reason="")
    assert "STRATEGY_ENABLE_REFUSED" not in _codes()
