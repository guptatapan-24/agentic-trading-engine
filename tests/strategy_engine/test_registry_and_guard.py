"""Registry, profiles, the strategy-regime matrix and the no-simulation guard (spec 4.3, 6.1, 11.3)."""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "apps" / "strategy_engine"


def test_registry_is_the_analyst_registry():
    from apps.strategy_engine.core.config import load_registry
    r = load_registry()
    assert r["version"] == "ffe-config-2.0.0" and r["rollout_stage_default"] == 1
    v = lambda *p: (lambda n: n["value"])(__import__("functools").reduce(lambda a, k: a[k], p, r))
    assert v("capital", "policy_capital_inr") == 600000
    assert v("capital", "max_positions") == 3 and v("capital", "lots_per_position") == 1
    assert v("capital", "defined_risk_only") is True and v("capital", "close_expiring_by") == "15:00"
    assert (v("capital", "max_loss_pct_nlv"), v("capital", "combined_max_loss_pct_nlv"), v("capital", "one_sided_max_loss_pct_nlv"),
            v("capital", "margin_use_max_pct_nlv"), v("capital", "daily_loss_limit_pct_nlv")) == (0.06, 0.2, 0.18, 0.4, 0.03)
    assert v("execution", "mode") == "DISABLED" and v("execution", "entry_window_end") == "14:30"
    assert v("execution", "max_quote_age_at_submit_seconds") == 15 and v("execution", "max_spread_pct_at_submit") == 0.05
    assert v("regime_engine", "confirmation_evaluations") == 2 and v("regime_engine", "min_confidence") == 0.55
    assert v("random_seed") == 20261115 and v("breach_simulation_paths") == 10000
    for undefined in [("regime", "iv_jump_threshold"), ("regime", "iv_rv_min_ratio"), ("strikes", "oi_wall_rule"),
                      ("economics", "ic_min_side_credit_share"), ("economics", "min_net_ev_to_max_loss")]:
        node = r[undefined[0]][undefined[1]]
        assert node["value"] is None and node["status"] == "UNDEFINED"
    assert r["strategies"]["fixed_weight_rebalance"]["target_weights"]["value"] == {}


def test_profiles_come_from_the_live_presets_file(db):
    from apps.strategy_engine.service import build_engine
    e = build_engine(gateway=None)
    cons = e.config().profile("CONSERVATIVE")
    presets = json.loads((ROOT.parent / "strategies" / "risk_profile_presets.json").read_text(encoding="utf-8"))["profiles"]
    assert cons["rps_entry_floor"] == presets["CONSERVATIVE"]["rps_entry_floor"]
    assert cons["rps_tqs_threshold"] == presets["CONSERVATIVE"]["rps_tqs_threshold"]


def test_lot_and_strike_step_never_fall_back(db):
    from apps.strategy_engine.service import build_engine
    cfg = build_engine(gateway=None).config()
    assert cfg.value("lot_size") is None and cfg.value("strike_step") is None


MATRIX = {  # spec 6.1: suitable / conditional per strategy
    "rps_auto_selector": ({"STRONG_UPTREND", "WEAK_UPTREND", "STRONG_DOWNTREND", "WEAK_DOWNTREND", "RANGE_BOUND", "LOW_VOLATILITY"}, set()),
    "put_credit_spread": ({"STRONG_UPTREND", "WEAK_UPTREND"}, {"RANGE_BOUND", "LOW_VOLATILITY"}),
    "call_credit_spread": ({"STRONG_DOWNTREND", "WEAK_DOWNTREND"}, {"RANGE_BOUND", "LOW_VOLATILITY"}),
    "delta_put_credit_spread": ({"STRONG_UPTREND", "WEAK_UPTREND"}, {"RANGE_BOUND"}),
    "iron_condor": ({"RANGE_BOUND", "LOW_VOLATILITY"}, set()),
    "iron_butterfly": ({"RANGE_BOUND", "LOW_VOLATILITY"}, set()),
    "cash_secured_put": ({"STRONG_UPTREND", "WEAK_UPTREND"}, {"RANGE_BOUND"}),
    "calendar_call": ({"WEAK_UPTREND", "RANGE_BOUND", "LOW_VOLATILITY"}, set()),
    "long_atm_straddle": ({"LOW_VOLATILITY", "BREAKOUT_TRANSITION"}, {"RANGE_BOUND"}),
    "donchian_breakout": ({"STRONG_UPTREND", "STRONG_DOWNTREND", "BREAKOUT_TRANSITION"}, {"WEAK_UPTREND", "WEAK_DOWNTREND"}),
    "sma_crossover": ({"STRONG_UPTREND", "WEAK_UPTREND", "STRONG_DOWNTREND", "WEAK_DOWNTREND"}, {"BREAKOUT_TRANSITION"}),
    "rsi_mean_reversion": ({"WEAK_UPTREND", "WEAK_DOWNTREND", "RANGE_BOUND"}, {"LOW_VOLATILITY"}),
    "vol_target_momentum": ({"STRONG_UPTREND", "WEAK_UPTREND", "STRONG_DOWNTREND", "WEAK_DOWNTREND"}, {"HIGH_VOLATILITY", "BREAKOUT_TRANSITION"}),
}


def test_strategy_regime_matrix_matches_the_vision_board():
    from apps.strategy_engine.core.regime import REGIMES
    from apps.strategy_engine.core.strategies import STRATEGIES, regime_fit
    assert len(STRATEGIES) == 14
    for sid, (suit, cond) in MATRIX.items():
        for reg in REGIMES:
            want = "SUITABLE" if reg in suit else "CONDITIONAL" if reg in cond else "UNSUITABLE"
            assert regime_fit(sid, reg)["fit"] == want, (sid, reg)
    assert all(regime_fit("fixed_weight_rebalance", r)["fit"] == "SUITABLE" for r in REGIMES)


# ------------------------------------------------------------------------- no-simulation guard (spec 11.3)
RUNTIME = [p for p in ROOT.rglob("*.py") if "migrations" not in p.parts]


@pytest.mark.parametrize("path", RUNTIME, ids=lambda p: str(p.relative_to(ROOT)))
def test_runtime_code_has_no_simulation_paths(path):
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"^\s*(from|import)\s+tests\b", text, re.M), "runtime imports the test package"
    assert "FakeBroker" not in text and "fakes" not in text
    code = "\n".join(l for l in text.split("\n") if not l.strip().startswith("#"))
    assert not re.search(r"\b(random\.(random|uniform|gauss|randint)|np\.random\.(rand|randn|normal|uniform)\()", code), \
        "random market data generator"
    assert not re.search(r"\b(demo_mode|mock_data|sample_data|SAMPLE_|DEMO_)\b", code, re.I)
    # hard-coded spot / lot / step / IV fallbacks
    assert not re.search(r"\bor\s+(65|75|50|25000|0\.1[0-9]?)\b", code), "hard-coded fallback value"


def test_only_the_seeded_breach_model_uses_a_random_generator():
    users = [p.name for p in RUNTIME if "default_rng" in p.read_text(encoding="utf-8")]
    assert users == ["pricing.py"]
