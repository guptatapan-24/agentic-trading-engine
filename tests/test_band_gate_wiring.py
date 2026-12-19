"""The band entry gate: the selector hook, the glue, the ranking wiring and the cool-down state.

The 17 Dec 2026 case is the one in the report: trade 3 was entered at 10:05 (spot 25,521.7) five minutes after trade 2 was
stopped, inside a band of 25,417 to 25,887, with the put wall at 25,246, POP 0.2611, net EV -239.15 and TQS 22.59 against
a threshold of 28. With every switch on, each of those is a reason to refuse it. Every switch ships off.
"""

from copy import deepcopy
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from apps.strategies.option_analytics import band_engine
from apps.strategies.option_analytics import selection
from apps.strategies.option_analytics import session_band
from apps.strategies.option_analytics.selection import MarketState, SelectionConfig, StrategyCandidate

IST = ZoneInfo("Asia/Kolkata")
UTC = datetime_timezone.utc
SESSION = date(2026, 12, 17)

ALL_ON = {
    "band_gate_hard_scores": True, "band_gate_cooldown": True, "band_gate_position": True,
    "band_gate_walls": True, "band_gate_shorts_outside": True, "rps_tqs_threshold": 28,
}


def _gate():
    from apps.strategies.option_analytics import band_gate
    return band_gate


def _band(*, session=SESSION, put_wall=25246.0, call_wall=25835.0, computed=(9, 0), stale=False, close=25652.2,
          atr=235.04 / 0.75):
    context = band_engine.BandContext(session, close, atr, 0.75)
    return session_band.BandRecord(
        session_date=session, band_id=context.band_id, k=0.75, prior_session_date=session - timedelta(days=1),
        prior_close=close, atr14=atr, support=context.sup, resistance=context.res,
        computed_at=datetime(session.year, session.month, session.day, *computed, tzinfo=IST), stale=stale,
        put_wall=put_wall, call_wall=call_wall,
        walls_observed_at=datetime(session.year, session.month, session.day, 9, 20, tzinfo=IST),
    )


def _condor(**changes):
    """The 17 Dec 10:05 candidate: shorts outside the band, so the only graded check passes."""
    values = dict(strategy="IRON_CONDOR", expected_pnl=-199.15, pop=0.2611, max_loss=2500.0, margin=2500.0,
                  net_credit=1300.0, wing_width=50.0, round_trip_cost=40.0, max_profit=1300.0)
    values.update(changes)
    candidate = StrategyCandidate(**values)
    candidate.tqs, candidate.net_expected_pnl = 22.59, -239.15
    return candidate


ROLES = {"short_put": 25400.0, "long_put": 25350.0, "short_call": 25900.0, "long_call": 25950.0}


def _filter(parameters, candidate, *, band=None, cooldown=None, rps=70.0, at=None, roles=None, credit=20.0, spot=25521.7,
            details=None):
    gate = _gate()
    parameters = {**parameters}
    details = {} if details is None else details
    made = gate.make_entry_filter(
        parameters, selection_config=SelectionConfig.from_parameters(parameters),
        band=_band() if band is None else band, cooldown=cooldown or band_engine.CooldownBook(),
        observation={"rps_base": rps}, observed_at=at or datetime(2026, 12, 17, 10, 5, tzinfo=IST), spot=spot,
        inputs={id(candidate): {"roles": roles or ROLES, "credit": credit}}, details=details,
    )
    return made, details


def _stopped(at=datetime(2026, 12, 17, 10, 0, tzinfo=IST), family="IRON_CONDOR"):
    book = band_engine.CooldownBook()
    book.record_stop(family, at)
    return book


def _names(reasons):
    return {reason.split(" ")[0] for reason in reasons}


# --------------------------------------------------------------------------------------- the selector hook
def _market():
    return MarketState(
        rps=70.0, upper_breach_probability=0.2, lower_breach_probability=0.2, expected_move=300.0, event_risk=10.0,
        pir=2.0, event_expiry_gap_sessions=3.0, iv_rank=50.0, iv_minus_realized=2.0, term_structure_slope=0.0,
        capital=1_000_000.0, data_quality_ok=True, event_risk_available=False, term_structure_available=False,
    )


def _pair():
    good = StrategyCandidate(strategy="IRON_CONDOR", expected_pnl=1500.0, pop=0.55, max_loss=3000.0, margin=3000.0,
                             net_credit=2000.0, wing_width=100.0, liquidity_score=0.8, round_trip_cost=100.0,
                             max_profit=2000.0, upper_breach_probability=0.2, lower_breach_probability=0.2)
    other = StrategyCandidate(strategy="PUT_CREDIT_SPREAD", expected_pnl=700.0, pop=0.65, max_loss=3000.0,
                              margin=3000.0, net_credit=900.0, wing_width=100.0, liquidity_score=0.8,
                              round_trip_cost=100.0, max_profit=900.0, upper_breach_probability=None,
                              lower_breach_probability=0.2)
    return [good, other]


