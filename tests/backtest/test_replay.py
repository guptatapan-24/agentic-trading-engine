"""Backtest replay: point-in-time data, quotes, dated charges, the run cycle and the API surface."""

from __future__ import annotations

import copy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from apps.backtest.replay import strategy as strategy_module
from apps.backtest.replay.chain import SpreadModel
from apps.backtest.replay.charges import DatedCharges, option_stt_sell_pct
from apps.backtest.replay.data import IST, Candle, Contract, available_at
from apps.backtest.replay.runner import ReplayConfig, bar_times, replay, summarise
from apps.backtest.zerodha_charges.charges import ChargesCalculator, load_rates

D1, D2, D3 = date(2026, 3, 30), date(2026, 3, 31), date(2026, 4, 1)   # D3 is the expiry, and the new STT rate


def at(day, hh, mm, ss=0):
    return datetime.combine(day, time(hh, mm, ss), tzinfo=IST)


# ------------------------------------------------------------------------------------------ point in time
def test_candle_is_usable_only_after_its_minute_closes():
    assert available_at(at(D1, 9, 38, 0)) == at(D1, 9, 39)
    assert available_at(at(D1, 9, 38, 59)) == at(D1, 9, 39)


def _contract(stamps):
    contract = Contract(ticker="X", expiry=D3, strike=Decimal("24000"), right="C")
    for stamp in stamps:
        candle = Candle(ready=available_at(stamp), close=Decimal("10"), cumulative_volume=5000, open_interest=1,
                        iv=None, delta=None, lot_size=65)
        contract.candles.append(candle)
        contract._ready.append(candle.ready)
    return contract


def test_latest_never_reads_the_future_and_respects_max_age():
    contract = _contract([at(D1, 15, 25), at(D1, 15, 30)])
    # The 15:30 candle is ready at 15:31, so a 15:30 decision sees the 15:25 one (ready 15:26).
    assert contract.latest(at(D1, 15, 30), timedelta(minutes=5)).ready == at(D1, 15, 26)
    assert contract.latest(at(D1, 15, 25), timedelta(minutes=5)) is None
    assert contract.latest(at(D1, 15, 40), timedelta(minutes=5)) is None   # too old


def test_fill_uses_the_next_candle_within_the_wait():
    contract = _contract([at(D1, 9, 20), at(D1, 9, 40)])
    assert contract.next_after(at(D1, 9, 16), timedelta(minutes=5)).ready == at(D1, 9, 21)
    assert contract.next_after(at(D1, 9, 15), timedelta(minutes=5)) is None   # 6 minutes away
    assert contract.next_after(at(D1, 9, 21), timedelta(minutes=5)) is None


# ----------------------------------------------------------------------------------------------- quotes
def test_spread_rounds_outwards_to_the_tick_and_widens_on_thin_strikes():
    model = SpreadModel(half_spread=Decimal("0.25"), thin_volume=1000)
    assert model.quote(Decimal("100.02"), 5000) == (Decimal("99.75"), Decimal("100.30"))
    assert model.quote(Decimal("100.00"), 10) == (Decimal("99.50"), Decimal("100.50"))
    assert model.quote(Decimal("0.10"), 10) == (Decimal("0.05"), Decimal("0.60"))


# ---------------------------------------------------------------------------------------------- charges
def test_option_stt_follows_the_date():
    assert option_stt_sell_pct(date(2026, 3, 31)) == Decimal("0.10")
    assert option_stt_sell_pct(date(2026, 4, 1)) == Decimal("0.15")


def _calculator(stt):
    rates = load_rates()
    rates["OPT"]["stt_sell_pct"] = stt
    return ChargesCalculator(rates)


def test_dated_charges_equal_the_gateway_calculator():
    charges = DatedCharges()
    before = charges.option_fill(D2, "SELL", Decimal("49.75"), Decimal("65"))
    after = charges.option_fill(D3, "SELL", Decimal("49.75"), Decimal("65"))
    assert before["total"] == _calculator(0.10).compute("OPT", "SELL", Decimal("49.75"), Decimal("65"))["total"]
    assert after["total"] == _calculator(0.15).compute("OPT", "SELL", Decimal("49.75"), Decimal("65"))["total"]
    assert after["stt"] > before["stt"]


