"""Readability redesign, Stream B: the plain-English explanation (prompt v4), its grounding, the v3 report, the Today page,
weekly plain bullets and the additive API fields. FakeLLMClient only (R9)."""
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.intelligence.llm.fake import FakeLLMClient
from apps.intelligence.models import EpisodeLiveSnapshot, LiveAlert, LlmRunLog, TradeEpisode, TradeReview
from apps.intelligence.services import commentary, explain as explain_module, grounding, live, prompts, report, report_export
from apps.intelligence.services import session_report, weekly
from apps.intelligence.services.reviews import review_episode
from tests.intelligence import helpers as h
from tests.intelligence.test_phase4 import _post, closed_condor_with_review, open_condor, quote_condor, staff_client
from tests.intelligence.test_phase9 import DAY, LATE, aapl_day, condor_day
from tests.intelligence.test_reviews import closed_stock, good_response

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def on(settings):
    settings.INTELLIGENCE_ENABLED = True
    settings.INTELLIGENCE_REVIEWS_ENABLED = True
    settings.INTELLIGENCE_SESSION_RECORD_ENABLED = True
    settings.INTELLIGENCE_LLM_PROVIDER = "fake"
    settings.INTELLIGENCE_MODEL_REVIEW = "fake-flash"
    settings.INTELLIGENCE_MODEL_FAST = "fake-fast"


# ---- a story per contract section 1 (built by hand: these unit tests do not depend on the story builder) ----------
def make_story(**overrides):
    story = {
        "version": "S1", "available": True, "as_of": "2026-12-11T07:59:00+00:00", "is_open": False, "currency": "INR",
        "outcome": {"net_pnl": 2156.74, "basis": "FILLS", "best_pnl": 16866.24, "worst_pnl": -2188.51, "giveback_pct": 87.2},
        "structure": {"strategy": "IRON_CONDOR", "planned_legs": 4, "filled_legs": 3, "missing_roles": ["SHORT_PUT"], "complete": False},
        "decision": {"quality": "WEAK", "against_model": True, "band": "NO_TRADE", "pop": 0.22, "gates": [
            {"key": "tqs", "name": "Trade quality (TQS)", "plain": "How good is the setup?", "value": 20.98, "threshold": 28.0,
             "margin": -7.02, "passed": False, "enforced": False}]},
        "reasons": [
            {"code": "TIME_DECAY", "direction": "helped", "impact": 1900.12, "currency": "INR", "confidence": "approx",
             "plain": "Time decay added about ₹1,900.12.", "numbers": {"impact": 1900.12}, "evidence_refs": ["story.attribution.time"]},
            {"code": "NEWS_WINDOW_IMPACT", "direction": "hurt", "impact": -1200.0, "currency": "INR", "confidence": "approx",
             "plain": "The trade lost ₹1,200.00 in the 30 minutes after an RBI release.", "numbers": {"impact": -1200.0}, "evidence_refs": []},
            {"code": "ENTERED_AGAINST_MODEL", "direction": "hurt", "impact": None, "currency": "INR", "confidence": "high",
             "plain": "Entered when the model said NO TRADE.", "numbers": {}, "evidence_refs": []},
            {"code": "QUOTES_STALE", "direction": "data", "impact": None, "currency": "INR", "confidence": "low",
             "plain": "Prices were stale for 12% of the time.", "numbers": {}, "evidence_refs": []}],
        "attribution": {"time": 1900.12, "price": -1200.0, "method": "BS_BACKSOLVED_IV", "approximate": True},
        "news": [], "verdict": {"code": "LUCKY_WIN", "so_far": False, "plain": "Lucky win"},
        "headline_template": "In profit mainly from time decay, but entered against the model's advice.",
        "next_time_template": ["Skip setups the model marks NO TRADE."],
    }
    story.update(overrides)
    return story


def story_facts(story):
    return {**explain_module.story_facts(story), "episode.net_pnl": "2156.74"}