def _select(candidates, **kwargs):
    return selection.select_strategy(_market(), candidates, tqs_threshold=28.0, min_net_pnl=-1000.0, **kwargs)


def test_no_filter_gives_the_same_selection_as_before():
    plain, explicit = _select(_pair()), _select(_pair(), entry_filter=None)
    assert plain["selected_strategy"] == explicit["selected_strategy"] == "IRON_CONDOR"
    for left, right in zip(plain["ranked_candidates"], explicit["ranked_candidates"]):
        assert asdict(left) == asdict(right)
        assert left.band_gate is None and right.band_gate is None


def test_a_filter_that_passes_everything_changes_nothing_but_records_an_empty_result():
    plain = _select(_pair())
    passed = _select(_pair(), entry_filter=lambda candidate: [])
    assert passed["selected_strategy"] == plain["selected_strategy"]
    assert [item.strategy for item in passed["eligible_candidates"]] == [item.strategy for item in plain["eligible_candidates"]]
    for left, right in zip(plain["ranked_candidates"], passed["ranked_candidates"]):
        assert {**asdict(left), "band_gate": None} == {**asdict(right), "band_gate": None}
    assert all(item.band_gate == [] for item in passed["ranked_candidates"])


def test_a_candidate_with_reasons_is_left_out_of_eligible_and_keeps_its_reasons():
    result = _select(_pair(), entry_filter=lambda c: ["OFF_CENTRE"] if c.strategy == "IRON_CONDOR" else [])
    assert result["selected_strategy"] == "PUT_CREDIT_SPREAD"
    assert [item.strategy for item in result["eligible_candidates"]] == ["PUT_CREDIT_SPREAD"]
    blocked = next(item for item in result["ranked_candidates"] if item.strategy == "IRON_CONDOR")
    assert blocked.band_gate == ["OFF_CENTRE"] and blocked.gate_failures == []


def test_blocking_every_candidate_leaves_no_winner():
    result = _select(_pair(), entry_filter=lambda c: ["X"])
    assert result["selected_candidate"] is None and result["decision"] == "NO_TRADE" and result["eligible_candidates"] == []


def test_the_filter_sees_only_candidates_that_were_scored():
    seen = []
    pair = _pair()
    pair[0].liquidity_score = 0.0           # fails GATE_LIQ, a hard gate: it is never scored

    def spy(candidate):
        seen.append((candidate.strategy, candidate.tqs is not None))
        return []

    _select(pair, entry_filter=spy)
    assert seen == [("PUT_CREDIT_SPREAD", True)]
    assert pair[0].band_gate is None


# ---------------------------------------------------------------------------------------------- the glue
def test_the_gate_is_off_unless_a_switch_is_on():
    candidate = _condor()
    assert _filter({}, candidate)[0] is None
    assert _filter({"band_gate_families": ["IRON_CONDOR"], "band_ev_floor_rs": 0}, candidate)[0] is None
    for switch in ("band_gate_hard_scores", "band_gate_cooldown", "band_gate_position", "band_gate_walls",
                   "band_gate_shorts_outside"):
        assert _filter({switch: True}, candidate)[0] is not None


def test_the_engine_config_is_built_from_the_strategy_parameters():
    parameters = {
        **ALL_ON, "rps_tqs_threshold": 37, "band_ev_floor_rs": 25, "band_reentry_gap_min": 20, "band_p_min": 0.35,
        "band_p_max": 0.65, "band_wall_slack": 0.1, "band_max_graded_fails": 2, "rps_atr_multiplier": 0.75,
        "rps_selection_pop_floor_iron_condor": 50,
    }
    config = _gate().band_config(parameters, "IRON_CONDOR", SelectionConfig.from_parameters(parameters))
    assert (config.tqs_threshold, config.pop_floor, config.ev_floor_rs) == (37.0, 0.5, 25.0)
    assert (config.reentry_gap_min, config.p_min, config.p_max, config.wall_slack, config.max_graded_fails) == (20, 0.35, 0.65, 0.1, 2)
    assert config.cooldown_whole_session is True
    assert (config.check_hard_scores, config.check_cooldown, config.check_position, config.check_walls,
            config.check_shorts_outside) == (True, True, True, True, True)
    off = _gate().band_config({"band_gate_walls": True}, "IRON_CONDOR", SelectionConfig.from_parameters({}))
    assert (off.check_hard_scores, off.check_cooldown, off.check_position, off.check_walls, off.check_shorts_outside) == (
        False, False, False, True, False)
    assert (off.pop_floor, off.tqs_threshold, off.ev_floor_rs, off.p_min, off.p_max, off.max_graded_fails, off.reentry_gap_min) == (
        0.45, 60.0, 0.0, 0.30, 0.70, 1, 15)


