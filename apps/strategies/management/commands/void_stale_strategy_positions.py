"""One-time clean-up after a paper broker account was reset (errorfixx.md F8). The logic lives in
apps/strategies/books_cleanup.py and is shared with the app's clean-up button. Dry run unless --apply."""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError

from apps.strategies.books_cleanup import CleanupRefused, apply, preview


class Command(BaseCommand):
    help = "Close strategy positions and orders a reset paper broker no longer has (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--portfolio", type=int, required=True)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--measured-from", default="", help="YYYY-MM-DD, default today (IST)")
        parser.add_argument("--max-snapshot-age-minutes", type=int, default=15)

    def handle(self, *args, **options):
        from apps.portfolios.models import TradingPortfolio

        portfolio = TradingPortfolio.objects.filter(pk=options["portfolio"]).select_related("account").first()
        if portfolio is None:
            raise CommandError(f"Portfolio {options['portfolio']} does not exist")
        max_age = timedelta(minutes=options["max_snapshot_age_minutes"])
        plan = preview(portfolio, max_age=max_age)
        if plan["blockers"]:
            raise CommandError(" ".join(plan["blockers"]))
        self.stdout.write(f"Portfolio {portfolio.pk} ({portfolio.account.account_id}), broker positions as of "
                          f"{plan['broker_positions_as_of']}")
        for row in plan["positions"]:
            self.stdout.write(f"  void  {row['symbol']:<28} strategy {row['strategy']!r}: {row['quantity']} at cost "
                              f"{row['average_cost']} (broker holds {row['broker_quantity']})")
        for row in plan["orders"]:
            self.stdout.write(f"  close order {row['internal_id']} {row['side']} {row['quantity']} {row['symbol']} "
                              f"({row['status']})")
        self.stdout.write(f"  scorecard measures of strategies {plan['affected_strategy_ids']} restart")
        if not options["apply"]:
            self.stdout.write("Dry run: nothing written. Run again with --apply.")
            return
        try:
            result = apply(portfolio, fingerprint=plan["fingerprint"], measured_from=options["measured_from"],
                           max_age=max_age)
        except CleanupRefused as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(
            f"Voided {result['voided_positions']} strategy positions, closed {result['closed_orders']} orders."))
