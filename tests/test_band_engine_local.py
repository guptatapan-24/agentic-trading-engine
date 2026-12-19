"""Tests for the local changes made to band_engine.py (see "Local changes" in its header).

The reference tests stay untouched in test_band_engine.py.
"""
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from apps.strategies.option_analytics.band_engine import *

D17 = date(2026, 12, 17)
NOW = datetime(2026, 12, 17, 10, 5)
REPO_ROOT = Path(__file__).resolve().parents[1]


def good_store(computed_at=datetime(2026, 12, 17, 9, 0), put_wall=25420, call_wall=25880):
    # prior close 25652, half width 235 -> support 25417, resistance 25887
    s = BandStore()
    s.put(build_band(D17, 25652.0, 313.33, put_wall, call_wall, now=computed_at))
    return s


def good_candidate(**kw):
    base = dict(short_put=25400, short_call=25900, long_put=25300, long_call=26000,
                credit=18.0, pop=0.62, ev_net_rs=450.0, tqs=41.0)
    base.update(kw)
    return Candidate(**base)


def gate(store=None, cand=None, cfg=DEFAULT_CONFIG, cooldown=None, spot=25650, now=NOW):
    return entry_gate(store or good_store(), now, spot, cand or good_candidate(), cooldown or CooldownBook(), cfg)


def has(result, prefix):
    return any(r.startswith(prefix) for r in result.reasons)


# a. graded fails must not block on their own ---------------------------------------------

# one graded fail: short put sits inside the band (25450 > support 25417)
ONE_GRADED = dict(short_put=25450, long_put=25350)
# a second graded fail: a rich credit with a POP below the break-even odds
TWO_GRADED = dict(ONE_GRADED, credit=55.0, pop=0.50)


def test_one_graded_fail_is_allowed():
    r = gate(cand=good_candidate(**ONE_GRADED))
    assert r.graded == ["SHORTS_INSIDE_BAND"]
    assert r.hard == []
    assert r.allowed


def test_two_graded_fails_are_blocked():
    r = gate(cand=good_candidate(**TWO_GRADED))
    assert sorted(r.graded) == ["NEAR_ATM_LOW_POP", "SHORTS_INSIDE_BAND"]
    assert "TOO_MANY_GRADED_FAILS" in r.hard
    assert not r.allowed


def test_max_graded_fails_zero_blocks_one_graded_fail():
    cfg = replace(DEFAULT_CONFIG, max_graded_fails=0)
    r = gate(cand=good_candidate(**ONE_GRADED), cfg=cfg)
    assert "TOO_MANY_GRADED_FAILS" in r.hard
    assert not r.allowed


# b. a late band is graded, not a block ---------------------------------------------------

def test_late_band_alone_is_allowed_but_reported():
    r = gate(store=good_store(computed_at=datetime(2026, 12, 17, 9, 20)))
    assert "BAND_LATE" in r.reasons
    assert r.allowed, r.reasons


# c. one switch per check -----------------------------------------------------------------

SWITCHES = ["check_hard_scores", "check_cooldown", "check_position", "check_walls", "check_shorts_outside"]


@pytest.mark.parametrize("name", SWITCHES)
def test_switches_default_to_true(name):
    assert getattr(DEFAULT_CONFIG, name) is True


def _cooled_down():
    cd = CooldownBook()
    cd.record_stop("IRON_CONDOR", datetime(2026, 12, 17, 10, 0))
    return cd


def _rolled():
    # a first evaluation on one band, then a second on another band 5 minutes later
    cd = CooldownBook()
    cd.last_eval["IRON_CONDOR"] = ("other-band", datetime(2026, 12, 17, 10, 0))
    return cd


def test_switch_hard_scores():
    cand = good_candidate(ev_net_rs=-1.0, pop=0.10, tqs=1.0)
    on = gate(cand=cand)
    assert has(on, "EV_NOT_POSITIVE") and has(on, "POP_BELOW_FLOOR") and has(on, "TQS_BELOW_THRESHOLD")
    off = gate(cand=cand, cfg=replace(DEFAULT_CONFIG, check_hard_scores=False))
    assert not has(off, "EV_NOT_POSITIVE") and not has(off, "POP_BELOW_FLOOR") and not has(off, "TQS_BELOW_THRESHOLD")


