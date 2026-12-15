"""Backtest vs live: each live entry is paired with the nearest backtest entry of the same half hour."""

from datetime import date
from decimal import Decimal

import pytest

from apps.backtest import live as live_module
from apps.backtest.models import BacktestRun, BacktestTrade


@pytest.mark.django_db
def test_live_entries_pair_with_backtest_entries(monkeypatch):
    run = BacktestRun.objects.create(
        status=BacktestRun.DONE, instance_id=3, instance_name="x", strategy_key="IRON_CONDOR", symbol="NIFTY",
        timeframe="5m", version_id=1, version_number=1, date_from=date(2026, 11, 16), date_to=date(2026, 11, 17),
        starting_capital=Decimal("500000"),
    )
    legs = [{"side": "SELL", "strike": "25350.0", "right": "C"}, {"side": "BUY", "strike": "25400.0", "right": "C"}]
    for sequence, decided, net in ((1, "2026-11-16T09:20:00+05:30", "-1213.00"), (2, "2026-11-17T12:05:00+05:30", "400.00")):
        BacktestTrade.objects.create(run=run, sequence=sequence, structure="IRON_CONDOR", expiry=date(2026, 11, 17),
                                     opened_at=decided, entry={"decided_at": decided}, legs=legs,
                                     net_pnl=Decimal(net))
    live = [{"decided_at": "2026-11-16T09:25:00+05:30", "structure": "IRON_CONDOR", "version": 1,
             "entry_score": "40", "expiry": "2026-11-17", "legs": ["BUY 25400.00000000 C", "SELL 25350.00000000 C"],
             "filled": True, "status": "CLOSED", "gross_pnl": "-900.00", "charges": "220.00", "net_pnl": "-1120.00",
             "opened_at": None, "closed_at": None}]
    monkeypatch.setattr(live_module, "live_structures", lambda *args: live)
    result = live_module.compare(run)
    assert result["live_entries"] == 1 and result["matched_entries"] == 1 and result["same_strikes"] == 1
    assert result["live_net_pnl"] == "-1120.00" and result["backtest_net_pnl"] == "-813.00"
    assert [bool(pair["live"]) for pair in result["pairs"]] == [True, False]   # the second backtest trade has no live twin


@pytest.mark.django_db
def test_live_structures_is_empty_without_live_entries():
    assert live_module.live_structures(999, date(2026, 11, 1), date(2026, 11, 30)) == []