def test_the_credit_is_in_points_per_unit():
    # 1,431.30 rupees of credit on 65 units of a multiplier-1 contract is 22.02 points, and a multiplier of 50 scales it back.
    assert _gate().credit_points(1431.3, 65, 1.0) == pytest.approx(22.02)
    assert _gate().credit_points(1431.3 * 50, 65, 50.0) == pytest.approx(22.02)
    assert _gate().credit_points(-10.0, 65, 1.0) == 0.0
    assert _gate().credit_points(100.0, 0, 1.0) == 0.0


def test_the_17_dec_entry_is_blocked_for_every_reason_with_all_switches_on():
    candidate = _condor()
    entry_filter, details = _filter(ALL_ON, candidate, cooldown=_stopped())
    reasons = entry_filter(candidate)
    assert _names(reasons) == {
        "COOLDOWN_AFTER_STOP", "OFF_CENTRE", "NO_PUT_WALL_AT_SUPPORT", "EV_NOT_POSITIVE", "POP_BELOW_FLOOR",
        "TQS_BELOW_THRESHOLD",
    }
    result = details[id(candidate)]
    assert result["allowed"] is False and result["band_id"] == _band().band_id
    assert result["position_in_band"] == pytest.approx(0.2224, abs=1e-3)
    assert result["graded"] == [] and set(result["hard"]) == set(reasons)


@pytest.mark.parametrize("switch, expected", [
    ("band_gate_hard_scores", {"EV_NOT_POSITIVE", "POP_BELOW_FLOOR", "TQS_BELOW_THRESHOLD"}),
    ("band_gate_cooldown", {"COOLDOWN_AFTER_STOP"}),
    ("band_gate_position", {"OFF_CENTRE"}),
    ("band_gate_walls", {"NO_PUT_WALL_AT_SUPPORT"}),
])
def test_each_switch_on_its_own_blocks_only_for_its_own_reasons(switch, expected):
    candidate = _condor()
    entry_filter, _ = _filter({switch: True, "rps_tqs_threshold": 28}, candidate, cooldown=_stopped())
    assert _names(entry_filter(candidate)) == expected


def test_the_shorts_check_is_graded_so_one_fail_alone_does_not_block():
    candidate = _condor()
    inside = {"short_put": 25500.0, "long_put": 25450.0, "short_call": 25800.0, "long_call": 25850.0}
    entry_filter, details = _filter({"band_gate_shorts_outside": True}, candidate, roles=inside)
    assert entry_filter(candidate) == []
    assert details[id(candidate)]["allowed"] is True and details[id(candidate)]["graded"] == ["SHORTS_INSIDE_BAND"]

    entry_filter, details = _filter({"band_gate_shorts_outside": True, "band_max_graded_fails": 0}, candidate, roles=inside)
    assert _names(entry_filter(candidate)) == {"SHORTS_INSIDE_BAND", "TOO_MANY_GRADED_FAILS"}


def test_a_candidate_inside_every_limit_passes():
    candidate = _condor(pop=0.52)
    candidate.tqs, candidate.net_expected_pnl = 41.0, 880.0
    entry_filter, details = _filter(ALL_ON, candidate, spot=25652.0, band=_band(put_wall=25400.0, call_wall=25900.0))
    assert entry_filter(candidate) == []
    assert details[id(candidate)]["allowed"] is True and details[id(candidate)]["hard"] == []


def test_only_the_listed_families_are_gated():
    spread = StrategyCandidate(strategy="PUT_CREDIT_SPREAD", expected_pnl=-100.0, pop=0.1, max_loss=2500.0, margin=2500.0)
    spread.tqs, spread.net_expected_pnl = 5.0, -150.0
    entry_filter, details = _filter(ALL_ON, spread)
    assert entry_filter(spread) == [] and details == {}

    entry_filter, details = _filter({**ALL_ON, "band_gate_families": ["CREDIT_SPREAD"]}, spread,
                                    roles={"short_put": 25400.0, "long_put": 25350.0, "short_call": None, "long_call": None})
    assert "EV_NOT_POSITIVE" in _names(entry_filter(spread)) and id(spread) in details
    # ... and the condor is no longer in the list.
    condor = _condor()
    entry_filter, details = _filter({**ALL_ON, "band_gate_families": ["CREDIT_SPREAD"]}, condor)
    assert entry_filter(condor) == [] and details == {}


