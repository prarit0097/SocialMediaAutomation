import time

from django.conf import settings
from django.core.management.base import BaseCommand

from core.services.meta_client import MetaClient, meta_app_over_budget
from integrations.models import ConnectedAccount


def _safe_console_text(value: str) -> str:
    return str(value).encode("cp1252", errors="replace").decode("cp1252")


class Command(BaseCommand):
    help = "Validate stored Meta tokens using debug_token endpoint"

    def add_arguments(self, parser):
        parser.add_argument("--user-id", type=int, help="Only check accounts owned by this user.")
        parser.add_argument("--limit", type=int, default=50, help="Maximum distinct tokens to check (default 50).")
        parser.add_argument("--include-inactive", action="store_true", help="Also check inactive accounts.")
        parser.add_argument("--sleep", type=float, default=0.5, help="Seconds to wait between Meta calls (default 0.5).")

    def handle(self, *args, **options):
        if not settings.META_APP_ID or not settings.META_APP_SECRET:
            self.stdout.write(self.style.WARNING("META_APP_ID / META_APP_SECRET missing"))
            return

        client = MetaClient()
        accounts = ConnectedAccount.objects.all().order_by("id")
        if not options["include_inactive"]:
            accounts = accounts.filter(is_active=True)
        if options["user_id"] is not None:
            accounts = accounts.filter(user_id=options["user_id"])

        if not accounts.exists():
            self.stdout.write("No connected accounts found")
            return

        seen_tokens = set()
        for account in accounts.iterator():
            # Facebook and Instagram rows for one page share the page token; check it once.
            if account.access_token in seen_tokens:
                continue
            if len(seen_tokens) >= options["limit"]:
                break
            if meta_app_over_budget(80):
                self.stdout.write(self.style.WARNING("Meta API usage is high; stopping early."))
                break
            if seen_tokens and options["sleep"] > 0:
                time.sleep(options["sleep"])
            seen_tokens.add(account.access_token)
            try:
                data = client.debug_token(account.access_token).get("data", {})
                active = data.get("is_valid", False)
                expires_at = data.get("expires_at")
                self.stdout.write(
                    _safe_console_text(
                        f"[{account.id}] {account.page_name} ({account.platform}) active={active} expires_at={expires_at}"
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self.stdout.write(self.style.ERROR(f"[{account.id}] failed: {type(exc).__name__}"))