def good_explain(**overrides):
    base = {"headline": "Made ₹2,156.74, mostly from time decay, but the entry went against the model.", "verdict": "LUCKY_WIN",
            "why": [{"text": "Time decay added about ₹1,900.12.", "direction": "helped", "reason_code": "TIME_DECAY",
                     "evidence_refs": ["story.reasons.0.impact"]},
                    {"text": "The trade was entered when the model said no trade.", "direction": "hurt",
                     "reason_code": "ENTERED_AGAINST_MODEL", "evidence_refs": ["story.reasons.2.code"]}],
            "next_time": ["Skip setups the model marks NO TRADE."], "analyst_note": "Check why the entry gate was not enforced.",
            "source": "AI"}
    base.update(overrides)
    return base


# =====================================================================================================
# grounding of the explain block (contract section 3)
# =====================================================================================================
def test_a_valid_explain_passes_and_keeps_the_story_verdict():
    story = make_story()
    clean, rejected, errors = grounding.validate_explain(good_explain(verdict="GOOD_TRADE"), story_facts(story), story)
    assert errors == [] and rejected == [] and clean["source"] == "AI" and clean["verdict"] == "LUCKY_WIN"
    assert [w["reason_code"] for w in clean["why"]] == ["TIME_DECAY", "ENTERED_AGAINST_MODEL"]
    assert "story.reasons.0.code" in clean["why"][0]["evidence_refs"]


def test_a_why_item_with_an_invented_number_is_dropped_alone():
    story = make_story()
    why = good_explain()["why"] + [{"text": "Time decay added ₹9,999.99 overall.", "direction": "helped", "reason_code": "TIME_DECAY"}]
    why[0], why[-1] = why[-1], why[0]  # the bad one first: the good TIME_DECAY item after it still counts
    clean, rejected, errors = grounding.validate_explain(good_explain(why=why), story_facts(story), story)
    assert errors == [] and len(clean["why"]) == 2 and "9,999.99" not in json.dumps(clean)
    assert any("not in the evidence" in r for item in rejected for r in item["reasons"])


def test_a_reason_code_not_in_the_story_is_dropped():
    story = make_story()
    why = [{"text": "Slippage cost money.", "direction": "hurt", "reason_code": "SLIPPAGE"}] + good_explain()["why"]
    clean, rejected, _ = grounding.validate_explain(good_explain(why=why), story_facts(story), story)
    assert [w["reason_code"] for w in clean["why"]] == ["TIME_DECAY", "ENTERED_AGAINST_MODEL"]
    assert "not one of the story's reasons" in rejected[0]["reasons"][0]


def test_a_direction_that_disagrees_with_the_story_is_dropped_and_data_reads_as_neutral():
    story = make_story()
    why = [{"text": "Time decay hurt the trade.", "direction": "hurt", "reason_code": "TIME_DECAY"},
           {"text": "Prices were stale for part of the time.", "direction": "neutral", "reason_code": "QUOTES_STALE"}]
    clean, rejected, _ = grounding.validate_explain(good_explain(why=why), story_facts(story), story)
    assert [w["reason_code"] for w in clean["why"]] == ["QUOTES_STALE"]
    assert "does not match the story" in rejected[0]["reasons"][0]


def test_internal_key_names_are_rejected_in_bullets_and_headline():
    story = make_story()
    why = [{"text": "opt.tqs was below margin.tqs at entry.", "direction": "hurt", "reason_code": "ENTERED_AGAINST_MODEL"}]
    clean, rejected, _ = grounding.validate_explain(good_explain(why=why), story_facts(story), story)
    assert clean["why"] == [] and "internal key" in rejected[0]["reasons"][0]
    _, _, errors = grounding.validate_explain(good_explain(headline="Profit came from story.attribution.time."), story_facts(story), story)
    assert errors and "internal key" in errors[0]


def test_saying_news_caused_a_result_is_rejected_but_during_or_after_is_fine():
    story = make_story()
    caused = [{"text": "The RBI announcement caused the loss.", "direction": "hurt", "reason_code": "NEWS_WINDOW_IMPACT"}]
    clean, rejected, _ = grounding.validate_explain(good_explain(why=caused), story_facts(story), story)
    assert clean["why"] == [] and "during/after" in rejected[0]["reasons"][0]
    after = [{"text": "The trade lost ₹1,200.00 in the 30 minutes after an RBI release.", "direction": "hurt", "reason_code": "NEWS_WINDOW_IMPACT"}]
    clean, _, _ = grounding.validate_explain(good_explain(why=after), story_facts(story), story)
    assert [w["reason_code"] for w in clean["why"]] == ["NEWS_WINDOW_IMPACT"]
    _, _, errors = grounding.validate_explain(good_explain(headline="Lost money because of the RBI news."), story_facts(story), story)
    assert errors


