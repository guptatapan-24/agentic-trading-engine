"""manage.py scorecard run [--as-of YYYY-MM-DD] [--instance KEY] | record [--close] | calendar-sync | self-test"""
import json
from datetime import date

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Strategy Scorecard: run the end-of-day scoring, record a snapshot, sync the NSE calendar, self-test"

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["run", "record", "calendar-sync", "self-test"])
        parser.add_argument("--as-of")
        parser.add_argument("--instance")
        parser.add_argument("--close", action="store_true")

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
        else:
            from apps.scorecard.calendar_service import sync
            self.stdout.write(json.dumps(sync(), indent=2, default=str))