def test_a_stale_or_missing_band_blocks_with_band_stale():
    candidate = _condor()
    for band in (_band(stale=True), False):
        entry_filter, details = _filter(ALL_ON, candidate, band=band if band is not False else None)
        if band is False:
            entry_filter = _gate().make_entry_filter(
                ALL_ON, selection_config=SelectionConfig.from_parameters(ALL_ON), band=None,
                cooldown=band_engine.CooldownBook(), observation={"rps_base": 70.0},
                observed_at=datetime(2026, 12, 17, 10, 5, tzinfo=IST), spot=25521.7,
                inputs={id(candidate): {"roles": ROLES, "credit": 20.0}}, details=details,
            )
        assert entry_filter(candidate) == ["BAND_STALE"]
        assert details[id(candidate)]["allowed"] is False


def test_a_band_for_another_session_is_stale_for_this_decision():
    candidate = _condor()
    entry_filter, _ = _filter(ALL_ON, candidate, band=_band(session=date(2026, 12, 16)))
    assert entry_filter(candidate) == ["BAND_STALE"]


def test_a_late_band_is_reported_but_does_not_block_by_itself():
    candidate = _condor(pop=0.52)
    candidate.tqs, candidate.net_expected_pnl = 41.0, 880.0
    entry_filter, details = _filter(ALL_ON, candidate, spot=25652.0, band=_band(put_wall=25400.0, call_wall=25900.0, computed=(9, 40)))
    assert entry_filter(candidate) == []
    assert details[id(candidate)]["graded"] == ["BAND_LATE"]


def test_utc_input_gives_the_same_result_as_ist_input():
    candidate = _condor()
    stopped = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
    results = []
    for at in (datetime(2026, 12, 17, 10, 5, tzinfo=IST), datetime(2026, 12, 17, 4, 35, tzinfo=UTC)):
        entry_filter, details = _filter(ALL_ON, candidate, cooldown=_stopped(stopped.astimezone(UTC)), at=at)
        results.append((entry_filter(candidate), details[id(candidate)]))
    assert results[0] == results[1]
    assert "COOLDOWN_AFTER_STOP" in _names(results[0][0])


def test_a_stop_blocks_the_rest_of_that_session_only():
    candidate = _condor(pop=0.52)
    candidate.tqs, candidate.net_expected_pnl = 41.0, 880.0
    band = _band(put_wall=25400.0, call_wall=25900.0)
    # Hours later on the same day: still blocked. The next day: free.
    entry_filter, _ = _filter(ALL_ON, candidate, band=band, spot=25652.0, cooldown=_stopped(),
                              at=datetime(2026, 12, 17, 14, 0, tzinfo=IST))
    assert _names(entry_filter(candidate)) == {"COOLDOWN_AFTER_STOP"}
    nextday = _band(session=date(2026, 12, 18), put_wall=25400.0, call_wall=25900.0)
    entry_filter, _ = _filter(ALL_ON, candidate, band=nextday, spot=25652.0, cooldown=_stopped(), rps=70.0,
                              at=datetime(2026, 12, 18, 10, 5, tzinfo=IST))
    assert entry_filter(candidate) == []


def test_the_session_after_a_stop_needs_a_higher_rps():
    candidate = _condor(pop=0.52)
    candidate.tqs, candidate.net_expected_pnl = 41.0, 880.0
    nextday = _band(session=date(2026, 12, 18), put_wall=25400.0, call_wall=25900.0)
    at = datetime(2026, 12, 18, 10, 5, tzinfo=IST)

    entry_filter, details = _filter(ALL_ON, candidate, band=nextday, spot=25652.0, cooldown=_stopped(), rps=50.0, at=at)
    assert _names(entry_filter(candidate)) == {"POST_STOP_RPS_BELOW"}
    assert details[id(candidate)]["allowed"] is False

    entry_filter, _ = _filter({**ALL_ON, "band_post_stop_min_rps": 45}, candidate, band=nextday, spot=25652.0,
                              cooldown=_stopped(), rps=50.0, at=at)
    assert entry_filter(candidate) == []

    # A stop two sessions earlier (Wednesday, for Friday) is not "the previous trading day".
    earlier = _stopped(datetime(2026, 12, 16, 10, 0, tzinfo=IST))
    entry_filter, _ = _filter(ALL_ON, candidate, band=nextday, spot=25652.0, cooldown=earlier, rps=50.0, at=at)
    assert entry_filter(candidate) == []

    # Another family's stop does not count, and the rule belongs to the cool-down switch.
    other = _stopped(family="CREDIT_SPREAD")
    entry_filter, _ = _filter(ALL_ON, candidate, band=nextday, spot=25652.0, cooldown=other, rps=50.0, at=at)
    assert entry_filter(candidate) == []
    entry_filter, _ = _filter({**ALL_ON, "band_gate_cooldown": False}, candidate, band=nextday, spot=25652.0,
                              cooldown=_stopped(), rps=50.0, at=at)
    assert entry_filter(candidate) == []


