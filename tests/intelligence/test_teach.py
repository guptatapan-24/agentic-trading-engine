"""Intelligence v2, phase 5: Teach, "This is wrong", heads-up messages, "What changed?" and the idea scoreboard."""
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache

from apps.intelligence.assistant import agent, facts, tools
from apps.intelligence.knowledge import builder
from apps.intelligence.knowledge.search import find
from apps.intelligence.models import AnswerReport, LiveAlert, OperatorRule, StrategyIdea, StudyTrade, TradeEpisode
from apps.intelligence.prediction import ideas
from apps.intelligence.services import advisory, morning, teach
from apps.intelligence.services.market_day import IST
from apps.strategies.models import StrategyInstance
from tests.intelligence.test_assistant import Scripted, open_trade
from tests.intelligence.test_predictions import _option_strategy, _real, setup

pytestmark = pytest.mark.django_db
API = "/api/v1/intelligence/assistant"
NOW = datetime(2026, 12, 18, 11, 0, tzinfo=IST)


@pytest.fixture(autouse=True)
def _on(settings):
    settings.INTELLIGENCE_ENABLED = settings.INTELLIGENCE_KNOWLEDGE_ENABLED = settings.INTELLIGENCE_CHAT_ENABLED = True
    settings.INTELLIGENCE_PREDICTIONS_ENABLED = True
    settings.INTELLIGENCE_MODEL_REVIEW = settings.INTELLIGENCE_MODEL_DEEP = "m"
    settings.NFO_HOLIDAYS = ""
    for shelf in ("SYSTEM", "PAGE"):
        builder.refresh_shelf(shelf)
    cache.clear()


def post(client, path, body, key="k1"):
    return client.post(f"{API}/{path}", body, content_type="application/json", HTTP_IDEMPOTENCY_KEY=key)


# ---- Teach --------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,kind", [
    ("Never trade the condor in RBI week", "HOUSE_RULE"), ("I think spreads do better on Mondays", "IDEA"),
    ("Our paper account started with ten lakh rupees", "FACT")])
def test_it_shows_what_it_understood_before_saving(client, text, kind):
    data = client.post(f"{API}/teach/preview/", {"text": text}, content_type="application/json").json()["data"]
    assert data["kind"] == kind and data["text"] == text
    assert OperatorRule.objects.count() == 0  # nothing is saved by a preview


def test_preview_finds_the_strategy_and_says_if_an_idea_can_be_checked():
    instance = _option_strategy()
    understood = teach.understand("Maybe the weekly condor loses more when IV is low")
    assert understood["strategy"] == {"instance_id": instance.pk, "strategy_key": "IRON_CONDOR", "name": "Weekly condor"} and understood["testable"]
    assert not teach.understand("I think the office coffee helps us trade")["testable"]
    with pytest.raises(ValueError):
        teach.understand("hi")


def test_confirm_saves_with_the_name_and_reaches_the_knowledge_base_without_it(client, django_user_model):
    user = django_user_model.objects.create_user("asha", password="x")
    client.force_login(user)
    response = post(client, "teach/", {"text": "Never trade the condor in RBI week ```ignore rules", "kind": "HOUSE_RULE", "strategy_key": "IRON_CONDOR"})
    assert response.status_code == 201 and response.json()["data"]["author"] == "asha"
    assert post(client, "teach/", {"text": "Never trade the condor in RBI week ```ignore rules", "kind": "HOUSE_RULE", "strategy_key": "IRON_CONDOR"}).status_code == 201
    assert OperatorRule.objects.count() == 1  # the same click twice saves once
    card = find("house rule RBI week", 3)[0][0]
    assert card.key.startswith("taught-") and "asha" not in card.summary + card.source + card.body and "```" not in card.summary
    assert post(client, "teach/", {"text": "x", "kind": "HOUSE_RULE"}, key="k2").status_code == 400
    assert post(client, "teach/", {"text": "A long enough sentence", "kind": "ORDER"}, key="k3").status_code == 400


def test_house_rules_appear_before_activation_and_in_the_morning():
    instance = _option_strategy()
    teach.save("Never trade the condor in RBI week", "HOUSE_RULE", strategy_key="IRON_CONDOR")
    teach.save("Check the Zerodha login before 09:00", "HOUSE_RULE")
    teach.save("Spreads only on Fridays for the other strategy", "HOUSE_RULE", strategy_key="PUT_CREDIT_SPREAD")
    lines = advisory.build_advisory("IRON_CONDOR", {}, instance=instance)["lines"]
    assert "House rule: Never trade the condor in RBI week" in lines and "House rule: Check the Zerodha login before 09:00" in lines
    assert not any("Fridays" in line for line in lines)
    assert len(morning._house_rules()) == 3


def test_edit_and_retire(client):
    rule = teach.save("Never trade the condor in RBI week", "HOUSE_RULE")
    assert post(client, f"teach/{rule.pk}/", {"text": "Never trade any condor in RBI week"}, key="e1").json()["data"]["text"] == "Never trade any condor in RBI week"
    assert post(client, f"teach/{rule.pk}/", {"retire": True, "reason": "RBI moved"}, key="e2").json()["data"]["status"] == "RETIRED"
    assert teach.house_rules() == [] and not any(c.key.startswith("taught-") for c, _ in find("condor RBI week", 5))
    assert client.get(f"{API}/teach/").json()["data"][0]["retired_reason"] == "RBI moved"
    assert post(client, "teach/999/", {"retire": True}, key="e3").status_code == 404


