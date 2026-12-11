"""errorfixx.md F8: Scorecard measures start at the clean restart; earlier days are kept but not scored."""
from datetime import date, datetime

import pandas as pd

from apps.scorecard.scoring import _measured_from


def test_measures_start_at_the_restart_and_pnl_is_rebased():
    by_day = {date(2026, 12, 9): {"running_pnl": 11393.95, "session_date": date(2026, 12, 9)},
              date(2026, 12, 12): {"running_pnl": 11500.0, "session_date": date(2026, 12, 12)},
              date(2026, 12, 15): {"running_pnl": 11200.0, "session_date": date(2026, 12, 15)}}
    snaps = list(by_day.values())
    trades = pd.DataFrame({"entry_time": [datetime(2026, 12, 8, 10, 21), datetime(2026, 12, 12, 10, 0)],
                           "status": ["open", "closed"]})
    notes = []
    kept, kept_snaps, kept_trades = _measured_from("legacy:7", {"measured_from": {"legacy:7": "2026-12-12"}},
                                                   by_day, snaps, trades, notes)
    assert {d: round(r["running_pnl"], 2) for d, r in kept.items()} == {date(2026, 12, 12): 106.05,
                                                                         date(2026, 12, 15): -193.95}
    assert [r["session_date"] for r in kept_snaps] == [date(2026, 12, 12), date(2026, 12, 15)]
    assert len(kept_trades) == 1 and "Measured from 2026-12-12" in notes[0]


def test_without_a_restart_nothing_changes():
    by_day = {date(2026, 12, 9): {"running_pnl": 5.0, "session_date": date(2026, 12, 9)}}
    trades = pd.DataFrame({"entry_time": [datetime(2026, 12, 8)], "status": ["open"]})
    notes = []
    assert _measured_from("legacy:7", {"measured_from": {}}, by_day, list(by_day.values()), trades, notes)[0] == by_day
    assert notes == []