def test_a_band_that_rolled_a_few_minutes_ago_is_rechecked_and_the_book_remembers():
    candidate = _condor(pop=0.52)
    candidate.tqs, candidate.net_expected_pnl = 41.0, 880.0
    band = _band(put_wall=25400.0, call_wall=25900.0)
    book = band_engine.CooldownBook()
    book.last_eval["IRON_CONDOR"] = ("20261217:25000.00:300.00", datetime(2026, 12, 17, 10, 0, tzinfo=IST))
    entry_filter, _ = _filter(ALL_ON, candidate, band=band, spot=25652.0, cooldown=book)
    assert _names(entry_filter(candidate)) == {"BAND_ROLLED_RECHECK"}
    assert book.last_eval["IRON_CONDOR"] == (band.band_id, datetime(2026, 12, 17, 10, 5, tzinfo=IST))

    book.last_eval["IRON_CONDOR"] = ("20261217:25000.00:300.00", datetime(2026, 12, 17, 9, 45, tzinfo=IST))
    entry_filter, _ = _filter(ALL_ON, candidate, band=band, spot=25652.0, cooldown=book)
    assert entry_filter(candidate) == []


# --------------------------------------------------------------------------------- the cool-down in state
def test_the_cooldown_round_trips_through_state_as_ist_strings():
    gate = _gate()
    book = band_engine.CooldownBook()
    book.record_stop("IRON_CONDOR", datetime(2026, 12, 17, 4, 30, tzinfo=UTC))
    book.last_eval["IRON_CONDOR"] = ("20261217:25652.20:313.39", datetime(2026, 12, 17, 4, 35, tzinfo=UTC))
    state = gate.cooldown_to_state(book)
    assert state == {
        "stops": {"IRON_CONDOR": "2026-12-17T10:00:00+05:30"},
        "last_eval": {"IRON_CONDOR": {"band_id": "20261217:25652.20:313.39", "at": "2026-12-17T10:05:00+05:30"}},
    }
    again = gate.cooldown_from_state({"band_cooldown": deepcopy(state)})
    assert again.stops == book.stops and again.last_eval == book.last_eval
    assert again.stops["IRON_CONDOR"].utcoffset() == timedelta(hours=5, minutes=30)


def test_missing_or_damaged_state_gives_an_empty_book():
    gate = _gate()
    for state in (None, {}, {"band_cooldown": None}, {"band_cooldown": {"stops": {"IRON_CONDOR": "not a time"}}},
                  {"band_cooldown": "x"}):
        book = gate.cooldown_from_state(state)
        assert book.stops == {} and book.last_eval == {}


# --------------------------------------------------------------------------------------- ranking wiring
def _ranking_setup():
    from tests.test_ibkr_option_execution import _chain_rows, _daily_history, _fixed_now, _observation
    from tests.test_option_strategy_execution import _portfolio, _underlying
    from apps.strategies.framework import create_instance

    portfolio, underlying = _portfolio(), _underlying()
    portfolio.account.net_liquidation = 1_000_000
    portfolio.account.save()
    parameters = {
        "rps_threshold": 10, "rps_tqs_min_net_pnl": -1000, "rps_tqs_threshold": 28,
        "rps_max_upper_breach_probability": 0.9, "rps_max_lower_breach_probability": 0.9,
        "rps_max_two_sided_breach_probability": 0.9,
    }
    instance, _ = create_instance(
        name="Gate", definition_key="RPS_OPTIONS_AUTO_SELECTOR", portfolio=portfolio, instrument_id=underlying.pk,
        timeframe="1d", parameters=parameters, target_configuration={}, qualify=False,
    )
    now = _fixed_now()
    expiry = now.date() + timedelta(days=7)
    _daily_history(underlying, now)
    rows = _chain_rows(22000, expiry)
    observation = _observation(underlying, now, 22000, rows)
    by = {(row["right"], row["strike"]): row for row in rows}

    def leg(right, strike, side, role):
        return {**by[(right, Decimal(strike))], "side": side, "role": role, "ratio": 1}

    legs = {
        "IRON_CONDOR": [leg("P", 21700, "BUY", "long_put"), leg("P", 21800, "SELL", "short_put"),
                        leg("C", 22200, "SELL", "short_call"), leg("C", 22300, "BUY", "long_call")],
        "PUT_CREDIT_SPREAD": [leg("P", 21700, "BUY", "long_put"), leg("P", 21800, "SELL", "short_put")],
    }
    half = (observation["atr_resistance"] - observation["atr_support"]) / 2
    centre = (observation["atr_resistance"] + observation["atr_support"]) / 2
    band = session_band.BandRecord(
        session_date=now.date(), band_id=observation["band_id"], k=0.75, prior_session_date=now.date() - timedelta(days=1),
        prior_close=centre, atr14=half / 0.75, support=observation["atr_support"], resistance=observation["atr_resistance"],
        computed_at=datetime(2026, 9, 1, 9, 0, tzinfo=IST), stale=False, put_wall=observation["oi_support"],
        call_wall=observation["oi_resistance"], walls_observed_at=datetime(2026, 9, 1, 9, 20, tzinfo=IST),
    )
    return instance, legs, observation, rows, expiry, now, band


