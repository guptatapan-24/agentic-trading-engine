from django.core.management.base import BaseCommand, CommandError

from apps.market_data import nfo_container


class Command(BaseCommand):
    help = ("Manage the nightly ingestion's QCH sub-container. status: show it; ensure: create it if absent (what the beat task does); "
            "recreate: roll out a new image or env (delete + create); delete: remove it (needs --yes). Prints no secrets.")

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["status", "ensure", "recreate", "delete"])
        parser.add_argument("--yes", action="store_true", help="required for delete and recreate")

    def handle(self, *args, **options):
        action = options["action"]
        try:
            if action in ("recreate", "delete") and not options["yes"]:
                raise CommandError(f"{action} needs --yes (it stops the ingestion container; a night's run in progress would be lost)")
            if action == "status":
                result = nfo_container.status()
            elif action == "ensure":
                result = nfo_container.ensure()
            elif action == "recreate":
                result = nfo_container.recreate()
            else:
                cfg = nfo_container.configuration()
                if cfg is None:
                    raise CommandError("NFO_INGEST_CONTAINER_IMAGE is not set")
                from apps.broker_gateway.qch import QCHBrokerClient
                result = {"status": "deleted" if QCHBrokerClient().delete_container(cfg.name) else "absent", "name": cfg.name}
        except nfo_container.ContainerConfigError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(", ".join(f"{key}={value}" for key, value in result.items()))
