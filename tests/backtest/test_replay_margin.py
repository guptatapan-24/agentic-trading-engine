"""Capital needed in the options backtest (report only): two iron condors whose margin can be worked out by hand.

The market is flat (spot and every close 24,000, so EWMA sigma is 0 and the price scan range sits on its 9.3% floor:
2,232 points). The condor is short 23800P / 24200C and long 23700P / 24300C, one lot of 65. A 2,232-point move takes
one side 100 points in the money and the other far out of it, so SPAN = the worst-case value of the book = 65 x 100
discounted to the expiry, whatever the marks are. Exposure is 2% of the previous close per short unit: 2 x 65 x 480 =
62,400, and on expiry day the same again as expiry-day ELM.

Trade 1 (expiry E1 = S3): decided S1 15:30, filled S2 09:16, exit decided S2 15:30, filled S3 09:16.
Trade 2 (expiry E2 = S5): decided S3 15:30, filled S4 09:16, exit decided S4 15:30, filled S5 09:16.
The binding moment is S3 09:15: the expiry-day ELM doubles the exposure while trade 1's credit is the only cash in.
At S5 09:15 the same margin is offset by trade 1's profit as well, so it binds less.
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from apps.backtest.replay import strategy as strategy_module
from apps.backtest.replay.charges import DatedCharges
from apps.backtest.replay.data import IST
from apps.backtest.replay.margin import MarginTape
from apps.backtest.replay.runner import ReplayConfig, assumptions, replay

S1, S2, S3, S4, S5 = (date(2026, 4, 6), date(2026, 4, 7), date(2026, 4, 8), date(2026, 4, 9), date(2026, 4, 10))
E1, E2 = S3, S5
SESSIONS = [S1, S2, S3, S4, S5]
STRIKES = [Decimal(value) for value in range(23500, 24600, 100)]
ENTRY = {("P", Decimal("23800")): "50", ("P", Decimal("23700")): "30",
         ("C", Decimal("24200")): "50", ("C", Decimal("24300")): "30"}
EXIT = {("P", Decimal("23800")): "20", ("P", Decimal("23700")): "10",
        ("C", Decimal("24200")): "20", ("C", Decimal("24300")): "10"}
CAPITAL = Decimal("100000")
EXPOSURE = 2 * 65 * 0.02 * 24000          # 62,400: two short legs, 2% of the previous close
RATE = 0.065                               # the model's Black-76 discount rate


def at(day, hh, mm):
    return datetime.combine(day, time(hh, mm), tzinfo=IST)


def discounted_width(now: datetime, expiry: date) -> float:
    """65 units x 100 points, discounted from `now` to the 15:30 expiry."""
    years = (datetime.combine(expiry, time(15, 30), tzinfo=IST) - now).total_seconds() / (365 * 86400)
    return 6500 * math.exp(-RATE * years)


class FlatReader:
    """Spot 24,000 at 09:15 and 15:25 every session; two expiries; option closes move to EXIT on their expiry day."""

    def daily_bars(self, symbol, start, end):
        day, rows = start, []
        while day <= end:
            rows.append({"session": day, "window_end": at(day, 15, 30), "open": 24000, "high": 24000, "low": 24000,
                         "close": 24000, "volume": 0})
            day += timedelta(days=1)
        return rows

    def chain_feature_table(self, symbol, start, end):
        return {}

    def contract_candles(self, symbol, session, expiry, strike, right):
        return []

    def underlying_minutes(self, symbol, session):
        return [(at(session, 9, 15), Decimal("24000")), (at(session, 15, 25), Decimal("24000"))]

    def session_expiries(self, symbol, session):
        return [expiry for expiry in (E1, E2) if expiry >= session]

    def option_candles(self, symbol, session, expiry, low=None, high=None):
        rows = []
        prices = EXIT if session == expiry else ENTRY
        for stamp in (at(session, 9, 15), at(session, 15, 25)):
            for strike in STRIKES:
                for right in ("C", "P"):
                    rows.append((stamp, f"NIFTY{strike}{right}", strike, "CALL" if right == "C" else "PUT",
                                 Decimal(prices.get((right, strike), "40")), 3000, 100000, Decimal("0.14"), None, 65))
        return rows


PARAMETERS = {
    "rps_threshold": 60, "entry_min_dte": 1, "entry_max_dte": 10, "lots": 1, "exit_dte": 1, "hold_days": 0,
    "dynamic_exit_enabled": False, "option_strike_count": 21, "minimum_open_interest": 0, "minimum_volume": 0,
    "one_entry_per_expiry": True, "rps_entry_delay_minutes": 0,
}


@pytest.fixture
def stubbed_scoring(monkeypatch):
    monkeypatch.setattr(strategy_module.rps_engine, "build_observation",
                        lambda **kwargs: {"rps_base": 80.0, "atr14_daily": 120.0, "spot": kwargs["spot"],
                                          "atr_support": 23700.0, "atr_resistance": 24300.0})
    monkeypatch.setattr(strategy_module, "rank_candidates",
                        lambda instance, candidates, **kwargs: ([{"strategy_key": next(iter(candidates))}],
                                                                {"rankings": []}))


def _config():
    return ReplayConfig(symbol="NIFTY", definition_key="IRON_CONDOR", parameters=dict(PARAMETERS), timeframe="1d",
                        capital=CAPITAL)


def _entry_charges(day):
    charges = DatedCharges()
    return sum((charges.option_fill(day, side, Decimal(price), Decimal("65"))["total"]
                for side, price in (("BUY", "30.25"), ("BUY", "30.25"), ("SELL", "49.75"), ("SELL", "49.75"))),
               Decimal("0"))


@pytest.fixture
def run(stubbed_scoring):
    tape = MarginTape("NIFTY")
    strategy, equity = replay(_config(), FlatReader(), SESSIONS, margin_tape=tape)
    return strategy, equity, tape.report(strategy, equity, capital=CAPITAL, lots=PARAMETERS["lots"])


def test_the_fixture_makes_the_two_trades_by_hand(run):
    strategy, _, _ = run
    assert [(t["expiry"], t["opened_at"], t["closed_at"]) for t in strategy.trades] == [
        (E1.isoformat(), at(S2, 9, 16).isoformat(), at(S3, 9, 16).isoformat()),
        (E2.isoformat(), at(S4, 9, 16).isoformat(), at(S5, 9, 16).isoformat()),
    ]


def test_the_margin_tape_changes_nothing_the_replay_reports(stubbed_scoring):
    plain = replay(_config(), FlatReader(), SESSIONS)
    taped = replay(_config(), FlatReader(), SESSIONS, margin_tape=MarginTape("NIFTY"))
    assert taped[0].trades == plain[0].trades and taped[1] == plain[1]
    assert taped[0].funnel == plain[0].funnel and taped[0].warnings == plain[0].warnings


def test_per_trade_entry_margin(run):
    _, _, report = run
    first = report["trades"][1]
    assert first["span"] == pytest.approx(discounted_width(at(S2, 9, 16), E1), abs=1)
    assert first["exposure"] == pytest.approx(EXPOSURE, abs=0.01)
    assert first["expiry_day_elm"] == 0
    assert first["blocked"] == pytest.approx(first["span"] + EXPOSURE, abs=0.01)
    # Hedge first: both wings are paid (2 x 30.25 x 65) before the shorts are sold.
    assert first["entry_cash_hedge_first"] == pytest.approx(2 * 30.25 * 65 + first["blocked"], abs=0.01)
    assert first["expiry_day_addon"] == pytest.approx(EXPOSURE, abs=0.01)
    # Held into expiry day: the peak is the 09:15 margin with the expiry-day ELM on top.
    assert first["peak_blocked_while_open"] == pytest.approx(discounted_width(at(S3, 9, 15), E1) + 2 * EXPOSURE, abs=1)
    assert first["peak_at"] == at(S3, 9, 15).isoformat()
    second = report["trades"][2]
    assert second["peak_at"] == at(S5, 9, 15).isoformat()


def test_required_deposit_and_binding_moment(run):
    strategy, _, report = run
    capital = report["summary"]
    cash_after_entry = 2535 - float(_entry_charges(S2))       # credit (49.75 - 30.25) x 2 x 65, less charges
    required = discounted_width(at(S3, 9, 15), E1) + 2 * EXPOSURE - cash_after_entry
    assert float(capital["required_deposit"]) == pytest.approx(required, abs=1)
    assert float(capital["recommended_deposit"]) == pytest.approx(float(capital["required_deposit"]) * 1.10, abs=0.01)
    assert capital["binding_at"] == at(S3, 9, 15).isoformat()
    assert capital["binding_reason"] == "expiry-day open (ELM +2%)"
    net = sum(Decimal(t["net_pnl"]) for t in strategy.trades)
    assert capital["return_on_recommended_pct"] == round(float(net) / float(capital["recommended_deposit"]) * 100, 2)
    # 100,000 is short on both expiry days (about 128k needed) and enough on every other session.
    assert capital["sessions_short"] == 2
    assert capital["lots_fit_starting_capital"] == 0
    assert capital["starting_capital"] == "100000.00"
    assert capital["sessions_without_previous_close"] == 0


def test_equity_points_carry_the_margin_of_each_session(run):
    _, equity, report = run
    rows = report["equity"]
    assert list(rows) == [day.isoformat() for day in SESSIONS] == [point["session_date"] for point in equity]
    assert rows[S1.isoformat()] == {"margin_blocked": "0.00", "deposit_needed": "0.00"}
    s3 = rows[S3.isoformat()]
    assert float(s3["margin_blocked"]) == pytest.approx(discounted_width(at(S3, 9, 15), E1) + 2 * EXPOSURE, abs=1)
    assert s3["deposit_needed"] == report["summary"]["required_deposit"]
    assert float(rows[S2.isoformat()]["deposit_needed"]) < float(CAPITAL) < float(s3["deposit_needed"])
    assert float(rows[S5.isoformat()]["deposit_needed"]) < float(s3["deposit_needed"])


def test_the_planner_books_the_same_cash_as_the_replay(run):
    strategy, _, report = run
    net = sum(Decimal(t["net_pnl"]) for t in strategy.trades)
    assert Decimal(report["summary"]["planner_net_pnl"]) == net


def test_no_trades_needs_no_capital(monkeypatch, stubbed_scoring):
    monkeypatch.setattr(strategy_module.rps_engine, "build_observation",
                        lambda **kwargs: {"rps_base": 10.0, "atr14_daily": 120.0})
    tape = MarginTape("NIFTY")
    strategy, equity = replay(_config(), FlatReader(), SESSIONS, margin_tape=tape)
    report = tape.report(strategy, equity, capital=CAPITAL, lots=1)
    assert report["summary"]["required_deposit"] == "0.00" and report["summary"]["sessions_short"] == 0
    assert report["trades"] == {} and all(row["deposit_needed"] == "0.00" for row in report["equity"].values())


class HistoryStartsTodayReader(FlatReader):
    """The first session is the first day of history: no index close before it (as on 3 Sep 2025 in the real data)."""

    def daily_bars(self, symbol, start, end):
        return [row for row in super().daily_bars(symbol, start, end) if row["session"] >= S1]


def test_the_first_day_of_history_uses_its_open_as_the_previous_close(stubbed_scoring):
    tape = MarginTape("NIFTY")
    strategy, equity = replay(_config(), HistoryStartsTodayReader(), SESSIONS, margin_tape=tape)
    report = tape.report(strategy, equity, capital=CAPITAL, lots=1)
    assert report["summary"]["sessions_without_previous_close"] == 1
    assert tape._markets[datetime(2026, 4, 6, 9, 15)].prev_close == 24000.0   # S1's first spot
    # Without the daily history the strategy also decides differently (its features are empty on S1), so only the
    # report being made is checked here, not its figures.
    assert float(report["summary"]["required_deposit"]) > 0 and report["summary"]["binding_at"]


def test_assumptions_report_margin_and_keep_rejections_unmodelled():
    block = assumptions(_config())
    assert "margin" in block and block["margin"]["enforced"] is False
    assert not [item for item in block["not_modelled"] if "margin calls" in item]
    assert [item for item in block["not_modelled"] if "rejections" in item]


# ------------------------------------------------------------------------------------------- stored and served
class StoredReader(FlatReader):
    def completed_sessions(self, start, end):
        return [day for day in SESSIONS if start <= day <= end]

    def close(self):
        pass


@pytest.mark.django_db
def test_a_run_stores_and_serves_the_capital_needed(monkeypatch, stubbed_scoring, client):
    from apps.backtest import services
    from apps.backtest.models import BacktestRun

    monkeypatch.setattr(services, "TimescaleReader", StoredReader)
    run = BacktestRun.objects.create(
        instance_id=1, instance_name="condor", strategy_key="IRON_CONDOR", symbol="NIFTY", timeframe="1d",
        version_id=1, version_number=1, parameters=dict(PARAMETERS), date_from=S1, date_to=S5,
        starting_capital=CAPITAL,
    )
    assert services.execute_run(run.pk) == "DONE"

    detail = client.get(f"/api/v1/backtest/runs/{run.pk}/").json()["data"]
    capital = detail["summary"]["capital"]
    assert capital["binding_at"] == at(S3, 9, 15).isoformat() and capital["sessions_short"] == 2
    assert detail["assumptions"]["margin"]["enforced"] is False
    assert not [w for w in detail["warnings"] if w["code"].startswith("MARGIN")]

    trades = client.get(f"/api/v1/backtest/runs/{run.pk}/trades/").json()["data"]
    assert [t["margin"]["exposure"] for t in trades] == [pytest.approx(EXPOSURE)] * 2

    equity = client.get(f"/api/v1/backtest/runs/{run.pk}/equity/").json()["data"]
    by_day = {row["session_date"]: row for row in equity}
    assert by_day[S1.isoformat()]["margin_blocked"] == "0.00"
    assert by_day[S3.isoformat()]["deposit_needed"] == capital["required_deposit"]


@pytest.mark.django_db
def test_a_margin_failure_never_fails_the_run(monkeypatch, stubbed_scoring):
    from apps.backtest import services
    from apps.backtest.models import BacktestEquityPoint, BacktestRun, BacktestTrade

    def broken(self, *args, **kwargs):
        raise ValueError("no implied vol")

    monkeypatch.setattr(services, "TimescaleReader", StoredReader)
    monkeypatch.setattr(MarginTape, "report", broken)
    run = BacktestRun.objects.create(
        instance_id=1, instance_name="condor", strategy_key="IRON_CONDOR", symbol="NIFTY", timeframe="1d",
        version_id=1, version_number=1, parameters=dict(PARAMETERS), date_from=S1, date_to=S5,
        starting_capital=CAPITAL,
    )
    assert services.execute_run(run.pk) == "DONE"
    run.refresh_from_db()
    assert "capital" not in run.summary and run.summary["trades"] == 2
    assert [w["code"] for w in run.warnings if w["code"].startswith("MARGIN")] == ["MARGIN_NOT_COMPUTED"]
    assert all(trade.margin == {} for trade in BacktestTrade.objects.filter(run=run))
    assert all(point.deposit_needed is None for point in BacktestEquityPoint.objects.filter(run=run))
