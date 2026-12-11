import pytest
from decimal import Decimal
from apps.accounts.models import BrokerAccount
from apps.broker_gateway.models import BrokerGatewaySession, BrokerSyncCursor
from apps.broker_gateway.models import BrokerPositionSnapshot
from apps.broker_gateway.sync import sync_events, sync_positions
from apps.execution.models import Fill
from apps.instruments.models import Instrument
from apps.oms.models import Order
from apps.portfolios.models import PortfolioPosition, TradingPortfolio

pytestmark=pytest.mark.django_db

class FakeGateway:
    def __init__(self, events): self._events=events; self.acked=0; self.requested_after=[]
    def events(self, after=0):
        self.requested_after.append(after)
        # Mirrors the Gateway endpoint: an `after` beyond its latest id means
        # its sequence restarted, so it pages from the beginning.
        latest=max((event["id"] for event in self._events),default=0)
        if after>latest and latest>0:after=0
        return [event for event in self._events if event["id"]>after]
    def ack_events(self, sequence): self.acked=sequence

def event(sequence, kind, rows): return {"id":sequence,"event_type":f"snapshot.{kind}","payload":{"value":rows}}

def position_event(sequence, account, rows, *, complete=True, snapshot_id=None):
    return {"id":sequence,"event_type":"snapshot.positions","payload":{"value":rows,"account":account,
        "complete":complete,"snapshot_id":snapshot_id or f"snapshot-{sequence}-{account}"}}

def test_gateway_snapshots_create_broker_truth_projections_and_ledgers():
    contract={"account":"DU123","conid":265598,"symbol":"AAPL","local_symbol":"AAPL","asset_class":"STK","exchange":"SMART","primary_exchange":"NASDAQ","currency":"USD"}
    events=[
        event(1,"accounts",[{"account_id":"DU123"}]),
        event(2,"account_summary",[
            {"account":"DU123","tag":"NetLiquidation","value":"125000","currency":"USD"},
            {"account":"DU123","tag":"AvailableFunds","value":"40000","currency":"USD"},
            {"account":"DU123","tag":"BuyingPower","value":"160000","currency":"USD"},
        ]),
        event(3,"open_orders",[{**contract,"internal_id":"","broker_order_id":"77","permanent_id":"9001","side":"BUY","quantity":"5","order_type":"LMT","limit_price":"100","stop_price":None,"time_in_force":"DAY","status":"Submitted","filled_quantity":"0","average_fill_price":"0"}]),
        event(4,"executions",[{**contract,"execution_id":"E-1","broker_order_id":"77","permanent_id":"9001","side":"BOT","quantity":"5","price":"99.50","commission":"1.25","executed_at":"2026-07-11T09:00:00+00:00"}]),
        event(5,"positions",[{**contract,"quantity":"5","average_cost":"99.75","market_price":"101.00"}]),
    ]
    session=BrokerGatewaySession.objects.create(
        display_name="IBKR",
        username_hint="test",
        mode="paper",
        status=BrokerGatewaySession.Status.CONNECTED,
        child_container_name="broker-sync-test",
        encrypted_gateway_token="test",
        encrypted_novnc_password="test",
        commands_enabled=True,
        last_gateway_state={"connected":True,"reconciled":True,"mode":"paper"},
    )
    gateway=FakeGateway(events)
    gateway.gateway_session=session
    assert sync_events(gateway)==5 and gateway.acked==5
    account=BrokerAccount.objects.get(account_id="DU123")
    assert account.net_liquidation==125000 and account.available_cash==40000
    assert TradingPortfolio.objects.get(account=account).name=="IBKR · DU123"
    assert PortfolioPosition.objects.get(portfolio__account=account).quantity==5
    assert Order.objects.get(broker_permanent_id="9001").status=="FILLED"
    assert Fill.objects.get(execution_id=f"{session.pk}:E-1").commission==pytest.approx(1.25)
    assert BrokerSyncCursor.objects.get().last_sequence==5
    assert sync_events(gateway)==0 and Fill.objects.count()==1


