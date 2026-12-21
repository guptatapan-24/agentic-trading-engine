"""Strategy behaviour, the RPS selector fixes, risk Q12 and the board regression against the analysts' reference
(spec 6, 7, 11.2)."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from .fakes import FakeBroker, FakeScores

REF = Path(__file__).resolve().parents[2] / "docs" / "strategy-engine" / "reference" / "finflock_strategy_engine.py"


@pytest.fixture(scope="module")
def reference():
    spec = importlib.util.spec_from_file_location("finflock_reference", REF)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["finflock_reference"] = mod
    spec.loader.exec_module(mod)
    # The analysts' file still has the 15:40-from-3-Aug rule. NSE closes at 15:30 (O4), so the reference is compared
    # with its close pinned to 15:30; the reference file itself stays unchanged.
    mod.CLOSE_CHANGE_DATE = mod.date.max
    return mod


def test_board_pcs_ccs_ic_decisions_equal_the_reference(make_engine, reference, clock):
    """11.2: same snapshot, chain and registry -> identical structure decisions, candidates, check results and ranks."""
    from apps.strategy_engine.core import legacy_board as ours
    from apps.strategy_engine.core.config import Config
    e = make_engine(FakeBroker(price_iv=0.16))
    run = e.evaluate("scheduled")
    ms = e.last_ms
    cfg = e.config()
    cfg.registry["lot_size"]["value"] = ms.lot_size()
    cfg.registry["strike_step"]["value"] = ms.chain["strike_step"]
    cfg.registry["economics"]["nlv_inr"]["value"] = run["budget_nlv"]
    reg = json.loads(json.dumps(cfg.registry, default=str))
    tqs = FakeScores(tqs=55.0)

    def board(mod, Cfg):
        c = Cfg(reg, rollout_stage=1, run_mode="SHADOW")
        d = ms.daily
        snap = mod.MarketSnapshot(
            scenario_id="live", provenance="IBKR", as_of=ms.as_of, spot=ms.spot, spot_ts=ms.spot_ts,
            session_open=ms.intraday[0].open, session_high=max(b.high for b in ms.intraday),
            session_low=min(b.low for b in ms.intraday), daily_closes=[(b.ts.date(), b.close) for b in d[-10:]],
            anchor_close=d[-1].close, anchor_date=d[-1].ts.date(), atr=45.0, atr_asof=d[-1].ts.date(), atr_multiplier=0.75,
            iv_score=50.0, rps=60.0, realised_vol=0.1, iv_change_pct=None,
            atm_iv_by_expiry={x: ms.atm_iv(x) for x in ms.chain["expirations"][:4]},
            trading_days=ms.calendar.trading_days(d[0].ts.date(), ms.as_of.date().replace(month=12, day=31)), holidays=[],
            events=[], events_asof=ms.as_of.date(), expiries=[x for x in ms.chain["expirations"] if x > ms.as_of.date()][:3])
        inst = [mod.InstanceStatus(i, i, p, [s], mod.InstanceState.FLAT, True, [], None, None) for i, s, p in
                (("pcs", "PUT_CREDIT_SPREAD", "AGGRESSIVE"), ("ccs", "CALL_CREDIT_SPREAD", "AGGRESSIVE"), ("ic", "IRON_CONDOR", "CONSERVATIVE"))]
        regime = {"regime": "RANGE", "reason": [], "permitted_structures": ["IRON_CONDOR"], "nodes": {}, "supporting": {}}
        quotes = [mod.OptionQuote(q.expiry, q.strike, q.right, q.bid, q.ask, q.iv, q.oi, q.volume, q.quote_ts) for q in ms.quotes]
        mc = mod.market_checks(snap, c)
        structs = mod.evaluate_structures(snap, regime, mc, inst, c)
        cands = mod.legacy_generate_candidates(snap, quotes, structs, c, tqs)
        rows = [{"candidate": x, "status": mod.candidate_status(x)[0], "checks": mod.candidate_status(x)[1]} for x in cands]
        mod.legacy_rank(rows)
        return [(r["candidate"].candidate_id, r["status"].value, r.get("rank"),
                 [(k.rule_id, k.status.value, k.mode.value) for k in r["checks"]],
                 round(r["candidate"].metrics.get("net_ev_inr") or 0, 6)) for r in rows]

    from types import SimpleNamespace
    from apps.strategy_engine.core import models as om
    ns = SimpleNamespace(**{**{k: getattr(om, k) for k in dir(om) if not k.startswith("__")},
                            **{k: getattr(ours, k) for k in dir(ours) if not k.startswith("__")}})
    mine = board(ns, Config)
    theirs = board(reference, reference.Config)
    assert mine and mine == theirs


def _rich(make_engine, **modes):
    e = make_engine(FakeBroker(price_iv=0.18))
    e.store.set_setting("strategy_modes", modes)
    return e


def test_selector_uses_an_off_peer_but_never_executes_it(make_engine):
    """Q7."""
    e = _rich(make_engine, iron_condor="OFF")
    run = e.evaluate("scheduled")
    ic = run["strategies"]["iron_condor"]
    assert ic["peer_only"] and ic["explanation"].startswith("Strategy OFF: evaluated only")
    assert all("Strategy mode OFF" in o["blockers"] for o in ic["opportunities"] if o["stage"] == "APPROVED_FOR_REVIEW")
    sel = run["strategies"]["rps_auto_selector"]["opportunities"]
    assert sel and sel[0]["source_strategy"] in ("iron_condor", "iron_butterfly", "calendar_call")


def test_selector_and_peer_on_auto_queue_the_legs_once(make_engine, paper):
    """Q8: one leg set per cycle; ties go to the selector."""
    e = _rich(make_engine, iron_condor="AUTO", rps_auto_selector="AUTO")
    e.store.set_setting("execution_mode", "PAPER")
    run = e.evaluate("scheduled")
    assert len(run["execution_queue"]) == 1 and run["execution_queue"][0].startswith("rps_auto_selector:")
    ic = run["strategies"]["iron_condor"]["opportunities"][0]
    assert any("Same legs already queued" in b for b in ic["blockers"])


def test_selector_position_thesis_uses_the_held_structure():
    """B1."""
    from apps.strategy_engine.core.strategies.exits import _regime_invalidation
    pos = {"strategy": "rps_auto_selector", "detail": json.dumps({"source_strategy": "put_credit_spread"})}
    ctx = type("C", (), {"regime": {"confirmed": "STRONG_DOWNTREND", "observed": "STRONG_DOWNTREND"}})()
    assert "Put Credit Spread" in _regime_invalidation(pos, ctx)


def test_unpriceable_butterfly_is_shown_awaiting_data(make_engine):
    """B8."""
    broker = FakeBroker()
    e = make_engine(broker)
    broker.quote_overrides = {}
    from datetime import date
    for k in range(24000, 26050, 50):
        broker.quote_overrides[(date(2026, 11, 23), "C", float(k))] = (None, None)
    run = e.evaluate("scheduled")
    ib = [o for o in run["strategies"]["iron_butterfly"]["opportunities"] if "23Nov" in o["candidate_id"]]
    assert ib and ib[0]["stage"] == "AWAITING_DATA"


def test_no_lot_from_ibkr_makes_options_unavailable(make_engine):
    """Q1: never 65 as a fallback."""
    e = make_engine(FakeBroker(lot=None))
    run = e.evaluate("scheduled")
    assert run["lot_size"] is None
    assert run["strategies"]["iron_condor"]["explanation"].startswith("Unavailable")


def test_policy_blocks_open_ended_risk(make_engine):
    """6.4: futures and the cash-secured put stop at R1 / their own loss budget; momentum cannot size one lot."""
    from .fakes import trend_bars
    b = trend_bars()
    e = make_engine(FakeBroker(daily=b, spot=b[-1].close - 10))
    run = e.evaluate("scheduled")
    fut = [o for sid in ("donchian_breakout", "sma_crossover", "rsi_mean_reversion", "vol_target_momentum")
           for o in run["strategies"][sid]["opportunities"]]
    for o in fut:
        r1 = next(c for c in o["risk_checks"] if c["rule_id"] == "R1")
        assert r1["status"] == "FAIL" and o["stage"] in ("REJECTED", "VALIDATED")
    csp = run["strategies"]["cash_secured_put"]["opportunities"]
    assert csp and all(o["stage"] in ("REJECTED", "VALIDATED", "AWAITING_DATA") for o in csp)
    fw = run["strategies"]["fixed_weight_rebalance"]
    assert fw["explanation"] == "No target portfolio configured"


def test_one_sided_limit_counts_neutral_structures(make_engine):
    """Q12."""
    from apps.strategy_engine.core.risk import RiskManager
    from apps.strategy_engine.core.strategies import Opportunity
    e = make_engine()
    cfg = e.config()
    ctx = type("C", (), {"budget_nlv": 600000.0, "ms": type("M", (), {"account": {"AvailableFunds": 1e6}})(), "queued": []})()
    live = [{"status": "OPEN", "strategy": "iron_condor", "max_loss": 60000.0, "legs": "[]", "detail": json.dumps({"direction": "NEUTRAL"})}]
    opp = Opportunity("x", "put_credit_spread", "OPTIONS", "", [], 65, 1, 1.0, 50000.0, 1, 50000.0, 0, 0.6, 0.1, True, [], {},
                      direction="LONG")
    r5 = next(c for c in RiskManager(cfg).check(opp, ctx, live, 0.0) if c.rule_id == "R5")
    assert r5.observed == 110000 and r5.status.value == "FAIL"          # 60k neutral + 50k long > 18% of 6 lakh
