from django.core.management.base import BaseCommand, CommandError

from control import security


class Command(BaseCommand):
    help = "Clear control panel sign-in lockouts (all owner emails and recently failing IPs, or just the ones given)."

    def add_arguments(self, parser):
        parser.add_argument("--email", action="append", default=[], help="Owner email to unlock (repeatable).")
        parser.add_argument("--ip", action="append", default=[], help="IP to unlock (repeatable).")

    def handle(self, *args, email, ip, **options):
        for e in email:
            if not security.is_owner_email(e):
                raise CommandError(f"{e} is not in CONTROL_OWNER_EMAILS.")
        if email or ip:
            targets = [("email", e.strip().lower()) for e in email] + [("ip", i.strip()) for i in ip]
        else:
            targets = [(row["kind"], row["value"]) for row in security.list_lockouts()]
            targets += [("email", e) for e in security.owner_emails()]
        cleared = sorted({f"{kind}:{value}" for kind, value in targets if security.clear_lockout(kind, value)})
        security.audit_server("security.unlock", ",".join(cleared)[:255], count=len(cleared))
        self.stdout.write(self.style.SUCCESS(f"Cleared {len(cleared)} lockout counter(s)."))