def test_gateway_generation_change_replays_a_restarted_event_sequence():
    session=BrokerGatewaySession.objects.create(
        display_name="Static paper",
        username_hint="test",
        mode="paper",
        status=BrokerGatewaySession.Status.CONNECTED,
        child_container_name="paper-ibkr-gateway",
        encrypted_gateway_token="test",
        encrypted_novnc_password="test",
        commands_enabled=True,
    )
    first=FakeGateway([event(9,"accounts",[{"account_id":"DU-A"}])])
    second=FakeGateway([event(1,"accounts",[{"account_id":"DU-B"}])])

    assert sync_events(first,session,connection_generation="generation-a")==1
    assert sync_events(second,session,connection_generation="generation-b")==1

    cursor=BrokerSyncCursor.objects.get(session=session)
    assert first.requested_after==[0] and second.requested_after==[9]
    assert cursor.connection_generation=="generation-b"
    assert cursor.last_sequence==1 and second.acked==1
    assert BrokerAccount.objects.filter(account_id="DU-B").exists()


def test_gateway_reconnect_on_the_same_event_log_does_not_replay_history():
    session=BrokerGatewaySession.objects.create(
        display_name="Reconnect",username_hint="test",mode="paper",
        status=BrokerGatewaySession.Status.CONNECTED,child_container_name="reconnect-gateway",
        encrypted_gateway_token="test",encrypted_novnc_password="test",commands_enabled=True,
    )
    gateway=FakeGateway([event(1,"accounts",[{"account_id":"DU-R"}]),event(2,"accounts",[{"account_id":"DU-R"}])])
    assert sync_events(gateway,session,connection_generation="generation-a")==2
    gateway._events.append(event(3,"accounts",[{"account_id":"DU-R"}]))

    assert sync_events(gateway,session,connection_generation="generation-b")==1

    cursor=BrokerSyncCursor.objects.get(session=session)
    assert gateway.requested_after==[0,2]
    assert cursor.connection_generation=="generation-b" and cursor.last_sequence==3


def test_replayed_disconnect_does_not_fail_a_subscription_requested_after_it(monkeypatch):
    from datetime import timedelta
    from django.utils import timezone
    from apps.broker_gateway.sync import process_snapshot
    from apps.market_streams.models import MarketDataSubscription
    from apps.instruments.models import BrokerContract
    import apps.market_data.fallback as fallback

    session=BrokerGatewaySession.objects.create(
        display_name="Stale",username_hint="test",mode="paper",
        status=BrokerGatewaySession.Status.CONNECTED,child_container_name="stale-gateway",
        encrypted_gateway_token="test",encrypted_novnc_password="test",commands_enabled=True,
    )
    instrument=Instrument.objects.create(symbol="NIFTY50",asset_class="IND",exchange="NSE",currency="INR")
    BrokerContract.objects.create(instrument=instrument,conid=51497778,local_symbol="NIFTY50")
    now=timezone.now()
    fresh=MarketDataSubscription.objects.create(gateway_session=session,instrument=instrument,timeframe="5m",
        conid=51497778,consumer_count=1,active_provider="IBKR",state="SUBSCRIBING",requested_at=now)
    failed=[]
    monkeypatch.setattr(fallback,"handle_ibkr_failure",lambda subscription,*args,**kwargs:failed.append(subscription.pk))

    old={"id":10,"event_type":"session.disconnected","created_at":(now-timedelta(hours=20)).isoformat(),
        "payload":{"error":"Socket disconnect","occurred_at":(now-timedelta(hours=20)).isoformat()}}
    process_snapshot(old,session)
    assert failed==[]

    current={"id":11,"event_type":"session.disconnected","created_at":(now+timedelta(seconds=5)).isoformat(),
        "payload":{"error":"Socket disconnect","occurred_at":(now+timedelta(seconds=5)).isoformat()}}
    process_snapshot(current,session)
    assert failed==[fresh.pk]


