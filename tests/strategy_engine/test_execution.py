"""Automatic execution lifecycle and the execution fixes Q10-Q19, B3, B4 (spec 8, 7)."""
import json
from datetime import timedelta

import pytest

from .fakes import FakeBroker


@pytest.fixture
def rich(make_engine, paper):
    def build(mode="PAPER", auto=("iron_condor",), **kw):
        broker = FakeBroker(price_iv=0.18, **kw)
        e = make_engine(broker)
        e.store.set_setting("execution_mode", mode)
        e.store.set_setting("strategy_modes", {s: "AUTO" for s in auto})
        return e, broker
    return build


def cycle(e, bar=True):
    from apps.strategy_engine.service import _ctx
    run = e.evaluate("scheduled")
    ctx = _ctx(e, run, e.last_ms, bar=bar)
    cfg = e.config()
    rec = e.execution.reconcile(cfg)
    man = e.execution.manage(ctx)
    ent = e.execution.enter(run, e.last_ms, cfg)
    return run, rec, man, ent


def open_condor(e, broker, clock):
    run, _, _, ent = cycle(e)
    assert ent and ent[0]["status"] == "SUBMITTED", ent
    ref = ent[0]["order_ref"]
    spec = broker.placed[-1]
    broker.fill(ref, spec.limit_price)
    e.execution.reconcile(e.config())
    pos = e.store.positions(statuses=("OPEN",))[0]
    return ref, spec, pos


def test_disabled_never_sends(rich):
    e, broker = rich(mode="DISABLED")
    run, _, _, ent = cycle(e)
    ic = run["strategies"]["iron_condor"]["opportunities"][0]
    assert ic["stage"] == "APPROVED_FOR_REVIEW" and "Execution mode DISABLED" in ic["blockers"]
    assert ent == [] and broker.placed == []


def test_paper_entry_is_one_credit_combo_and_fills_open(rich, clock):
    e, broker = rich()
    ref, spec, pos = open_condor(e, broker, clock)
    assert len(spec.legs) == 4 and spec.action == "BUY" and spec.limit_price < 0     # credit combo
    assert spec.quantity == 65                                                       # 1 lot in contracts (Q2)
    assert ref.startswith("FF-iron_condo-20261118-")
    assert pos["entry_net"] == pytest.approx(-spec.limit_price)
    d = json.loads(pos["detail"])
    assert d["mode"] == "PAPER" and d["lot_units"] == 65 and "LEG_PRICES_ALLOCATED_FROM_COMBO_FILL" in d["flags"]
    assert all(l["entry_price"] is not None for l in json.loads(pos["legs"]))


def test_duplicate_and_instance_not_flat_are_refused(rich, clock):
    e, broker = rich()
    open_condor(e, broker, clock)
    clock.advance(minutes=5)
    run, _, _, ent = cycle(e)
    ic = run["strategies"]["iron_condor"]["opportunities"][0]
    # The preserved board's own state machine (S1) rejects first; R3 would block it too.
    assert ic["stage"] == "REJECTED" and any("Instance is FLAT" in b for b in ic["blockers"])
    assert len(broker.placed) == 1


def test_submission_error_is_uncertain_and_blocks_entries(rich, clock):
    e, broker = rich()
    broker.place_raises = RuntimeError("gateway timeout")
    _, _, _, ent = cycle(e)
    assert ent[0]["status"] == "UNCERTAIN"
    clock.advance(minutes=5)
    run = e.evaluate("scheduled")
    assert any(g.startswith("Unreconciled order status") for g in run["execution"]["entry_gates"])


def test_uncertain_order_not_found_becomes_not_submitted(rich, clock):
    """B4: resolved from IBKR after 3x the timeout instead of blocking for ever."""
    e, broker = rich()
    broker.place_raises = RuntimeError("gateway timeout")
    _, _, _, ent = cycle(e)
    clock.advance(seconds=200)
    e.execution.reconcile(e.config())
    assert e.store.order(ent[0]["order_ref"])["status"] == "NOT_SUBMITTED"
    assert e.store.positions(statuses=("DISCARDED",))


def test_rejection_discards_the_pending_position(rich, clock):
    e, broker = rich()
    _, _, _, ent = cycle(e)
    broker.statuses[ent[0]["order_ref"]].update({"status": "Inactive", "log": ["NSE combo not supported"]})
    e.execution.reconcile(e.config())
    assert e.store.order(ent[0]["order_ref"])["status"] == "REJECTED"
    assert e.store.positions(statuses=("DISCARDED",))


def test_unfilled_order_is_cancelled_after_timeout(rich, clock):
    e, broker = rich()
    _, _, _, ent = cycle(e)
    clock.advance(seconds=61)
    e.execution.reconcile(e.config())
    assert broker.cancelled == [ent[0]["order_ref"]]


