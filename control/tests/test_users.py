from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user, get_user_model
from django.conf import settings
from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import HomepageLead, UserProfile
from control.models import AccessGrant, AuditLog
from dashboard.models import SubscriptionOrder
from integrations.models import ConnectedAccount
from publishing.models import ScheduledPost

from .helpers import OWNER, ControlTestCase

User = get_user_model()


def make_user(email, **kw):
    return User.objects.create_user(username=email, email=email, password="pw-test-123", **kw)


def logged_in_as(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


def session_user(client):
    return get_user(SimpleNamespace(session=client.session))


class UsersListTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.alice = make_user("alice@example.com", first_name="Alice")
        self.bob = make_user("bob@example.com")
        today = timezone.localdate()
        UserProfile.objects.get_or_create(user=self.alice)
        UserProfile.objects.filter(user=self.alice).update(subscription_plan="Monthly", subscription_expires_on=today + timedelta(days=20))
        UserProfile.objects.get_or_create(user=self.bob)
        UserProfile.objects.filter(user=self.bob).update(subscription_plan="Trial", subscription_expires_on=today - timedelta(days=1))
        ConnectedAccount.objects.create(platform="facebook", page_id="1", user=self.alice, page_name="Page", access_token="t")

    def test_not_signed_in_redirects(self):
        r = self.client.get(reverse("control:users"))
        self.assertRedirects(r, reverse("control:login"), fetch_redirect_response=False)
        r = self.client.post(reverse("control:users_action", args=[self.bob.pk]), {"action": "deactivate"})
        self.assertRedirects(r, reverse("control:login"), fetch_redirect_response=False)
        self.bob.refresh_from_db()
        self.assertTrue(self.bob.is_active)

    def test_list_search_and_filters(self):
        self.sign_in()
        r = self.client.get(reverse("control:users"))
        self.assertContains(r, "alice@example.com")
        self.assertContains(r, "bob@example.com")
        r = self.client.get(reverse("control:users"), {"q": "alice"})
        self.assertContains(r, "alice@example.com")
        self.assertNotContains(r, "bob@example.com")
        r = self.client.get(reverse("control:users"), {"filter": "paid"})
        self.assertEqual([u.email for u in r.context["page"].object_list], ["alice@example.com"])
        self.assertEqual(r.context["page"].object_list[0].accounts_count, 1)
        r = self.client.get(reverse("control:users"), {"filter": "expired"})
        self.assertEqual([u.email for u in r.context["page"].object_list], ["bob@example.com"])

    def test_complimentary_filter(self):
        AccessGrant.objects.create(email="BOB@example.com", note="friend")
        self.sign_in()
        r = self.client.get(reverse("control:users"), {"filter": "complimentary"})
        self.assertEqual([u.email for u in r.context["page"].object_list], ["bob@example.com"])

    def test_csv_export(self):
        self.sign_in()
        make_user("=evil@example.com")
        r = self.client.get(reverse("control:users"), {"export": "csv"})
        self.assertEqual(r["Content-Type"], "text/csv; charset=utf-8")
        body = r.content.decode()
        self.assertIn("alice@example.com", body)
        self.assertIn("'=evil@example.com", body)
        self.assertTrue(AuditLog.objects.filter(action="users.export").exists())

    def test_detail(self):
        self.sign_in()
        AccessGrant.objects.create(email="alice@example.com", note="vip")
        r = self.client.get(reverse("control:users_detail", args=[self.alice.pk]))
        self.assertContains(r, "Monthly")
        self.assertContains(r, "Page")
        self.assertContains(r, "vip")


class UserActionTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user("carol@example.com")
        self.url = reverse("control:users_action", args=[self.user.pk])

    def test_post_needs_fresh_stepup(self):
        self.sign_in(stepup_age=10_000)
        r = self.client.post(self.url, {"action": "deactivate"})
        self.assertRedirects(r, reverse("control:stepup"), fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_set_plan_and_extend(self):
        self.sign_in()
        expires = timezone.localdate() + timedelta(days=100)
        self.client.post(self.url, {"action": "set_plan", "plan": "Yearly", "expires_on": expires.isoformat()})
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual((profile.subscription_plan, profile.subscription_expires_on), ("Yearly", expires))
        self.assertEqual(profile.subscription_status, "active")
        self.client.post(self.url, {"action": "extend", "days": "10"})
        profile.refresh_from_db()
        self.assertEqual(profile.subscription_expires_on, expires + timedelta(days=10))
        self.assertTrue(AuditLog.objects.filter(action="users.set_plan", actor_email=OWNER).exists())
        self.assertTrue(AuditLog.objects.filter(action="users.extend").exists())

    def test_bad_plan_rejected(self):
        self.sign_in()
        self.client.post(self.url, {"action": "set_plan", "plan": "Admin", "expires_on": "2030-01-01"})
        self.assertNotEqual(UserProfile.objects.get_or_create(user=self.user)[0].subscription_plan, "Admin")

    def test_deactivate_blocks_login_and_open_sessions(self):
        customer = logged_in_as(self.user)
        self.sign_in()
        self.client.post(self.url, {"action": "deactivate"})
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertFalse(session_user(customer).is_authenticated)
        self.assertFalse(Client().login(username="carol@example.com", password="pw-test-123"))
        self.assertTrue(AuditLog.objects.filter(action="users.deactivate").exists())
        self.client.post(self.url, {"action": "reactivate"})
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_signout_everywhere(self):
        customer = logged_in_as(self.user)
        self.assertTrue(session_user(customer).is_authenticated)
        self.sign_in()
        self.client.post(self.url, {"action": "signout"})
        self.assertFalse(session_user(customer).is_authenticated)
        self.assertTrue(AuditLog.objects.filter(action="users.signout_all").exists())
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("pw-test-123"))  # credentials untouched
        self.assertTrue(Client().login(username="carol@example.com", password="pw-test-123"))

    def test_signout_refuses_owner_and_staff(self):
        staff = make_user("staff@example.com", is_staff=True)
        owner_user = make_user(OWNER)
        self.sign_in()
        for u in (staff, owner_user):
            self.client.post(reverse("control:users_action", args=[u.pk]), {"action": "signout"})
            self.assertIsNone(cache.get(f"user_signout_at:{u.pk}"))
        self.assertFalse(AuditLog.objects.filter(action="users.signout_all").exists())

    def test_delete_refused_with_paid_orders_or_in_flight_posts(self):
        self.sign_in()
        order = SubscriptionOrder.objects.create(user=self.user, order_id="order_x", plan_key="pro", billing_cycle="monthly", amount_paise=100, status="verified")
        self.client.post(self.url, {"action": "delete", "confirm_email": "carol@example.com"})
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(AuditLog.objects.filter(action="users.delete", success=False).exists())
        order.delete()
        account = ConnectedAccount.objects.create(platform="facebook", page_id="9", user=self.user, page_name="P", access_token="t")
        ScheduledPost.objects.create(account=account, platform="facebook", message="hi", scheduled_for=timezone.now(), status="processing")
        self.client.post(self.url, {"action": "delete", "confirm_email": "carol@example.com"})
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_never_makes_staff(self):
        self.sign_in()
        self.client.post(self.url, {"action": "set_plan", "plan": "Yearly", "expires_on": "2030-01-01", "is_staff": "1", "is_superuser": "1"})
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_staff or self.user.is_superuser)

    def test_delete_needs_typed_email(self):
        self.sign_in()
        self.client.post(self.url, {"action": "delete", "confirm_email": "wrong@example.com"})
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        r = self.client.post(self.url, {"action": "delete", "confirm_email": "Carol@example.com"})
        self.assertRedirects(r, reverse("control:users"), fetch_redirect_response=False)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        log = AuditLog.objects.get(action="users.delete", success=True)
        self.assertIn("orders_deleted", str(log.details))

    def test_delete_refuses_owner(self):
        owner_user = make_user(OWNER)
        self.sign_in()
        self.client.post(reverse("control:users_action", args=[owner_user.pk]), {"action": "delete", "confirm_email": OWNER})
        self.assertTrue(User.objects.filter(pk=owner_user.pk).exists())
        self.assertTrue(AuditLog.objects.filter(action="users.delete", success=False).exists())
        self.client.post(reverse("control:users_action", args=[owner_user.pk]), {"action": "deactivate"})
        owner_user.refresh_from_db()
        self.assertTrue(owner_user.is_active)


class OrdersTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user("dave@example.com")
        mk = SubscriptionOrder.objects.create
        mk(user=self.user, order_id="order_a", plan_key="pro", billing_cycle="monthly", amount_paise=49900, status="verified")
        mk(user=self.user, order_id="order_b", plan_key="pro", billing_cycle="yearly", amount_paise=499900, status="verified")
        mk(user=self.user, order_id="order_c", plan_key="pro", billing_cycle="monthly", amount_paise=49900, status="verified", refunded_at=timezone.now())
        mk(user=self.user, order_id="order_d", plan_key="pro", billing_cycle="monthly", amount_paise=49900, status="pending")
        old = mk(user=self.user, order_id="order_old", plan_key="pro", billing_cycle="monthly", amount_paise=10000, status="verified")
        SubscriptionOrder.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=400))

    def test_totals_and_filters(self):
        self.sign_in()
        r = self.client.get(reverse("control:orders"))
        t = r.context["totals"]
        self.assertEqual(t["month"], "5,498.00")
        self.assertEqual(t["all_time"], "5,598.00")
        self.assertEqual((t["refund_total"], t["refund_count"]), ("499.00", 1))
        r = self.client.get(reverse("control:orders"), {"status": "pending"})
        self.assertEqual([o.order_id for o in r.context["page"].object_list], ["order_d"])
        r = self.client.get(reverse("control:orders"), {"cycle": "yearly"})
        self.assertEqual([o.order_id for o in r.context["page"].object_list], ["order_b"])
        start = (timezone.localdate() - timedelta(days=30)).isoformat()
        r = self.client.get(reverse("control:orders"), {"start": start})
        self.assertNotIn("order_old", [o.order_id for o in r.context["page"].object_list])

    def test_detail_links_razorpay_and_has_no_refund_button(self):
        self.sign_in()
        order = SubscriptionOrder.objects.get(order_id="order_a")
        r = self.client.get(reverse("control:orders_detail", args=[order.pk]))
        self.assertContains(r, "dashboard.razorpay.com/app/orders/order_a")
        self.assertEqual(r.content.decode().count('method="post"'), 1)  # only the panel sign-out form

    def test_csv(self):
        self.sign_in()
        r = self.client.get(reverse("control:orders"), {"export": "csv"})
        self.assertIn("order_b", r.content.decode())


class LeadsTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.lead = HomepageLead.objects.create(name="Erin", email="erin@example.com")

    def test_list_csv_delete(self):
        self.sign_in()
        self.assertContains(self.client.get(reverse("control:leads")), "erin@example.com")
        self.assertIn("erin@example.com", self.client.get(reverse("control:leads"), {"export": "csv"}).content.decode())
        self.client.post(reverse("control:leads_delete", args=[self.lead.pk]))
        self.assertFalse(HomepageLead.objects.exists())
        self.assertTrue(AuditLog.objects.filter(action="leads.delete").exists())

    def test_delete_needs_stepup(self):
        self.sign_in(stepup_age=10_000)
        r = self.client.post(reverse("control:leads_delete", args=[self.lead.pk]))
        self.assertRedirects(r, reverse("control:stepup"), fetch_redirect_response=False)
        self.assertTrue(HomepageLead.objects.exists())


@override_settings(
    SESSION_ENGINE="django.contrib.sessions.backends.cache",
    MIDDLEWARE=[*settings.MIDDLEWARE, "control.user_sessions.ForceLogoutMiddleware"],
)
class ForceLogoutMiddlewareTests(ControlTestCase):
    """Cache sessions (production) cannot be enumerated: the middleware ends them on their next request."""

    def test_cache_sessions_end_and_new_login_works(self):
        from control.user_sessions import sign_out_everywhere

        user = make_user("frank@example.com")
        customer = logged_in_as(user)
        customer.get("/")
        self.assertTrue(session_user(customer).is_authenticated)
        sign_out_everywhere(user)
        customer.get("/")
        self.assertFalse(session_user(customer).is_authenticated)
        fresh = logged_in_as(user)
        fresh.get("/")
        self.assertTrue(session_user(fresh).is_authenticated)