def _position(account, quantity, *, conid=265598, symbol="AAPL"):
    return {"account":account,"conid":conid,"symbol":symbol,"local_symbol":symbol,"asset_class":"STK",
        "exchange":"SMART","primary_exchange":"NASDAQ","currency":"USD","quantity":str(quantity),
        "average_cost":"100","market_price":"101"}


def test_complete_snapshot_is_scoped_to_one_account_with_same_contract():
    account_a=BrokerAccount.objects.create(account_id="DU-A")
    account_b=BrokerAccount.objects.create(account_id="DU-B")
    portfolio_a=TradingPortfolio.objects.create(account=account_a,name="A")
    portfolio_b=TradingPortfolio.objects.create(account=account_b,name="B")
    instrument=Instrument.objects.create(symbol="AAPL",primary_exchange="NASDAQ")
    from apps.instruments.models import BrokerContract
    BrokerContract.objects.create(instrument=instrument,conid=265598)
    PortfolioPosition.objects.create(portfolio=portfolio_a,instrument=instrument,quantity=1,average_cost=80)
    PortfolioPosition.objects.create(portfolio=portfolio_b,instrument=instrument,quantity=9,average_cost=90)

    sync_events(FakeGateway([position_event(1,"DU-A",[_position("DU-A",3)])]))

    assert PortfolioPosition.objects.get(portfolio=portfolio_a,instrument=instrument).quantity==3
    untouched=PortfolioPosition.objects.get(portfolio=portfolio_b,instrument=instrument)
    assert untouched.quantity==9 and untouched.average_cost==90


def test_empty_complete_snapshot_zeros_only_the_target_account():
    account_a=BrokerAccount.objects.create(account_id="DU-A")
    account_b=BrokerAccount.objects.create(account_id="DU-B")
    portfolio_a=TradingPortfolio.objects.create(account=account_a,name="A")
    portfolio_b=TradingPortfolio.objects.create(account=account_b,name="B")
    instrument=Instrument.objects.create(symbol="MSFT")
    PortfolioPosition.objects.create(portfolio=portfolio_a,instrument=instrument,quantity=4,average_cost=10,market_price=11)
    PortfolioPosition.objects.create(portfolio=portfolio_b,instrument=instrument,quantity=7,average_cost=20,market_price=21)

    sync_events(FakeGateway([position_event(1,"DU-A",[])]))

    target=PortfolioPosition.objects.get(portfolio=portfolio_a,instrument=instrument)
    other=PortfolioPosition.objects.get(portfolio=portfolio_b,instrument=instrument)
    assert (target.quantity,target.average_cost,target.market_price)==(0,0,0)
    assert (other.quantity,other.average_cost,other.market_price)==(7,20,21)


def test_partial_snapshot_is_audited_but_not_applied():
    account=BrokerAccount.objects.create(account_id="DU-A")
    portfolio=TradingPortfolio.objects.create(account=account,name="A")
    instrument=Instrument.objects.create(symbol="AAPL",primary_exchange="NASDAQ")
    from apps.instruments.models import BrokerContract
    BrokerContract.objects.create(instrument=instrument,conid=265598)
    PortfolioPosition.objects.create(portfolio=portfolio,instrument=instrument,quantity=8,average_cost=75)

    sync_events(FakeGateway([position_event(1,"DU-A",[_position("DU-A",2)],complete=False)]))

    current=PortfolioPosition.objects.get(portfolio=portfolio,instrument=instrument)
    snapshot=BrokerPositionSnapshot.objects.get()
    assert (current.quantity,current.average_cost)==(8,75)
    assert snapshot.status=="INCOMPLETE" and snapshot.complete is False


def test_duplicate_complete_snapshot_is_applied_once():
    rows=[_position("DU-A",5)]
    gateway=FakeGateway([
        position_event(1,"DU-A",rows,snapshot_id="same-snapshot"),
        position_event(2,"DU-A",rows,snapshot_id="same-snapshot"),
    ])
    assert sync_events(gateway)==2
    snapshot=BrokerPositionSnapshot.objects.get(snapshot_key="same-snapshot")
    assert snapshot.status=="COMPLETED" and snapshot.attempt_count==1
    assert PortfolioPosition.objects.get(portfolio__account__account_id="DU-A").quantity==5


