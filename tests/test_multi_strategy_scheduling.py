"""Backend side of running several option strategies on one IBKR session."""

from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.market_data.ibkr_options import IBKROptionChainClient, IBKROptionDataUnavailable
from apps.market_streams.models import MarketBar, StrategyEvaluationJob
from apps.strategies.evaluation_jobs import claim_next_strategy_evaluation_job
from apps.strategies.models import StrategyAttributedPosition
from apps.strategies.option_execution import _expiry_already_entered
from tests.test_target_coordination import make_instrument, make_portfolio, make_strategy


class RecordingGateway:
    def __init__(self, respond):
        self.calls = []
        self.respond = respond

    def option_quotes(self, contracts):
        self.calls.append(list(contracts))
        return self.respond(contracts)


def _fresh(seconds_ago=5):
    return (timezone.now() - timedelta(seconds=seconds_ago)).isoformat()


# ------------------------------------------------------------ chunked requests

def test_selector_sized_chain_is_sent_in_gateway_sized_chunks():
    """41 strikes x 2 rights = 82 contracts; the gateway refuses more than 42."""
    gateway = RecordingGateway(lambda contracts: {"mode": "paper", "rows": [
        {"conid": contract["n"], "observed_at": _fresh(), "market_data_type": 3} for contract in contracts
    ]})
    client = IBKROptionChainClient(SimpleNamespace(mode="paper"), gateway=gateway)
    rows = client._quotes([{"n": index} for index in range(82)])
    assert [len(call) for call in gateway.calls] == [42, 40]
    assert [row["conid"] for row in rows] == list(range(82))


def test_a_chain_within_the_limit_is_one_request():
    gateway = RecordingGateway(lambda contracts: {"mode": "paper", "rows": []})
    IBKROptionChainClient(SimpleNamespace(mode="paper"), gateway=gateway)._quotes([{"n": i} for i in range(42)])
    assert len(gateway.calls) == 1


def test_errors_from_every_chunk_are_reported_when_nothing_came_back():
    gateway = RecordingGateway(lambda contracts: {"mode": "paper", "rows": [],
        "errors": [{"error_code": "354", "error_message": f"not subscribed {len(contracts)}"}]})
    client = IBKROptionChainClient(SimpleNamespace(mode="paper"), gateway=gateway)
    with pytest.raises(IBKROptionDataUnavailable, match="not subscribed 42.*not subscribed 1"):
        client._quotes([{"n": i} for i in range(43)])


# ------------------------------------------------- one request for exit quotes

UNDERLYING = SimpleNamespace(broker_contract=SimpleNamespace(conid=51497778), asset_class="IND",
                             exchange="NSE", currency="INR")


def _exit_gateway(rows, errors=()):
    return RecordingGateway(lambda contracts: {"mode": "paper", "rows": rows, "errors": list(errors)})


def test_exit_check_asks_for_underlying_and_legs_in_one_request():
    gateway = _exit_gateway([
        {"conid": 51497778, "observed_at": _fresh(), "market_data_type": 3, "last": 25010},
        {"conid": 7001, "observed_at": _fresh(), "market_data_type": 3, "bid": 10, "ask": 11, "iv": 0.14, "volume": 9},
        {"conid": 7002, "observed_at": _fresh(), "market_data_type": 3, "bid": 20, "ask": 22, "iv": 0.15, "volume": 4},
    ])
    client = IBKROptionChainClient(SimpleNamespace(mode="paper"), gateway=gateway)
    spot, quotes, legs_error = client.underlying_and_leg_quotes(UNDERLYING, [{"conid": 7001}, {"conid": 7002}])
    assert len(gateway.calls) == 1
    assert gateway.calls[0][0]["conid"] == 51497778 and gateway.calls[0][0]["asset_class"] == "IND"
    assert all(item["asset_class"] == "OPT" for item in gateway.calls[0][1:])
    assert spot == D("25010") and legs_error is None
    assert quotes["7001"]["close"] == D("10.5") and quotes["7002"]["close"] == D("21")
    # Identical to the two separate calls on the same rows.
    assert quotes == client._leg_quotes(client._filter_quote_rows({"mode": "paper", "rows": [
        row for row in gateway.respond([])["rows"] if row["conid"] != 51497778]}))


def test_stale_leg_rows_are_refused_exactly_as_before():
    gateway = _exit_gateway([
        {"conid": 51497778, "observed_at": _fresh(), "market_data_type": 3, "last": 25010},
        {"conid": 7001, "observed_at": _fresh(5000), "market_data_type": 3, "bid": 10, "ask": 11},
    ])
    client = IBKROptionChainClient(SimpleNamespace(mode="paper"), gateway=gateway)
    spot, quotes, legs_error = client.underlying_and_leg_quotes(UNDERLYING, [{"conid": 7001}])
    assert spot == D("25010") and quotes == {} and legs_error is None
    assert any("7001" in reason for reason in client.rejected_quotes)


