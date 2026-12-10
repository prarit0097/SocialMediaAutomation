"""End a customer's sessions without touching their credentials.

The production session engine is the cache (Redis), which cannot be enumerated per user, so "sign out
everywhere" stores a per-user timestamp and ``ForceLogoutMiddleware`` logs out any session that started
before it. Each session records ``_login_at`` on login (signal) or, for older sessions, on first sight.
"""

import time

from django.conf import settings
from django.contrib.auth import logout
from django.contrib.auth.signals import user_logged_in
from django.core.cache import cache
from django.dispatch import receiver
from django.utils import timezone

LOGIN_AT = "_login_at"


def _key(user_id) -> str:
    return f"user_signout_at:{user_id}"


def sign_out_everywhere(user) -> None:
    cache.set(_key(user.pk), time.time(), None)
    if settings.SESSION_ENGINE == "django.contrib.sessions.backends.db":
        # The db engine can be enumerated, so also drop the rows now (works even without the middleware).
        from django.contrib.sessions.models import Session

        for s in Session.objects.filter(expire_date__gt=timezone.now()).iterator():
            if str(s.get_decoded().get("_auth_user_id")) == str(user.pk):
                s.delete()


@receiver(user_logged_in, dispatch_uid="control.user_sessions.stamp_login")
def _stamp_login(sender, request, user, **kwargs):
    if request is not None and hasattr(request, "session"):
        request.session[LOGIN_AT] = time.time()


class ForceLogoutMiddleware:
    """Must sit after AuthenticationMiddleware."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            try:
                signed_out_at = cache.get(_key(user.pk))
            except Exception:  # noqa: BLE001 - a cache outage must not log everyone out
                signed_out_at = None
            login_at = request.session.get(LOGIN_AT)
            if signed_out_at is not None and (login_at is None or login_at <= signed_out_at):
                logout(request)
            elif login_at is None:
                request.session[LOGIN_AT] = time.time()
        return self.get_response(request)
