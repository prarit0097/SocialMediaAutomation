import calendar
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone


TRIAL_PERIOD_DAYS = 3


class HomepageLead(models.Model):
    name = models.CharField(max_length=120)
    email = models.EmailField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "homepage follow-up request"
        verbose_name_plural = "homepage follow-up requests"

    def __str__(self):
        return self.name


def _default_subscription_expiry():
    return timezone.localdate() + timedelta(days=TRIAL_PERIOD_DAYS)


class UserProfile(models.Model):
    SUBSCRIPTION_PLAN_TRIAL = "Trial"
    SUBSCRIPTION_PLAN_MONTHLY = "Monthly"
    SUBSCRIPTION_PLAN_YEARLY = "Yearly"
    SUBSCRIPTION_STATUS_ACTIVE = "active"
    SUBSCRIPTION_STATUS_EXPIRED = "expired"
    SUBSCRIPTION_STATUS_CHOICES = (
        (SUBSCRIPTION_STATUS_ACTIVE, "Active"),
        (SUBSCRIPTION_STATUS_EXPIRED, "Expired"),
    )

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile")
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    profile_picture_url = models.URLField(blank=True)
    subscription_plan = models.CharField(max_length=120, default=SUBSCRIPTION_PLAN_TRIAL)
    subscription_status = models.CharField(
        max_length=20,
        choices=SUBSCRIPTION_STATUS_CHOICES,
        default=SUBSCRIPTION_STATUS_ACTIVE,
    )
    subscription_expires_on = models.DateField(default=_default_subscription_expiry)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        indexes = [
            models.Index(fields=["subscription_status", "subscription_expires_on"]),
        ]

    def __str__(self):
        return f"UserProfile(user_id={self.user_id}, email={self.user.email})"

    @property
    def resolved_first_name(self) -> str:
        if self.first_name:
            return self.first_name
        if self.user.first_name:
            return self.user.first_name
        return self.user.username.split("@")[0]

    @property
    def resolved_last_name(self) -> str:
        if self.last_name:
            return self.last_name
        return self.user.last_name or ""

    @staticmethod
    def _add_months(base_date, months: int):
        month_index = base_date.month - 1 + months
        year = base_date.year + month_index // 12
        month = month_index % 12 + 1
        day = min(base_date.day, calendar.monthrange(year, month)[1])
        return base_date.replace(year=year, month=month, day=day)

    @staticmethod
    def _add_years(base_date, years: int):
        month = base_date.month
        day = base_date.day
        max_day = calendar.monthrange(base_date.year + years, month)[1]
        return base_date.replace(year=base_date.year + years, day=min(day, max_day))

    def _normalized_subscription_state(self):
        today = timezone.localdate()
        normalized_plan = (self.subscription_plan or "").strip() or self.SUBSCRIPTION_PLAN_TRIAL
        if normalized_plan.lower() == "starter":
            normalized_plan = self.SUBSCRIPTION_PLAN_TRIAL

        expires_on = self.subscription_expires_on or today
        status = self.SUBSCRIPTION_STATUS_ACTIVE if expires_on >= today else self.SUBSCRIPTION_STATUS_EXPIRED
        return normalized_plan, status, expires_on

    @property
    def is_subscription_active(self) -> bool:
        return self._normalized_subscription_state()[1] == self.SUBSCRIPTION_STATUS_ACTIVE

    def refresh_subscription_state(self, commit: bool = True) -> bool:
        normalized_plan, status, expires_on = self._normalized_subscription_state()

        changed = False
        if self.subscription_plan != normalized_plan:
            self.subscription_plan = normalized_plan
            changed = True
        if self.subscription_expires_on != expires_on:
            self.subscription_expires_on = expires_on
            changed = True
        if self.subscription_status != status:
            self.subscription_status = status
            changed = True

        if changed and commit:
            self.save(update_fields=["subscription_plan", "subscription_status", "subscription_expires_on", "updated_at"])
        return changed

    def activate_trial(self, commit: bool = True):
        self.subscription_plan = self.SUBSCRIPTION_PLAN_TRIAL
        self.subscription_expires_on = timezone.localdate() + timedelta(days=TRIAL_PERIOD_DAYS)
        self.subscription_status = self.SUBSCRIPTION_STATUS_ACTIVE
        if commit:
            self.save(update_fields=["subscription_plan", "subscription_status", "subscription_expires_on", "updated_at"])

    def activate_paid_plan(self, billing_cycle: str, commit: bool = True):
        cycle = str(billing_cycle or "").strip().lower()
        today = timezone.localdate()
        normalized_plan, _, expires_on = self._normalized_subscription_state()
        base_date = today
        # Preserve remaining prepaid time from ANY active paid plan (Monthly/Yearly),
        # including a cross-plan switch — never forfeit days the user already paid for.
        paid_plans = {self.SUBSCRIPTION_PLAN_MONTHLY.lower(), self.SUBSCRIPTION_PLAN_YEARLY.lower()}
        if normalized_plan.lower() in paid_plans and expires_on >= today:
            base_date = expires_on

        if cycle == "monthly":
            self.subscription_plan = self.SUBSCRIPTION_PLAN_MONTHLY
            self.subscription_expires_on = self._add_months(base_date, 1)
        elif cycle == "yearly":
            self.subscription_plan = self.SUBSCRIPTION_PLAN_YEARLY
            self.subscription_expires_on = self._add_years(base_date, 1)
        else:
            raise ValueError("Unsupported billing cycle.")

        self.subscription_status = self.SUBSCRIPTION_STATUS_ACTIVE
        if commit:
            self.save(update_fields=["subscription_plan", "subscription_status", "subscription_expires_on", "updated_at"])


def is_user_subscription_active(user_id) -> bool:
    """Shared helper for Celery tasks: True when the owning user may consume paid work.

    Fail-OPEN: an account with no owner, or any unexpected error, resolves to True so
    background publishing/insights are never wrongly blocked. A brand-new profile is
    created with an active 3-day trial, so freshly-created users (incl. tests) pass.
    """
    if not user_id:
        return True
    try:
        from control.access import has_full_access

        profile, _ = UserProfile.objects.select_related("user").get_or_create(user_id=user_id)
        if has_full_access(profile.user):
            return True
        profile.refresh_subscription_state()
        return profile.subscription_status == UserProfile.SUBSCRIPTION_STATUS_ACTIVE
    except Exception:  # noqa: BLE001 - never block background work on a lookup error
        return True


@receiver(post_save, sender=UserProfile)
def _clear_subscription_access_cache(sender, instance, **kwargs):
    # Same key as dashboard.middleware.SubscriptionAccessMiddleware, so admin/plan edits apply now.
    cache.delete(f"sub_profile:{instance.user_id}")
