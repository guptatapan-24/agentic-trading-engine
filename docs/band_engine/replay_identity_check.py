"""Replay a fixture with the real scoring (nothing stubbed) and dump trades, funnel and decisions as JSON.

Switch-off identity check for the band phases: run it on `zerodha_backend` and on the branch, then compare the two files
(the branch file may only add the keys `band_id`, `entry_band_id` and `exit_band_id`). From the repo root, in the test image:

    docker run --rm -v "$PWD":/app -w /app finflock-backend-test:local \\
        python -I docs/band_engine/replay_identity_check.py /tmp/replay_<name>.json
"""
import json, os, sys
from datetime import date, timedelta
from decimal import Decimal

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.test_settings")
sys.path.insert(0, os.getcwd())
import django
django.setup()

from apps.backtest.replay.runner import ReplayConfig, replay
from apps.intelligence.prediction.studies import setups
from tests.backtest.test_replay import FakeReader, at


class Reader(FakeReader):
    """Sixty weekday daily bars; two minutes a day (09:15, 15:25); strikes move from ENTRY to EXIT prices on expiry day."""

    def daily_bars(self, symbol, start, end):
        days, day = [], date(2026, 3, 27)
        while len(days) < 60:
            if day.weekday() < 5:
                days.append(day)
            day -= timedelta(days=1)
        rows = []
        for index, session in enumerate(reversed(days)):
            price = 24000 + (40 if index % 2 else -35)
            rows.append({"session": session, "window_end": at(session, 15, 30), "open": price - 10, "high": price + 60,
                         "low": price - 60, "close": price, "volume": 0})
        return rows


D1, D2, D3 = date(2026, 3, 30), date(2026, 3, 31), date(2026, 4, 1)
out = {}
for key, profile, timeframe, parameters in setups():
    if key not in {"IRON_CONDOR", "RPS_OPTIONS_AUTO_SELECTOR"}:
        continue
    for label, extra in (("default", {}), ("rps1", {"rps_threshold": 1, "entry_min_dte": 1, "entry_max_dte": 10,
                                                      "minimum_open_interest": 0, "minimum_volume": 0})):
        params = {**parameters, **extra}
        config = ReplayConfig(symbol="NIFTY", definition_key=key, parameters=params, timeframe=timeframe,
                              capital=Decimal("500000"))
        times = (lambda s: [at(s, 9, 20), at(s, 12, 0), at(s, 15, 25), at(s, 15, 30)]) if timeframe != "1d" else None
        strategy, equity = replay(config, Reader(), [D1, D2, D3], times_for=times, keep_decisions=True)
        out[f"{key}|{profile}|{timeframe}|{label}"] = {
            "trades": strategy.trades, "funnel": strategy.funnel, "warnings": strategy.warnings,
            "decisions": strategy.decisions, "equity": equity}
json.dump(out, open(sys.argv[1], "w"), indent=1, sort_keys=True, default=str)
print(len(out), "runs;", sum(len(v["trades"]) for v in out.values()), "trades;",
      sum(sum(v["funnel"].values()) for v in out.values()), "decisions")