def _rank(instance, legs, observation, rows, expiry, now, **kwargs):
    from apps.strategies.option_analytics.runtime import rank_candidates
    return rank_candidates(instance, legs, spot=Decimal(22000), observation=observation, chains={expiry: rows},
                           observed_at=now, expiration=expiry, **kwargs)


@pytest.mark.django_db
def test_with_all_switches_off_the_ranking_is_the_same_field_by_field():
    instance, legs, observation, rows, expiry, now, band = _ranking_setup()
    plain, plain_evidence = _rank(instance, legs, observation, rows, expiry, now)
    gated, gated_evidence = _rank(instance, legs, observation, rows, expiry, now, band=band, cooldown=band_engine.CooldownBook())
    assert [item["strategy_key"] for item in plain] == ["IRON_CONDOR"]
    assert plain == gated and plain_evidence == gated_evidence
    assert all("band_gate" not in item for item in gated_evidence["rankings"])


@pytest.mark.django_db
def test_a_condor_blocked_by_the_gate_is_reported_and_a_credit_spread_is_not_touched():
    instance, legs, observation, rows, expiry, now, band = _ranking_setup()
    instance.parameters = {**instance.parameters, "band_gate_hard_scores": True}
    book = band_engine.CooldownBook()
    ranked, evidence = _rank(instance, legs, observation, rows, expiry, now, band=band, cooldown=book)

    by_key = {item["strategy_key"]: item for item in evidence["rankings"]}
    condor, spread = by_key["IRON_CONDOR"], by_key["PUT_CREDIT_SPREAD"]
    assert condor["eligible"] is False and condor["rejection_reason"].startswith("BAND_GATE")
    assert "POP_BELOW_FLOOR" in condor["rejection_reason"]
    assert condor["band_gate"]["allowed"] is False and condor["band_gate"]["band_id"] == band.band_id
    assert any(reason.startswith("POP_BELOW_FLOOR") for reason in condor["band_gate"]["hard"])
    assert "band_gate" not in spread and spread["eligible"] is True and spread["rejection_reason"] is None
    assert [item["strategy_key"] for item in ranked] == ["PUT_CREDIT_SPREAD"]


@pytest.mark.django_db
def test_when_the_gate_leaves_no_winner_the_reason_names_the_band_reasons():
    instance, legs, observation, rows, expiry, now, band = _ranking_setup()
    instance.parameters = {**instance.parameters, "band_gate_hard_scores": True}
    ranked, evidence = _rank(instance, {"IRON_CONDOR": legs["IRON_CONDOR"]}, observation, rows, expiry, now,
                             band=band, cooldown=band_engine.CooldownBook())
    assert ranked == []
    assert "band entry gate" in evidence["reason"] and "POP_BELOW_FLOOR" in evidence["reason"]


@pytest.mark.django_db
def test_the_credit_in_the_gate_is_the_credit_of_the_legs():
    from apps.strategies.option_analytics import runtime

    instance, legs, observation, rows, expiry, now, band = _ranking_setup()
    seen = {}
    real = _gate().make_entry_filter

    def spy(*args, **kwargs):
        seen.update(kwargs["inputs"])
        return real(*args, **kwargs)

    instance.parameters = {**instance.parameters, "band_gate_hard_scores": True}
    from unittest import mock
    with mock.patch.object(_gate(), "make_entry_filter", spy):
        _rank(instance, {"IRON_CONDOR": legs["IRON_CONDOR"]}, observation, rows, expiry, now, band=band,
              cooldown=band_engine.CooldownBook())
    (inputs,) = seen.values()
    by = {leg["role"]: leg for leg in legs["IRON_CONDOR"]}
    expected = float(by["short_put"]["bid"] + by["short_call"]["bid"] - by["long_put"]["ask"] - by["long_call"]["ask"])
    assert inputs["credit"] == pytest.approx(expected)
    assert inputs["roles"] == {"short_put": 21800.0, "short_call": 22200.0, "long_put": 21700.0, "long_call": 22300.0}


