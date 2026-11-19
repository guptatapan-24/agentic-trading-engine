"""Recording, end-of-day runs, calendar, API and the no-simulation guard for the Strategy Scorecard."""
import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.utils import timezone

from apps.scorecard import instances as I
from apps.scorecard import recorder as R
from apps.scorecard import scoring as S
from apps.scorecard.calendar_service import Calendar
from apps.scorecard.models import NseTradingDay, ScPnlSnapshot, ScResult, ScRun

IST = R.IST


def fake_legacy(key="legacy:1", currency="INR"):
    return I.Instance(key=key, name="Test condor", kind="Iron Condor", source="LEGACY", modes=["PAPER"], currency=currency,
                      timeframe="5m", obj=None)


def ev(t, iid, qty, px, comm=36.0, mult=1):
    return {"time": t.replace(tzinfo=IST), "execution_id": f"x{t}{iid}", "instrument_id": iid, "symbol": f"S{iid}",
            "quantity": Decimal(str(qty)), "price": Decimal(str(px)), "multiplier": Decimal(mult),
            "commission": Decimal(str(comm)), "currency": "INR", "side": "BUY" if qty > 0 else "SELL"}


@pytest.fixture
def legacy(monkeypatch, db):
    inst = fake_legacy()
    events = [ev(datetime(2026, 11, 16, 10, 0), 1, -65, 100.0), ev(datetime(2026, 11, 16, 10, 0, 4), 2, 65, 40.0)]
    monkeypatch.setattr(S, "legacy_events", lambda i: list(events))
    monkeypatch.setattr(R, "legacy_events", lambda i: list(events))
    monkeypatch.setattr(S, "all_instances", lambda: [inst])
    monkeypatch.setattr(R, "all_instances", lambda: [inst])
    monkeypatch.setattr(R, "settle_expired_legs", lambda i, d: 0)
    monkeypatch.setattr(S, "bar_quality", lambda *a: {"bars_expected": 0, "bars_evaluated": 0, "bar_coverage": None,
                                                     "not_evaluated_bars": 0, "duplicate_rows": 0})
    monkeypatch.setattr(S, "unattributed_fills", lambda i: 0)
    return inst, events


def test_unrealised_is_cost_to_close_at_bid_ask(legacy, monkeypatch):
    inst, _ = legacy
    now = timezone.now()
    monkeypatch.setattr(R, "_quote_legs", lambda i, b: {1: {"bid": 79.0, "ask": 80.0, "observed_at": now.isoformat()},
                                                        2: {"bid": 30.0, "ask": 31.0, "observed_at": now.isoformat()}})
    out = R.record(close=False, now=datetime(2026, 11, 16, 11, 0))
    assert out["snapshots"] == 1, out
    s = ScPnlSnapshot.objects.get()
    # short S1 at 100 bought back at the ask 80 -> +20 x 65; long S2 at 40 sold at the bid 30 -> -10 x 65
    assert s.unrealised == pytest.approx(20 * 65 - 10 * 65)
    assert s.commissions_cum == pytest.approx(72) and s.realised_net == pytest.approx(-72)
    assert s.mark_source == "BID_ASK" and s.mark_quality == "FRESH" and s.fills_cum == 2


def test_stale_quotes_carry_the_last_good_mark(legacy, monkeypatch):
    now = timezone.now()
    monkeypatch.setattr(R, "_quote_legs", lambda i, b: {1: {"bid": 79.0, "ask": 80.0, "observed_at": now.isoformat()},
                                                        2: {"bid": 30.0, "ask": 31.0, "observed_at": now.isoformat()}})
    R.record(now=datetime(2026, 11, 16, 11, 0))
    monkeypatch.setattr(R, "_quote_legs", lambda i, b: {1: {"bid": None, "ask": None, "observed_at": None}})
    R.record(now=datetime(2026, 11, 16, 11, 5))
    last = ScPnlSnapshot.objects.order_by("ts").last()
    assert last.mark_quality == "STALE" and last.mark_source == "CARRIED" and last.unrealised == pytest.approx(650)


def test_close_snapshot_retries_then_settles(legacy, monkeypatch):
    monkeypatch.setattr(R, "_quote_legs", lambda i, b: {1: {"bid": None, "ask": None, "last": 81.0, "observed_at": None},
                                                        2: {"bid": None, "ask": None, "last": 29.0, "observed_at": None}})
    d = date(2026, 11, 16)
    close = datetime.combine(d, Calendar().session_close(d))
    assert R.record(close=True, now=close + timedelta(minutes=2))["snapshots"] == 0          # retry
    out = R.record(close=True, now=close + timedelta(minutes=21))
    s = ScPnlSnapshot.objects.get(is_close=True)
    assert out["snapshots"] == 1 and s.mark_source == "SETTLEMENT" and s.unrealised == pytest.approx((100 - 81) * 65 + (29 - 40) * 65)


