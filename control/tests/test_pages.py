from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from accounts.models import UserProfile
from control import site
from control.models import AuditLog

from .helpers import OWNER, ControlTestCase, panel_url


def set_cfg(**changes):
    cfg = site.default_config()
    for key, value in changes.items():
        if isinstance(value, dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    site.save_config(cfg)


def app_user(email="customer@example.com"):
    user = get_user_model().objects.create_user(username=email, email=email, password="x-test-pass-123")
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.activate_trial()
    return user


@override_settings(SECURE_SSL_REDIRECT=False)
class SiteControlTests(ControlTestCase):
    def test_defaults_leave_site_on(self):
        self.assertEqual(self.client.get("/pricing/").status_code, 200)

    def test_maintenance_blocks_public_and_app(self):
        set_cfg(maintenance={"on": True, "message": "Upgrading servers",
                             "until": (timezone.now() + timedelta(hours=1)).isoformat()})
        response = self.client.get("/pricing/")
        self.assertEqual(response.status_code, 503)
        self.assertContains(response, "Upgrading servers", status_code=503)
        self.assertContains(response, "Expected back by", status_code=503)
        self.client.force_login(app_user())
        self.assertEqual(self.client.get("/dashboard/overview/").status_code, 503)

    def test_maintenance_lets_panel_webhook_and_callback_through(self):
        set_cfg(maintenance={"on": True})
        self.assertNotEqual(self.client.get(panel_url("signin/")).status_code, 503)
        self.assertNotEqual(self.client.post("/dashboard/razorpay/webhook/", data="{}",
                                             content_type="application/json").status_code, 503)
        self.assertNotEqual(self.client.get("/signup/google/callback/").status_code, 503)

    def test_owner_bypasses_maintenance(self):
        set_cfg(maintenance={"on": True})
        self.sign_in()
        self.assertEqual(self.client.get("/pricing/").status_code, 200)
        self.client.logout()
        self.client.force_login(app_user(OWNER))
        self.assertEqual(self.client.get("/pricing/").status_code, 200)

    def test_disabled_public_page_404_and_app_section_unavailable(self):
        set_cfg(disabled=["pricing", "dashboard:scheduler", "homepage_assistant"])
        self.assertEqual(self.client.get("/pricing/").status_code, 404)
        self.assertEqual(self.client.get("/help/").status_code, 200)
        self.assertEqual(self.client.post("/assistant/ask/").status_code, 404)
        self.client.force_login(app_user())
        response = self.client.get("/dashboard/scheduler/")
        self.assertEqual(response.status_code, 503)
        self.assertContains(response, "temporarily unavailable", status_code=503)

    def test_unknown_page_names_are_ignored(self):
        set_cfg(disabled=["google_signup_callback", "control:home"])
        self.assertEqual(site.get_config()["disabled"], [])

    def test_fails_open_when_cache_breaks(self):
        set_cfg(maintenance={"on": True})
        broken = Mock(get=Mock(side_effect=RuntimeError("down")))
        with patch("control.site.cache", broken):
            self.assertEqual(self.client.get("/pricing/").status_code, 200)

    def test_banner_shows_on_public_and_app_within_window(self):
        now = timezone.now()
        set_cfg(banner={"on": True, "text": "Big news today", "audience": "both",
                        "starts": (now - timedelta(hours=1)).isoformat(), "ends": (now + timedelta(hours=1)).isoformat()})
        self.assertContains(self.client.get("/pricing/"), "Big news today")
        self.client.force_login(app_user())
        self.assertContains(self.client.get("/dashboard/overview/"), "Big news today")

    def test_banner_respects_window_and_audience(self):
        now = timezone.now()
        set_cfg(banner={"on": True, "text": "Later news", "starts": (now + timedelta(hours=1)).isoformat()})
        self.assertNotContains(self.client.get("/pricing/"), "Later news")
        set_cfg(banner={"on": True, "text": "Old news", "ends": (now - timedelta(minutes=1)).isoformat()})
        self.assertNotContains(self.client.get("/pricing/"), "Old news")
        set_cfg(banner={"on": True, "text": "App only", "audience": "app"})
        self.assertNotContains(self.client.get("/pricing/"), "App only")


@override_settings(SECURE_SSL_REDIRECT=False)
class SignupSwitchTests(ControlTestCase):
    def _callback(self, email, mock_post, mock_get):
        state = "pagesstate123"
        session = self.client.session
        session["google_oauth_state"] = state
        session.save()
        cache.set(f"google_oauth_state:{state}", {"issued": True}, timeout=600)
        mock_post.return_value = Mock(status_code=200, content=b"{}", json=Mock(return_value={"access_token": "t"}))
        mock_get.return_value = Mock(status_code=200, content=b"{}",
                                     json=Mock(return_value={"email": email, "email_verified": True}))
        with self.settings(GOOGLE_OAUTH_CLIENT_ID="id", GOOGLE_OAUTH_CLIENT_SECRET="secret",
                           GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/"):
            return self.client.get("/signup/google/callback/", {"code": "abc", "state": state})

    @patch("accounts.views.requests.get")
    @patch("accounts.views.requests.post")
    def test_closed_signups_block_new_google_signup(self, mock_post, mock_get):
        set_cfg(signups_open=False)
        response = self._callback("newbie@example.com", mock_post, mock_get)
        self.assertIn("signups_closed", response.url)
        self.assertFalse(get_user_model().objects.filter(email="newbie@example.com").exists())

    @patch("accounts.views.requests.get")
    @patch("accounts.views.requests.post")
    def test_closed_signups_still_let_existing_users_log_in(self, mock_post, mock_get):
        app_user("existing@example.com")
        set_cfg(signups_open=False)
        response = self._callback("existing@example.com", mock_post, mock_get)
        self.assertIn("/dashboard/", response.url)


@override_settings(SECURE_SSL_REDIRECT=False)
class PagesPanelTests(ControlTestCase):
    def test_requires_panel_session(self):
        self.assertEqual(self.client.get(panel_url("pages/")).status_code, 302)

    def test_page_lists_toggles(self):
        self.sign_in()
        response = self.client.get(panel_url("pages/"))
        self.assertContains(response, "Maintenance mode")
        self.assertContains(response, 'value="dashboard:scheduler"')
        self.assertNotContains(response, 'value="google_signup_callback"')

    def test_post_needs_fresh_stepup(self):
        self.sign_in(stepup_age=10_000)
        response = self.client.post(panel_url("pages/"), {"action": "maintenance", "on": "1"})
        self.assertIn("confirm", response.url)
        self.assertFalse(site.get_config()["maintenance"]["on"])

    def test_toggle_pages_and_audit(self):
        self.sign_in()
        live = [n for n in site.PAGES if n != "pricing"]
        self.client.post(panel_url("pages/"), {"action": "pages", "live": live})
        self.assertEqual(site.get_config()["disabled"], ["pricing"])
        self.assertTrue(AuditLog.objects.filter(action="pages.toggle", actor_email=OWNER).exists())

    def test_maintenance_signups_banner_saved_and_audited(self):
        self.sign_in()
        url = panel_url("pages/")
        self.client.post(url, {"action": "maintenance", "on": "1", "message": "Back soon", "until": "2030-01-01T10:00"})
        self.client.post(url, {"action": "signups", "open": "0"})
        self.client.post(url, {"action": "banner", "on": "1", "text": "Hello", "style": "warn", "audience": "public",
                               "link": "javascript:alert(1)"})
        cfg = site.get_config()
        self.assertTrue(cfg["maintenance"]["on"])
        self.assertTrue(cfg["maintenance"]["until"].startswith("2030-01-01T10:00"))
        self.assertFalse(cfg["signups_open"])
        self.assertEqual(cfg["banner"]["style"], "warn")
        self.assertEqual(cfg["banner"]["link"], "")
        for action in ("pages.maintenance", "pages.signups", "pages.banner"):
            self.assertTrue(AuditLog.objects.filter(action=action).exists(), action)
        # The owner can still use the panel during maintenance.
        self.assertEqual(self.client.get(url).status_code, 200)
