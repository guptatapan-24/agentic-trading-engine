"""The Assistant's answers read like a client briefing: plain warnings, plain numbers, the right strategy (18 Dec 2026)."""
import json
import math

from apps.intelligence.assistant import agent, facts
from apps.intelligence.views_assistant import _line

STRATEGIES = [
    {"id": 1, "name": "Test", "type": "Iron condor", "on": False},
    {"id": 22, "name": "test", "type": "Iron condor", "on": False},
    {"id": 3, "name": "Test Delta", "type": "Delta", "on": False},
    {"id": 7, "name": "Iron Condor Test", "type": "Iron condor", "on": False},
    {"id": 9, "name": "Call Credit Spread", "type": "Call credit", "on": True},
]


def test_a_breached_strike_reads_as_plain_words():
    text = facts.plain_alert("The underlying is -0.24% from the short C strike 25600 (strike breached).", "NIFTY")
    assert text == "NIFTY has moved 0.24% past the 25600 call we sold, into the zone where that option loses money for us."
    assert facts.plain_alert("The underlying is 0.29% from the short P strike 25800.", "NIFTY") == \
        "NIFTY is 0.29% away from the 25800 put we sold."


def test_profit_given_back_reads_as_plain_words():
    over = facts.plain_alert("305% of the peak profit has been given back (soft-exit giveback level 25%).")
    assert over.startswith("The trade has lost all of its best profit and is now below where it started")
    assert "305%" in over and "25%" in over
    assert facts.plain_alert("100% of the peak profit has been given back (soft-exit giveback level 25%).") == \
        "The trade has given back all of its best profit (the warning level is 25%)."
    assert facts.plain_alert("48% of the peak profit has been given back (soft-exit giveback level 25%).") == \
        "The trade has given back 48% of its best profit (the warning level is 25%)."
    assert facts.plain_alert("Hedge leg unfilled.") == "Hedge leg unfilled."


def test_infinity_never_reaches_the_browser():
    assert facts.number(float("inf")) is None and facts.number(float("nan")) is None and facts.number(1.23456) == 1.23
    line = _line({"type": "cards", "cards": [{"data": {"profit_factor": float("inf"), "ok": [1.5, float("-inf")]}}]})
    assert json.loads(line) == {"type": "cards", "cards": [{"data": {"profit_factor": None, "ok": [1.5, None]}}]}


def test_scorecard_figures_come_with_plain_values():
    measures = {"absolute_return": {"value": 0.0179, "status": "Insufficient data"},
                "win_rate": {"value": 1.0, "status": "Insufficient data"},
                "profit_factor": {"value": math.inf, "status": "Insufficient data"},
                "sharpe": {"value": 18.9628, "status": "Insufficient data"}}
    plain = facts._plain_measures(measures)
    assert plain == {"return": "+1.79%", "trades_won": "100.00%", "profit_factor": "no losing trade yet", "sharpe": "18.96",
                     "too_early": True}
    assert facts._plain_measures({"absolute_return": {"value": -0.05, "status": "OK"}})["too_early"] is False
    assert facts._plain_returns({"absolute_return": 0.0179, "nifty_return": -0.0044, "days": 7}) == \
        {"absolute_return": "+1.79%", "nifty_return": "-0.44%"}


def test_a_name_shared_by_two_strategies_keeps_both():
    assert [s["id"] for s in agent.named_strategies("Why did the test strategy go bad?", STRATEGIES)] == [1, 22]
    assert [s["id"] for s in agent.named_strategies("How is Iron Condor Test doing?", STRATEGIES)] == [7]
    assert [s["id"] for s in agent.named_strategies("Compare Test Delta with Call Credit Spread", STRATEGIES)] == [3, 9]
    assert agent.named_strategies("Testing the waters", STRATEGIES) == []


def test_a_strategy_question_reads_open_trades_and_finished_trades():
    lookups, named = agent.strategy_lookups("Why did the test strategy go bad?", STRATEGIES, {})
    assert [s["id"] for s in named] == [1, 22]
    assert lookups == [{"name": "positions", "args": {}}, {"name": "trade_breakdown", "args": {"strategy": 1}},
                       {"name": "trade_breakdown", "args": {"strategy": 22}}, {"name": "trades", "args": {"strategy": 1}},
                       {"name": "trades", "args": {"strategy": 22}}, {"name": "strategies", "args": {}}]
    lookups, _ = agent.strategy_lookups("How is Call Credit Spread doing?", STRATEGIES, {})
    assert lookups[0] == {"name": "positions", "args": {"strategy": 9}}
    assert agent.strategy_lookups("Open Call Credit Spread", STRATEGIES, {})[0] == []


def test_the_answer_prompt_names_the_strategies_that_share_a_name():
    named = agent.named_strategies("Why did the test strategy go bad?", STRATEGIES)
    user = agent._answer_prompt("Why did the test strategy go bad?", [], {}, "", set(), [], None, named)
    assert "SEVERAL STRATEGIES MATCH THE NAME IN THE QUESTION: Test (off, Iron condor); test (off, Iron condor)" in user
    assert "SEVERAL STRATEGIES" not in agent._answer_prompt("q", [], {}, "", set(), [], None, named[:1])


def test_the_answer_rules_ask_for_a_client_briefing():
    rules = agent.ANSWER_SYSTEM
    for words in ('"1.79%"', "Never show ids", "too early", "on paper", "conclusion first", "warnings"):
        assert words in rules
    assert agent.ANSWER_SCHEMA["properties"]["blocks"]["maxItems"] == 4
    assert "suggestions" in agent.ANSWER_SCHEMA["properties"] and "Consider" in rules


def test_a_leg_reads_as_a_sentence():
    from types import SimpleNamespace as Leg

    sold = Leg(right="C", strike=24500, entry_side="SELL", entry_quantity=65, exit_quantity=0, entry_avg_price=40, symbol="NIFTY-24500-C")
    bought = Leg(right="P", strike=21900, entry_side="BUY", entry_quantity=65, exit_quantity=0, entry_avg_price=32.5, symbol="NIFTY-21900-P")
    stock = Leg(right=None, strike=None, entry_side="BUY", entry_quantity=50, exit_quantity=0, entry_avg_price=None, symbol="AAPL")
    assert facts.plain_leg(sold) == "Sold 65 x 24500 call at 40"
    assert facts.plain_leg(bought) == "Bought 65 x 21900 put at 32.5"
    assert facts.plain_leg(stock) == "Bought 50 x AAPL"


def test_after_the_repair_a_bad_paragraph_is_dropped_not_the_whole_answer():
    from apps.intelligence.assistant import checks

    found = {"F1": {"title": "Market", "as_of": "18 Dec 2026", "source": "Market history", "link": "",
                    "data": {"close": 25663, "trend_strength": 33.0}}}
    parsed = {"answer": "NIFTY closed at 25,663.", "followups": [], "blocks": [
        {"text": "It closed at 25,663 after a quiet day.", "sources": ["F1"]},
        {"text": "Trend strength is 33.0 (above 25 is strong).", "sources": ["F1"]}]}
    assert checks.check(parsed, found, set())[0] is None
    clean, problems = checks.check(parsed, found, set(), drop_bad_blocks=True)
    assert problems == [] and [b["text"] for b in clean["blocks"]] == ["It closed at 25,663 after a quiet day."]
    only_bad = {**parsed, "blocks": parsed["blocks"][1:]}
    assert checks.check(only_bad, found, set(), drop_bad_blocks=True)[0] is None
    bad_head = {**parsed, "answer": "NIFTY closed at 99,999."}
    assert checks.check(bad_head, found, set(), drop_bad_blocks=True)[0] is None
