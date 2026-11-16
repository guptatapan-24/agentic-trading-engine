"""Strategy Selection board: regime-first, shadow-only selection (strategy_selection.md).

Covers the analyst's prototype scenarios (range, 6 Nov up-trend, stale anchor, event day, pending/open, data
gaps, stage 3) re-run against OUR implementation, plus engine agreement (the board's engine_template legs and
TQS are the engine's own), frozen-input re-evaluation, the API, settlement and non-interference.
"""
import json
import math
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.db.models.signals import pre_save
from django.test import override_settings
from django.utils import timezone

from apps.strategies.option_templates import COMMON_DEFAULTS
from apps.strategy_selection import pipeline, registry, services, snapshot
from apps.strategy_selection.costs import _fill, economics, round_trip_costs
from apps.strategy_selection.freshness import build_trading_days, trading_dte
from apps.strategy_selection.inputs import ChainQuote, EventItem, InstanceView, MarketInputs, OpenPosition
from apps.strategy_selection.probability import itm_breach, payoff_stats, touch_breach
from apps.strategy_selection.registry import Config, ConfigRejected

IST = ZoneInfo("Asia/Kolkata")
HOLIDAYS = {date(2026, 11, 10), date(2026, 11, 24)}
EXPIRIES = [date(2026, 11, 17), date(2026, 11, 23), date(2026, 12, 1)]


@pytest.fixture(autouse=True)
def fast_paths(monkeypatch):
    """Fewer Monte Carlo paths keep the suite fast; the logic is unchanged."""
    original = registry._registry()
    patched = json.loads(json.dumps(original))
    patched["parameters"]["breach_simulation_paths"]["value"] = 1500
    patched["parameters"]["breach_steps_per_trading_day"]["value"] = 12
    monkeypatch.setattr(registry, "_registry", lambda: patched)


