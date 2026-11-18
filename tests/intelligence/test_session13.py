"""Session 13 (17 Nov 2026): lost reviews are retried, the option-path flag reflects the live monitor, and
reviews say when the configured values did not suit the market the trade was entered into."""
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.intelligence import tasks
from apps.intelligence.analyzers import rules
from apps.intelligence.models import EpisodeLiveSnapshot, LlmRunLog, TradeEpisode, TradeReview
from apps.intelligence.services.episodes import build_or_update_episodes, upgrade_option_path_flag
from tests.intelligence import helpers as h
from tests.intelligence.test_episodes import _condor_trades


@pytest.fixture(autouse=True)
def on(settings):
    settings.INTELLIGENCE_ENABLED = True
    settings.INTELLIGENCE_REVIEWS_ENABLED = True
    settings.INTELLIGENCE_LLM_PROVIDER = "fake"
    settings.INTELLIGENCE_MODEL_REVIEW = "fake-flash"


def _closed_condor():
    pf, underlying, instance, legs, snapshot, _ = h.condor_setup()
    _condor_trades(instance, pf, legs, snapshot)
    build_or_update_episodes(instance.pk)
    return instance, TradeEpisode.objects.get()


# ---- option path flag ---------------------------------------------------------------------------------------
@pytest.mark.django_db
def test_without_live_marks_the_option_path_is_unavailable():
    _, episode = _closed_condor()
    assert "OPTION_PATH_UNAVAILABLE" in episode.data_quality_flags
    assert "OPTION_PATH_APPROXIMATE" not in episode.data_quality_flags


@pytest.mark.django_db
def test_the_first_live_mark_turns_unavailable_into_approximate():
    _, episode = _closed_condor()
    EpisodeLiveSnapshot.objects.create(episode=episode, observed_at=h.at(1), quote_freshness="FRESH", mark_pnl=100)
    assert upgrade_option_path_flag(episode) is True
    stored = TradeEpisode.objects.get(pk=episode.pk).data_quality_flags
    assert "OPTION_PATH_APPROXIMATE" in stored and "OPTION_PATH_UNAVAILABLE" not in stored
    assert upgrade_option_path_flag(episode) is False  # idempotent


@pytest.mark.django_db
def test_a_rebuild_with_live_marks_keeps_approximate():
    instance, episode = _closed_condor()
    EpisodeLiveSnapshot.objects.create(episode=episode, observed_at=h.at(1), quote_freshness="FRESH", mark_pnl=100)
    build_or_update_episodes(instance.pk, force=True)
    stored = TradeEpisode.objects.get(pk=episode.pk).data_quality_flags
    assert "OPTION_PATH_APPROXIMATE" in stored and "OPTION_PATH_UNAVAILABLE" not in stored


# ---- settings vs market -------------------------------------------------------------------------------------
OPTION = {"episode.asset_family": "OPTION", "episode.direction": "NET_CREDIT"}


def _ids(facts):
    return {f.rule_id for f in rules.analyze(facts)}


def test_the_17_nov_condor_is_called_out_on_every_setting_that_let_it_in():
    # The numbers of the 17 Nov 15:25 Iron Condor entry (strategy_entry_exit_conditions_2026-11-17.json, O1).
    facts = {**OPTION, "metrics.opt.decision_band": "NO_TRADE", "metrics.opt.size_multiplier": 0.0,
             "metrics.opt.tqs": 22.11, "params.rps_tqs_threshold": 39, "metrics.opt.net_ev": -248.4,
             "params.rps_tqs_min_net_pnl": -1000, "metrics.opt.iv_rv": 0.956, "metrics.opt.iv_at_entry": 0.1403,
             "metrics.opt.realized_vol_at_entry": 0.1468, "metrics.opt.pop": 0.2333,
             "metrics.opt.selected_strategy": "IRON_CONDOR", "params.rps_max_upper_breach_probability": 0.8,
             "params.rps_max_lower_breach_probability": 0.8, "metrics.opt.breach_up": 0.406,
             "metrics.opt.breach_down": 0.358}
    findings = {f.rule_id: f for f in rules.analyze(facts)}
    assert {"ENTERED_AGAINST_SELECTOR_BAND", "NEGATIVE_EV_ENTRY", "NO_VOLATILITY_PREMIUM",
            "POP_BELOW_FAMILY_FLOOR", "LOOSE_BREACH_CEILING"} <= set(findings)
    assert "-1000" in findings["NEGATIVE_EV_ENTRY"].description
    assert "0.96" in findings["NO_VOLATILITY_PREMIUM"].description
    assert "23%" in findings["POP_BELOW_FAMILY_FLOOR"].description and "45%" in findings["POP_BELOW_FAMILY_FLOOR"].description
    for finding in findings.values():  # every citation is a key the review actually holds
        assert finding.refs and set(finding.refs) <= set(facts)
    # one trade cannot prove a setting wrong: these are misfit observations, never defects
    assert not any(findings[r].is_defect for r in ("NEGATIVE_EV_ENTRY", "NO_VOLATILITY_PREMIUM", "LOOSE_BREACH_CEILING"))