def test_long_headlines_and_missing_blocks_ask_for_a_repair():
    story = make_story()
    _, _, errors = grounding.validate_explain(good_explain(headline=" ".join(["word"] * 30)), story_facts(story), story)
    assert errors and "25 words" in errors[0]
    assert grounding.validate_explain(None, {}, story, expect=True)[2] == ["explain block missing"]
    assert grounding.validate_explain(None, {}, story, expect=False) == (None, [], [])


def test_template_explain_comes_from_the_story():
    story = make_story()
    tpl = explain_module.template_explain(story)
    assert tpl["source"] == "TEMPLATE" and tpl["headline"] == story["headline_template"] and tpl["verdict"] == "LUCKY_WIN"
    assert [w["reason_code"] for w in tpl["why"]] == ["TIME_DECAY", "NEWS_WINDOW_IMPACT", "ENTERED_AGAINST_MODEL", "QUOTES_STALE"]
    assert tpl["why"][3]["direction"] == "neutral" and tpl["next_time"] == ["Skip setups the model marks NO TRADE."]
    unavailable = explain_module.template_explain({"version": "S1", "available": False, "reason": "no legs"})
    assert unavailable["verdict"] == "NOT_ENOUGH_INFO" and unavailable["why"] == []


def test_formatting_helpers():
    assert explain_module.money(123456.789, "INR") == "₹1,23,456.79" and explain_module.money(-1200, "INR") == "-₹1,200.00"
    assert explain_module.signed_money(5, "USD") == "+$5.00"
    assert explain_module.ist("2026-12-11T07:55:00.123456+00:00") == "11 Dec, 1:25 PM"
    assert explain_module.iso_seconds("2026-12-11T07:55:00.123456+00:00") == "2026-12-11T07:55:00+00:00"


# =====================================================================================================
# the trade review (prompt v4)
# =====================================================================================================
def _explain_for_story(story):
    why = [{"text": r["plain"], "direction": "neutral" if r["direction"] == "data" else r["direction"], "reason_code": r["code"],
            "evidence_refs": [f"story.reasons.{i}.code"]} for i, r in list(enumerate(story.get("reasons") or []))[:3] if r.get("plain")]
    return {"headline": "The trade closed; the reasons below come from the stored numbers.", "verdict": "NOT_ENOUGH_INFO",
            "why": why, "next_time": [], "analyst_note": "", "source": "AI"}


def test_v4_review_persists_a_valid_ai_explain_and_puts_the_story_first():
    instance, episode = closed_condor_with_review()
    story = explain_module.safe_story(episode)
    assert story["available"], story
    fake = FakeLLMClient("valid", good_response(summary="The trade made 829 INR net.", suggestions=[], explain=_explain_for_story(story)))
    review = review_episode(episode.pk, client=fake)
    assert review.prompt_version == "trade_review:v4" and not review.is_fallback
    assert review.explain["source"] == "AI" and review.explain["verdict"] == story["verdict"]["code"]
    assert len(review.explain["why"]) == len(_explain_for_story(story)["why"]) and len(fake.calls) == 1
    user = fake.calls[0]["user"]
    facts_text = user.split("<<<FACTS_JSON\n")[1]
    assert facts_text.index('"story.') < facts_text.index('"episode.')    # story group first
    assert "plain-English" not in fake.calls[0]["user"] and "explain" in fake.calls[0]["system"]


