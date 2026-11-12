from django.core.management.base import BaseCommand, CommandError

from nfo_ingestion.scheduler import RunState, record_manual_run, run_worker


class Command(BaseCommand):
    help = ("Run the NFO ingestion by hand, with all the guardrails (idle window 16:30-08:30 IST only, one session at a time). "
            "--dry-run reports only: no download, no database write, no gateway contact. --session D ingests exactly that session; "
            "--catch-up runs exactly what the nightly schedule runs (the next pending sessions, weekend files skipped). "
            "Re-running a finished session is a no-op (the ledger skips it). Refuses to start while another run is active.")

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--session", help="YYYY-MM-DD")
        parser.add_argument("--catch-up", action="store_true",
                            help="Run the scheduled logic now (for when the nightly run fell behind).")
        parser.add_argument("--max-sessions", type=int, default=0)
        parser.add_argument("--daytime", action="store_true",
                            help="Operator run outside 16:30-08:30 IST; allowed only with NFO_INGEST_ALLOW_DAYTIME_MANUAL=true and "
                                 "no strategy enabled (re-checked before every spot request).")

    def handle(self, *args, **options):
        if options["catch_up"] and options["session"]:
            raise CommandError("Use either --session or --catch-up, not both.")
        extra = []
        if options["dry_run"]:
            extra.append("--dry-run")
        if options["session"]:
            extra += ["--session", options["session"]]
        if options["max_sessions"]:
            extra += ["--max-sessions", str(options["max_sessions"])]
        state = RunState()
        token = state.acquire(6 * 3600)
        if token is None:
            raise CommandError("An ingestion run is already active; try again when it has finished.")
        try:
            summary = run_worker(extra, schedule_enabled=bool(options["catch_up"]), log=self.stdout.write,
                                 extra_env={"NFO_INGEST_MANUAL_DAYTIME": "1"} if options["daytime"] else None)
        finally:
            state.release(token)
        record_manual_run(summary, requested_session=options["session"], catch_up=bool(options["catch_up"]),
                          dry_run=bool(options["dry_run"]))
        if summary.get("exit_code") not in (0, None):
            raise CommandError(f"Ingestion ended with exit code {summary['exit_code']} ({summary.get('code')}): {summary.get('message', '')}")
