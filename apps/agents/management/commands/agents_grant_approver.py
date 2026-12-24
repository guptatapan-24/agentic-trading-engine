from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError

from apps.agents import conf


class Command(BaseCommand):
    help = "Let a user approve agent actions and change agent modes (adds them to AGENTS_APPROVER_GROUP)."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--revoke", action="store_true", help="remove the user from the approver group")

    def handle(self, *args, username, revoke=False, **options):
        user = get_user_model().objects.filter(username=username).first()
        if user is None:
            raise CommandError(f"No user '{username}'")
        group, _ = Group.objects.get_or_create(name=conf.approver_group())
        if revoke:
            user.groups.remove(group)
            self.stdout.write(f"{username} can no longer approve agent actions")
        else:
            user.groups.add(group)
            self.stdout.write(f"{username} can now approve agent actions (group '{group.name}')")
