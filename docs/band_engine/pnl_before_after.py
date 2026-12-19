"""Running P&L before and after Phase 6, on one instance's real fills. Read-only.

    INSTANCE_ID=22 python manage.py shell < docs/band_engine/pnl_before_after.py

Prints the old series (one point per fill) and the new one (one point per entry or exit of an option structure), then
checks that every kept point is the point the old series had, that the final figure is identical, and lists the points
that were dropped. Needs deployed database access (the fills and their rebalance runs are not in the API).
"""
import os

from apps.strategies.models import StrategyInstance
from apps.strategies.reporting import strategy_pnl

instance = StrategyInstance.objects.get(pk=int(os.environ["INSTANCE_ID"]))
old, new = strategy_pnl(instance, complete_structures_only=False), strategy_pnl(instance)
old_points = {point["time"]: point for point in old["series"][:-1]}
kept = [point["time"] for point in new["series"][:-1]]
print(f"{'time':32} {'total':>14}  kept")
for time, point in old_points.items():
    print(f"{time.isoformat():32} {point['total']:>14}  {'yes' if time in kept else 'DROPPED'}")
print("every kept point equals the old one:", all(point == old_points[point["time"]] for point in new["series"][:-1]))
for key in ("running_pnl", "realized_pnl", "gross_realized_pnl", "unrealized_pnl", "commissions", "legs"):
    print(f"{key} identical:", old[key] == new[key])
print("marks_valid:", new["marks_valid"], "| marks_fresh:", new["marks_fresh"], "| marks_complete:", new["marks_complete"])
