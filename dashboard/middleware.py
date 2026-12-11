from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

from accounts.models import UserProfile
from control.access import has_full_access

# Cache subscription state per user — avoids two DB queries on every request.
_SUB_CACHE_PREFIX = "sub_profile"
_SUB_CACHE_TTL = 300  # 5 minutes


class SubscriptionAccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated:
            return self.get_response(request)

        if request.path.startswith(("/static/", "/media/", "/admin/", f"/{settings.CONTROL_PANEL_PATH}/")):
            return self.get_response(request)

        # Staff run the service; never paywall them (the admin is their recovery path).
        if request.user.is_staff:
            return self.get_response(request)

        # Owners and complimentary grants (control panel) always have the full plan.
        if has_full_access(request.user):
            return self.get_response(request)

        user_id = request.user.pk
        cache_key = f"{_SUB_CACHE_PREFIX}:{user_id}"
        profile = cache.get(cache_key)

        if profile is None:
            profile, _ = UserProfile.objects.get_or_create(user=request.user)
            profile.refresh_subscription_state()
            cache.set(cache_key, profile, _SUB_CACHE_TTL)

        request.subscription_profile = profile

        # Recompute status from today's date on EVERY request (cheap, no DB) rather than
        # trusting the cached subscription_status. Otherwise a trial/plan that lapses by
        # date passage keeps full paid access for up to the cache TTL (5 min).
        _, current_status, _ = profile._normalized_subscription_state()

        if current_status == UserProfile.SUBSCRIPTION_STATUS_ACTIVE:
            return self.get_response(request)

        allowed_paths = {
            reverse("dashboard:subscription"),
            reverse("dashboard:subscription_expired"),
            reverse("dashboard:subscription_create_order"),
            reverse("dashboard:subscription_verify_payment"),
            reverse("dashboard:razorpay_webhook"),
            reverse("logout"),
            reverse("pricing"),
            reverse("help"),
        }
        # Public growth pages (free audit, link-in-bio pages) stay open to everyone.
        if request.path in allowed_paths or request.path.startswith(("/@", "/free-instagram-audit/")):
            return self.get_response(request)

        if request.method == "GET" and not request.path.startswith("/api/"):
            return redirect("dashboard:subscription")

        return JsonResponse(
            {
                "error": "Your app access has expired. Complete payment to continue.",
                "code": "subscription_expired",
                "redirect_url": reverse("dashboard:subscription"),
            },
            status=402,
        )