def _snap(key, d, pnl, close=True, quality="FRESH", source="BID_ASK"):
    ScPnlSnapshot.objects.create(instance_key=key, mode="PAPER", ts=datetime.combine(d, time(15, 45)).replace(tzinfo=IST),
                                 session_date=d, running_pnl=pnl, realised_gross=0, realised_net=-72.0, unrealised=pnl + 72,
                                 commissions_cum=72, fills_cum=2, open_positions=1, mark_source=source, mark_quality=quality,
                                 is_close=close)


def test_end_of_day_run_scores_tier_1_and_is_idempotent(legacy):
    inst, _ = legacy
    I.set_capital(inst.key, 200000, date(2026, 11, 2), "tester", "INR")
    cal = Calendar()
    days = cal.trading_days(date(2026, 11, 2), date(2026, 11, 18))
    for i, d in enumerate(days):
        if d != date(2026, 11, 12):                                   # one missing day is carried forward
            _snap(inst.key, d, -72.0 + 100 * i)
    out = S.run(as_of=date(2026, 11, 18), trigger="test")
    r = ScResult.objects.get(run__run_id=out["run_id"])
    assert r.error == "" and r.data_tier == 1 and r.capital == 200000
    assert r.measures["cagr"]["status"] == "Insufficient data" and r.measures["absolute_return"]["status"] == "OK"
    assert r.data_quality["carried_forward_days"] == 1
    assert r.data_quality["reconciliation"]["ok"] is True
    assert "2026-11-10" not in [str(x) for x in r.run.equity.values_list("date", flat=True)]       # NSE holiday
    second = S.run(as_of=date(2026, 11, 18), trigger="test")
    assert ScRun.objects.get(run_id=out["run_id"]).status == "SUPERSEDED"
    assert ScRun.objects.get(run_id=second["run_id"]).status == "COMPLETED"


def test_no_capital_means_no_return_measures(legacy):
    inst, _ = legacy
    _snap(inst.key, date(2026, 11, 17), 10.0)
    out = S.run(as_of=date(2026, 11, 18), trigger="test")
    r = ScResult.objects.get(run__run_id=out["run_id"])
    assert r.measures["cagr"]["status"] == "Capital not configured" and r.measures["cagr"]["value"] is None
    assert r.measures["profit_factor"]["status"] == "Insufficient data"                 # trade measures still computed


def test_one_failing_instance_does_not_stop_the_others(legacy, monkeypatch):
    inst, _ = legacy
    broken = fake_legacy("legacy:2")
    monkeypatch.setattr(S, "all_instances", lambda: [broken, inst])
    real = S.score

    def score(i, *a):
        if i.key == "legacy:2":
            raise RuntimeError("boom")
        return real(i, *a)
    monkeypatch.setattr(S, "score", score)
    I.set_capital(inst.key, 200000, date(2026, 11, 2), "tester", "INR")
    _snap(inst.key, date(2026, 11, 17), 10.0)
    out = S.run(as_of=date(2026, 11, 18), trigger="test")
    by = {x["instance_key"]: x["ok"] for x in out["results"]}
    assert by == {"legacy:2": False, "legacy:1": True}


def test_unreconciled_instance_is_flagged(legacy):
    inst, _ = legacy
    I.set_capital(inst.key, 200000, date(2026, 11, 2), "tester", "INR")
    ScPnlSnapshot.objects.create(instance_key=inst.key, mode="PAPER", ts=datetime(2026, 11, 17, 15, 45, tzinfo=IST),
                                 session_date=date(2026, 11, 17), running_pnl=0, realised_gross=0, realised_net=500.0,
                                 unrealised=0, commissions_cum=0, fills_cum=0, open_positions=0, mark_source="NONE",
                                 mark_quality="NO_POSITION", is_close=True)
    out = S.run(as_of=date(2026, 11, 18), trigger="test")
    r = ScResult.objects.get(run__run_id=out["run_id"])
    assert r.data_quality["reconciliation"]["ok"] is False and any("Unreconciled" in n for n in r.notes)


def test_usd_instance_has_no_assumed_risk_free_rate(legacy, monkeypatch):
    inst = fake_legacy(currency="USD")
    monkeypatch.setattr(S, "all_instances", lambda: [inst])
    I.set_capital(inst.key, 10000, date(2026, 11, 2), "tester", "USD")
    _snap(inst.key, date(2026, 11, 17), 10.0)
    out = S.run(as_of=date(2026, 11, 18), trigger="test")
    r = ScResult.objects.get(run__run_id=out["run_id"])
    assert r.measures["sharpe"]["value"] is None and "Risk-free rate not configured" in r.measures["sharpe"]["status"]