def test_switch_cooldown_stop():
    on = gate(cooldown=_cooled_down())
    assert has(on, "COOLDOWN_AFTER_STOP")
    off = gate(cooldown=_cooled_down(), cfg=replace(DEFAULT_CONFIG, check_cooldown=False))
    assert not has(off, "COOLDOWN_AFTER_STOP") and off.allowed, off.reasons


def test_switch_cooldown_band_roll():
    on = gate(cooldown=_rolled())
    assert has(on, "BAND_ROLLED_RECHECK")
    off = gate(cooldown=_rolled(), cfg=replace(DEFAULT_CONFIG, check_cooldown=False))
    assert not has(off, "BAND_ROLLED_RECHECK") and off.allowed, off.reasons


def test_switch_position():
    on = gate(spot=25450)
    assert has(on, "OFF_CENTRE")
    off = gate(spot=25450, cfg=replace(DEFAULT_CONFIG, check_position=False))
    assert not has(off, "OFF_CENTRE") and off.allowed, off.reasons


def test_switch_walls():
    store = good_store(put_wall=None, call_wall=None)
    on = gate(store=store)
    assert has(on, "NO_PUT_WALL_AT_SUPPORT") and has(on, "NO_CALL_WALL_AT_RESISTANCE")
    off = gate(store=store, cfg=replace(DEFAULT_CONFIG, check_walls=False))
    assert not has(off, "NO_PUT_WALL_AT_SUPPORT") and not has(off, "NO_CALL_WALL_AT_RESISTANCE")
    assert off.allowed, off.reasons


def test_switch_shorts_outside():
    cand = good_candidate(**ONE_GRADED)
    on = gate(cand=cand)
    assert has(on, "SHORTS_INSIDE_BAND")
    off = gate(cand=cand, cfg=replace(DEFAULT_CONFIG, check_shorts_outside=False))
    assert not has(off, "SHORTS_INSIDE_BAND") and off.graded == [] and off.allowed


def test_stale_band_check_has_no_switch_and_always_runs():
    cfg = replace(DEFAULT_CONFIG, **{name: False for name in SWITCHES})
    r = entry_gate(BandStore(), NOW, 25650, good_candidate(), CooldownBook(), cfg)
    assert not r.allowed and r.reasons == ["BAND_STALE"]


def test_all_switches_off_leaves_only_the_stale_check():
    cfg = replace(DEFAULT_CONFIG, **{name: False for name in SWITCHES})
    cand = good_candidate(ev_net_rs=-1.0, pop=0.10, tqs=1.0, **ONE_GRADED)
    r = gate(store=good_store(put_wall=None, call_wall=None), cand=cand, cfg=cfg,
             cooldown=_cooled_down(), spot=25450)
    assert r.hard == [] and r.graded == [] and r.allowed


# d. validation must survive python -O ----------------------------------------------------

def test_validate_rejects_bad_profit_target():
    with pytest.raises(ValueError):
        BandEngineConfig(profit_target_capture=1.5).validate()


@pytest.mark.parametrize("bad", [dict(profit_target_capture=0.0), dict(hard_stop_frac=1.5),
                                 dict(hard_stop_frac=0.0), dict(p_min=0.7, p_max=0.3), dict(p_max=1.5)])
def test_validate_rejects_other_bad_values(bad):
    with pytest.raises(ValueError):
        BandEngineConfig(**bad).validate()


def test_validate_accepts_defaults():
    DEFAULT_CONFIG.validate()


def test_with_profile_rejects_bad_values():
    with pytest.raises(ValueError):
        DEFAULT_CONFIG.with_profile({"band_engine": {"profit_target_capture": 1.5}})


def test_validate_still_raises_under_python_O():
    code = ("from apps.strategies.option_analytics.band_engine import BandEngineConfig\n"
            "try:\n"
            "    BandEngineConfig(profit_target_capture=1.5).validate()\n"
            "except ValueError:\n"
            "    print('RAISED')\n")
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    out = subprocess.run([sys.executable, "-O", "-c", code], cwd=REPO_ROOT, env=env,
                         capture_output=True, text=True)
    assert "RAISED" in out.stdout, out.stdout + out.stderr