def test_snapshot_failure_rolls_back_all_position_changes_and_is_audited(monkeypatch):
    account=BrokerAccount.objects.create(account_id="DU-A")
    portfolio=TradingPortfolio.objects.create(account=account,name="A")
    instrument=Instrument.objects.create(symbol="AAPL",primary_exchange="NASDAQ")
    from apps.instruments.models import BrokerContract
    BrokerContract.objects.create(instrument=instrument,conid=265598)
    PortfolioPosition.objects.create(portfolio=portfolio,instrument=instrument,quantity=9,average_cost=90)
    from apps.broker_gateway import sync as sync_module
    real_ensure=sync_module.ensure_instrument
    def fail_second(row):
        if row.get("symbol")=="FAIL":
            raise RuntimeError("mid-snapshot failure")
        return real_ensure(row)
    monkeypatch.setattr(sync_module,"ensure_instrument",fail_second)
    rows=[_position("DU-A",2),_position("DU-A",1,conid=999,symbol="FAIL")]

    with pytest.raises(RuntimeError,match="mid-snapshot failure"):
        sync_positions(rows,account_id="DU-A",complete=True,snapshot_key="failed-snapshot")

    current=PortfolioPosition.objects.get(portfolio=portfolio,instrument=instrument)
    snapshot=BrokerPositionSnapshot.objects.get(snapshot_key="failed-snapshot")
    assert (current.quantity,current.average_cost)==(9,90)
    assert snapshot.status=="FAILED" and "mid-snapshot failure" in snapshot.last_error


def test_position_row_without_contract_details_keeps_the_qualified_option_identity():
    from apps.broker_gateway.sync import ensure_instrument
    from apps.instruments.models import BrokerContract
    from apps.instruments.services import record_qualified_contract

    index=Instrument.objects.create(symbol="NIFTY50",asset_class="IND",exchange="NSE",currency="INR")
    BrokerContract.objects.create(instrument=index,conid=51497778,local_symbol="NIFTY50")
    option=Instrument.objects.create(symbol="NIFTY26SEP22950CE",asset_class="OPT",exchange="NSE",currency="INR")
    contract={"conid":897478542,"symbol":"NIFTY","local_symbol":"NIFTY26SEP22950CE","asset_class":"OPT",
        "exchange":"NSE","primary_exchange":"","currency":"INR","expiration":"20260929","strike":"22950.0",
        "right":"C","multiplier":"1","trading_class":"NIFTY"}
    record_qualified_contract(option,{**contract,"underlying_conid":51497778,"style":"EUROPEAN","settlement":"CASH"})

    # A position/execution/order row: the gateway serializes these without
    # contract details, so underConId, style and settlement are absent.
    assert ensure_instrument({**contract,"account":"DU123","quantity":"65","underlying_conid":None})==option

    option.option_contract.refresh_from_db()
    assert option.option_contract.underlying_conid==51497778
    assert option.option_contract.underlying==index
    assert (option.option_contract.style,option.option_contract.settlement)==("EUROPEAN","CASH")
    assert option.option_contract.trading_class=="NIFTY"