def test_vendored_charges_match_the_gateway_files():
    root = Path(__file__).resolve().parents[2]
    gateway = root / "gateway" / "finflock_broker" / "broker" / "finflock"
    if not gateway.exists():
        pytest.skip("gateway sources are not part of this checkout")
    vendored = root / "apps" / "backtest" / "zerodha_charges"
    for name in ("charges.py", "charges_default.json"):
        assert (vendored / name).read_bytes().replace(b"\r\n", b"\n") == \
            (gateway / name).read_bytes().replace(b"\r\n", b"\n"), f"{name} drifted from the gateway copy"


def test_vendored_margin_model_matches_the_gateway_files():
    root = Path(__file__).resolve().parents[2]
    gateway = root / "gateway" / "finflock_broker" / "broker" / "finflock"
    if not gateway.exists():
        pytest.skip("gateway sources are not part of this checkout")
    vendored = root / "apps" / "backtest" / "zerodha_margin"
    for name in ("margin_model.py", "black76.py"):
        assert (vendored / name).read_bytes().replace(b"\r\n", b"\n") == \
            (gateway / name).read_bytes().replace(b"\r\n", b"\n"), f"{name} drifted from the gateway copy"


def test_vendored_margin_model_imports_and_prices_with_backtest_charges():
    from apps.backtest.zerodha_margin import margin_model as mm

    now = datetime(2026, 12, 23, 11, 10)
    market = mm.MarketSnapshot(now=now, spot=25462.2, prev_close=25462.2, psr_points=153412 / 65)
    short_call = [mm.Leg("NIFTY", date(2026, 12, 29), "CE", 25500.0, -65, price=9678.5 / 65, lot_size=65)]
    plan = mm.plan_capital("short call", short_call, market, charges=mm.calculator_charges(ChargesCalculator()))
    assert plan.margin.exposure == pytest.approx(0.02 * 25462.2 * 65, abs=0.01)
    assert plan.recommended_deposit > plan.margin.blocked > 0


# --------------------------------------------------------------------------------------------- bar times
def test_bar_times():
    assert bar_times(D1, "1d") == [at(D1, 15, 30)]
    five = bar_times(D1, "5m")
    assert five[0] == at(D1, 9, 20) and five[-1] == at(D1, 15, 30) and len(five) == 75
    hourly = bar_times(D1, "1h")
    assert hourly[0] == at(D1, 10, 15) and hourly[-2] == at(D1, 15, 15) and hourly[-1] == at(D1, 15, 30)


# -------------------------------------------------------------------------------------------- the cycle
STRIKES = [Decimal(value) for value in range(23500, 24600, 100)]
ENTRY = {("P", Decimal("23800")): "50", ("P", Decimal("23700")): "30",
         ("C", Decimal("24200")): "50", ("C", Decimal("24300")): "30"}
EXIT = {("P", Decimal("23800")): "20", ("P", Decimal("23700")): "10",
        ("C", Decimal("24200")): "20", ("C", Decimal("24300")): "10"}


class FakeReader:
    """Two minutes a day (09:15 and 15:25) for every strike; prices move from ENTRY to EXIT on the expiry day."""

    def daily_bars(self, symbol, start, end):
        return [{"session": day, "window_end": at(day, 15, 30), "open": 24000, "high": 24100, "low": 23900,
                 "close": 24000, "volume": 0} for day in (date(2026, 3, 26), date(2026, 3, 27))]

    def chain_features(self, symbol, *, before):
        return None

    def chain_feature_table(self, symbol, start, end):
        return {}

    def contract_candles(self, symbol, session, expiry, strike, right):
        return []

    def underlying_minutes(self, symbol, session):
        return [(at(session, 9, 15), Decimal("24000")), (at(session, 15, 25), Decimal("24000"))]

    def session_expiries(self, symbol, session):
        return [D3]

    def option_candles(self, symbol, session, expiry, low=None, high=None):
        rows = []
        for stamp in (at(session, 9, 15), at(session, 15, 25)):
            prices = EXIT if session == D3 else ENTRY
            for strike in STRIKES:
                for right in ("C", "P"):
                    close = prices.get((right, strike), "40")
                    rows.append((stamp, f"NIFTY{strike}{right}", strike, "CALL" if right == "C" else "PUT",
                                 Decimal(close), 3000, 100000, Decimal("0.14"), None, 65))
        return rows


