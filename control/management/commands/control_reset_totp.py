from django.core.management.base import BaseCommand, CommandError

from control import security
from control.models import OwnerBackupCode, OwnerTOTP


class Command(BaseCommand):
    help = (
        "Server-side recovery for a lost phone: delete an owner's Authenticator and backup codes and end their "
        "panel sessions. Their next sign-in sets up a new Authenticator - do that right away."
    )

    def add_arguments(self, parser):
        parser.add_argument("email")

    def handle(self, *args, email, **options):
        email = email.strip().lower()
        if not security.is_owner_email(email):
            raise CommandError(f"{email} is not in CONTROL_OWNER_EMAILS.")
        devices, _ = OwnerTOTP.objects.filter(email=email).delete()
        codes, _ = OwnerBackupCode.objects.filter(email=email).delete()
        security.audit_server("security.totp_reset", email, devices=devices, backup_codes=codes)
        security.audit_server(security.SIGNOUT_ALL_ACTION, email)  # ends every panel session of this owner
        security.alert_owners(
            "Authenticator reset on the server",
            f"The Authenticator and backup codes for {email} were deleted from the server. "
            "The next sign-in for this account will set up a new Authenticator.",
        )
        self.stdout.write(self.style.SUCCESS(f"Reset Authenticator for {email}. Sign in now to set up the new one."))