def test_hallucinated_number_in_why_is_dropped_but_the_review_and_headline_stay():
    instance, episode = closed_condor_with_review()
    story = explain_module.safe_story(episode)
    bad = _explain_for_story(story)
    bad["why"] = [{"text": "The trade earned ₹987,654.32 from luck.", "direction": story["reasons"][0]["direction"]
                   if story["reasons"][0]["direction"] != "data" else "neutral", "reason_code": story["reasons"][0]["code"]}] + bad["why"][1:]
    review = review_episode(episode.pk, client=FakeLLMClient("valid", good_response(summary="The trade made 829 INR net.", suggestions=[], explain=bad)))
    assert review.explain["source"] == "AI" and "987,654.32" not in json.dumps(review.explain)
    assert any(r.get("item") == "explain.why[0]" for r in review.rejected_items)


def test_an_invalid_headline_is_repaired_once_then_the_template_is_used():
    strat, episode = closed_stock()
    resp = good_response(explain={"headline": "opt.pop shows a 424242 rupee gain.", "verdict": "GOOD_TRADE", "why": [], "next_time": []})
    fake = FakeLLMClient("valid", resp)
    review = review_episode(episode.pk, client=fake)
    assert len(fake.calls) == 2 and "Your previous answer was rejected" in fake.calls[1]["user"]   # one repair retry
    assert not review.is_fallback and review.explain["source"] == "TEMPLATE"                       # the review itself is kept
    assert any(r.get("item") == "explain" for r in review.rejected_items)


def test_template_explain_when_the_model_is_off(settings):
    strat, episode = closed_stock()
    settings.INTELLIGENCE_MODEL_REVIEW = ""
    review = review_episode(episode.pk, client=FakeLLMClient("valid", good_response()))
    assert review.is_fallback and review.explain["source"] == "TEMPLATE" and review.explain["headline"]


def test_v4_is_only_a_candidate_while_an_older_prompt_is_active():
    from apps.intelligence.models import PromptTemplate

    PromptTemplate.objects.create(name="trade_review", version=3, system_prompt="v3", output_schema=prompts.output_schema_v3(), active=True)
    assert prompts.get_active_template().version == 3
    candidate = PromptTemplate.objects.get(name="trade_review", version=4)
    assert not candidate.active and "explain" in candidate.output_schema["properties"] and "during or after" in candidate.system_prompt.lower()
    strat, episode = closed_stock()
    review = review_episode(episode.pk, client=FakeLLMClient("valid", good_response()))   # v3 output has no explain
    assert review.prompt_version == "trade_review:v3" and review.explain["source"] == "TEMPLATE"


def test_explain_scores_and_the_gate_for_a_v4_candidate():
    from apps.intelligence.services import evals

    case = next(c for c in evals.load_golden() if c["name"] == "broken_condor_against_model")
    story = explain_module.story_from_facts(case["facts"])
    good = {"headline": story["headline_template"], "verdict": "LUCKY_WIN", "next_time": [],
            "why": [{"text": r["plain"], "direction": r["direction"], "reason_code": r["code"]} for r in story["reasons"]]}
    scored = evals.score_explain(good, case["facts"], case)
    assert scored["schema_valid"] and scored["reason_code_valid"] == 5 and scored["direction_agrees"] == 5
    assert scored["banned_key_texts"] == 0 and scored["causal_news_texts"] == 0 and scored["required_codes_met"]
    bad = dict(good, why=[{"text": "margin.tqs caused by the news.", "direction": "helped", "reason_code": "PRICE_MOVE"}])
    worse = evals.score_explain(bad, case["facts"], case)
    assert worse["reason_code_valid"] == 0 and worse["banned_key_texts"] == 1 and worse["causal_news_texts"] == 1
    base = {"schema_valid_rate": 1.0, "fatal_rate": 0.0, "hallucinated_number_rate": 0.0, "composite": 0.9}
    passing = {"explain_schema_valid_rate": 1.0, "banned_key_rate": 0.0, "causal_wording_rate": 0.0, "reason_code_validity": 1.0, "composite": 0.95}
    assert evals.beats({**base, "explain": passing}, base)                                   # tie on v3 metrics, but it explains
    assert not evals.beats({**base, "explain": {**passing, "causal_wording_rate": 0.1}}, base)