def test_kill_switch_and_live_without_gates(rich):
    e, broker = rich()
    e.store.set_setting("kill_switch", True)
    run, _, _, ent = cycle(e)
    assert "Global kill switch ON" in run["execution"]["entry_gates"] and ent == []
    e.store.set_setting("kill_switch", False)
    e.store.set_setting("execution_mode", "LIVE")
    mode, why = e.execution.mode()
    assert mode == "DISABLED"
    assert any("FINFLOCK_ALLOW_LIVE" in w for w in why) and any("paper lifecycle" in w for w in why)


def test_delayed_market_data_blocks_entries(rich):
    e, broker = rich(market_data_type=3)
    run, _, _, ent = cycle(e)
    assert "Market data not live" in run["execution"]["entry_gates"] and ent == []


def _blow_out(broker, pos):
    """Quotes that put the condor beyond the 50%-of-max-loss stop."""
    for l in json.loads(pos["legs"]):
        k = (__import__("datetime").date.fromisoformat(str(l["expiry"])[:10]), l["right"], float(l["strike"]))
        broker.quote_overrides[k] = (l["entry_price"] * 6 + 20, l["entry_price"] * 6 + 21) if l["side"] == "SELL" \
            else (l["entry_price"] * 2, l["entry_price"] * 2 + 1)


def test_credit_exit_uses_existing_gate_and_continues_when_disabled(rich, clock):
    """Desk: existing exit numbers; Q13: exits continue after the mode is set to DISABLED; Q16: exits are MKT."""
    e, broker = rich()
    ref, spec, pos = open_condor(e, broker, clock)
    e.store.set_setting("execution_mode", "DISABLED")
    _blow_out(broker, pos)
    clock.advance(minutes=5)
    broker.now = clock.now
    from apps.strategy_engine.service import _ctx
    man = e.execution.manage(_ctx(e, e.last_run, e.last_ms, bar=False))
    assert man == [] and e.store.positions(statuses=("OPEN",))   # 60 s tick: the gate decides once per bar
    man = e.execution.manage(_ctx(e, e.last_run, e.last_ms, bar=True))
    assert man and man[0]["rule"] == "HARD_STOP_LOSS", man
    exit_spec = broker.placed[-1]
    assert exit_spec.order_type == "MKT" and exit_spec.limit_price is None
    assert {l["side"] for l in exit_spec.legs} == {"BUY", "SELL"}
    assert e.store.positions(statuses=("PENDING_EXIT",))


def test_pause_exits_raises_red_alert(rich, clock):
    e, broker = rich()
    open_condor(e, broker, clock)
    pos = e.store.positions(statuses=("OPEN",))[0]
    e.store.set_setting("pause_exits", True)
    _blow_out(broker, pos)
    clock.advance(minutes=5)
    from apps.strategy_engine.service import _ctx
    assert e.execution.manage(_ctx(e, e.last_run, e.last_ms, bar=True)) == []
    assert any(a["level"] == "RED" and "paused" in a["message"] for a in e.store.alerts())


def test_partial_exit_splits_the_position(rich, clock):
    """Q18: P&L booked on the filled quantity only; the remainder stays OPEN."""
    e, broker = rich()
    ref, spec, pos = open_condor(e, broker, clock)
    _blow_out(broker, pos)
    clock.advance(minutes=5)
    from apps.strategy_engine.service import _ctx
    e.execution.manage(_ctx(e, e.last_run, e.last_ms, bar=True))
    xref = broker.placed[-1].order_ref
    broker.statuses[xref].update({"status": "Cancelled", "filled": 25.0, "avg_fill_price": 40.0, "remaining": 40.0})
    e.execution.reconcile(e.config())
    closed = e.store.positions(statuses=("CLOSED",))
    still = e.store.positions(statuses=("OPEN",))
    assert len(closed) == 1 and closed[0]["quantity"] == 25 and closed[0]["parent_id"] == pos["position_id"]
    assert closed[0]["realised_pnl"] == pytest.approx((pos["entry_net"] - 40.0) * 25)
    assert len(still) == 1 and still[0]["quantity"] == 40


def test_commission_reported_later_is_rebooked(rich, clock):
    """B3."""
    e, broker = rich()
    ref, spec, pos = open_condor(e, broker, clock)
    _blow_out(broker, pos)
    clock.advance(minutes=5)
    from apps.strategy_engine.service import _ctx
    e.execution.manage(_ctx(e, e.last_run, e.last_ms, bar=True))
    xref = broker.placed[-1].order_ref
    broker.fill(xref, 30.0)
    broker.execs.append({"exec_id": "E1", "order_ref": xref, "ts": clock.now, "side": "BOT", "shares": 65, "price": 30.0,
                         "symbol": "NIFTY", "con_id": 1, "commission": None})
    e.execution.reconcile(e.config())
    p = e.store.positions(statuses=("CLOSED",))[0]
    gross = (pos["entry_net"] - 30.0) * 65
    assert p["realised_pnl"] == pytest.approx(gross)
    broker.execs[0] = {**broker.execs[0], "commission": 120.0}
    e.execution.reconcile(e.config())
    assert e.store.positions(statuses=("CLOSED",))[0]["realised_pnl"] == pytest.approx(gross - 120.0)