def test_engine_strategy_uses_engine_positions(db):
    from apps.strategy_engine.models import EngineFill, EnginePosition
    t0 = datetime(2026, 11, 16, 10, 0, tzinfo=IST)
    EnginePosition.objects.create(position_id="POS-A", strategy="iron_condor", mode="PAPER", opened_at=t0, status="CLOSED",
                                  entry_order_ref="FF-a", exit_order_ref="POS-A-X1", exit_rule="FAVOURABLE_PROFIT_LOCK",
                                  legs=[], entry_net=30.0, quantity=65, multiplier=1.0, exit_plan={}, max_loss=4000,
                                  closed_at=t0 + timedelta(days=1), gross_pnl=1300.0, realised_pnl=1156.0, detail={})
    for i, ref in enumerate(["FF-a", "FF-a", "POS-A-X1", "POS-A-X1"]):
        EngineFill.objects.create(exec_id=f"E{i}", order_ref=ref, ts=t0, symbol="N", con_id=str(i % 2), side="SLD" if i in (0, 3) else "BOT",
                                  quantity=65, price=10.0, commission=36.0)
    snap = R.engine_snapshot("iron_condor", "PAPER", I.get_settings())
    assert snap["realised_net"] == pytest.approx(1156) and snap["commissions_cum"] == pytest.approx(144)
    trades, rebuild = S.engine_trades("iron_condor", "PAPER", datetime(2026, 11, 18, 16, 0))
    assert len(trades) == 1 and trades["pnl_net"].iloc[0] == pytest.approx(1156) and trades["fees"].iloc[0] == pytest.approx(144)
    keys = {i.key: i.modes for i in I.engine_instances()}
    assert keys["engine:iron_condor"] == ["PAPER"] and keys["engine:calendar_call"] == []


def test_calendar_expected_bars_and_sync(db, monkeypatch, settings):
    cal = Calendar(rows=[])
    assert cal.expected_bars(date(2026, 7, 31)) == 76 and cal.expected_bars(date(2026, 8, 3)) == 78
    assert not cal.is_trading_day(date(2026, 11, 24))
    from apps.scorecard import calendar_service as C
    monkeypatch.setattr(C, "_feed_holidays", lambda: {date(2026, 12, 25): "Christmas"})
    monkeypatch.setattr(C, "_ibkr_hours", lambda: {date(2026, 12, 25): (True, time(15, 40)), date(2026, 12, 24): (True, time(15, 30))})
    out = C.sync(days_back=1, days_ahead=60)
    assert out["conflicts"] == 1
    x = NseTradingDay.objects.get(date=date(2026, 12, 25))
    assert not x.is_trading_day and "holiday list is used" in x.conflict
    assert NseTradingDay.objects.get(date=date(2026, 12, 24)).session_close == time(15, 30)       # IBKR's actual close


def test_tick_skips_non_trading_days(db, monkeypatch):
    from apps.scorecard import tasks
    monkeypatch.setattr(R, "now_ist", lambda: datetime(2026, 11, 24, 11, 0))
    assert tasks.tick() == {"skipped": "not a trading day"}


# ------------------------------------------------------------------------------------------- API
API = "/api/v1/scorecard/"


def test_api_empty_state_and_notebook_schema(client, db):
    assert client.get(API + "summary/").json()["ok"]
    j = client.get(API + "scorecard-json/").json()
    assert j["schema_version"] == "1.0" and j["example_data"] is False and j["strategies"] == []
    assert client.get(API + "settings/").json()["data"]["settings"]["risk_free"] == {"INR": 0.053}


def test_api_capital_needs_key_and_is_audited(client, db, monkeypatch):
    monkeypatch.setattr(I, "all_instances", lambda: [fake_legacy()])
    body = json.dumps({"instance_key": "legacy:1", "capital": 250000, "effective_from": "2026-11-01"})
    assert client.post(API + "capital/", data=body, content_type="application/json").status_code == 400
    r = client.post(API + "capital/", data=body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="c1")
    assert r.status_code == 200
    assert I.capital_series("legacy:1") == [(date(2026, 11, 1), 250000.0, "CONFIGURED")]


# ------------------------------------------------------------------------------------------- guard
RUNTIME = [p for p in (Path(__file__).resolve().parents[2] / "apps" / "scorecard").rglob("*.py") if "migrations" not in p.parts]


@pytest.mark.parametrize("path", RUNTIME, ids=lambda p: p.name)
def test_no_synthetic_data_in_runtime_code(path):
    code = "\n".join(l for l in path.read_text(encoding="utf-8").split("\n") if not l.strip().startswith("#"))
    assert not re.search(r"default_rng|np\.random|random\.(random|uniform|gauss)|build_example|RUN_EXAMPLE\s*=", code)
    assert not re.search(r"^\s*(from|import)\s+tests\b", code, re.M)
    assert "DEFAULT_CAPITAL" not in code and not re.search(r"bors+2_?00_?000b", code)
