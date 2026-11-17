"""The board reuses the strategies' chains (only strategies talk to IBKR), and shows the engine's own decision."""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from apps.market_data.ibkr_options import IBKROptionChainClient
from apps.strategy_selection import capture
from apps.strategy_selection.models import ChainCapture

ON = dict(STRATEGY_SELECTION_ENABLED=True, STRATEGY_SELECTION_CHAIN_SOURCE="STRATEGIES")
SESSION = SimpleNamespace(pk=uuid.UUID("11111111-2222-3333-4444-555555555555"), mode="paper")


def _rows(expiry, strikes=(24000, 24050), observed=None):
    observed = (observed or timezone.now()).isoformat()
    definition = {"exchange": "NSE", "trading_class": "NIFTY", "multiplier": "1",
                  "expirations": ["2026-11-24", "2026-12-01", "2026-12-29"], "strikes": [str(s) for s in range(20000, 28000, 50)]}
    return [{"conid": f"{strike}{right}", "strike": Decimal(str(strike)), "right": right, "bid": Decimal("10"),
             "ask": Decimal("11"), "iv": Decimal("0.14"), "expiration": expiry, "observed_at": observed,
             "chain_definition": definition} for strike in strikes for right in ("C", "P")]


def _chain(expiry, **kwargs):
    return {"rows": _rows(expiry, **kwargs), "spot": Decimal("24020"), "observed_at": timezone.now(),
            "expiration": expiry, "provider": "IBKR"}


# ----------------------------------------------------------------- capture side

@pytest.mark.django_db
def test_nothing_is_captured_while_the_board_is_off():
    instrument = SimpleNamespace(pk=7)
    with override_settings(STRATEGY_SELECTION_ENABLED=False):
        assert capture.record_chain(SESSION, instrument, date(2026, 11, 24), _chain(date(2026, 11, 24))) is False
    with override_settings(STRATEGY_SELECTION_ENABLED=True, STRATEGY_SELECTION_CHAIN_SOURCE="IBKR"):
        assert capture.record_chain(SESSION, instrument, date(2026, 11, 24), _chain(date(2026, 11, 24))) is False
    assert not ChainCapture.objects.exists()


@pytest.mark.django_db
@override_settings(**ON)
def test_latest_chain_per_expiry_is_kept_small_and_exact():
    instrument, expiry = SimpleNamespace(pk=7), date(2026, 11, 24)
    assert capture.record_chain(SESSION, instrument, expiry, _chain(expiry, strikes=(24000,)))
    assert capture.record_chain(SESSION, instrument, expiry, _chain(expiry, strikes=(24000, 24050, 24100)))
    row = ChainCapture.objects.get()
    assert row.strike_count == 3  # latest wins, one row per key
    decoded = capture.recent_chains(SESSION, 7, today=date(2026, 11, 17), max_expiries=3, max_dte_days=24)
    (got_expiry, rows, spot, *_rest) = decoded[0]
    assert got_expiry == expiry and spot == Decimal("24020")
    assert rows[0]["strike"] == Decimal("24000") and rows[0]["expiration"] == expiry  # types survive
    assert rows[0]["chain_definition"] == {"multiplier": "1", "trading_class": "NIFTY", "exchange": "NSE"}


@pytest.mark.django_db
@override_settings(**ON)
def test_a_failed_capture_never_breaks_the_strategys_transaction():
    from apps.instruments.models import Instrument

    with transaction.atomic():
        before = Instrument.objects.count()
        # A session without a primary key makes the write fail; the caller must not notice.
        assert capture.record_chain(SimpleNamespace(), SimpleNamespace(pk=7), date(2026, 11, 24),
                                    _chain(date(2026, 11, 24))) is False
        assert Instrument.objects.count() == before  # the outer transaction is still usable