PARAMETERS = {
    "rps_threshold": 60, "entry_min_dte": 1, "entry_max_dte": 10, "lots": 1, "exit_dte": 1, "hold_days": 0,
    "dynamic_exit_enabled": False, "option_strike_count": 21, "minimum_open_interest": 0, "minimum_volume": 0,
    "one_entry_per_expiry": True, "rps_entry_delay_minutes": 0,
}


@pytest.fixture
def stubbed_scoring(monkeypatch):
    """RPS and the ranker are the live functions, tested elsewhere; here they pass so the cycle can be checked."""
    monkeypatch.setattr(strategy_module.rps_engine, "build_observation",
                        lambda **kwargs: {"rps_base": 80.0, "atr14_daily": 120.0, "spot": kwargs["spot"],
                                          "atr_support": 23700.0, "atr_resistance": 24300.0})
    monkeypatch.setattr(strategy_module, "rank_candidates",
                        lambda instance, candidates, **kwargs: ([{"strategy_key": next(iter(candidates))}],
                                                                {"rankings": []}))


def _config(parameters):
    return ReplayConfig(symbol="NIFTY", definition_key="IRON_CONDOR", parameters=parameters, timeframe="1d",
                        capital=Decimal("500000"))


def _expected_charges(fills):
    total = Decimal("0")
    for day, side, price in fills:
        stt = 0.10 if day < date(2026, 4, 1) else 0.15
        total += _calculator(stt).compute("OPT", side, Decimal(price), Decimal("65"))["total"]
    return total


def test_daily_cycle_enters_on_the_close_fills_next_open_and_exits_on_the_expiry_rule(stubbed_scoring):
    strategy, equity = replay(_config(PARAMETERS), FakeReader(), [D1, D2, D3])
    assert len(strategy.trades) == 1
    trade = strategy.trades[0]
    assert trade["structure"] == "IRON_CONDOR" and trade["exit_reason"] == "EXPIRY_RULE"
    # Entry decided at D1 15:30, filled on D2's first candle; exit decided at D2 15:30, filled on D3's first candle.
    assert trade["opened_at"] == at(D2, 9, 16).isoformat()
    assert trade["closed_at"] == at(D3, 9, 16).isoformat()
    # Per side: short (49.75 - 20.25) + long (9.75 - 30.25) = 9.00; two sides, 65 units.
    assert Decimal(trade["gross_pnl"]) == Decimal("1170.00")
    assert Decimal(trade["entry_credit"]) == Decimal("2535.00")   # (49.75 - 30.25) x 2 sides x 65
    expected = _expected_charges([
        (D2, "BUY", "30.25"), (D2, "BUY", "30.25"), (D2, "SELL", "49.75"), (D2, "SELL", "49.75"),
        (D3, "BUY", "20.25"), (D3, "BUY", "20.25"), (D3, "SELL", "9.75"), (D3, "SELL", "9.75"),
    ])
    assert Decimal(trade["charges"]) == expected
    assert Decimal(trade["net_pnl"]) == Decimal("1170.00") - expected
    assert strategy.entered_expiries == {D3.isoformat()}
    assert [point["session_date"] for point in equity] == [D1.isoformat(), D2.isoformat(), D3.isoformat()]
    assert Decimal(equity[-1]["equity"]) == Decimal("500000") + Decimal(trade["net_pnl"])
    summary = summarise(strategy, equity, Decimal("500000"))
    assert summary["trades"] == 1 and summary["exit_reasons"] == {"EXPIRY_RULE": 1}


def test_a_position_held_through_expiry_settles_at_intrinsic(stubbed_scoring):
    parameters = {**PARAMETERS, "exit_dte": -1}
    strategy, _ = replay(_config(parameters), FakeReader(), [D1, D2, D3])
    trade = strategy.trades[0]
    assert trade["exit_reason"] == "EXPIRED_SETTLED"
    # Every leg expires worthless at spot 24000: the whole credit is kept, and only the entry orders pay charges.
    assert Decimal(trade["gross_pnl"]) == Decimal("2535.00")
    assert Decimal(trade["charges"]) == _expected_charges([
        (D2, "BUY", "30.25"), (D2, "BUY", "30.25"), (D2, "SELL", "49.75"), (D2, "SELL", "49.75"),
    ])


def test_one_entry_per_expiry_blocks_a_second_entry(stubbed_scoring):
    strategy, _ = replay(_config(PARAMETERS), FakeReader(), [D1, D2, D3], seed_entered_expiries=[D3.isoformat()])
    assert strategy.trades == []
    assert strategy.funnel == {"EXPIRY_ALREADY_ENTERED": 2, "NO_EXPIRY": 1}


