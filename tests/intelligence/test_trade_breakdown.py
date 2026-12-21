"""The trade worked out in code, suggestions to test, and the Insights page fixes (21 Dec 2026).

The iron butterfly below is the real paper trade of 16-22 Dec 2026: sold the 25800 call and put, bought the 25700 put and
the 25900 call, 65 each, prices from the 21 Dec close, NIFTY at 25,562.
"""
from datetime import date, datetime, timezone as tz
from types import SimpleNamespace as Row

import pytest

from apps.intelligence.assistant import breakdown, checks, tools
from apps.intelligence.services.market_day import is_underlying

EXPIRY = date(2026, 12, 22)


def leg(symbol, side, right, strike, price):
    return Row(symbol=symbol, entry_side=side, right=right, strike=strike, entry_avg_price=price, entry_quantity=65, exit_quantity=0,
               exit_avg_price=0, multiplier=1, expiration=EXPIRY)


LEGS = [leg("NIFTY-25700-PE", "BUY", "P", 25700, 119.00), leg("NIFTY-25800-CE", "SELL", "C", 25800, 212.20),
        leg("NIFTY-25800-PE", "SELL", "P", 25800, 161.20), leg("NIFTY-25900-CE", "BUY", "C", 25900, 163.00)]
NOW = {"NIFTY-25700-PE": 161.85, "NIFTY-25800-CE": 15.50, "NIFTY-25800-PE": 244.35, "NIFTY-25900-CE": 7.80}


def butterfly():
    episode = Row(pk=41, status="OPEN", instance_name="test", instrument_symbol="NIFTY50", execution_mode="PAPER", currency="INR",
                  opened_at=datetime(2026, 12, 16, 4, 0, tzinfo=tz.utc), closed_at=None, commissions=81.52, exit_reason="", net_pnl=0,
                  legs=Row(all=lambda: LEGS))
    snap = Row(marks={k: {"price": v, "quality": "STALE"} for k, v in NOW.items()}, distances={"underlying": 25562.0},
               observed_at=datetime(2026, 12, 21, 10, 31, tzinfo=tz.utc), quote_freshness="STALE", mark_pnl=-3.52)
    return episode, snap


def test_the_structure_of_an_iron_butterfly():
    shape = breakdown.structure([(l, 65) for l in LEGS])
    assert shape["credit_received"] == 5941.0            # 91.40 x 65
    assert shape["most_it_can_make"] == 5941.0           # NIFTY exactly at 25,800 at expiry
    assert shape["most_it_can_lose"] == 559.0            # (100 - 91.40) x 65, capped by the bought wings
    assert shape["break_even_levels"] == [25708.6, 25891.4]
    assert shape["shape"] == "iron butterfly"
    assert shape["strikes"] == [25700.0, 25800.0, 25900.0] and shape["debit_paid"] is None


def test_the_trade_in_numbers_matches_the_strategy_page(monkeypatch):
    episode, snap = butterfly()
    monkeypatch.setattr(breakdown, "latest_snapshot", lambda e: snap)
    data = breakdown.of_episode(episode)["data"]
    results = {row["leg"]: row["result"] for row in data["legs"]}
    assert results == {"25700 put": 2785.25, "25800 call": 12785.5, "25800 put": -5404.75, "25900 call": -10088.0}
    assert data["legs_total"] == 78.0 and data["charges"] == 81.52 and data["result_after_charges"] == -3.52
    assert data["legs"][1]["plain"] == "Sold 65 x 25800 call at 212.2"
    assert data["index_now"] == 25562.0 and data["index_zone"] == "below the lowest strike (25700)"
    assert data["if_index_stays_here_until_expiry"] == -559.0
    now_row = [row for row in data["expiry_table"] if row["is_index_now"]]
    assert now_row == [{"index_at_expiry": 25562.0, "result_before_charges": -559.0, "is_index_now": True}]
    assert data["prices"] == "stale" and data["status"] == "open"