@pytest.mark.django_db
@override_settings(**ON)
def test_the_engine_chain_client_shares_every_chain_it_fetches():
    from tests.test_option_strategy_execution import _underlying

    underlying = _underlying()
    expiry = date.today() + timedelta(days=7)

    def quotes(contracts):
        common = {"observed_at": timezone.now().isoformat(), "market_data_type": 3}
        rows = [{**common, "last": 22000}] if contracts[0]["asset_class"] == "IND" else [{
            **contract, **common, "conid": 1000 + index, "bid": 99, "ask": 101, "iv": 0.2, "delta": 0.4,
            "oi": 5000, "volume": 100, "min_size": 1, "size_increment": 1,
        } for index, contract in enumerate(contracts)]
        return {"mode": "paper", "rows": rows}

    client = IBKROptionChainClient(SESSION, gateway=SimpleNamespace(option_quotes=quotes))
    client.definitions = {"chains": [{"exchange": "NSE", "trading_class": "NIFTY", "multiplier": "65",
        "expirations": [expiry.isoformat()], "strikes": [str(x) for x in range(20000, 24050, 50)]}]}
    chain = client.chain(underlying, {}, expiry)
    stored = ChainCapture.objects.get(instrument_id=underlying.pk, expiry=expiry)
    assert stored.gateway_session_id == str(SESSION.pk)
    assert stored.strike_count == len({row["strike"] for row in chain["rows"]})


@pytest.mark.django_db
@override_settings(**ON, STRATEGY_SELECTION_CHAIN_MAX_AGE_SECONDS=600)
def test_old_and_expired_captures_are_not_used_and_expired_ones_are_pruned():
    instrument = SimpleNamespace(pk=7)
    capture.record_chain(SESSION, instrument, date(2026, 11, 24), _chain(date(2026, 11, 24)))
    capture.record_chain(SESSION, instrument, date(2026, 11, 10), _chain(date(2026, 11, 10)))
    ChainCapture.objects.filter(expiry=date(2026, 11, 24)).update(captured_at=timezone.now() - timedelta(minutes=30))
    assert capture.recent_chains(SESSION, 7, today=date(2026, 11, 17), max_expiries=3, max_dte_days=24) == []
    assert capture.prune_captures(date(2026, 11, 17)) == 1
    assert list(ChainCapture.objects.values_list("expiry", flat=True)) == [date(2026, 11, 24)]


# ------------------------------------------------------------------- board side

@pytest.fixture
def lead(db):
    from apps.broker_gateway.models import BrokerGatewaySession
    from apps.strategies.framework import create_instance
    from tests.test_option_strategy_execution import _portfolio, _underlying

    portfolio, underlying = _portfolio(), _underlying()
    instance, _ = create_instance(name="IC", definition_key="IRON_CONDOR", portfolio=portfolio,
                                  instrument_id=underlying.pk, timeframe="5m", parameters={"lots": 1},
                                  target_configuration={"target_weight": 0}, execution_mode="PAPER", qualify=False)
    instance.refresh_from_db()
    assert isinstance(instance.portfolio.gateway_session, BrokerGatewaySession)
    return instance


@pytest.mark.django_db
@override_settings(**ON)
def test_board_uses_strategy_chains_and_never_asks_the_gateway(lead, monkeypatch):
    from apps.strategies import option_execution
    from apps.strategy_selection import sources
    from apps.strategy_selection.registry import Config

    asked = []
    monkeypatch.setattr(option_execution, "_chain_client", lambda *a, **k: asked.append(a) or (_ for _ in ()).throw(RuntimeError))
    expiry = timezone.localdate() + timedelta(days=5)
    capture.record_chain(lead.portfolio.gateway_session, lead.instrument, expiry, _chain(expiry))

    m = sources.market_inputs(lead, Config())

    assert asked == []
    assert m.expiries == [expiry] and m.spot == 24020.0
    assert m.extra["chain_source"]["source"] == "STRATEGIES"
    assert m.extra["chain_source"]["captures"][0]["strikes"] == 2
    assert len(m.chain) == 4 and not any("Option chain unavailable" in e for e in m.errors)


@pytest.mark.django_db
@override_settings(**ON)
def test_without_a_recent_strategy_chain_the_board_says_so_and_still_does_not_fetch(lead, monkeypatch):
    from apps.strategies import option_execution
    from apps.strategy_selection import sources
    from apps.strategy_selection.registry import Config

    asked = []
    monkeypatch.setattr(option_execution, "_chain_client", lambda *a, **k: asked.append(a))
    m = sources.market_inputs(lead, Config())
    assert asked == [] and m.chain == [] and m.expiries == []
    assert any("does not query IBKR itself" in e for e in m.errors)