def test_execution_times_are_utc_and_a_re_reported_time_corrects_the_fill():
    from apps.broker_gateway.sync import sync_executions
    from datetime import datetime, timezone

    contract={"account":"DU123","conid":265598,"symbol":"AAPL","local_symbol":"AAPL","asset_class":"STK",
        "exchange":"SMART","primary_exchange":"NASDAQ","currency":"USD"}
    execution={**contract,"execution_id":"E-TZ","broker_order_id":"78","permanent_id":"9002","side":"BOT",
        "quantity":"5","price":"99.50","commission":"1.25"}
    session=BrokerGatewaySession.objects.create(
        display_name="IBKR",username_hint="test",mode="paper",status=BrokerGatewaySession.Status.CONNECTED,
        child_container_name="broker-sync-tz-test",encrypted_gateway_token="test",encrypted_novnc_password="test",
        commands_enabled=True,last_gateway_state={"connected":True,"reconciled":True,"mode":"paper"},
    )
    # A zone-less time is UTC, whatever the process zone is.
    sync_executions([{**execution,"executed_at":"2026-09-28T11:36:34"}],gateway_session=session)
    fill=Fill.objects.get(execution_id=f"{session.pk}:E-TZ")
    assert fill.executed_at==datetime(2026,9,28,11,36,34,tzinfo=timezone.utc)

    # The fixed Gateway re-reports the true time of the same execution.
    sync_executions([{**execution,"executed_at":"2026-09-28T06:36:34+00:00"}],gateway_session=session)
    fill.refresh_from_db()
    assert fill.executed_at==datetime(2026,9,28,6,36,34,tzinfo=timezone.utc)
    assert Fill.objects.filter(execution_id=f"{session.pk}:E-TZ").count()==1
    assert fill.order.filled_quantity==5


def test_sync_lock_is_released_without_lua_so_back_to_back_syncs_both_run(monkeypatch):
    import redis

    class AclRestrictedRedis:
        """Managed Redis whose ACL user may SET/GET/DEL but not run scripts."""
        def __init__(self): self.store={}
        def set(self, key, value, nx=False, ex=None):
            if nx and key in self.store:return None
            self.store[key]=value.encode() if isinstance(value,str) else value;return True
        def get(self, key): return self.store.get(key)
        def delete(self, key): self.store.pop(key,None)
        def eval(self, *args): raise redis.exceptions.NoPermissionError("NOPERM no permissions to run the 'eval' command")

    fake=AclRestrictedRedis()
    monkeypatch.setattr(redis.Redis,"from_url",classmethod(lambda cls,*args,**kwargs:fake))
    session=BrokerGatewaySession.objects.create(
        display_name="Lock",username_hint="test",mode="paper",
        status=BrokerGatewaySession.Status.CONNECTED,child_container_name="lock-gateway",
        encrypted_gateway_token="test",encrypted_novnc_password="test",commands_enabled=True,
    )
    gateway=FakeGateway([event(1,"accounts",[{"account_id":"DU-L"}])])
    assert sync_events(gateway,session)==1
    assert fake.store=={}
    gateway._events.append(event(2,"accounts",[{"account_id":"DU-L"}]))
    assert sync_events(gateway,session)==1
    assert BrokerSyncCursor.objects.get(session=session).last_sequence==2


# ---- 18 Nov 2026: a new session queued ~250,000 snapshots ahead of its subscription confirmation ----------
class PagedGateway(FakeGateway):
    """The real endpoint: at most 500 events per call."""
    def events(self, after=0):
        return super().events(after)[:500]


def test_superseded_snapshots_are_skipped_but_order_and_market_events_never_are(monkeypatch):
    import apps.broker_gateway.sync as sync

    processed = []
    monkeypatch.setattr(sync, "process_snapshot", lambda event, session=None: processed.append(event["id"]))
    events = [
        event(1, "open_orders", []), event(2, "executions", []), position_event(3, "DU-A", []),
        {"id": 4, "event_type": "broker.order", "payload": {}},
        event(5, "open_orders", []), position_event(6, "DU-B", []),
        {"id": 7, "event_type": "market.raw", "payload": {}},
        event(8, "open_orders", []), event(9, "executions", []), position_event(10, "DU-A", []),
    ]
    gateway = FakeGateway(events)
    assert sync_events(gateway) == 10
    # latest open_orders (8), executions (9), positions per account (DU-B 6, DU-A 10); order 4 and market 7 always
    assert processed == [4, 6, 7, 8, 9, 10]
    assert BrokerSyncCursor.objects.get(name="gateway-events").last_sequence == 10 and gateway.acked == 10