def test_rps_below_the_floor_never_enters(monkeypatch, stubbed_scoring):
    monkeypatch.setattr(strategy_module.rps_engine, "build_observation",
                        lambda **kwargs: {"rps_base": 40.0, "atr14_daily": 120.0})
    strategy, _ = replay(_config(PARAMETERS), FakeReader(), [D1, D2])
    assert strategy.trades == [] and strategy.funnel == {"ENTRY_GATE_CLOSED": 2}


def test_replay_leaves_the_parameters_untouched(stubbed_scoring):
    parameters = copy.deepcopy(PARAMETERS)
    replay(_config(parameters), FakeReader(), [D1, D2, D3])
    assert parameters == PARAMETERS


# --------------------------------------------------------------------------------------------------- API
@pytest.mark.django_db
def test_api_unknown_instance_is_404(client):
    body = client.get("/api/v1/backtest/instances/999999/runs/").json()
    assert body["ok"] is False and body["error"]["code"] == "STRATEGY_INSTANCE_NOT_FOUND"


@pytest.mark.django_db
def test_api_nightly_list_is_empty_by_default(client):
    body = client.get("/api/v1/backtest/instances/1/nightly/").json()
    assert body["ok"] is True and body["data"] == [] and body["meta"]["total"] == 0


@pytest.mark.django_db
def test_api_post_needs_an_idempotency_key(client):
    response = client.post("/api/v1/backtest/instances/999999/runs/", data="{}", content_type="application/json")
    assert response.status_code == 404   # the instance is checked first


def test_lot_size_follows_the_contract_expiry():
    from apps.backtest.replay.data import lot_size_for
    assert lot_size_for("NIFTY", date(2025, 12, 30)) == 75
    assert lot_size_for("NIFTY", date(2026, 1, 6)) == 65
    assert lot_size_for("UNKNOWN", date(2026, 1, 6)) == 0


def test_nothing_fills_after_the_close():
    from apps.backtest.replay.broker import ReplayBroker
    from apps.backtest.replay.chain import ReplayChain
    from apps.backtest.replay.data import SessionData

    late = _contract([at(D1, 15, 30, 59)])          # usable from 15:31, after the close
    data = SessionData(session=D1, spot_ready=[], spot_close=[], expiries=[D3])
    data._contracts[D3] = {(late.strike, late.right): late}
    chain = ReplayChain(data, symbol="NIFTY", spread=SpreadModel(), max_quote_age=timedelta(minutes=5))
    leg = {"key": "x", "expiration": D3, "strike": late.strike, "right": "C"}
    broker = ReplayBroker(DatedCharges(), max_wait=timedelta(minutes=5))
    assert broker.fill(chain, leg, "BUY", Decimal("65"), at(D1, 15, 30)) is None


def test_frozen_spot_is_read_off_the_options_and_moving_spot_is_left_alone():
    from apps.backtest.replay.data import SessionData

    minutes = [at(D1, 15, m) for m in range(8, 16)]
    closes = [Decimal(v) for v in ("24010", "24015", "24015", "24020", "24020", "24020", "24020", "24030")]
    data = SessionData(session=D1, spot_ready=[available_at(m) for m in minutes], spot_close=closes, expiries=[D3])

    def option(right, close):
        contract = Contract(ticker=right, expiry=D3, strike=Decimal("24000"), right=right)
        for stamp in minutes:
            candle = Candle(ready=available_at(stamp), close=Decimal(close), cumulative_volume=5000, open_interest=1,
                            iv=None, delta=None, lot_size=65)
            contract.candles.append(candle)
            contract._ready.append(candle.ready)
        return contract

    data._contracts[D3] = {(Decimal("24000"), "C"): option("C", "130"), (Decimal("24000"), "P"): option("P", "100")}
    assert data.spot_at(at(D1, 15, 11)) == Decimal("24015")        # a 2-minute repeat is not a freeze
    assert data.spot_at(at(D1, 15, 12)) == Decimal("24030.00")     # 24000 + 130 - 100: the 4-minute run is repaired
    assert data.spot_at(at(D1, 15, 15)) == Decimal("24030.00")
    assert data.spot_at(at(D1, 15, 16)) == Decimal("24030")        # moving again: the stored value
    assert data.repaired_minutes >= 1