@pytest.mark.django_db
@override_settings(STRATEGY_SELECTION_ENABLED=True, STRATEGY_SELECTION_CHAIN_SOURCE="IBKR")
def test_source_ibkr_keeps_the_previous_own_snapshot(lead, monkeypatch):
    from apps.strategies import option_execution
    from apps.strategy_selection import sources
    from apps.strategy_selection.registry import Config

    asked = []

    def client(*args, **kwargs):
        asked.append(args)
        raise RuntimeError("gateway offline in tests")

    monkeypatch.setattr(option_execution, "_chain_client", client)
    m = sources.market_inputs(lead, Config())
    assert len(asked) == 1
    assert m.extra["chain_source"]["source"] == "IBKR"


# --------------------------------------------------------- the engine's own answer

@pytest.mark.django_db
def test_instance_shows_the_engines_own_latest_decision_and_path(lead):
    from apps.strategy_selection import sources

    lead.state_data = {"last_entry_check": {
        "status": "NO_ELIGIBLE_STRUCTURE", "reason": "Selector: IV/RV 1.10 below 1.25",
        "evaluated_at": "2026-11-18T04:20:00+00:00", "entry_score": "62", "entry_threshold": "50",
        "selection_evidence": {"route": "IRON_CONDOR"}, "spot": 24010}}
    lead.save(update_fields=["state_data"])
    view = sources.instance_view(lead, timezone.now())
    assert view.engine_path == "RANKED_TEMPLATES"  # IRON_CONDOR on 5m bars: no selector since 17 Nov 2026
    assert view.engine_decision["status"] == "NO_ELIGIBLE_STRUCTURE"
    assert view.engine_decision["selection_evidence"] == {"route": "IRON_CONDOR"}
    assert "spot" not in view.engine_decision

    lead.timeframe = "1d"
    assert sources.instance_view(lead, timezone.now()).engine_path == "RANKED_TEMPLATES"


def test_old_frozen_runs_without_the_new_fields_still_replay():
    from apps.strategy_selection import snapshot
    from apps.strategy_selection.inputs import InstanceView

    view = InstanceView(instance_id=1, name="IC", definition_key="IRON_CONDOR", structures=["IRON_CONDOR"],
                        profile="NEUTRAL", profile_thresholds={}, engine_state="FLAT", state="FLAT",
                        execution_mode="PAPER", enabled=True, lots=1, parameters={})
    encoded = snapshot.encode(view)
    encoded.pop("engine_path"), encoded.pop("engine_decision")  # as stored before this change
    restored = snapshot.decode(encoded)
    assert restored.engine_path == "RANKED_TEMPLATES" and restored.engine_decision == {}


def test_selector_instances_do_not_get_a_template_verdict_they_would_not_take():
    from dataclasses import replace

    from tests.test_strategy_selection import instances, run

    ic, spreads = instances()
    selector_ic = replace(ic, engine_path="TWO_SIDED_SELECTOR",
                          engine_decision={"status": "NO_ELIGIBLE_STRUCTURE", "reason": "Selector: no trade"})
    payload = run(inst=[selector_ic, spreads])
    mine = [c for c in payload["candidates"] if c["instance_id"] == ic.instance_id and c["engine"].get("available")]
    others = [c for c in payload["candidates"] if c["instance_id"] == spreads.instance_id and c["engine"].get("available")]
    assert mine and others
    for c in mine:
        assert c["engine"]["verdict_applies"] is False and c["engine"]["engine_would_accept"] is None
        assert c["engine_rank"] is None
        assert 0 <= c["engine"]["tqs"] <= 100  # the engine's numbers are still shown
    assert all(isinstance(c["engine"]["engine_would_accept"], bool) for c in others)
    shown = next(i for i in payload["instances"] if i["instance_id"] == ic.instance_id)
    assert shown["engine_path"] == "TWO_SIDED_SELECTOR"
    assert shown["engine_decision"]["reason"] == "Selector: no trade"
