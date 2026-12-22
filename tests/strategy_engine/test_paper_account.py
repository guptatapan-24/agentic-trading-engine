"""F1 (KITE_SIMULATOR_PLAN.md): the board engine treats a FinFlock paper account (FFP-...) as paper, keeps DU... for IBKR."""
import pytest

from apps.broker_gateway.models import BrokerGatewaySession
from apps.strategy_engine.broker_adapter import TerminalGateway
from apps.strategy_engine.store import DjangoStore


def session(broker, mode="paper"):
    return BrokerGatewaySession.objects.create(
        broker=broker, display_name=f"{broker} {mode}", username_hint="test", mode=mode, status="CONNECTED",
        commands_enabled=True, child_container_name=f"paper-account-{broker.lower()}-{mode}",
        internal_base_url="http://paper-account-test:8080/api/v1", encrypted_gateway_token="unused",
        encrypted_novnc_password="unused", last_gateway_state={"connected": True})


def status_for(broker, account, mode="paper"):
    store = DjangoStore()
    store.set_setting("gateway_session_id", str(session(broker, mode).pk))
    store.set_setting("account_id", account)
    return TerminalGateway(store).status()


@pytest.mark.django_db
@pytest.mark.parametrize("broker,account,mode,paper", [
    ("ZERODHA", "FFP-SIM001", "paper", True),
    ("ZERODHA", "AB1234", "live", False),
    ("IBKR", "DU1234567", "paper", True),
    ("IBKR", "U1234567", "live", False),
    ("IBKR", "FFP-SIM001", "paper", False),
])
def test_paper_account_by_broker(broker, account, mode, paper):
    st = status_for(broker, account, mode)
    assert st["connected"] and st["paper_account"] is paper


@pytest.mark.django_db
def test_board_engine_reaches_paper_on_a_finflock_paper_session(make_engine):
    store = DjangoStore()
    store.set_setting("gateway_session_id", str(session("ZERODHA").pk))
    store.set_setting("account_id", "FFP-SIM001")
    e = make_engine(TerminalGateway(store))
    e.store.set_setting("execution_mode", "PAPER")
    assert e.execution.mode() == ("PAPER", [])