def test_a_setup_that_suits_the_market_raises_none_of_them():
    facts = {**OPTION, "metrics.opt.decision_band": "TRADE_FULL", "metrics.opt.size_multiplier": 1.0,
             "metrics.opt.net_ev": 310.0, "params.rps_tqs_min_net_pnl": 0, "metrics.opt.iv_rv": 1.4,
             "metrics.opt.pop": 0.71, "metrics.opt.selected_strategy": "IRON_CONDOR",
             "params.rps_max_upper_breach_probability": 0.4, "params.rps_max_lower_breach_probability": 0.4}
    assert not ({"ENTERED_AGAINST_SELECTOR_BAND", "NEGATIVE_EV_ENTRY", "NO_VOLATILITY_PREMIUM",
                 "POP_BELOW_FAMILY_FLOOR", "LOOSE_BREACH_CEILING"} & _ids(facts))


def test_a_debit_structure_is_not_judged_on_volatility_premium():
    assert "NO_VOLATILITY_PREMIUM" not in _ids({**OPTION, "episode.direction": "NET_DEBIT", "metrics.opt.iv_rv": 0.8})


def test_stock_trades_get_no_option_settings_findings():
    facts = {"episode.asset_family": "STOCK", "metrics.opt.net_ev": -5.0, "metrics.opt.decision_band": "NO_TRADE"}
    assert not ({"ENTERED_AGAINST_SELECTOR_BAND", "NEGATIVE_EV_ENTRY"} & _ids(facts))


# ---- lost reviews -------------------------------------------------------------------------------------------
@pytest.mark.django_db
def test_a_closed_trade_without_a_review_is_queued_again(monkeypatch):
    _, episode = _closed_condor()
    TradeReview.objects.all().delete()  # the review that was lost in a restart
    TradeEpisode.objects.filter(pk=episode.pk).update(closed_at=timezone.now() - timedelta(minutes=30))
    queued = []
    monkeypatch.setattr(tasks.run_trade_review, "apply_async", lambda args, **kwargs: queued.append(args[0]))
    assert tasks.retry_missing_reviews() == {"queued": [episode.pk]} and queued == [episode.pk]


@pytest.mark.django_db
def test_no_retry_when_reviewed_too_recent_or_recently_attempted(monkeypatch):
    _, episode = _closed_condor()
    queued = []
    monkeypatch.setattr(tasks.run_trade_review, "apply_async", lambda args, **kwargs: queued.append(args[0]))
    TradeReview.objects.all().delete()
    TradeEpisode.objects.filter(pk=episode.pk).update(closed_at=timezone.now() - timedelta(minutes=2))
    assert tasks.retry_missing_reviews() == {"queued": []}  # still inside the first-attempt window
    TradeEpisode.objects.filter(pk=episode.pk).update(closed_at=timezone.now() - timedelta(minutes=30))
    LlmRunLog.objects.create(scope="TRADE_REVIEW", provider="fake", status="OK", idempotency_key="recent",
                             episode_id=episode.pk)
    assert tasks.retry_missing_reviews() == {"queued": []}  # an attempt is in flight or just ran
    LlmRunLog.objects.all().delete()
    TradeReview.objects.create(scope="TRADE", episode=episode, instance_id=episode.instance_id, verdict="fallback",
                               is_fallback=True)
    assert tasks.retry_missing_reviews() == {"queued": []} and queued == []  # a fallback review counts


# ---- 18 Nov: a deleted strategy's snapshot must not break the advisory ------------------------------------------
@pytest.mark.django_db
def test_advisory_comparisons_survive_a_snapshot_whose_version_was_deleted():
    from apps.intelligence.models import RunConfigSnapshot
    from apps.intelligence.services.advisory import _comparisons

    RunConfigSnapshot.objects.create(strategy_key="IRON_CONDOR", instance_id=14, instance_name="Iron Condor Test",
                                     strategy_version=1, strategy_version_ref_id=999999, idempotency_key="deleted-14")
    rows = _comparisons("IRON_CONDOR", {"rps_threshold": 35})
    assert len(rows) == 1 and rows[0]["changed"]["rps_threshold"] == {"then": None, "now": 35}