def test_a_snapshot_backlog_is_cleared_in_one_run_and_the_newest_state_applied(monkeypatch):
    import apps.broker_gateway.sync as sync

    processed = []
    monkeypatch.setattr(sync, "process_snapshot", lambda event, session=None: processed.append(event["id"]))
    backlog = [event(i, "open_orders", []) for i in range(1, 1201)]
    backlog.append({"id": 1201, "event_type": "market.raw", "payload": {}})
    gateway = PagedGateway(backlog)
    assert sync_events(gateway) == 1201
    assert BrokerSyncCursor.objects.get(name="gateway-events").last_sequence == 1201
    assert processed == [500, 1000, 1200, 1201]  # one snapshot per page, then the market event
    assert gateway.requested_after == [0, 500, 1000]  # page 3 is short: done


def _at(seconds_ago):
    from datetime import timedelta as _td
    from django.utils import timezone as _tz
    return (_tz.now() - _td(seconds=seconds_ago)).isoformat()


def test_backlog_market_ticks_are_skipped_but_fresh_ones_are_published(monkeypatch):
    # 18 Nov: ~220 old ticks per page were replayed one by one, so the backlog never shrank.
    import apps.broker_gateway.sync as sync

    processed = []
    monkeypatch.setattr(sync, "process_snapshot", lambda event, session=None: processed.append(event["id"]))
    events = [
        {"id": 1, "event_type": "market.raw", "payload": {}, "created_at": _at(3600)},
        {"id": 2, "event_type": "broker.order", "payload": {}, "created_at": _at(3600)},  # never skipped
        {"id": 3, "event_type": "market.raw", "payload": {}, "created_at": _at(5)},
        {"id": 4, "event_type": "market.raw", "payload": {}},  # no timestamp: kept
    ]
    gateway = FakeGateway(events)
    assert sync_events(gateway) == 4
    assert processed == [2, 3, 4]
    assert BrokerSyncCursor.objects.get(name="gateway-events").last_sequence == 4 and gateway.acked == 4


def test_a_failing_event_keeps_the_events_before_it_done(monkeypatch):
    import apps.broker_gateway.sync as sync

    def process(event, session=None):
        if event["id"] == 3:
            raise RuntimeError("boom")
    monkeypatch.setattr(sync, "process_snapshot", process)
    events = [{"id": i, "event_type": "broker.order", "payload": {}} for i in range(1, 6)]
    with pytest.raises(RuntimeError):
        sync_events(FakeGateway(events))
    cursor = BrokerSyncCursor.objects.get(name="gateway-events")
    assert cursor.last_sequence == 2 and "boom" in cursor.last_error


# ---- 18 Nov 2026: a manual close in Client Portal, reported by IBKR as two executions of one order ----------
def _session(name):
    return BrokerGatewaySession.objects.create(
        display_name="IBKR",username_hint="test",mode="paper",status=BrokerGatewaySession.Status.CONNECTED,
        child_container_name=name,encrypted_gateway_token="test",encrypted_novnc_password="test",
        commands_enabled=True,last_gateway_state={"connected":True,"reconciled":True,"mode":"paper"},
    )


NIFTY_PUT={"account":"DU123","conid":700125300,"symbol":"NIFTY","local_symbol":"NIFTY26NOV25300PE","asset_class":"OPT",
           "exchange":"NSE","currency":"INR","right":"P","strike":"25300","expiry":"20261124","multiplier":"1"}


def test_a_manual_order_filled_in_two_executions_is_recorded_whole_and_does_not_stop_sync():
    from apps.broker_gateway.sync import sync_executions

    session=_session("broker-sync-split-fill")
    first={**NIFTY_PUT,"execution_id":"E-A","broker_order_id":"11","permanent_id":"5001","side":"BOT",
           "quantity":"40","price":"20","commission":"10","executed_at":"2026-11-18T04:30:00+00:00"}
    second={**first,"execution_id":"E-B","quantity":"25","price":"21"}
    assert sync_executions([first],gateway_session=session)==[]
    order=Order.objects.get(broker_permanent_id="5001")
    assert order.status=="FILLED" and order.quantity==40
    # The second execution of the same order used to raise "Invalid order transition FILLED -> FILLED".
    assert sync_executions([first,second],gateway_session=session)==[]
    order.refresh_from_db()
    assert order.status=="FILLED" and order.quantity==65 and order.filled_quantity==65
    assert Fill.objects.filter(order=order).count()==2