# =====================================================================================================
# open-trade "explain so far"
# =====================================================================================================
def test_explain_so_far_returns_an_ai_explain_when_grounded(monkeypatch):
    pf, underlying, instance, legs, episode = open_condor()
    quote_condor(underlying, legs)
    live.monitor_episode(episode)
    story = explain_module.safe_story(episode)
    resp = {"commentary": "The structure is open.", "watch_items": [], "explain": {**_explain_for_story(story), "verdict": "LUCKY_WIN"}}
    out = commentary.comment_on(episode, client=FakeLLMClient("valid", resp))
    assert out["commentary"] == "The structure is open." and out["source"] == "AI" and out["explain"]["source"] == "AI"
    assert LlmRunLog.objects.get(scope="LIVE_COMMENTARY").model == "fake-fast"


def test_explain_so_far_falls_back_to_the_template(settings):
    pf, underlying, instance, legs, episode = open_condor()
    quote_condor(underlying, legs)
    live.monitor_episode(episode)
    out = commentary.comment_on(episode, client=FakeLLMClient("timeout"))
    assert out["commentary"] is None and out["explain"]["source"] == "TEMPLATE" and "did not succeed" in out["fallback_reason"]
    settings.INTELLIGENCE_REVIEWS_ENABLED = False
    assert commentary.comment_on(episode)["explain"]["source"] == "TEMPLATE"


# =====================================================================================================
# report v3 (contract section 4)
# =====================================================================================================
PRIMARY = ["summary", "numbers", "news"]
TECHNICAL = ["entry_checks", "legs", "timeline", "context", "inputs", "selection", "metrics", "provenance"]


def _check_layout(data):
    ids = [s["id"] for s in data["sections"]]
    assert ids[:3] == PRIMARY and ids[-len(TECHNICAL):] == TECHNICAL
    for sec in data["sections"]:
        assert sec["importance"] in ("primary", "secondary", "technical") and isinstance(sec["default_open"], bool)
        assert sec["default_open"] == (sec["importance"] == "primary")
    by_id = {s["id"]: s for s in data["sections"]}
    assert all(by_id[i]["importance"] == "primary" for i in PRIMARY) and all(by_id[i]["importance"] == "technical" for i in TECHNICAL)
    assert all(s["importance"] == "secondary" for s in data["sections"] if s["id"] not in PRIMARY + TECHNICAL)
    return by_id


def test_report_v3_for_a_closed_condor_has_the_new_blocks_in_order():
    instance, episode = closed_condor_with_review()
    LiveAlert.objects.filter(episode=episode).update(occurrences=13598, last_seen=h.at(4, hours=3))  # seen many times: shown once
    review_episode(episode.pk, client=FakeLLMClient("valid", good_response(summary="The trade made 829 INR net.", suggestions=[],
                                                                          explain=_explain_for_story(explain_module.safe_story(episode)))))
    data = report.build_report(TradeEpisode.objects.get(pk=episode.pk))
    assert data["report_version"] == "3"
    by_id = _check_layout(data)
    kinds = [b["type"] for b in by_id["summary"]["blocks"]]
    assert kinds[0] == "verdict" and "reasons" in kinds
    verdict = by_id["summary"]["blocks"][0]
    assert verdict["source"] == "AI" and verdict["result"]["currency"] == "INR" and verdict["so_far"] is False and verdict["label"]
    numbers = [b["type"] for b in by_id["numbers"]["blocks"]]
    assert numbers == ["stat_strip", "chart_series"]
    chart = by_id["numbers"]["blocks"][1]
    assert len(chart["points"]) == 2 and {m["kind"] for m in chart["markers"]} >= {"entry", "peak", "worst", "exit", "alert"}
    legs = by_id["legs"]["blocks"][0]
    assert legs["type"] == "table" and len(legs["rows"]) == 4 and "Entry slippage (bps)" in legs["columns"]
    timeline = by_id["timeline"]["blocks"][0]
    assert timeline["columns"][0] == "Time (IST)" and all("." not in t.split("+")[0][-7:] for t in timeline["iso_times"])
    alert_rows = [r for r in timeline["rows"] if r[1].startswith("Alert")]
    assert len(alert_rows) == 1 and "seen 13598x" in alert_rows[0][2]
    assert all(" AM" in r[0] or " PM" in r[0] for r in timeline["rows"])
    gates = [b for b in by_id["entry_checks"]["blocks"] if b["type"] == "gate_checks"]
    story = explain_module.safe_story(episode)
    assert bool(gates) == bool((story.get("decision") or {}).get("gates"))