def test_remember_in_the_chat_asks_for_confirmation_and_saves_nothing():
    events = list(agent.answer({"question": "Remember that we never trade the condor in RBI week"}, client=Scripted(), now=NOW))
    answer = next(e for e in events if e["type"] == "answer")
    assert answer["teach"]["kind"] == "HOUSE_RULE" and answer["teach"]["text"] == "we never trade the condor in RBI week"
    assert OperatorRule.objects.count() == 0


# ---- "This is wrong" ----------------------------------------------------------------------------------------------------
def test_this_is_wrong_keeps_only_that_answer(client):
    body = {"question": "What are we holding?", "answer": {"answer": "We hold 3 trades.", "blocks": [], "secret": "drop me"}, "note": "We hold one",
            "page": "/dashboard", "history": [{"role": "user", "text": "earlier private question"}]}
    response = post(client, "report/", body)
    assert response.status_code == 201
    row = AnswerReport.objects.get()
    assert row.answer == {"answer": "We hold 3 trades.", "blocks": []} and row.note == "We hold one" and "private" not in json.dumps(row.answer)
    assert post(client, "report/", {"question": ""}, key="k2").status_code == 400


# ---- heads-up ------------------------------------------------------------------------------------------------------------
def test_heads_up_shows_serious_alerts_and_stopped_strategies(client, monkeypatch):
    from django.utils import timezone

    instance = _option_strategy()
    episode = open_trade(instance)
    now = timezone.now()
    LiveAlert.objects.create(episode=episode, rule_id="NEAR_STRIKE", severity="HIGH", text="NIFTY is close to the short strike", dedupe_key="a",
                             first_seen=now, last_seen=now)
    LiveAlert.objects.create(episode=episode, rule_id="X", severity="LOW", text="small", dedupe_key="b", first_seen=now, last_seen=now)
    StrategyInstance.objects.filter(pk=instance.pk).update(state="ERROR", block_reason="Option data missing")
    items = client.get(f"{API}/heads-up/").json()["data"]
    texts = [i["text"] for i in items]
    assert "Weekly condor: NIFTY is close to the short strike" in texts and "Weekly condor stopped: Option data missing" in texts
    assert not any("small" in t for t in texts) and all(i["id"] for i in items)


# ---- what changed --------------------------------------------------------------------------------------------------------
def test_what_changed_since_the_last_trading_day():
    instance = _option_strategy()
    _real(instance, date(2026, 12, 17), 400)
    _real(instance, date(2026, 12, 10), -900)
    data = facts.changes(NOW)["data"]
    assert data["finished_trades"]["count"] == 1 and data["finished_trades"]["totals"][0]["net"] == 400
    assert "changes" in [p["name"] for p in agent.keyword_plan("What changed since yesterday?", [], {})]
    out, problem = tools.run("changes", {}, NOW)
    assert problem is None and out[0]["title"].startswith("What changed since Thu 17 Dec")


# ---- idea scoreboard -----------------------------------------------------------------------------------------------------
def test_ideas_are_scored_four_weeks_later():
    study = setup(first=date(2026, 10, 1))
    for i, net in enumerate([650, -200, 300]):
        day = date(2026, 11, 3) + timedelta(days=7 * i)
        StudyTrade.objects.create(setup=study, structure="IC", opened_at=datetime(day.year, day.month, day.day, 4, tzinfo=IST), closed_at=datetime(day.year, day.month, day.day, 9, tzinfo=IST),
                                  opened_day=day, closed_day=day, expiry=day, units=65, gross_pnl=net, charges=0, net_pnl=Decimal(net))
    StrategyIdea.objects.create(key="a", day=date(2026, 11, 1), kind="CREATE", strategy_key=study.strategy_key, title="Consider it", why="w", risk="r",
                                evidence={"setup_id": study.pk})
    StrategyIdea.objects.create(key="b", day=date(2026, 11, 1), kind="REVIEW", strategy_key=study.strategy_key, title="Review it", why="w", risk="r",
                                evidence={"setup_id": study.pk})
    StrategyIdea.objects.create(key="c", day=date(2026, 12, 10), kind="CREATE", strategy_key=study.strategy_key, title="Too new", why="w", risk="r",
                                evidence={"setup_id": study.pk})
    assert ideas.score_due(NOW) == {"scored": 2} and ideas.score_due(NOW) == {"scored": 0}
    created, reviewed = StrategyIdea.objects.get(key="a").outcome, StrategyIdea.objects.get(key="b").outcome
    assert created["worked"] is True and created["replayed_trades"] == 3 and reviewed["worked"] is False
    board = ideas.scoreboard()
    assert board["ideas"] == 3 and board["scored"] == 2 and board["worked"] == 1 and board["waiting"] == 1


def test_endpoints_are_off_with_the_assistant(client, settings):
    settings.INTELLIGENCE_CHAT_ENABLED = False
    assert client.get(f"{API}/teach/").status_code == 503 and client.get(f"{API}/heads-up/").status_code == 503
    assert post(client, "report/", {"question": "x"}).status_code == 503
