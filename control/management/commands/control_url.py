from django.conf import settings
from django.core.management.base import BaseCommand
from django.urls import reverse


class Command(BaseCommand):
    help = "Print the full URL of the owner control panel (keep it private)."

    def handle(self, *args, **options):
        base = (settings.PUBLIC_BASE_URL or settings.SEO_CANONICAL_ORIGIN or "").rstrip("/")
        self.stdout.write(f"{base}{reverse('control:login')}")