def test_report_v3_for_an_open_trade_has_a_so_far_story():
    pf, underlying, instance, legs, episode = open_condor()
    quote_condor(underlying, legs)
    live.monitor_episode(episode)
    data = report.build_report(TradeEpisode.objects.get(pk=episode.pk))
    by_id = _check_layout(data)
    verdict = by_id["summary"]["blocks"][0]
    assert verdict["type"] == "verdict" and verdict["so_far"] is True and verdict["source"] == "TEMPLATE" and verdict["status"] == "OPEN"
    assert by_id["numbers"]["blocks"][0]["items"][0]["label"] == "P&L now"


def test_exports_follow_the_same_order_and_render():
    instance, episode = closed_condor_with_review()
    data = report.build_report(TradeEpisode.objects.get(pk=episode.pk))
    frozen, digest, artifact = report_export.freeze(episode, data)
    md = report.to_markdown(frozen)
    headline = frozen["sections"][0]["blocks"][0]["headline"]
    assert headline and headline in md and md.index("## Summary") < md.index("# Appendix: technical details") < md.index("## Legs and fills")
    html = report_export.to_html(frozen, digest, True)
    assert "class=\"card\"" in html and "Appendix: technical details" in html and "Verdict" in html
    pdf = report_export.to_pdf(frozen, digest, True)
    assert pdf.startswith(b"%PDF") and pdf.rstrip().endswith(b"%%EOF") and b"Appendix: technical details" in pdf  # uncompressed


def test_a_v3_report_gets_a_new_hash_and_old_artifacts_are_kept():
    from apps.intelligence.models import ReportArtifact

    instance, episode = closed_condor_with_review(with_live=False)
    old = {"title": "x", "report_version": "2", "sections": []}
    ReportArtifact.objects.create(kind="TRADE", scope_key=f"episode:{episode.pk}", content_hash=report_export.canonical_hash(old),
                                  report_version="2", content=old, provenance={})
    _, digest, artifact = report_export.freeze(episode, report.build_report(TradeEpisode.objects.get(pk=episode.pk)))
    assert artifact.report_version == "3" and ReportArtifact.objects.filter(scope_key=f"episode:{episode.pk}").count() == 2
    assert ReportArtifact.objects.get(report_version="2").content_hash == report_export.canonical_hash(old)


# =====================================================================================================
# Today page (daily report, contract section 4)
# =====================================================================================================
def test_daily_report_has_the_plain_primary_sections_first():
    condor_day()
    aapl_day()
    data, frozen = session_report.daily_report(DAY, now=LATE)
    ids = [s["id"] for s in data["sections"]]
    assert ids[:5] == ["day_summary", "went_well", "went_badly", "common_thread", "news"] and ids[-1] == "provenance"
    assert data["report_version"] == "D2"
    by_id = {s["id"]: s for s in data["sections"]}
    assert all(by_id[i]["importance"] == "primary" for i in ids[:5])
    assert all(s["importance"] == "technical" and s["default_open"] is False for s in data["sections"][5:])
    strips = [b for b in by_id["day_summary"]["blocks"] if b["type"] == "stat_strip"]
    assert {s["zone"] for s in strips} == {"XNSE", "XNYS"}                  # one strip per exchange: currencies never mixed
    assert {i.get("currency") for s in strips for i in s["items"] if i.get("currency")} == {"INR", "USD"}
    assert all(len({i.get("currency") for i in s["items"] if i.get("currency")}) == 1 for s in strips)
    well = by_id["went_well"]["blocks"][0]
    assert well["type"] == "reasons" and len(well["items"]) == 2
    assert all(i["episode_id"] and i["link"].endswith("/report/") and i["direction"] == "helped" for i in well["items"])
    md = report.to_markdown(data)
    assert md.index("## What happened today") < md.index("# Appendix: technical details")


