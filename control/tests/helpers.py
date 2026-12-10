"""Shared helpers for control panel tests: sign in as an owner without hitting Google."""

import time

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings

from control import security, totp
from control.models import OwnerTOTP

# Tests use stand-in owner addresses; the real allowlist lives in settings.CONTROL_OWNER_EMAILS.
OWNER = "owner.one@example.com"
OWNER2 = "owner.two@example.com"
UA = "Mozilla/5.0 control-tests"

TEST_SETTINGS = dict(
    CONTROL_OWNER_EMAILS=[OWNER, OWNER2],
    CONTROL_LOGIN_ALERTS=False,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "control-tests"}},
)


def panel_url(suffix: str = "") -> str:
    return f"/{settings.CONTROL_PANEL_PATH}/{suffix}"


def _ua_hash() -> str:
    return security._ua_hash(type("R", (), {"META": {"HTTP_USER_AGENT": UA}})())


@override_settings(**TEST_SETTINGS)
class ControlTestCase(TestCase):
    """self.sign_in() gives self.client a live owner panel session (fresh step-up)."""

    def setUp(self):
        cache.clear()
        self.client.defaults["HTTP_USER_AGENT"] = UA

    def sign_in(self, email: str = OWNER, *, stepup_age: int = 0):
        session = self.client.session
        now = int(time.time())
        session[security.SESSION_KEY] = {
            "email": email,
            "started": now,
            "last_seen": now,
            "stepup_at": now - stepup_age,
            "ua": _ua_hash(),
            "ip": "127.0.0.1",
        }
        session.save()

    def make_device(self, email: str = OWNER) -> OwnerTOTP:
        from django.utils import timezone

        return OwnerTOTP.objects.create(email=email, secret=totp.new_secret(), confirmed_at=timezone.now())