# --------------------------------------------------------------------------- live path and plugin state
# The live-entry fixture's condor is refused by the entry signal, so these gate the credit spreads it does pick.
SPREADS = {"band_gate_families": ["CREDIT_SPREAD"], "band_gate_cooldown": True}


@pytest.mark.django_db
def test_the_live_entry_returns_the_updated_cooldown_only_when_the_gate_is_on(monkeypatch, settings):
    from apps.strategies.models import OptionSelectionSnapshot
    from apps.strategies.option_execution import prepare_option_context
    from tests.test_option_strategy_execution import _approved_entry

    _, instance, version, now = _approved_entry(monkeypatch, settings)
    bar = {"bar_id": "gate-off", "version": 1, "window_end": now.isoformat()}
    off = prepare_option_context(instance, version, bar, {})
    assert off["selected_strategy"] == "PUT_CREDIT_SPREAD" and "band_cooldown" not in off

    OptionSelectionSnapshot.objects.all().delete()
    instance.parameters = {**instance.parameters, **SPREADS}
    on = prepare_option_context(instance, version, {**bar, "bar_id": "gate-on"}, {})
    assert on["selected_strategy"] == "PUT_CREDIT_SPREAD"
    assert set(on["band_cooldown"]) == {"stops", "last_eval"} and on["band_cooldown"]["stops"] == {}
    stored = on["band_cooldown"]["last_eval"]["CREDIT_SPREAD"]
    assert stored["band_id"] == on["band_id"] and stored["at"].endswith("+05:30")


@pytest.mark.django_db
def test_the_live_entry_loads_the_stored_cooldown_and_refuses_after_a_stop(monkeypatch, settings):
    from apps.strategies.models import OptionSelectionSnapshot
    from apps.strategies.option_execution import prepare_option_context
    from tests.test_option_strategy_execution import _approved_entry

    _, instance, version, now = _approved_entry(monkeypatch, settings)
    instance.parameters = {**instance.parameters, **SPREADS}
    free = prepare_option_context(instance, version, {"bar_id": "no-stop", "version": 1, "window_end": now.isoformat()}, {})
    assert free["selected_strategy"] == "PUT_CREDIT_SPREAD"

    OptionSelectionSnapshot.objects.all().delete()
    stop = (now.astimezone(IST) - timedelta(minutes=5)).isoformat()
    instance.state_data = {"band_cooldown": {"stops": {"CREDIT_SPREAD": stop}, "last_eval": {}}}
    refused = prepare_option_context(instance, version, {"bar_id": "after-stop", "version": 1, "window_end": now.isoformat()}, {})
    assert refused["status"] == "NO_ELIGIBLE_STRUCTURE"
    assert "COOLDOWN_AFTER_STOP" in refused["reason"] and "band entry gate" in refused["reason"]
    assert refused["band_cooldown"]["stops"] == {"CREDIT_SPREAD": stop}
    assert all(item["band_gate"]["band_id"] == refused["band_id"] for item in refused["selection_evidence"]["rankings"]
               if item.get("band_gate"))


def _flat_instance(parameters=None):
    from apps.strategies.framework import create_instance
    from tests.test_option_strategy_execution import _portfolio, _underlying

    portfolio, underlying = _portfolio(), _underlying()
    instance, _ = create_instance(
        name="Cooldown state", definition_key="IRON_CONDOR", portfolio=portfolio, instrument_id=underlying.pk,
        timeframe="1d", parameters={"lots": 1, **(parameters or {})}, target_configuration={"target_weight": 0},
        execution_mode="PAPER", qualify=False,
    )
    instance.enabled, instance.state = True, "FLAT"
    instance.save(update_fields=["enabled", "state", "updated_at"])
    return instance, underlying


COOLDOWN = {"stops": {"IRON_CONDOR": "2026-09-01T10:00:00+05:30"}, "last_eval": {}}