def test_futures_pnl_uses_contracts_filled(make_engine):
    """Q17: price difference x contracts x multiplier (multiplier 1, 65 contracts)."""
    from apps.strategy_engine.core.calendar import now_ist
    e = make_engine()
    e.store.insert_position({"position_id": "POS-F", "strategy": "sma_crossover", "opened_at": now_ist(), "status": "PENDING_EXIT",
                             "entry_order_ref": "FF-e", "exit_order_ref": "POS-F-X1", "legs": json.dumps([{"side": "BUY", "sec_type": "FUT"}]),
                             "entry_net": 25000.0, "quantity": 65, "multiplier": 1.0, "exit_plan": "{}", "max_loss": 1000,
                             "detail": json.dumps({"instrument": "FUTURES", "multiplier": 1.0}), "mode": "PAPER"})
    od = {"order_ref": "POS-F-X1", "purpose": "EXIT", "legs": json.dumps([{"side": "SELL"}])}
    e.execution._on_fill(od, {"avg_fill_price": 25100.0, "filled": 65})
    assert e.store.position("POS-F")["realised_pnl"] == pytest.approx(100 * 65)


def test_flatten_sends_market_exits_even_with_stale_quotes(rich, clock):
    e, broker = rich()
    open_condor(e, broker, clock)
    broker.stale_quotes = True
    from apps.strategy_engine.service import _ctx
    out = e.execution.manage(_ctx(e, e.last_run, e.last_ms), force_rule="EMERGENCY_FLATTEN")
    assert out and out[0]["rule"] == "EMERGENCY_FLATTEN" and broker.placed[-1].order_type == "MKT"


def test_daily_loss_includes_open_marks(rich, clock):
    """Q11: an open position's mark counts toward the daily loss limit."""
    e, broker = rich()
    open_condor(e, broker, clock)
    pos = e.store.positions(statuses=("OPEN",))[0]
    e.store.update_position(pos["position_id"], unrealised_pnl=-20000.0)
    assert e.day_pnl() == pytest.approx(-20000.0)
    clock.advance(minutes=5)
    run = e.evaluate("scheduled")
    assert "Daily loss limit reached" in run["execution"]["entry_gates"]


def test_debit_time_exit_with_stale_quotes_alerts_every_tick(make_engine, clock):
    """Q15."""
    from apps.strategy_engine.core.calendar import now_ist
    from apps.strategy_engine.service import _ctx
    broker = FakeBroker()
    e = make_engine(broker)
    e.evaluate("scheduled")
    exp = "2026-11-20"                                   # two sessions left: the straddle time exit is due
    e.store.insert_position({"position_id": "POS-S", "strategy": "long_atm_straddle", "opened_at": now_ist(), "status": "OPEN",
                             "entry_order_ref": "FF-s", "legs": json.dumps([
                                 {"con_id": 1, "sec_type": "OPT", "expiry": exp, "strike": 25000.0, "right": "C", "side": "BUY"},
                                 {"con_id": 2, "sec_type": "OPT", "expiry": exp, "strike": 25000.0, "right": "P", "side": "BUY"}]),
                             "entry_net": -300.0, "quantity": 65, "multiplier": 1.0,
                             "exit_plan": json.dumps({"type": "debit", "expiry": exp, "exit_sessions_before_expiry": 2}),
                             "max_loss": 20000, "detail": json.dumps({"instrument": "OPTIONS", "mode": "PAPER"}), "mode": "PAPER"})
    broker.stale_quotes = True
    for n in (1, 2):
        e.execution.manage(_ctx(e, e.last_run, e.last_ms))
        assert any("Time exit due, no fresh quotes" in a["message"] and f"{n} ticks" in a["message"] for a in e.store.alerts())
    assert e.store.position("POS-S")["status"] == "OPEN"


def test_equity_rebalance_trade_completes_on_fill(make_engine):
    """Q10."""
    from apps.strategy_engine.core.calendar import now_ist
    e = make_engine()
    e.store.insert_position({"position_id": "POS-R", "strategy": "fixed_weight_rebalance", "opened_at": now_ist(),
                             "status": "PENDING_ENTRY", "entry_order_ref": "FF-r", "legs": json.dumps([{"side": "BUY", "sec_type": "STK"}]),
                             "entry_net": 100.0, "quantity": 10, "multiplier": 1.0, "exit_plan": "{}", "max_loss": None,
                             "detail": json.dumps({"instrument": "EQUITIES"}), "mode": "PAPER"})
    e.execution._on_fill({"order_ref": "FF-r", "purpose": "ENTRY", "legs": json.dumps([{"side": "BUY"}])},
                         {"avg_fill_price": 101.0, "filled": 10})
    assert e.store.position("POS-R")["status"] == "COMPLETED"
    assert not e.open_positions()