def test_missing_legs_with_ibkr_errors_report_the_leg_error_but_keep_spot():
    gateway = _exit_gateway(
        [{"conid": 51497778, "observed_at": _fresh(), "market_data_type": 3, "last": 25010}],
        errors=[{"error_code": "200", "error_message": "No security definition"}],
    )
    client = IBKROptionChainClient(SimpleNamespace(mode="paper"), gateway=gateway)
    spot, quotes, legs_error = client.underlying_and_leg_quotes(UNDERLYING, [{"conid": 7001}])
    assert spot == D("25010") and quotes == {}
    assert legs_error == "IBKR option market data unavailable: 200: No security definition"


def test_nothing_at_all_with_errors_still_raises():
    gateway = _exit_gateway([], errors=[{"error_code": "1100", "error_message": "Connectivity lost"}])
    client = IBKROptionChainClient(SimpleNamespace(mode="paper"), gateway=gateway)
    with pytest.raises(IBKROptionDataUnavailable, match="Connectivity lost"):
        client.underlying_and_leg_quotes(UNDERLYING, [{"conid": 7001}])


# ---------------------------------------------- already-entered expiry, early

NEXT = date(2026, 11, 24)


def _instance(state_data=None, **parameters):
    return SimpleNamespace(parameters=parameters, state_data=state_data or {})


def test_an_entered_expiry_is_refused_before_any_chain_request():
    refused = _expiry_already_entered(_instance({"entered_expiries": ["2026-11-24"]}), {NEXT})
    assert refused == {"status": "EXPIRY_ALREADY_ENTERED",
                       "reason": "The strategy already entered this contract expiry"}


def test_a_new_expiry_or_the_rule_switched_off_still_fetches():
    assert _expiry_already_entered(_instance({"entered_expiries": ["2026-11-17"]}), {NEXT}) is None
    assert _expiry_already_entered(_instance({}), {NEXT}) is None
    for off in (False, "false", "0", "no"):
        assert _expiry_already_entered(
            _instance({"entered_expiries": ["2026-11-24"]}, one_entry_per_expiry=off), {NEXT}) is None


def test_calendar_checks_both_of_its_expiries():
    far = date(2026, 12, 29)
    assert _expiry_already_entered(_instance({"entered_expiries": ["2026-12-29"]}), {NEXT, far})


# ------------------------------------------------ exits are evaluated first

def _job(instance, version, bar_id, created_offset):
    now = timezone.now()
    bar = MarketBar.objects.create(
        instrument=instance.instrument, bar_id=bar_id, interval="5m",
        window_start=now - timedelta(minutes=5), window_end=now,
        open=100, high=101, low=99, close=100, volume=1, version=1, is_final=True, produced_at=now,
    )
    return StrategyEvaluationJob.objects.create(
        strategy_instance=instance, strategy_version=version, bar=bar, market_bar_id=bar.bar_id,
        bar_version=1, event_id=bar_id, event_time=now, status="PENDING",
        next_attempt_at=now - timedelta(seconds=created_offset), idempotency_key=f"job-{bar_id}",
    )


@pytest.mark.django_db
def test_a_strategy_holding_a_position_is_evaluated_before_entry_scans():
    portfolio = make_portfolio("exit-first")
    scanners = []
    for index in range(3):
        instance, version, *_ = make_strategy(portfolio, make_instrument(f"SCAN{index}"), f"scan-{index}")
        scanners.append(_job(instance, version, f"scan-{index}", created_offset=60 - index))
    holder, holder_version, *_ = make_strategy(portfolio, make_instrument("HOLD"), "holder")
    StrategyAttributedPosition.objects.create(strategy_instance=holder, instrument=holder.instrument,
                                              portfolio=portfolio, quantity=-65)
    exit_job = _job(holder, holder_version, "hold", created_offset=1)  # due last

    order = [claim_next_strategy_evaluation_job() for _ in range(4)]

    assert order[0] == exit_job.pk
    assert order[1:] == [job.pk for job in scanners]  # due order unchanged among the rest


@pytest.mark.django_db
def test_a_job_that_is_not_due_yet_is_never_pulled_forward():
    portfolio = make_portfolio("not-due")
    holder, version, *_ = make_strategy(portfolio, make_instrument("HOLD2"), "holder")
    StrategyAttributedPosition.objects.create(strategy_instance=holder, instrument=holder.instrument,
                                              portfolio=portfolio, quantity=65)
    future = _job(holder, version, "future", created_offset=-60)
    assert claim_next_strategy_evaluation_job() is None
    future.refresh_from_db()
    assert future.status == "PENDING"
