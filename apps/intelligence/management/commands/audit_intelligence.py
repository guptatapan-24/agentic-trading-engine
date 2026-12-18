import json

from django.core.management.base import BaseCommand
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.utils import timezone

from apps.intelligence.knowledge.quality import audit_episodes
from apps.intelligence.services.ai_usage import usage_summary


class Command(BaseCommand):
    """Read-only audit of our own AI call log (to compare with the provider's dashboard) and of every stored trade.
    Prints ids and counts only: no prompts, answers, account ids, names or keys. On PostgreSQL the whole audit runs
    inside a READ ONLY transaction, so the database itself refuses any write."""

    help = "Read-only audit: AI calls by day, model and purpose, plus data problems in stored trades."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30, help="Days of AI calls to include (default 30)")

    def handle(self, *args, **options):
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
                    cursor.execute("SET LOCAL statement_timeout = '60s'")
            report = {"generated_at": timezone.now(), "ai_usage": usage_summary(max(1, options["days"])),
                      "trade_data": audit_episodes(timezone.localdate())}
        self.stdout.write(json.dumps(report, cls=DjangoJSONEncoder, indent=2))
