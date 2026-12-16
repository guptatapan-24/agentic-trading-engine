"""manage.py scorecard run [--as-of YYYY-MM-DD] [--instance KEY] | record [--close] | calendar-sync | self-test
       | index-sync | index-rebuild | import-bhavcopy --file F [--file F ...] | import-tri --file F"""
import json
from datetime import date

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Strategy Scorecard: run the end-of-day scoring, record a snapshot, sync the NSE calendar, self-test"

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["run", "record", "calendar-sync", "self-test", "index-sync", "index-rebuild",
                                               "import-bhavcopy", "import-tri"])
        parser.add_argument("--as-of")
        parser.add_argument("--instance")
        parser.add_argument("--close", action="store_true")
        parser.add_argument("--file", action="append", default=[], help="a bhavcopy (.csv or .csv.zip) or TRI export")

    def handle(self, *args, **o):
        if o["action"] == "self-test":
            from apps.scorecard.core.metrics import self_test
            self_test()
            self.stdout.write(self.style.SUCCESS("self-test passed"))
        elif o["action"] == "run":
            from apps.scorecard.scoring import run
            out = run(as_of=date.fromisoformat(o["as_of"]) if o["as_of"] else None, instance=o["instance"], trigger="cli")
            self.stdout.write(json.dumps(out, indent=2, default=str))
        elif o["action"] == "record":
            from apps.scorecard.recorder import record
            self.stdout.write(json.dumps(record(close=o["close"], only=o["instance"]), indent=2, default=str))
        elif o["action"] in ("index-sync", "index-rebuild", "import-bhavcopy", "import-tri"):
            self.stdout.write(json.dumps(_benchmarks(o), indent=2, default=str))
        else:
            from apps.scorecard.calendar_service import sync
            self.stdout.write(json.dumps(sync(), indent=2, default=str))


def _read(path: str) -> str:
    from pathlib import Path
    from apps.scorecard.passive import _unzip
    raw = Path(path).read_bytes()
    return _unzip(raw) if raw[:2] == b"PK" else raw.decode("utf-8-sig")


def _benchmarks(o) -> dict:
    """Weekly CAGR benchmarks (docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8)."""
    from apps.scorecard import passive as P
    if o["action"] == "index-sync":
        return P.sync_bhavcopy(force_rebuild=True)
    if o["action"] == "index-rebuild":
        return P.rebuild_indices()
    if not o["file"]:
        raise SystemExit("--file is required")
    if o["action"] == "import-tri":
        return {f: P.import_tri(_read(f), actor="manage.py") for f in o["file"]}
    out = {f: P.import_bhavcopy(_read(f), source="file import (manage.py)") for f in o["file"]}
    out["rebuilt"] = P.rebuild_indices()
    return out
