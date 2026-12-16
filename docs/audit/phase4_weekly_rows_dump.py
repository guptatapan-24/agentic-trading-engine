"""Dump every stored strategy's Weekly CAGR report as JSON, to diff before and after Phase 4.

Run on the deployed backend (or any DB with real scorecard results), once on the commit before Phase 4 and once on
the Phase 4 branch:

    python manage.py shell < docs/audit/phase4_weekly_rows_dump.py > rows_<label>.json
    diff <(python -m json.tool rows_before.json) <(python -m json.tool rows_after.json)

Only weeks that start before a strategy's first day (C5), blank NIFTY figures (C2b, C4), and alpha with carried-forward
days (C8) may differ. Every other weekly row must be identical.
"""
import json

from apps.scorecard import benchmark as SB
from apps.scorecard.models import ScResult, ScRun

run = ScRun.objects.filter(status="COMPLETED").order_by("-id").first()
out = {}
for res in ScResult.objects.filter(run=run):
    rep = SB.instance_report(res, full=True)
    out[f"{res.instance_key}|{res.mode}"] = {"weeks": rep.get("weeks"), "since_inception": rep.get("since_inception"),
                                             "alpha_since_inception": rep.get("alpha_since_inception"),
                                             "what_if": rep.get("what_if_capital"), "notes": rep.get("notes")}
print(json.dumps(out, default=str, indent=1, sort_keys=True))