def test_common_thread_counts_reasons_across_losing_trades():
    trades = [{"pnl": -10.0, "reasons": [{"code": "PRICE_NEAR_SHORT_STRIKE", "direction": "hurt"}]} for _ in range(3)]
    trades.append({"pnl": -5.0, "reasons": [{"code": "COSTS", "direction": "hurt"}]})
    lines, codes = session_report.common_thread(trades)
    assert lines[0].startswith("3 of 4 losing trades") and codes[0] == {"group": "losing", "code": "PRICE_NEAR_SHORT_STRIKE", "count": 3, "of": 4}


# =====================================================================================================
# weekly plain bullets
# =====================================================================================================
def test_weekly_plain_bullets_carry_n_and_the_range():
    totals = {"INR": {"n": 12, "losses": 7, "wins": 5, "codes": {
        "INCOMPLETE_STRUCTURE": {"trades": 7, "losses_with": 7, "wins_with": 0, "total_impact": -4200.0, "min_impact": -900.0,
                                 "max_impact": -200.0, "with_impact": 7}}}}
    bullets = weekly.plain_bullets(totals)
    assert bullets[0].startswith("7 of 7 losing INR trades had a missing leg") and "-₹4,200.00 in total" in bullets[0]
    assert "-₹900.00 to -₹200.00" in bullets[0] and "n = 7" in bullets[0]


def test_weekly_review_stores_plain_bullets_and_the_model_sees_them(settings):
    closed_stock()
    review = weekly.weekly_review("SMA_CROSSOVER", client=FakeLLMClient("valid", {}))
    assert review.verdict == "Insufficient data" and isinstance(review.explain["plain_bullets"], list)
    from tests.intelligence.test_phase4 import staff_client as client_for

    rows = client_for().get("/api/v1/intelligence/reviews/?scope=WEEKLY").json()["data"]
    weekly_rows = [r for r in rows if r["scope"] == "WEEKLY"]
    assert weekly_rows and "plain_bullets" in weekly_rows[0]
    facts = weekly.build_facts("SMA_CROSSOVER", plain=({"USD": {"n": 1, "losses": 0, "wins": 1, "codes": {}}}, ["x"]))
    assert facts["plain_bullets[0]"] == "x" and facts["reasons.USD.n"] == 1


# =====================================================================================================
# API fields (additive)
# =====================================================================================================
def test_episode_list_rows_carry_the_verdict_and_headline():
    instance, closed = closed_condor_with_review(with_live=False)
    review_episode(closed.pk, client=FakeLLMClient("valid", good_response(summary="The trade made 829 INR net.", suggestions=[],
                                                                         explain=_explain_for_story(explain_module.safe_story(closed)))))
    client = staff_client()
    rows = client.get("/api/v1/intelligence/episodes/").json()["data"]
    row = rows[0]
    assert {"verdict", "verdict_label", "headline"} <= set(row)
    assert row["headline"] == TradeReview.objects.get(episode=closed).explain["headline"] and row["verdict_label"]


def test_open_episode_list_row_and_live_story_now_come_from_the_template_story():
    pf, underlying, instance, legs, episode = open_condor()
    quote_condor(underlying, legs)
    live.monitor_episode(episode)
    client = staff_client()
    row = client.get("/api/v1/intelligence/episodes/").json()["data"][0]
    story = explain_module.safe_story(episode)
    if story["available"]:
        assert row["headline"] == story["headline_template"] and row["verdict_label"].endswith("so far") or row["verdict"] == "NOT_ENOUGH_INFO"
    detail = client.get(f"/api/v1/intelligence/episodes/{episode.pk}/live/").json()["data"]
    assert "story_now" in detail
    if story["available"]:
        assert detail["story_now"]["headline"] == story["headline_template"] and len(detail["story_now"]["reasons"]) <= 3


def test_commentary_endpoint_returns_the_explain_shape(monkeypatch):
    pf, underlying, instance, legs, episode = open_condor()
    quote_condor(underlying, legs)
    live.monitor_episode(episode)
    monkeypatch.setattr("apps.intelligence.services.commentary.get_client", lambda: FakeLLMClient("timeout"))
    data = _post(staff_client(), f"/api/v1/intelligence/episodes/{episode.pk}/live-commentary/", "rb1").json()["data"]
    assert set(data["explain"]) >= {"headline", "verdict", "why", "next_time", "source"} and data["explain"]["source"] == "TEMPLATE"
