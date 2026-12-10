from django.conf import settings
from django.core.cache import cache
from django.urls import reverse

from accounts.subscriptions import SUBSCRIPTION_PLAN_CONFIG
from control import runtime
from control.models import AuditLog, RuntimeSetting
from control.tests.helpers import ControlTestCase

SECRET = "sk-test-ABCDEFGHIJKLMNOP-1234"


class SettingsPanelTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._drop_overrides)

    def _drop_overrides(self):
        RuntimeSetting.objects.all().delete()
        cache.delete(runtime.VERSION_KEY)
        runtime.refresh(force=True)

    def edit_url(self, key):
        return reverse("control:settings_edit", args=[key])

    def test_requires_panel_session(self):
        self.assertEqual(self.client.get(reverse("control:settings")).status_code, 302)

    def test_override_applies_live_and_reset_restores_env(self):
        env = settings.OPENAI_MODEL
        self.sign_in()
        response = self.client.post(self.edit_url("OPENAI_MODEL"), {"action": "save", "value": "gpt-panel"})
        self.assertRedirects(response, reverse("control:settings"))
        self.assertEqual(settings.OPENAI_MODEL, "gpt-panel")
        self.assertEqual(runtime.get_setting("OPENAI_MODEL"), "gpt-panel")
        self.assertEqual(runtime.env_value("OPENAI_MODEL"), env)

        # Another process sees the new version token and reloads.
        runtime._loaded_version = "stale"
        self.client.get(reverse("control:settings"))
        self.assertEqual(settings.OPENAI_MODEL, "gpt-panel")

        self.client.post(self.edit_url("OPENAI_MODEL"), {"action": "reset"})
        self.assertFalse(RuntimeSetting.objects.filter(key="OPENAI_MODEL").exists())
        self.assertEqual(settings.OPENAI_MODEL, env)
        self.assertTrue(AuditLog.objects.filter(action="settings.reset", target="OPENAI_MODEL").exists())

    def test_secret_is_masked_and_never_rendered(self):
        self.sign_in()
        self.client.post(self.edit_url("OPENAI_API_KEY"), {"action": "save", "value": SECRET})
        self.assertEqual(settings.OPENAI_API_KEY, SECRET)
        for url in (reverse("control:settings"), self.edit_url("OPENAI_API_KEY")):
            html = self.client.get(url).content.decode()
            self.assertNotIn(SECRET, html)
            self.assertNotIn("ABCDEFGHIJKLMNOP", html)
            self.assertIn("********1234", html)
            self.assertNotIn("sk-t", html)
        self.assertIn('type="password"', self.client.get(self.edit_url("OPENAI_API_KEY")).content.decode())
        log = AuditLog.objects.get(action="settings.update", target="OPENAI_API_KEY")
        self.assertNotIn(SECRET, str(log.details))
        self.assertNotIn(SECRET, log.target)

    def test_secret_stored_encrypted(self):
        from django.db import connection

        self.sign_in()
        self.client.post(self.edit_url("RAZORPAY_KEY_SECRET"), {"action": "save", "value": SECRET})
        with connection.cursor() as cursor:
            cursor.execute("SELECT value FROM control_runtimesetting WHERE key = %s", ["RAZORPAY_KEY_SECRET"])
            raw = cursor.fetchone()[0]
        self.assertNotIn(SECRET, raw)

    def test_empty_secret_rejected_and_bad_values_not_saved(self):
        self.sign_in()
        cases = [
            ("OPENAI_API_KEY", ""),
            ("OPENAI_TIMEOUT_SECONDS", "abc"),
            ("OPENAI_TIMEOUT_SECONDS", "-5"),
            ("AI_PROVIDER", "anthropic-ish"),
            ("HELP_SUPPORT_EMAIL", "not-an-email"),
            ("META_REDIRECT_URI", "javascript:alert(1)"),
            ("HELP_FORM_RATE", "lots"),
            ("PUBLISH_CANARY_USER_IDS", "1,x"),
            ("EMAIL_HOST", "smtp.example.com\nBcc: x@example.com"),
        ]
        for key, value in cases:
            response = self.client.post(self.edit_url(key), {"action": "save", "value": value})
            self.assertEqual(response.status_code, 400, key)
        self.assertFalse(RuntimeSetting.objects.exists())
        self.assertFalse(AuditLog.objects.filter(action="settings.update").exists())

    def test_typed_values(self):
        self.sign_in()
        self.client.post(self.edit_url("OPENAI_TIMEOUT_SECONDS"), {"action": "save", "value": "30"})
        self.client.post(self.edit_url("META_INSIGHTS_USAGE_THROTTLE"), {"action": "save", "value": "false"})
        self.client.post(self.edit_url("PUBLISH_CANARY_USER_IDS"), {"action": "save", "value": "3, 7"})
        self.assertEqual(settings.OPENAI_TIMEOUT_SECONDS, 30)
        self.assertIs(settings.META_INSIGHTS_USAGE_THROTTLE, False)
        self.assertEqual(settings.PUBLISH_CANARY_USER_IDS, [3, 7])

    def test_change_needs_fresh_stepup(self):
        self.sign_in(stepup_age=3600)
        response = self.client.post(self.edit_url("OPENAI_MODEL"), {"action": "save", "value": "gpt-x"})
        self.assertRedirects(response, reverse("control:stepup"), fetch_redirect_response=False)
        self.assertFalse(RuntimeSetting.objects.exists())
        # Viewing still works without step-up.
        self.assertEqual(self.client.get(self.edit_url("OPENAI_MODEL")).status_code, 200)

    def test_bootstrap_keys_not_editable(self):
        self.sign_in()
        for key in ("SECRET_KEY", "FERNET_KEY", "DATABASE_URL", "ALLOWED_HOSTS", "CONTROL_OWNER_EMAILS", "DEBUG"):
            self.assertEqual(self.client.post(self.edit_url(key), {"action": "save", "value": "x"}).status_code, 404)
            self.assertEqual(self.client.get(self.edit_url(key)).status_code, 404)
        html = self.client.get(reverse("control:settings")).content.decode()
        self.assertIn("SECRET_KEY", html)
        self.assertNotIn(settings.SECRET_KEY, html)
        self.assertFalse(RuntimeSetting.objects.exists())

    def test_search(self):
        self.sign_in()
        html = self.client.get(reverse("control:settings"), {"q": "razorpay"}).content.decode()
        self.assertIn("RAZORPAY_KEY_ID", html)
        self.assertNotIn("OPENAI_MODEL", html)

    def test_plan_price_change_visible_on_pricing(self):
        self.sign_in()
        self.client.post(self.edit_url("PLAN_MONTHLY_PRICE_PAISE"), {"action": "save", "value": "450000"})
        self.client.post(self.edit_url("PLAN_MONTHLY_PRICE_LABEL"), {"action": "save", "value": "INR 4,500 / month"})
        self.assertEqual(SUBSCRIPTION_PLAN_CONFIG["monthly"]["amount_paise"], 450000)
        self.assertIn("INR 4,500 / month", self.client.get(reverse("pricing")).content.decode())
        answer = self.client.post(reverse("homepage_assistant_ask"), {"question": "monthly plan price"}).json()
        self.assertIn("INR 4,500 / month", answer["answer"])