def test_one_bad_execution_row_does_not_block_the_others(monkeypatch):
    import apps.broker_gateway.sync as sync

    session=_session("broker-sync-bad-row")
    good={**NIFTY_PUT,"execution_id":"E-OK","broker_order_id":"12","permanent_id":"5002","side":"SLD",
          "quantity":"65","price":"18","commission":"10","executed_at":"2026-11-18T04:31:00+00:00"}
    bad={**good,"execution_id":"E-BAD","permanent_id":"5003","broker_order_id":"13"}
    real=sync._sync_execution_row

    def flaky(row, gateway_session=None):
        if row["execution_id"]=="E-BAD":
            raise ValueError("Conflicting broker execution payload for an existing execution ID")
        return real(row,gateway_session)
    monkeypatch.setattr(sync,"_sync_execution_row",flaky)
    assert sync.sync_executions([bad,good],gateway_session=session)==["E-BAD"]
    assert Fill.objects.filter(execution_id=f"{session.pk}:E-OK").exists()


def test_a_same_status_transition_is_a_no_op_but_a_wrong_one_still_raises():
    from apps.oms.services import transition

    session=_session("broker-sync-same-status")
    from apps.broker_gateway.sync import sync_executions
    sync_executions([{**NIFTY_PUT,"execution_id":"E-S","broker_order_id":"14","permanent_id":"5004","side":"BOT",
                      "quantity":"65","price":"20","commission":"0","executed_at":"2026-11-18T04:32:00+00:00"}],
                    gateway_session=session)
    order=Order.objects.get(broker_permanent_id="5004")
    assert transition(order,"FILLED","test","again-1").status=="FILLED"
    with pytest.raises(ValueError,match="Invalid order transition FILLED -> SUBMITTED"):
        transition(order,"SUBMITTED","test","wrong-1")


def test_a_reused_execution_id_after_a_broker_renumbering_reaches_the_new_order():
    """errorfixx.md F2. On 11 Dec 2026 the FinFlock child lost its account and numbered orders from 1 again: the
    new order's fill came back with the execution id of a fill from before, was taken for a replay of the old one,
    and the new order stayed at 0/65 for ever."""
    from apps.broker_gateway.sync import sync_executions, sync_orders

    session=_session("broker-sync-renumbered")
    old={**NIFTY_PUT,"execution_id":"FFP-100000000001-001","broker_order_id":"100000000001",
         "permanent_id":"100000000001","internal_id":"old-order-uuid","side":"SLD","quantity":"65","price":"134.40",
         "commission":"20","executed_at":"2026-12-08T04:31:00+00:00"}
    assert sync_executions([old],gateway_session=session)==[]
    old_order=Fill.objects.get(execution_id=f"{session.pk}:FFP-100000000001-001").order
    assert old_order.filled_quantity==65
    # The old order was one of ours (a strategy order): give it its own internal id and origin.
    Order.objects.filter(pk=old_order.pk).update(internal_id="old-order-uuid")
    old_order.intent.__class__.objects.filter(pk=old_order.intent_id).update(origin="REBALANCE")

    # The renumbered broker reports a new order (our own internal id) under the same broker numbers.
    sync_orders([{**NIFTY_PUT,"internal_id":"new-order-uuid","broker_order_id":"100000000001",
                  "permanent_id":"100000000001","side":"BUY","quantity":"65","order_type":"LMT",
                  "status":"Submitted","filled_quantity":"0"}],"open",session)
    new_order=Order.objects.get(internal_id="new-order-uuid")
    # F3: the 300 s rebalance timeout had already asked to cancel it; the broker says it filled.
    Order.objects.filter(pk=new_order.pk).update(status="CANCEL_PENDING")
    new={**old,"internal_id":"new-order-uuid","side":"BOT","price":"277.00","executed_at":"2026-12-11T05:06:00+00:00"}
    assert sync_executions([new],gateway_session=session)==[]
    new_order.refresh_from_db();old_order.refresh_from_db()
    assert new_order.filled_quantity==65 and new_order.status=="FILLED"
    assert Fill.objects.get(order=new_order).price==Decimal("277.00")
    assert old_order.filled_quantity==65 and Fill.objects.filter(order=old_order).count()==1

    # Replays of both executions stay idempotent.
    assert sync_executions([old,new],gateway_session=session)==[]
    assert Fill.objects.filter(order=new_order).count()==1 and Fill.objects.filter(order=old_order).count()==1