def test_a_closed_trade_uses_its_exit_prices(monkeypatch):
    closed = [Row(**{**vars(l), "exit_quantity": 65, "exit_avg_price": NOW[l.symbol]}) for l in LEGS]
    episode, _ = butterfly()
    episode.status, episode.closed_at, episode.legs = "CLOSED", datetime(2026, 12, 22, 9, 0, tzinfo=tz.utc), Row(all=lambda: closed)
    episode.net_pnl, episode.exit_reason = -3.52, "EXPIRY_RULE"
    monkeypatch.setattr(breakdown, "latest_snapshot", lambda e: pytest.fail("a closed trade needs no live prices"))
    data = breakdown.of_episode(episode)["data"]
    assert data["legs_total"] == 78.0 and data["result_after_charges"] == -3.52 and data["exit_reason"] == "expiry rule"
    assert data["structure"]["most_it_can_lose"] == 559.0 and "index_now" not in data


def test_a_naked_short_has_no_fixed_loss():
    short_call = [(leg("NIFTY-26000-CE", "SELL", "C", 26000, 50.0), 65)]
    shape = breakdown.structure(short_call)
    assert shape["most_it_can_lose"].startswith("very large") and shape["credit_received"] == 3250.0
    assert breakdown.structure([(Row(**{**vars(LEGS[0]), "strike": None}), 65)]) is None


def test_the_lookup_is_offered_to_the_planner():
    assert "trade_breakdown" in tools.TOOLS and tools.TOOLS["trade_breakdown"].card == "breakdown"
    assert "trade_breakdown" in tools.catalogue()


FOUND = {"F1": {"title": "test: the trade in numbers", "as_of": "21 Dec 2026", "source": "Trade record", "link": "",
                "data": {"index_now": 25562, "most_it_can_lose": 559, "strikes": [25700, 25800, 25900]}}}


def test_suggestions_to_test_are_kept_and_orders_are_dropped():
    parsed = {"answer": "It is near its largest loss of 559.", "followups": [],
              "blocks": [{"title": "Why it is not making money", "text": "NIFTY at 25,562 is below the 25,700 strike.", "sources": ["F1"]}],
              "suggestions": [{"text": "Consider testing wider wings in a backtest.", "sources": ["F1"]},
                              {"text": "Consider closing this trade now to stop the loss.", "sources": ["F1"]},
                              {"text": "Worth testing a smaller size when the index sits 900 points away.", "sources": ["F1"]}]}
    clean, problems = checks.check(parsed, FOUND, set())
    assert problems == []
    assert [s["text"] for s in clean["suggestions"]] == ["Consider testing wider wings in a backtest."]
    assert clean["blocks"][0]["title"] == "Why it is not making money"


def test_the_strategies_trade_nifty50_which_is_our_nifty():
    assert is_underlying("NIFTY50") and is_underlying("NIFTY") and is_underlying("nifty 50")
    assert not is_underlying("BANKNIFTY") and not is_underlying("AAPL") and not is_underlying(None)


def test_insights_gets_a_range_for_today(monkeypatch):
    from apps.intelligence.prediction import forecasts
    from apps.intelligence.services import morning

    monkeypatch.setattr(forecasts, "for_market", lambda horizon=5, history=None: {
        "status": "RANGE", "horizon": horizon, "low": 25601.2, "middle": 25808.0, "high": 25990.7, "chance_positive": 0.487,
        "last_day": date(2026, 12, 18)})
    today = morning._today()
    assert today["range"]["horizon"] == 1 and today["range"]["last_day"] == "2026-12-18"
    assert today["text"].startswith("Today: in about 8 of 10 similar past days, NIFTY closed between 25,601 and 25,991")
    assert "about as often higher as lower (49 of 100 higher)" in today["text"]
    monkeypatch.setattr(forecasts, "for_market", lambda horizon=5, history=None: {"status": "NOT_ENOUGH", "horizon": horizon})
    assert morning._today()["text"] == "There is not enough market history for today's range yet."
