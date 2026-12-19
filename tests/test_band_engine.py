from datetime import date, datetime
import pytest
from apps.strategies.option_analytics.band_engine import *

D17 = date(2026, 12, 17)

def store17():
    s = BandStore(); s.put(build_band(D17, 25652.0, 235 / 0.75, 25246, 25835, now=datetime(2026, 12, 17, 9, 0))); return s

def test_band_values():
    b = store17().get(D17)
    assert round(b.sup) == 25417 and round(b.res) == 25887

def test_1005_reentry_blocked():
    cd = CooldownBook(); cd.record_stop("IRON_CONDOR", datetime(2026, 12, 17, 10, 0))
    c = Candidate(25400, 25600, 25350, 25650, 40.0, 0.2611, -239.15, 22.59)
    r = entry_gate(store17(), datetime(2026, 12, 17, 10, 5), 25521.7, c, cd)
    assert not r.allowed and "COOLDOWN_AFTER_STOP" in r.reasons
    assert any(x.startswith("EV_NOT_POSITIVE") for x in r.reasons)

def test_good_candidate_passes():
    s = BandStore(); s.put(build_band(D17, 25652.0, 313.33, 25420, 25880, now=datetime(2026, 12, 17, 9, 0)))
    c = Candidate(25400, 25900, 25300, 26000, 18.0, 0.62, 450.0, 41.0)
    r = entry_gate(s, datetime(2026, 12, 17, 10, 5), 25650, c, CooldownBook())
    assert r.allowed, r.reasons

def test_stale_band_blocks():
    r = entry_gate(BandStore(), datetime(2026, 12, 17, 10, 5), 25650, Candidate(1, 2, 0, 3, 1, .9, 1, 99), CooldownBook())
    assert not r.allowed and r.reasons == ["BAND_STALE"]

def _gate_and_pos(credit=40.0):
    s = store17(); g = ExitGate(s)
    p = OpenPosition(s.get(D17).band_id, 25400, 25900, 25300, 26000, credit, 65)
    return g, p

def test_profit_target_70():
    g, p = _gate_and_pos()
    now = datetime(2026, 12, 18, 11, 0)
    assert g.evaluate(p, now, 12.5, True, 25650, False).action == "HOLD"        # 68.75%
    d = g.evaluate(p, now, 12.0, True, 25650, False)                            # 70.0%
    assert d.action == "CLOSE" and d.rule == "PROFIT_TARGET_70" and d.detail["capture"] == 0.7

def test_band_break_beats_stop():
    g, p = _gate_and_pos()
    d = g.evaluate(p, datetime(2026, 12, 18, 11, 0), 75.0, True, 25350, False)
    assert d.rule == "BAND_BREAK_DOWN"

def test_hard_stop_backstop():
    g, p = _gate_and_pos()
    d = g.evaluate(p, datetime(2026, 12, 18, 11, 0), 70.0, True, 25650, False)  # loss 30 >= 0.5*60
    assert d.rule == "HARD_STOP_LOSS"

def test_invalid_marks_defer():
    g, p = _gate_and_pos()
    assert g.evaluate(p, datetime(2026, 12, 18, 11, 0), 12.0, False, 25650, False).action == "DEFER"

def test_expiry_time_exit():
    g, p = _gate_and_pos()
    assert g.evaluate(p, datetime(2026, 12, 22, 14, 45), 30.0, True, 25650, True).rule == "EXPIRY_DAY_TIME_EXIT"

def test_env_override(monkeypatch):
    monkeypatch.setenv("FINFLOCK_BAND_PROFIT_TARGET_CAPTURE", "0.6")
    assert BandEngineConfig.from_env().profit_target_capture == 0.6

def test_marks_bounds():
    now = datetime(2026, 12, 17, 10, 0)
    ok, why = validate_marks(40.35, 50, 65, 40.35 + 8800 / 65, [], now)
    assert not ok and any("OUT_OF_BOUNDS" in w for w in why)

def test_cost_to_close():
    now = datetime(2026, 12, 17, 10, 0)
    legs = [LegQuote("SP", -1, 100, 102, now), LegQuote("LP", 1, 60, 62, now)]
    assert cost_to_close_mid(legs) == 40.0

def test_paper_fill():
    assert paper_fill_price("BUY", 330, 334) == 334 and paper_fill_price("SELL", 330, 334) == 330
