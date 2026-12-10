from datetime import timedelta
from django.contrib.auth import get_user_model
from django.conf import settings
from django.core import mail
from django.test import TestCase, override_settings
from django.core.cache import cache
from django.utils import timezone
from unittest.mock import patch, Mock

from .models import UserProfile


@override_settings(
    SECURE_SSL_REDIRECT=False,
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "accounts-tests",
        }
    },
)
class AccountsLandingTests(TestCase):
    def test_root_shows_landing_for_anonymous_user(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Login")
        self.assertContains(response, "Signup")
        self.assertContains(response, '<h1 id="landing-title">Schedule Facebook and Instagram posts in one place</h1>', html=True)
        self.assertContains(response, "1703024424409702")
        self.assertContains(response, "G-SCZT2H8750")
        self.assertContains(response, "googletagmanager.com/gtag/js")
        self.assertContains(response, 'data-pixel-event="Lead"')

    def test_queued_pixel_events_render_once(self):
        session = self.client.session
        session["pixel_events"] = [{"name": "CompleteRegistration", "payload": {"method": "google"}, "custom": False}]
        session.save()

        response = self.client.get("/login/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "queuedPixelEvents")
        self.assertContains(response, "CompleteRegistration")
        self.assertContains(response, 'window.gtag("event", event.name, payload)')
        self.assertEqual(self.client.session.get("pixel_events"), None)

    def test_root_redirects_to_dashboard_for_authenticated_user(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="landingadmin", password="pass12345")
        self.client.login(username="landingadmin", password="pass12345")

        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/dashboard/", response.url)

    def test_root_redirects_expired_user_to_subscription_page(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="expiredroot", password="pass12345")
        UserProfile.objects.create(
            user=user,
            subscription_plan=UserProfile.SUBSCRIPTION_PLAN_TRIAL,
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.client.login(username="expiredroot", password="pass12345")

        response = self.client.get("/")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/dashboard/subscription/", response.url)

    def test_signup_page_loads(self):
        response = self.client.get("/signup/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sign up with Google")

    def test_login_page_shows_google_button_when_configured(self):
        with self.settings(
            GOOGLE_OAUTH_CLIENT_ID="google-client-id",
            GOOGLE_OAUTH_CLIENT_SECRET="google-client-secret",
            GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/",
        ):
            response = self.client.get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Continue with Google")

    def test_privacy_policy_page_loads(self):
        response = self.client.get("/privacy-policy/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Privacy Policy")
        self.assertContains(response, "1995praritsidana@gmail.com")

    def test_terms_page_loads(self):
        response = self.client.get("/terms/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Terms of Service")

    def test_data_deletion_page_loads(self):
        response = self.client.get("/data-deletion/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "User Data Deletion")
        self.assertContains(response, "Postzyo Data Deletion Request")

    def test_help_page_loads_for_anonymous_user(self):
        response = self.client.get("/help/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Postzyo Help Desk")
        self.assertContains(response, "Submit Help Request")
        self.assertContains(response, "Common Postzyo questions")
        self.assertNotContains(response, "1995praritsidana@gmail.com")
        self.assertNotContains(response, "Support mailbox")

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="Postzyo Support <support@postzyo.com>",
        HELP_SUPPORT_EMAIL="1995praritsidana@gmail.com",
    )
    def test_help_form_emails_support_and_shows_success(self):
        response = self.client.post(
            "/help/",
            {
                "name": "Test User",
                "email": "testuser@example.com",
                "topic": "scheduler",
                "priority": "urgent",
                "page_url": "https://postzyo.com/dashboard/scheduler/",
                "message": "My scheduled post did not publish.",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/help/?submitted=1")
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["1995praritsidana@gmail.com"])
        self.assertEqual(email.reply_to, ["testuser@example.com"])
        self.assertIn("[Postzyo Help] Scheduling or publishing - Test User", email.subject)
        self.assertIn("My scheduled post did not publish.", email.body)
        self.assertEqual(email.alternatives[0][1], "text/html")

        success_response = self.client.get(response.url)
        self.assertContains(
            success_response,
            "Thank you. Our support team will review your request and contact you within 24 hours.",
        )

    def test_help_page_remains_available_for_expired_user(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="expiredhelp", email="expiredhelp@example.com", password="pass12345")
        UserProfile.objects.create(
            user=user,
            subscription_plan=UserProfile.SUBSCRIPTION_PLAN_TRIAL,
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.client.login(username="expiredhelp", password="pass12345")

        response = self.client.get("/help/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "expiredhelp@example.com")

    @patch("accounts.views.requests.get")
    @patch("accounts.views.requests.post")
    def test_google_signup_callback_creates_user_and_logs_in(self, mock_post, mock_get):
        state = "teststate123"
        session = self.client.session
        session["google_oauth_state"] = state
        session.save()
        cache.set(f"google_oauth_state:{state}", {"issued": True}, timeout=600)

        token_response = Mock(status_code=200)
        token_response.content = b"{}"
        token_response.json.return_value = {"access_token": "token123"}
        mock_post.return_value = token_response

        profile_response = Mock(status_code=200)
        profile_response.content = b"{}"
        profile_response.json.return_value = {
            "email": "newoperator@gmail.com",
            "email_verified": True,
            "given_name": "New",
            "family_name": "Operator",
        }
        mock_get.return_value = profile_response

        with self.settings(
            GOOGLE_OAUTH_CLIENT_ID="google-client-id",
            GOOGLE_OAUTH_CLIENT_SECRET="google-client-secret",
            GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/",
        ):
            response = self.client.get("/signup/google/callback/", {"code": "abc", "state": state})

        self.assertEqual(response.status_code, 302)
        self.assertIn("/dashboard/", response.url)
        user = get_user_model().objects.get(email="newoperator@gmail.com")
        self.assertEqual(user.profile.subscription_plan, UserProfile.SUBSCRIPTION_PLAN_TRIAL)
        self.assertEqual(user.profile.subscription_status, UserProfile.SUBSCRIPTION_STATUS_ACTIVE)
        self.assertEqual(self.client.session["pixel_events"][0]["name"], "CompleteRegistration")

    @patch("accounts.views.requests.get")
    @patch("accounts.views.requests.post")
    def test_google_signup_callback_sets_persistent_session_cookie(self, mock_post, mock_get):
        state = "persiststate123"
        session = self.client.session
        session["google_oauth_state"] = state
        session.save()
        cache.set(f"google_oauth_state:{state}", {"issued": True}, timeout=600)

        token_response = Mock(status_code=200)
        token_response.content = b"{}"
        token_response.json.return_value = {"access_token": "token123"}
        mock_post.return_value = token_response

        profile_response = Mock(status_code=200)
        profile_response.content = b"{}"
        profile_response.json.return_value = {
            "email": "persistoperator@gmail.com",
            "email_verified": True,
            "given_name": "Persist",
            "family_name": "Operator",
        }
        mock_get.return_value = profile_response

        with self.settings(
            GOOGLE_OAUTH_CLIENT_ID="google-client-id",
            GOOGLE_OAUTH_CLIENT_SECRET="google-client-secret",
            GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/",
            SESSION_COOKIE_AGE=86400,
            SESSION_EXPIRE_AT_BROWSER_CLOSE=False,
        ):
            response = self.client.get("/signup/google/callback/", {"code": "abc", "state": state})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session.get_expiry_age(), 86400)
        self.assertEqual(int(response.cookies[settings.SESSION_COOKIE_NAME]["max-age"]), 86400)
        self.assertTrue(response.cookies[settings.SESSION_COOKIE_NAME]["expires"])

    @patch("accounts.views.requests.get")
    @patch("accounts.views.requests.post")
    def test_existing_expired_google_login_redirects_to_subscription_page(self, mock_post, mock_get):
        user_model = get_user_model()
        user = user_model.objects.create_user(
            username="expiredgoogle@gmail.com",
            email="expiredgoogle@gmail.com",
            password="pass12345",
        )
        UserProfile.objects.create(
            user=user,
            subscription_plan=UserProfile.SUBSCRIPTION_PLAN_TRIAL,
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )
        state = "expiredgooglestate"
        session = self.client.session
        session["google_oauth_state"] = state
        session.save()
        cache.set(f"google_oauth_state:{state}", {"issued": True}, timeout=600)

        token_response = Mock(status_code=200)
        token_response.content = b"{}"
        token_response.json.return_value = {"access_token": "token123"}
        mock_post.return_value = token_response

        profile_response = Mock(status_code=200)
        profile_response.content = b"{}"
        profile_response.json.return_value = {
            "email": "expiredgoogle@gmail.com",
            "email_verified": True,
            "given_name": "Expired",
            "family_name": "Google",
        }
        mock_get.return_value = profile_response

        with self.settings(
            GOOGLE_OAUTH_CLIENT_ID="google-client-id",
            GOOGLE_OAUTH_CLIENT_SECRET="google-client-secret",
            GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/",
        ):
            response = self.client.get("/signup/google/callback/", {"code": "abc", "state": state})

        self.assertEqual(response.status_code, 302)
        self.assertIn("/dashboard/subscription/", response.url)
        user.profile.refresh_from_db()
        self.assertEqual(user.profile.subscription_status, UserProfile.SUBSCRIPTION_STATUS_EXPIRED)

    def test_password_login_sets_persistent_session_cookie(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="persistadmin", password="pass12345")

        with self.settings(SESSION_COOKIE_AGE=86400, SESSION_EXPIRE_AT_BROWSER_CLOSE=False):
            response = self.client.post("/login/", {"username": "persistadmin", "password": "pass12345"})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session.get_expiry_age(), 86400)
        self.assertEqual(int(response.cookies[settings.SESSION_COOKIE_NAME]["max-age"]), 86400)
        self.assertTrue(response.cookies[settings.SESSION_COOKIE_NAME]["expires"])
        self.assertEqual(self.client.session["pixel_events"][0]["name"], "Login")

    def test_expired_password_login_redirects_to_subscription_page(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="expiredlogin", password="pass12345")
        UserProfile.objects.create(
            user=user,
            subscription_plan=UserProfile.SUBSCRIPTION_PLAN_TRIAL,
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )

        response = self.client.post("/login/", {"username": "expiredlogin", "password": "pass12345"})

        self.assertEqual(response.status_code, 302)
        self.assertIn("/dashboard/subscription/", response.url)

    def test_google_signup_start_redirects_to_google_auth(self):
        with self.settings(
            GOOGLE_OAUTH_CLIENT_ID="google-client-id",
            GOOGLE_OAUTH_CLIENT_SECRET="google-client-secret",
            GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/",
        ):
            response = self.client.get("/signup/google/start/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("accounts.google.com/o/oauth2/v2/auth", response.url)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    LOGIN_FAILURE_LIMIT=3,
    LOGIN_USER_FAILURE_LIMIT=3,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "accounts-audit-tests"}},
)
class LoginHardeningTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_admin_login_is_locked_after_repeated_failures(self):
        get_user_model().objects.create_superuser(username="boss", email="boss@example.com", password="pass12345")
        for _ in range(3):
            self.client.post("/admin/login/", {"username": "boss", "password": "wrong"})

        response = self.client.post("/admin/login/?next=/admin/", {"username": "boss", "password": "pass12345"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Too many failed login attempts")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_admin_login_rejects_non_staff_and_admits_staff(self):
        get_user_model().objects.create_user(username="plain", password="pass12345")
        get_user_model().objects.create_superuser(username="boss2", email="b2@example.com", password="pass12345")

        denied = self.client.post("/admin/login/?next=/admin/", {"username": "plain", "password": "pass12345"})
        self.assertEqual(denied.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

        ok = self.client.post("/admin/login/?next=/admin/", {"username": "boss2", "password": "pass12345"})
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(ok.url, "/admin/")

    def test_login_honors_safe_next_and_ignores_external_next(self):
        get_user_model().objects.create_user(username="nexter", password="pass12345")

        safe = self.client.post("/login/?next=/dashboard/scheduler/", {"username": "nexter", "password": "pass12345"})
        self.assertEqual(safe.url, "/dashboard/scheduler/")

        self.client.logout()
        unsafe = self.client.post("/login/", {"username": "nexter", "password": "pass12345", "next": "https://evil.example.com/"})
        self.assertNotIn("evil.example.com", unsafe.url)

    def test_signup_error_param_shows_only_known_messages(self):
        known = self.client.get("/signup/", {"error": "unverified_email"})
        self.assertContains(known, "Google signup requires a verified email")

        legacy = self.client.get("/signup/", {"error": "Google signup is not configured"})
        self.assertContains(legacy, "Google signup is not configured")

        injected = self.client.get("/signup/", {"error": "Call 555-0100 to claim your refund"})
        self.assertNotContains(injected, "555-0100")

    @patch("accounts.views.requests.get")
    @patch("accounts.views.requests.post")
    def test_google_signup_with_overlong_email_gets_valid_username(self, mock_post, mock_get):
        state = "longstate"
        session = self.client.session
        session["google_oauth_state"] = state
        session.save()
        cache.set(f"google_oauth_state:{state}", {"issued": True}, timeout=600)
        mock_post.return_value = Mock(status_code=200, content=b"{}", json=Mock(return_value={"access_token": "t"}))
        email = ("a" * 60) + "@" + ("b" * 100) + ".example.com"
        mock_get.return_value = Mock(
            status_code=200, content=b"{}", json=Mock(return_value={"email": email, "email_verified": True})
        )

        with self.settings(
            GOOGLE_OAUTH_CLIENT_ID="cid",
            GOOGLE_OAUTH_CLIENT_SECRET="csecret",
            GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/",
        ):
            response = self.client.get("/signup/google/callback/", {"code": "abc", "state": state})

        self.assertEqual(response.status_code, 302)
        user = get_user_model().objects.get(email=email)
        self.assertLessEqual(len(user.username), 150)