def test_an_execution_without_our_id_takes_the_newest_order_with_that_broker_number():
    from apps.broker_gateway.sync import sync_executions, sync_orders

    session=_session("broker-sync-newest")
    for number,internal in (("7","first-uuid"),("8","second-uuid")):
        sync_orders([{**NIFTY_PUT,"internal_id":internal,"broker_order_id":number,"permanent_id":"","side":"BUY",
                      "quantity":"65","order_type":"LMT","status":"Submitted","filled_quantity":"0"}],"open",session)
    Order.objects.filter(internal_id="second-uuid").update(broker_order_id="7")   # the broker reused number 7
    row={**NIFTY_PUT,"execution_id":"X-1","broker_order_id":"7","permanent_id":"","side":"BOT","quantity":"65",
         "price":"10","commission":"0","executed_at":"2026-12-11T05:06:00+00:00"}
    assert sync_executions([row],gateway_session=session)==[]
    assert Order.objects.get(internal_id="second-uuid").filled_quantity==65
    assert Order.objects.get(internal_id="first-uuid").filled_quantity==0


def test_a_broker_expiry_settlement_closes_every_strategy_holding_the_contract():
    """errorfixx.md F9. The paper broker cash-settles an expired option with an order of its own; before, the
    account's position closed but every strategy kept claiming the expired leg for ever."""
    from apps.allocation.models import StrategySettlement
    from apps.broker_gateway.sync import ensure_account, ensure_instrument, sync_executions
    from apps.strategies.models import StrategyAttributedPosition
    from apps.strategies.reporting import attributed_fills
    from tests.test_strategy_reporting import _auto_selector, _underlying

    session=_session("broker-sync-expiry")
    _,portfolio=ensure_account("DU123",session)
    put=ensure_instrument(NIFTY_PUT)
    PortfolioPosition.objects.create(portfolio=portfolio,instrument=put,quantity=0)
    underlying=_underlying()
    a=_auto_selector(portfolio,underlying,name="condor A");b=_auto_selector(portfolio,underlying,name="condor B")
    StrategyAttributedPosition.objects.create(strategy_instance=a,portfolio=portfolio,instrument=put,quantity=65,average_cost=20)
    StrategyAttributedPosition.objects.create(strategy_instance=b,portfolio=portfolio,instrument=put,quantity=-130,average_cost=30)
    settlement={**NIFTY_PUT,"execution_id":"FFP-100000000009-001","broker_order_id":"100000000009",
                "permanent_id":"100000000009","internal_id":"FFP-EXPIRY-100000000009","side":"BOT","quantity":"65",
                "price":"12.50","commission":"0","kind":"EXPIRY","executed_at":"2026-11-24T10:05:00+00:00"}
    assert sync_executions([settlement],gateway_session=session)==[]
    held={row.strategy_instance_id:row.quantity for row in StrategyAttributedPosition.objects.filter(instrument=put)}
    assert held=={a.pk:0,b.pk:0}
    rows={row.strategy_instance_id:(row.quantity,row.price) for row in StrategySettlement.objects.all()}
    assert rows=={a.pk:(Decimal("-65"),Decimal("12.5")),b.pk:(Decimal("130"),Decimal("12.5"))}
    assert [e["settlement"] for e in attributed_fills(a) if e.get("settlement")]==["EXPIRY"]
    # A replay of the same settlement settles nothing twice.
    assert sync_executions([settlement],gateway_session=session)==[]
    assert StrategySettlement.objects.count()==2
