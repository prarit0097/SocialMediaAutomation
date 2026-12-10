from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone

from accounts.models import UserProfile, is_user_subscription_active
from accounts.views import _post_login_redirect_name
from control.access import LIFETIME, full_access_end, has_full_access
from control.models import AccessGrant, AuditLog

from .helpers import OWNER, ControlTestCase, panel_url

User = get_user_model()


def _expire(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.subscription_expires_on = timezone.localdate() - timedelta(days=1)
    profile.save()
    return profile


class AccessRulesTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()

    def make_user(self, email):
        return User.objects.create_user(username=email, email=email, password="x-test-pass-123")

    def test_grant_before_signup_applies_on_signup(self):
        AccessGrant.objects.create(email="later@example.com", expires_on=self.today + timedelta(days=10))
        user = self.make_user("Later@Example.com")
        _expire(user)
        self.assertTrue(has_full_access(user))
        self.assertEqual(full_access_end(user), self.today + timedelta(days=10))

    def test_lifetime(self):
        AccessGrant.objects.create(email="life@example.com", expires_on=None)
        self.assertEqual(full_access_end(self.make_user("life@example.com")), LIFETIME)

    def test_expiry_boundary(self):
        today_user = self.make_user("today@example.com")
        AccessGrant.objects.create(email="today@example.com", expires_on=self.today)
        self.assertTrue(has_full_access(today_user))
        old_user = self.make_user("old@example.com")
        AccessGrant.objects.create(email="old@example.com", expires_on=self.today - timedelta(days=1))
        self.assertFalse(has_full_access(old_user))

    def test_revoke_clears_cached_answer(self):
        user = self.make_user("rev@example.com")
        grant = AccessGrant.objects.create(email="rev@example.com", expires_on=None)
        self.assertTrue(has_full_access(user))  # now cached
        grant.revoked_at = timezone.now()
        grant.save()
        self.assertFalse(has_full_access(user))

    def test_no_grant_and_anonymous(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertFalse(has_full_access(self.make_user("none@example.com")))
        self.assertFalse(has_full_access(AnonymousUser()))

    def test_owner_always_active_even_with_expired_profile(self):
        owner = self.make_user(OWNER.upper())
        _expire(owner)
        self.assertEqual(full_access_end(owner), LIFETIME)
        self.assertTrue(is_user_subscription_active(owner.pk))
        self.assertEqual(_post_login_redirect_name(owner), "dashboard:home")

    def test_middleware_lets_granted_expired_trial_user_in(self):
        user = self.make_user("vip@example.com")
        _expire(user)
        self.client.force_login(user)
        self.assertRedirects(self.client.get("/dashboard/"), "/dashboard/subscription/", fetch_redirect_response=False)
        AccessGrant.objects.create(email="vip@example.com", expires_on=self.today + timedelta(days=3))
        cache.delete(f"sub_profile:{user.pk}")
        self.assertEqual(self.client.get("/dashboard/").status_code, 200)
        page = self.client.get("/dashboard/subscription/")
        self.assertContains(page, "Complimentary access until")
        self.assertNotContains(page, "Pay Monthly")

    def test_celery_helper(self):
        user = self.make_user("bg@example.com")
        _expire(user)
        self.assertFalse(is_user_subscription_active(user.pk))
        AccessGrant.objects.create(email="bg@example.com", expires_on=None)
        self.assertTrue(is_user_subscription_active(user.pk))


class GrantPanelTests(ControlTestCase):
    def test_list_shows_owner_row_and_needs_sign_in(self):
        self.assertEqual(self.client.get(panel_url("grants/")).status_code, 302)
        self.sign_in()
        page = self.client.get(panel_url("grants/"))
        self.assertContains(page, "Owner (lifetime)")
        self.assertContains(page, OWNER)

    def test_create_needs_fresh_stepup(self):
        self.sign_in(stepup_age=10_000)
        resp = self.client.post(panel_url("grants/create/"), {"email": "a@example.com", "amount": 1, "unit": "months"})
        self.assertRedirects(resp, panel_url("confirm/"), fetch_redirect_response=False)
        self.assertFalse(AccessGrant.objects.exists())

    def test_create_days_months_lifetime_and_audit(self):
        self.sign_in()
        today = timezone.localdate()
        self.client.post(panel_url("grants/create/"), {"email": "A@Example.com", "amount": 10, "unit": "days", "mode": "new"})
        grant = AccessGrant.objects.get()
        self.assertEqual((grant.email, grant.expires_on, grant.created_by), ("a@example.com", today + timedelta(days=10), OWNER))
        log = AuditLog.objects.get(action="grants.create")
        self.assertEqual((log.target, log.actor_email), ("a@example.com", OWNER))

        self.client.post(panel_url("grants/create/"), {"email": "a@example.com", "amount": 5, "unit": "days", "mode": "extend"})
        self.assertEqual(AccessGrant.objects.order_by("-id").first().expires_on, today + timedelta(days=15))

        self.client.post(panel_url("grants/create/"), {"email": "b@example.com", "unit": "lifetime"})
        self.assertIsNone(AccessGrant.objects.get(email="b@example.com").expires_on)

        page = self.client.get(panel_url("grants/?q=a@example"))
        self.assertContains(page, "Not yet")

    def test_create_rejects_owner_and_bad_input(self):
        self.sign_in()
        self.assertEqual(self.client.post(panel_url("grants/create/"), {"email": OWNER, "unit": "lifetime"}).status_code, 400)
        self.assertEqual(self.client.post(panel_url("grants/create/"), {"email": "x@example.com", "unit": "days"}).status_code, 400)
        self.assertEqual(self.client.post(panel_url("grants/create/"), {"email": "nope", "unit": "lifetime"}).status_code, 400)
        self.assertFalse(AccessGrant.objects.exists())

    def test_revoke_needs_confirm_and_audits(self):
        self.sign_in()
        grant = AccessGrant.objects.create(email="r@example.com", expires_on=None)
        self.client.post(panel_url(f"grants/{grant.pk}/revoke/"), {})
        grant.refresh_from_db()
        self.assertIsNone(grant.revoked_at)
        self.client.post(panel_url(f"grants/{grant.pk}/revoke/"), {"confirm": "yes"})
        grant.refresh_from_db()
        self.assertIsNotNone(grant.revoked_at)
        self.assertEqual(grant.revoked_by, OWNER)
        self.assertTrue(AuditLog.objects.filter(action="grants.revoke", target="r@example.com").exists())
        self.assertContains(self.client.get(panel_url("grants/?status=revoked")), "r@example.com")