# ---------------------------------------------------------------- synthetic market (SIMULATED, tests only)
def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _bs(spot, strike, years, iv, right, r=0.068, q=0.012):
    d1 = (math.log(spot / strike) + (r - q + 0.5 * iv * iv) * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    if right == "C":
        price = spot * math.exp(-q * years) * _ncdf(d1) - strike * math.exp(-r * years) * _ncdf(d2)
        delta = math.exp(-q * years) * _ncdf(d1)
    else:
        price = strike * math.exp(-r * years) * _ncdf(-d2) - spot * math.exp(-q * years) * _ncdf(-d1)
        delta = math.exp(-q * years) * (_ncdf(d1) - 1)
    return max(price, 0.05), delta


def _chain(spot, as_of, iv=0.14, count=21, step=50, age_s=30.0, missing=(), stale=()):
    quotes, rows_by_expiry = [], {}
    atm = round(spot / step) * step
    for expiry in EXPIRIES:
        years = (datetime.combine(expiry, datetime.min.time(), tzinfo=IST).replace(hour=15, minute=30) - as_of).total_seconds() / (365 * 86400)
        rows = []
        for i in range(count):
            strike = atm + step * (i - count // 2)
            for right in ("C", "P"):
                if (expiry, right, strike) in missing:
                    continue
                price, delta = _bs(spot, strike, years, iv, right)
                half = max(0.05, 0.01 * price)
                age = 900.0 if (expiry, right, strike) in stale else age_s
                observed = as_of - timedelta(seconds=age)
                row = {"conid": f"{expiry:%m%d}{strike}{right}", "right": right, "strike": Decimal(str(strike)),
                       "bid": Decimal(str(round(price - half, 2))), "ask": Decimal(str(round(price + half, 2))),
                       "price": Decimal(str(round(price, 2))), "oi": 5000, "volume": 1000,
                       "iv": Decimal(str(iv)), "delta": Decimal(str(round(delta, 4))), "expiration": expiry,
                       "lot_size": "65", "observed_at": observed.isoformat(),
                       "chain_definition": {"multiplier": "1", "trading_class": "NIFTY", "exchange": "NSE"}}
                rows.append(row)
                quotes.append(ChainQuote(expiry, right, float(strike), float(row["bid"]), float(row["ask"]), iv,
                                         float(row["delta"]), 5000, 1000, age, row["conid"], row))
        rows_by_expiry[expiry] = rows
    return quotes, rows_by_expiry


def market(*, spot=25210.0, closes=None, anchor=date(2026, 11, 13), events=(), events_ok=True, as_of=None,
           session=(25170.0, 25260.0, 25155.0), atr=335.0, **chain_kw):
    as_of = as_of or datetime(2026, 11, 16, 11, 35, tzinfo=IST)
    quotes, rows = _chain(spot, as_of, **chain_kw)
    closes = closes or [(date(2026, 11, 11), 25080.0), (date(2026, 11, 12), 25120.0), (date(2026, 11, 13), 25150.0)]
    obs = {"rps_base": 54.0, "hv20": 0.11, "realized_volatility_20": 0.11, "expected_move": 210.0,
           "event_risk": 0.0, "pir": 1.25, "event_expiry_gap_sessions": 1.0, "support": closes[-1][1] - 0.75 * atr,
           "resistance": closes[-1][1] + 0.75 * atr, "atr14_daily": atr, "data_quality_ok": True,
           "event_risk_data_available": False, "iv_rank_252": None, "atm_iv": 0.14}
    return MarketInputs(
        underlying="NIFTY", instrument_id=1, as_of=as_of, market_zone="Asia/Kolkata", provenance="PAPER",
        spot=spot, spot_ts=as_of - timedelta(seconds=15), session_open=session[0], session_high=session[1],
        session_low=session[2], daily_closes=closes, atr=atr, atr_asof=anchor, anchor_close=closes[-1][1],
        anchor_date=anchor, rps=54.0, iv_score=62.0, realised_vol=0.11,
        atm_iv_by_expiry={e: 0.14 for e in EXPIRIES},
        events=None if not events_ok else list(events), events_asof=as_of.date() if events_ok else None,
        trading_days=build_trading_days(date(2026, 10, 1), date(2026, 12, 31), HOLIDAYS),
        expiries=list(EXPIRIES), chain=quotes, strike_step=50.0, lot_size=65, nlv=600000.0,
        observation=obs, engine_chain_rows=rows)


def uptrend_market():
    """The 6 Nov pattern: +2.4% then a second up-day, spot well above the close two sessions back."""
    return market(spot=24790.0, session=(24560.0, 24800.0, 24540.0),
                  closes=[(date(2026, 11, 11), 23900.0), (date(2026, 11, 12), 23961.0), (date(2026, 11, 13), 24536.6)])


def _params(**extra):
    return {**COMMON_DEFAULTS, "rps_threshold": 35, "rps_iv_score_threshold": 20, "rps_tqs_threshold": 35,
            "rps_breach_simulation_paths": 1500, "lots": 1, **extra}


def instances(*, ic_state="FLAT", spread_state="FLAT", last_loss=None, open_positions=None, monitoring=30.0):
    ic = InstanceView(1, "Iron Condor Test", "IRON_CONDOR", ["IRON_CONDOR"], "CONSERVATIVE",
                      {"rps_entry_floor": 41.0, "rps_iv_score_threshold": 30.0, "rps_tqs_threshold": 39.0},
                      ic_state if ic_state != "PENDING_ENTRY" else "ENTRY_PENDING", ic_state, "PAPER", True, 1,
                      _params(rps_threshold=41, rps_iv_score_threshold=30, rps_tqs_threshold=39,
                              _template_keys={"IRON_CONDOR": "IRON_CONDOR"}),
                      pending_order_ref="selection 7" if ic_state == "PENDING_ENTRY" else None,
                      monitoring_age_s=monitoring)
    spreads = InstanceView(2, "Test Instance", "RPS_OPTIONS_AUTO_SELECTOR", ["PUT_CREDIT_SPREAD", "CALL_CREDIT_SPREAD"],
                           "AGGRESSIVE", {"rps_entry_floor": 35.0, "rps_iv_score_threshold": 20.0, "rps_tqs_threshold": 35.0},
                           "LONG" if spread_state == "OPEN" else spread_state, spread_state, "PAPER", True, 1,
                           _params(_template_keys={"PUT_CREDIT_SPREAD": "PUT_CREDIT_SPREAD",
                                                   "CALL_CREDIT_SPREAD": "CALL_CREDIT_SPREAD"}),
                           monitoring_age_s=monitoring, last_loss_exit_at=last_loss,
                           open_positions=open_positions or [])
    return [ic, spreads]


def run(m=None, inst=None, stage=1, overrides=None):
    return pipeline.evaluate(m or market(), inst or instances(), Config(rollout_stage=stage, overrides=overrides or {}))


def _structure(payload, instance_id, structure):
    return next(s for s in payload["structures"] if s["instance_id"] == instance_id and s["structure"] == structure)


# ---------------------------------------------------------------- regime
def test_range_regime_permits_only_the_condor():
    payload = run()
    regime = payload["regime"]
    assert regime["regime"] == "RANGE"
    assert regime["permitted_structures"] == ["IRON_CONDOR"]
    assert regime["supporting"]["move_two_session_atr"] == pytest.approx((25210 - 25120) / 335, abs=1e-3)
    assert regime["supporting"]["spot_vs_band"] == "INSIDE"


def test_two_day_rally_is_up_trend_and_whitelists_only_the_put_spread():
    payload = run(uptrend_market())
    assert payload["regime"]["regime"] == "UP_TREND"
    assert payload["regime"]["permitted_structures"] == ["PUT_CREDIT_SPREAD"]


def test_scheduled_high_impact_event_today_is_expansion():
    m = market(events=[EventItem("RBI policy decision", date(2026, 11, 16), "high", "IN")])
    payload = run(m)
    assert payload["regime"]["regime"] == "EXPANSION"
    assert payload["regime"]["permitted_structures"] == []


def test_low_impact_event_does_not_trigger_expansion():
    m = market(events=[EventItem("Minor print", date(2026, 11, 16), "low", "IN")])
    assert run(m)["regime"]["regime"] == "RANGE"


def test_opening_gap_beyond_one_and_a_half_atr_is_expansion():
    m = market(session=(25150.0 + 600, 25800.0, 25700.0))
    assert run(m)["regime"]["regime"] == "EXPANSION"


def test_missing_calendar_is_unclassified_never_range():
    payload = run(market(events_ok=False))
    assert payload["regime"]["regime"] == "UNCLASSIFIED"
    assert "event calendar" in payload["regime"]["reason"][0]


def test_decision_time_window():
    inside = run(market(as_of=datetime(2026, 11, 16, 11, 40, tzinfo=IST)))["regime"]["decision_time"]
    outside = run(market(as_of=datetime(2026, 11, 16, 12, 10, tzinfo=IST)))["regime"]["decision_time"]
    assert inside["status"] == "PASS" and inside["slot"] == "11:30"
    assert outside["status"] == "FAIL" and outside["next"] == "13:30"


# ---------------------------------------------------------------- freshness and calendar
def test_trading_dte_skips_exchange_holidays():
    days = build_trading_days(date(2026, 11, 1), date(2026, 12, 31), HOLIDAYS)
    assert trading_dte(days, date(2026, 11, 16), date(2026, 11, 23)) == 5
    assert trading_dte(days, date(2026, 11, 16), date(2026, 12, 1)) == 10


def test_stale_anchor_blocks_every_structure_from_stage_zero():
    payload = run(market(anchor=date(2026, 11, 12)), stage=0)
    for record in payload["structures"]:
        assert record["status"] == "REJECTED"
        assert "Band anchor is the previous session close" in record["blocking"]
    assert all(c["decision"] == "REJECTED" for c in payload["candidates"])


# ---------------------------------------------------------------- eligibility and stages
def test_stage_one_up_trend_call_spread_is_shadow_flagged_not_blocked():
    m = uptrend_market()
    payload = run(m, stage=1)
    call = _structure(payload, 2, "CALL_CREDIT_SPREAD")
    assert call["status"] == "ELIGIBLE"
    assert "Structure permitted by regime" in call["shadow_flags"]


def test_stage_two_up_trend_rejects_condor_and_call_spread():
    m = uptrend_market()
    payload = run(m, stage=2)
    assert _structure(payload, 1, "IRON_CONDOR")["status"] == "REJECTED"
    assert _structure(payload, 2, "CALL_CREDIT_SPREAD")["status"] == "REJECTED"
    assert _structure(payload, 2, "PUT_CREDIT_SPREAD")["status"] in ("ELIGIBLE", "AWAITING")


def test_stage_two_cooldown_after_loss_exit_blocks():
    m = market()
    payload = run(m, instances(last_loss=m.as_of - timedelta(minutes=20)), stage=2)
    assert "Minutes since last loss exit" in _structure(payload, 2, "PUT_CREDIT_SPREAD")["blocking"]


def test_range_stage_two_spreads_await_the_undefined_fallback():
    payload = run(stage=2)
    assert _structure(payload, 2, "PUT_CREDIT_SPREAD")["status"] == "AWAITING"
    assert "RANGE: spread only if one condor side's premium is inadequate" in _structure(payload, 2, "PUT_CREDIT_SPREAD")["awaiting"]


def test_pending_entry_and_open_position_lock_selection():
    inst = instances(ic_state="PENDING_ENTRY", spread_state="OPEN",
                     open_positions=[OpenPosition("PUT_CREDIT_SPREAD", date(2026, 11, 17), [24900.0])])
    payload = run(inst=inst)
    assert _structure(payload, 1, "IRON_CONDOR")["status"] == "REJECTED"
    blocking = _structure(payload, 2, "PUT_CREDIT_SPREAD")["blocking"]
    assert "Instance is FLAT (no pending order, no open position)" in blocking
    assert "Open positions in family CREDIT_SPREAD" in blocking


def test_disabled_or_unmonitored_instance_fails_monitoring():
    inst = instances(monitoring=5000.0)
    payload = run(inst=inst)
    assert "Position monitoring active" in _structure(payload, 1, "IRON_CONDOR")["blocking"]


# ---------------------------------------------------------------- candidates, engine agreement, ranking
def test_engine_template_legs_are_exactly_the_engines_selection():
    from apps.strategies.option_execution import select_template_legs

    m = market()
    payload = run(m)
    expiry = EXPIRIES[1]
    chain = {"rows": m.engine_chain_rows[expiry], "expiration": expiry}
    engine_legs = select_template_legs("IRON_CONDOR", {"main": chain, "near": chain, "far": chain}, _params(),
                                       spot=Decimal(str(m.spot)))
    board = next(c for c in payload["candidates"] if c["instance_id"] == 1 and c["method"] == "engine_template"
                 and c["expiry"] == expiry.isoformat())
    assert sorted((l["right"], l["strike"], l["side"]) for l in board["legs"]) == \
        sorted((l["right"], float(l["strike"]), l["side"]) for l in engine_legs)


def test_engine_view_reports_the_engines_tqs_and_verdict():
    payload = run()
    priced = [c for c in payload["candidates"] if c["legs"] and c["engine"]["available"]]
    assert priced, "the engine view must be available for priced candidates"
    for c in priced:
        assert 0 <= c["engine"]["tqs"] <= 100
        assert 0 < c["engine"]["tqs_coverage"] <= 1
        assert c["metrics"]["tqs"] == c["engine"]["tqs"]
        assert isinstance(c["engine"]["engine_would_accept"], bool)
        assert c["engine"]["cost_basis"].startswith("round_trip_cost_per_lot")


def test_rejected_and_awaiting_candidates_are_never_ranked_and_rank_one_is_selected_in_shadow():
    payload = run()
    for c in payload["candidates"]:
        if c["decision"] in ("REJECTED", "AWAITING"):
            assert c["rank"] is None
        if c["rank"] == 1:
            assert c["decision"] == "SELECTED" and c["display_state"] == "SHADOW"
    for instance_id, ids in payload["ranking"].items():
        ranked = [next(c for c in payload["candidates"] if c["candidate_id"] == cid) for cid in ids]
        keys = [c["metrics"]["net_ev_to_max_loss"] for c in ranked]
        assert keys == sorted(keys, reverse=True)


def test_missing_leg_quote_awaits_and_stale_quote_rejects():
    m0 = market()
    probe = next(c for c in run(m0)["candidates"] if c["instance_id"] == 2 and c["method"] == "target_delta"
                 and c["structure"] == "CALL_CREDIT_SPREAD" and c["expiry"] == EXPIRIES[1].isoformat())
    short = next(l for l in probe["legs"] if l["side"] == "SELL")
    key = (EXPIRIES[1], "C", int(short["strike"]))
    awaiting = run(market(missing={key}))
    stale = run(market(stale={key}), stage=0)

    def find(payload):
        return [c for c in payload["candidates"] if c["instance_id"] == 2 and c["structure"] == "CALL_CREDIT_SPREAD"
                and c["expiry"] == EXPIRIES[1].isoformat() and any(l["strike"] == short["strike"] and l["side"] == "SELL" for l in c["legs"])]
    assert all(c["decision"] == "AWAITING" for c in find(awaiting))
    assert any("quote age" in c["reason"] for c in find(stale))
    assert all(c["decision"] == "REJECTED" for c in find(stale))


def test_atm_iv_basis_and_analyst_preset_change_the_numbers_not_the_inputs():
    engine = run()
    analyst = run(overrides={"breach_measure": "touch", "probability.volatility_source": "atm_iv",
                             "probability.breach_volatility_source": "same_as_ev"})
    a = {c["candidate_id"]: c for c in engine["candidates"] if c["legs"]}
    b = {c["candidate_id"]: c for c in analyst["candidates"] if c["legs"]}
    assert a.keys() == b.keys()
    cid = next(iter(a))
    # Both EVs are always shown; the basis only picks which one gates.
    assert a[cid]["metrics"]["ev_by_basis"] == b[cid]["metrics"]["ev_by_basis"]
    assert a[cid]["metrics"]["breach_itm"] and a[cid]["metrics"]["breach_touch"]
    assert b[cid]["metric_flags"]["breach_max_side"].startswith("ESTIMATED (touch")


def test_stage_three_uses_horizon_scaled_strikes_and_width_candidates():
    payload = run(stage=3)
    methods = {c["method"] for c in payload["candidates"] if c["legs"]}
    assert methods == {"horizon_scaled"}
    widths = {c["width"] for c in payload["candidates"] if c["instance_id"] == 1 and c["legs"]}
    assert widths <= {100.0, 150.0, 200.0}


def test_decision_record_groups_every_rule_with_mode_and_source():
    payload = run()
    record = next(iter(payload["decisions"].values()))
    groups = ("failed", "awaiting", "shadow_flags", "passed", "not_configured", "retired", "info")
    assert set(groups) <= set(record)
    rule = (record["passed"] + record["failed"] + record["shadow_flags"])[0]
    for key in ("rule_id", "observed", "threshold", "comparator", "mode", "source", "value_status"):
        assert key in rule
    assert record["decision_mode"] in ("SHADOW_ONLY", "NOT_ACTIONABLE")
    assert record["data_provenance"] == "PAPER"


def test_payload_is_strict_json():
    json.dumps(run(), allow_nan=False)


# ---------------------------------------------------------------- registry, costs, probability
def test_overrides_are_limited_to_listed_test_values():
    Config(overrides={"regime.trend_threshold_atr_2s": 1.5})
    with pytest.raises(ConfigRejected):
        Config(overrides={"regime.trend_threshold_atr_2s": 1.4})
    with pytest.raises(ConfigRejected):
        Config(overrides={"regime.iv_rv_min_ratio": 1.1})
    with pytest.raises(ConfigRejected):
        Config(run_mode="PAPER_HANDOFF")


def test_rule_modes_follow_the_rollout_stage():
    assert Config(rollout_stage=1).mode("regime.regime_whitelist") == "SHADOW"
    assert Config(rollout_stage=2).mode("regime.regime_whitelist") == "ENFORCED"
    assert Config(rollout_stage=0).mode("economics.ic_existing_min_net_pnl") == "ENFORCED"
    assert Config(rollout_stage=1).mode("economics.ic_existing_min_net_pnl") == "RETIRED"
    assert Config().mode("risk_free_rate") == "INFO"


def test_per_fill_statutory_cost_matches_hand_calculation():
    cfg = Config()
    sell = _fill(40.0, "SELL", 65, cfg)
    turnover = 40.0 * 65
    expected = 20 + 0.0015 * turnover + 0.0003503 * turnover + 1e-6 * turnover + 0.18 * (20 + 0.0003503 * turnover + 1e-6 * turnover)
    assert sell["total"] == pytest.approx(expected, abs=0.01)


def test_engine_flat_cost_is_per_leg_per_lot():
    class L:
        def __init__(self, side, bid, ask):
            self.side, self.bid, self.ask, self.strike, self.right = side, bid, ask, 25000.0, "C"
    legs = [L("SELL", 40, 41), L("BUY", 25, 26), L("SELL", 50, 51), L("BUY", 33, 34)]
    rt = round_trip_costs(legs, 65, 1, 40, Config(overrides={"economics.cost_model": "engine_flat"}))
    assert rt["round_trip_cost"] == 160.0 and rt["cost_model"] == "engine_flat"
    assert rt["cost_statutory"] > 160.0


def test_economics_formulae():
    econ = economics(32.2, 100, 20.0, 65, 212.0)
    assert econ["max_loss_inr"] == pytest.approx((100 - 32.2) * 65)
    assert econ["net_ev_inr"] == pytest.approx((32.2 - 20.0) * 65 - 212.0)


def test_touch_breach_exceeds_settlement_breach():
    itm = itm_breach(25210, 5 / 252, 0.14, 0.068, 0.012, 25600, 24900)
    touch = touch_breach(25210, 5 / 252, 5, 0.14, 0.068, 0.012, 25600, 24900, 4000, 75, 7)
    assert touch["either_side"] > itm["either_side"]
    stats = payoff_stats(25210, 5 / 252, 0.14, 0.068, 0.012, [("C", 25600, "SELL"), ("C", 25700, "BUY")], 15.0, 65, 100)
    assert 0 < stats["pop_net_of_cost"] <= stats["pop"] < 1


# ---------------------------------------------------------------- frozen inputs
def test_snapshot_round_trip_reproduces_the_board():
    m, inst = market(), instances()
    frozen = json.loads(json.dumps(snapshot.freeze(m, inst)))
    m2, inst2 = snapshot.thaw(frozen)
    first, second = run(m, inst), run(m2, inst2)
    assert [c["candidate_id"] for c in first["candidates"]] == [c["candidate_id"] for c in second["candidates"]]
    assert [c["metrics"].get("net_ev_inr") for c in first["candidates"]] == [c["metrics"].get("net_ev_inr") for c in second["candidates"]]


# ---------------------------------------------------------------- persistence, API, tasks (database)
@pytest.fixture
def board_db(db, monkeypatch):
    from tests.test_option_strategy_execution import _portfolio, _underlying
    from apps.strategies.framework import create_instance

    portfolio, underlying = _portfolio(), _underlying()
    ic, _ = create_instance(name="IC", definition_key="IRON_CONDOR", portfolio=portfolio, instrument_id=underlying.pk,
                            timeframe="5m", parameters={"lots": 1}, target_configuration={"target_weight": 0},
                            execution_mode="PAPER", qualify=False)
    m = market()
    m.instrument_id = underlying.pk
    monkeypatch.setattr(services.sources, "market_inputs", lambda lead, cfg, now=None: m)
    return portfolio, underlying, ic


@pytest.mark.django_db
def test_execute_run_records_every_candidate_without_touching_engine_tables(board_db):
    from apps.strategy_selection.models import SelectionRun, ShadowCandidate

    portfolio, _, _ = board_db
    saved = []

    def guard(sender, **kwargs):
        if sender._meta.app_label in ("strategies", "oms", "execution", "portfolios", "rebalancing"):
            saved.append(sender.__name__)
    pre_save.connect(guard, weak=False, dispatch_uid="ss-guard")
    try:
        run_row = SelectionRun.objects.create(run_key="t:1", portfolio_id=portfolio.pk, trigger="MANUAL")
        result = services.execute_run(run_row)
    finally:
        pre_save.disconnect(dispatch_uid="ss-guard")
    assert result.status == "COMPLETED", result.error
    assert saved == []
    assert ShadowCandidate.objects.filter(run=result).count() == result.candidate_count > 0
    assert result.payload["regime"]["regime"] == "RANGE"
    assert result.inputs["version"] == snapshot.SNAPSHOT_VERSION


@pytest.mark.django_db
def test_reevaluate_uses_frozen_inputs_without_a_new_snapshot(board_db, monkeypatch):
    from apps.strategy_selection.models import SelectionRun

    portfolio, _, _ = board_db
    run_row = services.execute_run(SelectionRun.objects.create(run_key="t:2", portfolio_id=portfolio.pk, trigger="MANUAL"))
    monkeypatch.setattr(services.sources, "market_inputs", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no fetch")))
    payload = services.reevaluate(run_row, rollout_stage=2, overrides={})
    assert payload["config"]["rollout_stage"] == 2
    assert payload["run"]["reevaluated"] is True


@pytest.mark.django_db
def test_api_meta_latest_and_disabled_evaluate(board_db, client):
    from apps.strategy_selection.models import SelectionRun

    portfolio, _, _ = board_db
    services.execute_run(SelectionRun.objects.create(run_key="t:3", portfolio_id=portfolio.pk, trigger="MANUAL"))
    meta = client.get("/api/v1/strategy-selection/meta/").json()
    assert meta["ok"] and meta["data"]["handoff"].startswith("DISABLED")
    latest = client.get(f"/api/v1/strategy-selection/runs/latest/?portfolio_id={portfolio.pk}").json()
    assert latest["data"]["run"]["payload"]["regime"]["regime"] == "RANGE"
    with override_settings(STRATEGY_SELECTION_ENABLED=False):
        denied = client.post("/api/v1/strategy-selection/evaluate/", data=json.dumps({"portfolio_id": portfolio.pk}),
                             content_type="application/json", HTTP_IDEMPOTENCY_KEY="k1")
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "FEATURE_DISABLED"
    shadow = client.get(f"/api/v1/strategy-selection/shadow/?portfolio_id={portfolio.pk}").json()
    assert shadow["ok"] and shadow["data"]["total"] > 0 and all(r["executed"] is False for r in shadow["data"]["rows"])


@pytest.mark.django_db
def test_api_evaluate_requires_key_is_idempotent_and_rejects_bad_overrides(board_db, client, monkeypatch):
    from apps.strategy_selection import tasks

    portfolio, _, _ = board_db
    monkeypatch.setattr(tasks.execute_selection_run, "apply_async", lambda *a, **k: None)
    url = "/api/v1/strategy-selection/evaluate/"
    body = json.dumps({"portfolio_id": portfolio.pk})
    with override_settings(STRATEGY_SELECTION_ENABLED=True):
        assert client.post(url, data=body, content_type="application/json").status_code == 400
        first = client.post(url, data=body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="abc")
        again = client.post(url, data=body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="abc")
        limited = client.post(url, data=body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="other")
        bad = client.post(url, data=json.dumps({"portfolio_id": portfolio.pk, "overrides": {"regime.trend_threshold_atr_2s": 9}}),
                          content_type="application/json", HTTP_IDEMPOTENCY_KEY="bad")
    assert first.status_code == 202
    assert again.json()["data"]["run_id"] == first.json()["data"]["run_id"] and again.json()["meta"]["replayed"]
    assert limited.status_code == 429
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "CONFIG_REJECTED"


@pytest.mark.django_db
def test_settlement_uses_the_expiry_close_and_summarises_accepted_vs_rejected(board_db):
    from apps.market_streams.models import MarketBar
    from apps.strategy_selection.models import SelectionRun, ShadowCandidate

    portfolio, underlying, _ = board_db
    run_row = services.execute_run(SelectionRun.objects.create(run_key="t:4", portfolio_id=portfolio.pk, trigger="MANUAL"))
    stamp = datetime(2026, 11, 17, 10, 0, tzinfo=ZoneInfo("UTC"))
    MarketBar.objects.create(instrument=underlying, bar_id="NIFTY-1d-20261117", interval="1d", window_start=stamp - timedelta(hours=6),
                             window_end=stamp, open=25200, high=25260, low=25150, close=25210, version=1, is_final=True,
                             produced_at=stamp)
    settled = services.settle_outcomes(today=date(2026, 11, 18))
    rows = ShadowCandidate.objects.filter(run=run_row, expiry=date(2026, 11, 17), outcome_status="SETTLED")
    assert settled == rows.count() > 0
    row = rows.first()
    assert row.settlement_price == 25210.0 and row.outcome_net_pnl is not None
    summary = services.shadow_summary(ShadowCandidate.objects.filter(outcome_status="SETTLED"))
    assert all(v["n"] > 0 for v in summary.values())


def test_scheduled_slot_detection():
    from apps.strategy_selection.tasks import current_slot

    cfg = Config()
    assert current_slot(datetime(2026, 11, 16, 9, 50, tzinfo=IST), cfg) == "09:45"
    assert current_slot(datetime(2026, 11, 16, 10, 5, tzinfo=IST), cfg) is None
    assert current_slot(datetime(2026, 11, 21, 11, 35, tzinfo=IST), cfg) is None  # Saturday


@pytest.mark.django_db
def test_scheduled_tick_is_a_no_op_when_disabled(board_db):
    from apps.strategy_selection.models import SelectionRun
    from apps.strategy_selection.tasks import scheduled_tick

    with override_settings(STRATEGY_SELECTION_ENABLED=False):
        scheduled_tick()
    assert SelectionRun.objects.count() == 0