@pytest.mark.django_db
def test_the_cooldown_survives_the_post_exit_reset():
    from apps.strategies.framework import evaluate_instance

    instance, _ = _flat_instance()
    instance.state_data = {
        "exit_requested": True, "entered_expiries": ["2026-09-08"], "band_cooldown": deepcopy(COOLDOWN),
        "legs": [], "exit_reason": "HARD_STOP_LOSS", "selected_strategy": "IRON_CONDOR",
    }
    instance.save(update_fields=["state_data"])
    evaluate_instance(
        instance, bar={"bar_id": "after-exit", "window_end": "2026-09-01T10:05:00+00:00", "is_final": True,
                       "option_context": {"status": "ENTRY_GATE_CLOSED", "reason": "RPS below floor"}},
        indicators={}, event_id="after-exit",
    )
    instance.refresh_from_db()
    assert instance.state_data["band_cooldown"] == COOLDOWN
    assert instance.state_data["entered_expiries"] == ["2026-09-08"]
    assert "legs" not in instance.state_data and "exit_requested" not in instance.state_data


@pytest.mark.django_db
def test_the_cooldown_in_the_entry_context_is_written_on_both_paths():
    from apps.strategies.framework import evaluate_instance
    from tests.test_strategy_reporting import EXPIRY, _option

    instance, underlying = _flat_instance()
    updated = {"stops": {}, "last_eval": {"IRON_CONDOR": {"band_id": "b", "at": "2026-09-01T10:05:00+05:30"}}}
    evaluate_instance(
        instance, bar={"bar_id": "no-action", "window_end": "2026-09-01T10:05:00+00:00", "is_final": True,
                       "option_context": {"status": "NO_ELIGIBLE_STRUCTURE", "reason": "band gate",
                                          "band_cooldown": deepcopy(updated)}},
        indicators={}, event_id="no-action",
    )
    instance.refresh_from_db()
    assert instance.state_data["band_cooldown"] == updated

    instruments = [_option(underlying, 21800, "P", 1), _option(underlying, 21900, "P", 2),
                   _option(underlying, 22100, "C", 3), _option(underlying, 22200, "C", 4)]
    legs = [
        {"instrument_id": item.pk, "role": role, "side": side, "ratio": 1, "right": item.option_contract.right,
         "strike": str(item.option_contract.strike), "expiration": EXPIRY.isoformat(), "multiplier": "50"}
        for item, role, side in zip(instruments, ("long_put", "short_put", "short_call", "long_call"),
                                    ("BUY", "SELL", "SELL", "BUY"))
    ]
    entered = {"stops": {}, "last_eval": {"IRON_CONDOR": {"band_id": "b", "at": "2026-09-01T10:10:00+05:30"}}}
    evaluate_instance(
        instance, bar={"bar_id": "enter", "window_end": "2026-09-01T10:10:00+00:00", "is_final": True,
                       "option_context": {"status": "READY", "selected_strategy": "IRON_CONDOR", "entry_score": "75",
                                          "reason": "ok", "legs": legs, "band_id": "b",
                                          "band_cooldown": deepcopy(entered)}},
        indicators={}, event_id="enter",
    )
    instance.refresh_from_db()
    assert instance.state_data["band_cooldown"] == entered and instance.state_data["entry_band_id"] == "b"


@pytest.mark.django_db
def test_without_a_gate_no_cooldown_key_appears_in_state():
    from apps.strategies.framework import evaluate_instance

    instance, _ = _flat_instance()
    evaluate_instance(
        instance, bar={"bar_id": "plain", "window_end": "2026-09-01T10:05:00+00:00", "is_final": True,
                       "option_context": {"status": "ENTRY_GATE_CLOSED", "reason": "RPS below floor"}},
        indicators={}, event_id="plain",
    )
    instance.refresh_from_db()
    assert "band_cooldown" not in instance.state_data


# -------------------------------------------------------------------------------------------- parameters
def test_the_new_parameters_are_in_the_schema_and_the_presets_with_off_defaults():
    from apps.strategies import risk_profiles
    from apps.strategies.option_templates import COMMON_DEFAULTS, option_parameter_schema

    expected = {
        "band_gate_families": ["IRON_CONDOR"], "band_gate_hard_scores": False, "band_ev_floor_rs": 0,
        "band_gate_cooldown": False, "band_reentry_gap_min": 15, "band_post_stop_min_rps": 55,
        "band_gate_position": False, "band_p_min": 0.30, "band_p_max": 0.70, "band_gate_walls": False,
        "band_wall_slack": 0.25, "band_gate_shorts_outside": False, "band_max_graded_fails": 1,
    }
    properties = option_parameter_schema()["properties"]
    base = risk_profiles._PRESETS["base"]
    for name, default in expected.items():
        assert properties[name]["default"] == default, name
        assert base[name] == default, name
        assert COMMON_DEFAULTS[name] == default, name
