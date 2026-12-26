from django.core.management.base import BaseCommand
from django.utils import timezone

from website.models import ShoppingState, TelegramNotice
from website.telegram_queue import deliver_one


class Command(BaseCommand):
    help = "Deliver due order events to the owner's Telegram chat and expire guest baskets."

    def add_arguments(self, parser):
        parser.add_argument("--check-only", action="store_true")

    def handle(self, *args, **options):
        sent = 0
        if not options["check_only"]:
            ShoppingState.objects.filter(user=None, expires_at__lte=timezone.now()).delete()
            for _ in range(20):
                result = deliver_one()
                if not result:
                    # Do not hammer the provider during a network failure.
                    break
                sent += 1
        pending = TelegramNotice.objects.filter(sent_at=None).count()
        self.stdout.write(f"Telegram sent={sent} pending={pending}")
