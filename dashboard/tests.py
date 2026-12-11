from unittest.mock import patch
from datetime import timedelta
import json
import hmac
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from core.exceptions import MetaAPIError
from integrations.models import ConnectedAccount
from accounts.models import UserProfile


class DashboardAuthTests(TestCase):
    def setUp(self):
        self.client = Client()
        cache.clear()

    def test_dashboard_requires_login(self):
        response = self.client.get("/dashboard/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_meta_app_config_requires_login(self):
        response = self.client.post(
            "/dashboard/meta-app-config/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_meta_app_config_forbids_non_staff_user(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="metablocked", password="pass12345")
        self.client.login(username="metablocked", password="pass12345")

        response = self.client.get("/dashboard/meta-app-config/")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Forbidden.")

    def test_ai_insights_page_loads_for_authenticated_user(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="aiadmin", password="pass12345")
        self.client.login(username="aiadmin", password="pass12345")

        response = self.client.get("/dashboard/ai-insights/")
        self.assertEqual(response.status_code, 200)

    def test_planning_page_loads_for_authenticated_user(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="planningadmin", password="pass12345")
        self.client.login(username="planningadmin", password="pass12345")

        response = self.client.get("/dashboard/planning/")
        self.assertEqual(response.status_code, 200)

    def test_dashboard_home_omits_meta_configuration_and_setup_guide_sections(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="homeadmin", password="pass12345")
        self.client.login(username="homeadmin", password="pass12345")

        response = self.client.get("/dashboard/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose where you want to work today.")
        self.assertNotContains(response, "Meta App Configuration")
        self.assertNotContains(response, "Setup Guide")
        self.assertNotContains(response, 'id="metaAppConfigForm"', html=False)
        self.assertNotContains(response, 'id="metaSetupGuide"', html=False)
        self.assertNotContains(response, "home-command-hero", html=False)
        self.assertNotContains(response, "home-module-card", html=False)

    @patch("core.services.meta_client.MetaClient.debug_token")
    @patch("core.services.meta_client.MetaClient.get_managed_pages")
    @patch(
        "core.services.meta_client.MetaClient.exchange_user_token_for_long_lived",
        return_value={"access_token": "user-token"},
    )
    @patch("core.services.meta_client.MetaClient.exchange_code_for_token")
    def test_meta_callback_upserts_accounts(self, mock_exchange, _mock_long_lived, mock_pages, mock_debug_token):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="admin", password="pass12345")
        self.client.login(username="admin", password="pass12345")

        cache.set("meta_oauth_state:state123", {"user_id": user.id}, timeout=600)

        mock_exchange.return_value = {"access_token": "user-token"}
        mock_pages.return_value = [
            {
                "id": "1",
                "name": "Main Page",
                "access_token": "page-token",
                "instagram_business_account": {"id": "ig-1"},
            }
        ]
        mock_debug_token.return_value = {"data": {"granular_scopes": []}}

        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "state123"})
        self.assertEqual(response.status_code, 302)

    @override_settings(
        PUBLIC_BASE_URL="https://old-tunnel.ngrok-free.app",
        META_REDIRECT_URI="https://old-tunnel.ngrok-free.app/auth/meta/callback",
        ALLOWED_HOSTS=["testserver", "new-tunnel.ngrok-free.app"],
    )
    def test_public_url_status_reports_request_host_mismatch(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="admin", password="pass12345")
        self.client.login(username="admin", password="pass12345")

        response = self.client.get("/dashboard/public-url-status/", HTTP_HOST="new-tunnel.ngrok-free.app")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertTrue(any("PUBLIC_BASE_URL points to old-tunnel.ngrok-free.app" in item for item in body["warnings"]))
        self.assertTrue(any("Ngrok free domains can rotate" in item for item in body["notes"]))

    @patch("dashboard.views.MetaClient.debug_token")
    def test_token_health_status_reports_green_when_tokens_valid(self, mock_debug_token):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="admin", password="pass12345")
        self.client.login(username="admin", password="pass12345")
        ConnectedAccount.objects.create(
            user=user,
            platform="facebook",
            page_id="fb-1",
            page_name="Valid FB",
            access_token="token-shared",
        )
        ConnectedAccount.objects.create(
            user=user,
            platform="instagram",
            page_id="ig-1",
            page_name="Valid IG",
            ig_user_id="ig-1",
            access_token="token-shared",
        )
        mock_debug_token.return_value = {"data": {"is_valid": True}}

        response = self.client.get("/dashboard/token-health-status/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["level"], "ok")
        self.assertEqual(body["checked_accounts"], 2)
        self.assertEqual(body["checked_tokens"], 1)
        self.assertEqual(body["invalid_accounts"], [])

    @patch("dashboard.views.MetaClient.debug_token")
    def test_token_health_and_sync_status_share_partial_resync_note(self, mock_debug_token):
        from integrations.models import MetaUserToken
        from integrations.sync_state import resync_cache_key

        user = get_user_model().objects.create_user(username="resync", password="pass12345")
        self.client.login(username="resync", password="pass12345")
        ConnectedAccount.objects.create(user=user, platform="facebook", page_id="fb-1", page_name="FB", access_token="t")
        credential = MetaUserToken.objects.create(user=user, access_token="user-token")
        cache.set(resync_cache_key(user.id, credential.generation), {"status": "partial", "errors": 2, "unresolved": 1})
        mock_debug_token.return_value = {"data": {"is_valid": True}}

        health = self.client.get("/dashboard/token-health-status/").json()
        sync = self.client.get("/api/accounts/sync-status/").json()

        self.assertTrue(health["ok"])
        self.assertIn("3 profile(s) did not get a fresh token", health["next_steps"][0])
        self.assertEqual(health["resync_note"], sync["warning"])

    def test_token_health_status_reports_red_when_no_accounts_connected(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="noaccounts", password="pass12345")
        self.client.login(username="noaccounts", password="pass12345")

        response = self.client.get("/dashboard/token-health-status/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["level"], "bad")
        self.assertEqual(body["checked_accounts"], 0)
        self.assertIn("No connected Meta accounts found", body["summary"])
        self.assertIn("Connect Facebook + Instagram", body["next_steps"][0])

    @patch("dashboard.views.MetaClient.debug_token")
    def test_token_health_cache_is_scoped_per_user(self, mock_debug_token):
        user_model = get_user_model()
        user_one = user_model.objects.create_user(username="cacheuser1", password="pass12345")
        user_two = user_model.objects.create_user(username="cacheuser2", password="pass12345")

        self.client.login(username="cacheuser1", password="pass12345")
        first = self.client.get("/dashboard/token-health-status/")
        self.client.logout()

        ConnectedAccount.objects.create(
            user=user_two,
            platform="facebook",
            page_id="fb-cache",
            page_name="Cache FB",
            access_token="cache-token",
        )
        mock_debug_token.return_value = {"data": {"is_valid": True}}

        self.client.login(username="cacheuser2", password="pass12345")
        second = self.client.get("/dashboard/token-health-status/")

        self.assertFalse(first.json()["ok"])
        self.assertTrue(second.json()["ok"])

    @patch("dashboard.views.MetaClient.debug_token")
    def test_token_health_status_reports_red_when_token_invalid(self, mock_debug_token):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="admin", password="pass12345")
        self.client.login(username="admin", password="pass12345")
        ConnectedAccount.objects.create(
            user=user,
            platform="facebook",
            page_id="fb-1",
            page_name="Broken FB",
            access_token="broken-token",
        )
        mock_debug_token.return_value = {"data": {"is_valid": False, "error": {"message": "Token expired"}}}

        response = self.client.get("/dashboard/token-health-status/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["level"], "bad")
        self.assertEqual(body["invalid_accounts"][0]["page_name"], "Broken FB")
        self.assertIn("Connect Facebook + Instagram", body["next_steps"][0])

    @patch("dashboard.views.MetaClient.debug_token")
    def test_token_health_status_stays_green_on_meta_rate_limit_without_confirmed_invalid_token(self, mock_debug_token):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="admin", password="pass12345")
        self.client.login(username="admin", password="pass12345")
        ConnectedAccount.objects.create(
            user=user,
            platform="facebook",
            page_id="fb-1",
            page_name="Recent FB",
            access_token="recent-token",
        )
        cache.set(
            f"meta_last_sync:{user.id}",
            {
                "synced_at": timezone.now().isoformat(),
            },
            timeout=600,
        )
        mock_debug_token.side_effect = MetaAPIError("(#4) Application request limit reached (code=4)")

        response = self.client.get("/dashboard/token-health-status/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["level"], "ok")
        self.assertEqual(body["scope"], "recent_sync")
        self.assertIn("rate limit", body["summary"].lower())

    @patch("dashboard.views.MetaClient.debug_token")
    def test_token_health_status_stays_green_when_connected_accounts_exist_but_some_rows_are_stale(self, mock_debug_token):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="staleadmin", password="pass12345")
        self.client.login(username="staleadmin", password="pass12345")
        fresh = ConnectedAccount.objects.create(
            user=user,
            platform="facebook",
            page_id="fb-fresh",
            page_name="Fresh FB",
            access_token="fresh-token",
        )
        stale = ConnectedAccount.objects.create(
            user=user,
            platform="facebook",
            page_id="fb-stale",
            page_name="Stale FB",
            access_token="stale-token",
        )
        ConnectedAccount.objects.filter(id=fresh.id).update(updated_at=timezone.now())
        ConnectedAccount.objects.filter(id=stale.id).update(updated_at=timezone.now() - timedelta(hours=2))
        mock_debug_token.return_value = {"data": {"is_valid": True}}

        response = self.client.get("/dashboard/token-health-status/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["level"], "ok")

    def test_meta_app_config_updates_env_and_runtime_settings(self):
        user_model = get_user_model()
        user_model.objects.create_superuser(username="metaadmin", email="metaadmin@example.com", password="pass12345")
        self.client.login(username="metaadmin", password="pass12345")

        with TemporaryDirectory() as tmp_dir:
            env_path = Path(tmp_dir) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "META_APP_ID=old-app-id",
                        "META_APP_SECRET=old-secret",
                        "META_REDIRECT_URI=https://old.example.com/auth/meta/callback",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            with self.settings(
                BASE_DIR=Path(tmp_dir),
                META_APP_ID="old-app-id",
                META_APP_SECRET="old-secret",
                META_REDIRECT_URI="https://old.example.com/auth/meta/callback",
                PUBLIC_BASE_URL="https://new.example.com",
            ):
                response = self.client.post(
                    "/dashboard/meta-app-config/",
                    data=json.dumps(
                        {
                            "meta_app_id": "new-app-id",
                            "meta_app_secret": "new-secret",
                            "meta_redirect_uri": "https://new.example.com/auth/meta/callback",
                        }
                    ),
                    content_type="application/json",
                )

                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["meta_app_id"], "new-app-id")
                self.assertEqual(body["meta_redirect_uri"], "https://new.example.com/auth/meta/callback")
                self.assertTrue(body["meta_app_secret_configured"])
                self.assertTrue(str(body["meta_app_secret_masked"]).endswith("cret"))

                file_content = env_path.read_text(encoding="utf-8")
                self.assertIn("META_APP_ID=new-app-id", file_content)
                self.assertIn("META_APP_SECRET=new-secret", file_content)
                self.assertIn("META_REDIRECT_URI=https://new.example.com/auth/meta/callback", file_content)

                self.assertEqual(settings.META_APP_ID, "new-app-id")
                self.assertEqual(settings.META_APP_SECRET, "new-secret")
                self.assertEqual(settings.META_REDIRECT_URI, "https://new.example.com/auth/meta/callback")

    def test_meta_app_config_keeps_existing_secret_when_field_blank(self):
        user_model = get_user_model()
        user_model.objects.create_superuser(username="metaadmin2", email="metaadmin2@example.com", password="pass12345")
        self.client.login(username="metaadmin2", password="pass12345")

        with TemporaryDirectory() as tmp_dir:
            env_path = Path(tmp_dir) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "META_APP_ID=old-app-id",
                        "META_APP_SECRET=old-secret",
                        "META_REDIRECT_URI=https://old.example.com/auth/meta/callback",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            with self.settings(
                BASE_DIR=Path(tmp_dir),
                META_APP_ID="old-app-id",
                META_APP_SECRET="old-secret",
                META_REDIRECT_URI="https://old.example.com/auth/meta/callback",
                PUBLIC_BASE_URL="https://old.example.com",
            ):
                response = self.client.post(
                    "/dashboard/meta-app-config/",
                    data=json.dumps(
                        {
                            "meta_app_id": "old-app-id",
                            "meta_app_secret": "",
                            "meta_redirect_uri": "https://old.example.com/auth/meta/callback",
                        }
                    ),
                    content_type="application/json",
                )

                self.assertEqual(response.status_code, 200)
                file_content = env_path.read_text(encoding="utf-8")
                self.assertIn("META_APP_SECRET=old-secret", file_content)

    def test_meta_app_config_rejects_invalid_redirect_uri(self):
        user_model = get_user_model()
        user_model.objects.create_superuser(username="metaadmin3", email="metaadmin3@example.com", password="pass12345")
        self.client.login(username="metaadmin3", password="pass12345")

        response = self.client.post(
            "/dashboard/meta-app-config/",
            data=json.dumps(
                {
                    "meta_app_id": "abc",
                    "meta_app_secret": "def",
                    "meta_redirect_uri": "not-a-url",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(body["error"], "Validation failed.")

    def test_profile_page_requires_login(self):
        response = self.client.get("/dashboard/profile/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_profile_page_hides_profile_picture_url_field(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="profilepageuser", password="pass12345")
        self.client.login(username="profilepageuser", password="pass12345")

        response = self.client.get("/dashboard/profile/")

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Profile Picture URL")
        self.assertNotContains(response, 'id="profilePictureUrl"', html=False)

    def test_profile_data_get_returns_user_profile_payload(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(
            username="profileadmin",
            email="profile@example.com",
            first_name="Priya",
            last_name="Sharma",
            password="pass12345",
        )
        UserProfile.objects.create(
            user=user,
            first_name="Priya",
            last_name="Sharma",
            profile_picture_url="https://example.com/avatar.jpg",
            subscription_plan="Pro",
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
        )
        self.client.login(username="profileadmin", password="pass12345")

        response = self.client.get("/dashboard/profile-data/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["email"], "profile@example.com")
        self.assertEqual(body["first_name"], "Priya")
        self.assertEqual(body["last_name"], "Sharma")
        self.assertEqual(body["profile_picture_url"], "https://example.com/avatar.jpg")
        self.assertEqual(body["subscription_plan"], "Pro")
        self.assertEqual(body["subscription_status"], "active")

    def test_profile_data_post_updates_only_first_and_last_name(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(
            username="profileeditor",
            email="locked@example.com",
            first_name="Old",
            last_name="Name",
            password="pass12345",
        )
        UserProfile.objects.create(user=user)
        self.client.login(username="profileeditor", password="pass12345")

        response = self.client.post(
            "/dashboard/profile-data/",
            data=json.dumps(
                {
                    "first_name": "New",
                    "last_name": "Person",
                    "email": "hacker@example.com",
                    "profile_picture_url": "https://example.com/new-avatar.jpg",
                    "subscription_plan": "Growth",
                    "subscription_status": "expired",
                    "subscription_expires_on": "2026-12-31",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        profile = user.profile
        self.assertEqual(user.email, "locked@example.com")
        self.assertEqual(user.first_name, "New")
        self.assertEqual(user.last_name, "Person")
        self.assertEqual(profile.profile_picture_url, "")
        self.assertEqual(profile.subscription_plan, "Trial")
        self.assertEqual(profile.subscription_status, "active")

    def test_profile_data_post_ignores_non_name_fields_in_payload(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(
            username="profileinvalid",
            email="invalid@example.com",
            first_name="Old",
            last_name="Name",
            password="pass12345",
        )
        UserProfile.objects.create(
            user=user,
            first_name="Old",
            last_name="Name",
            profile_picture_url="https://example.com/old-avatar.jpg",
            subscription_plan="Pro",
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() + timedelta(days=10),
        )
        self.client.login(username="profileinvalid", password="pass12345")

        response = self.client.post(
            "/dashboard/profile-data/",
            data=json.dumps(
                {
                    "first_name": "Test",
                    "last_name": "User",
                    "profile_picture_url": "https://example.com/new-avatar.jpg",
                    "subscription_plan": "Trial",
                    "subscription_status": "paused",
                    "subscription_expires_on": "2026-12-31",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        profile = user.profile
        self.assertEqual(user.first_name, "Test")
        self.assertEqual(user.last_name, "User")
        self.assertEqual(profile.profile_picture_url, "https://example.com/old-avatar.jpg")
        self.assertEqual(profile.subscription_plan, "Pro")
        self.assertEqual(profile.subscription_status, UserProfile.SUBSCRIPTION_STATUS_ACTIVE)

    def test_profile_data_post_rejects_overlong_names(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="profiletoolong", password="pass12345")
        self.client.login(username="profiletoolong", password="pass12345")

        response = self.client.post(
            "/dashboard/profile-data/",
            data=json.dumps({"first_name": "a" * 151, "last_name": "b" * 151}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Validation failed.")
        self.assertIn("First name should be 150 characters or less.", response.json()["details"])
        self.assertIn("Last name should be 150 characters or less.", response.json()["details"])

    def test_subscription_page_requires_login(self):
        response = self.client.get("/dashboard/subscription/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_subscription_create_order_returns_error_when_razorpay_missing(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="subs1", password="pass12345")
        self.client.login(username="subs1", password="pass12345")

        with self.settings(RAZORPAY_KEY_ID="", RAZORPAY_KEY_SECRET=""):
            response = self.client.post(
                "/dashboard/subscription/create-order/",
                data=json.dumps({"plan": "monthly"}),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Razorpay is not configured", response.json()["error"])

    @patch("dashboard.views.requests.post")
    def test_subscription_create_order_success(self, mock_post):
        user_model = get_user_model()
        user_model.objects.create_user(
            username="subs2",
            email="subs2@example.com",
            first_name="Sub",
            last_name="User",
            password="pass12345",
        )
        self.client.login(username="subs2", password="pass12345")

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"id": "order_test_123", "amount": 600000, "currency": "INR"}

        mock_post.return_value = _Resp()

        with self.settings(RAZORPAY_KEY_ID="rzp_test_abc", RAZORPAY_KEY_SECRET="secret_xyz", RAZORPAY_CURRENCY="INR"):
            response = self.client.post(
                "/dashboard/subscription/create-order/",
                data=json.dumps({"plan": "monthly"}),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["order_id"], "order_test_123")
        self.assertEqual(body["plan"], "monthly")
        self.assertEqual(body["razorpay_key_id"], "rzp_test_abc")
        self.assertEqual(cache.get("subscription_order:order_test_123")["billing_cycle"], "monthly")

    @patch("dashboard.views._razorpay_capture_verified", return_value=(True, None))
    def test_subscription_verify_payment_success(self, _capture):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="subs3", password="pass12345")
        self.client.login(username="subs3", password="pass12345")

        order_id = "order_test_999"
        payment_id = "pay_test_888"
        secret = "secret_xyz"
        signature = hmac.new(secret.encode("utf-8"), f"{order_id}|{payment_id}".encode("utf-8"), hashlib.sha256).hexdigest()
        cache.set(
            f"subscription_order:{order_id}",
            {"user_id": user.id, "plan_key": "monthly", "billing_cycle": "monthly"},
            timeout=3600,
        )

        with self.settings(RAZORPAY_KEY_ID="rzp_test_abc", RAZORPAY_KEY_SECRET=secret):
            response = self.client.post(
                "/dashboard/subscription/verify-payment/",
                data=json.dumps(
                    {
                        "razorpay_order_id": order_id,
                        "razorpay_payment_id": payment_id,
                        "razorpay_signature": signature,
                    }
                ),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        user.refresh_from_db()
        self.assertEqual(user.profile.subscription_plan, "Monthly")
        self.assertEqual(user.profile.subscription_status, "active")

    def test_subscription_verify_payment_rejects_bad_signature(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="subs4", password="pass12345")
        self.client.login(username="subs4", password="pass12345")

        with self.settings(RAZORPAY_KEY_ID="rzp_test_abc", RAZORPAY_KEY_SECRET="secret_xyz"):
            response = self.client.post(
                "/dashboard/subscription/verify-payment/",
                data=json.dumps(
                    {
                        "razorpay_order_id": "order_test",
                        "razorpay_payment_id": "pay_test",
                        "razorpay_signature": "invalid_signature",
                    }
                ),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("verification failed", response.json()["error"].lower())

    @patch("dashboard.views._razorpay_capture_verified", return_value=(True, None))
    def test_subscription_verify_payment_can_activate_yearly_plan(self, _capture):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="subs5", password="pass12345")
        self.client.login(username="subs5", password="pass12345")

        order_id = "order_test_yearly"
        payment_id = "pay_test_yearly"
        secret = "secret_xyz"
        signature = hmac.new(secret.encode("utf-8"), f"{order_id}|{payment_id}".encode("utf-8"), hashlib.sha256).hexdigest()
        cache.set(
            f"subscription_order:{order_id}",
            {"user_id": user.id, "plan_key": "yearly", "billing_cycle": "yearly"},
            timeout=3600,
        )

        with self.settings(RAZORPAY_KEY_ID="rzp_test_abc", RAZORPAY_KEY_SECRET=secret):
            response = self.client.post(
                "/dashboard/subscription/verify-payment/",
                data=json.dumps(
                    {
                        "razorpay_order_id": order_id,
                        "razorpay_payment_id": payment_id,
                        "razorpay_signature": signature,
                    }
                ),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.profile.subscription_plan, "Yearly")

    def test_expired_user_is_redirected_to_subscription_page(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="expired1", password="pass12345")
        profile = UserProfile.objects.create(
            user=user,
            subscription_plan="Trial",
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.client.login(username="expired1", password="pass12345")

        response = self.client.get("/dashboard/accounts/")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/dashboard/subscription/", response.url)
        profile.refresh_from_db()
        self.assertEqual(profile.subscription_status, UserProfile.SUBSCRIPTION_STATUS_EXPIRED)

    def test_expired_user_api_request_returns_payment_required(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="expired2", password="pass12345")
        UserProfile.objects.create(
            user=user,
            subscription_plan="Trial",
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.client.login(username="expired2", password="pass12345")

        response = self.client.get("/api/accounts/")

        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.json()["code"], "subscription_expired")

    def test_expired_user_can_open_subscription_page(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="expired3", password="pass12345")
        UserProfile.objects.create(
            user=user,
            subscription_plan="Monthly",
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.client.login(username="expired3", password="pass12345")

        response = self.client.get("/dashboard/subscription/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your app access has expired")

    @override_settings(PLAN_MONTHLY_PRICE_LABEL="INR 999 / month", PLAN_YEARLY_PRICE_LABEL="INR 9,999 / year")
    def test_subscription_page_shows_live_plan_prices(self):
        # Prices edited in the owner panel must be the ones shown next to the Pay buttons.
        user = get_user_model().objects.create_user(username="pricecheck", password="pass12345")
        UserProfile.objects.create(
            user=user, subscription_plan="Monthly", subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.client.login(username="pricecheck", password="pass12345")
        response = self.client.get("/dashboard/subscription/")
        self.assertContains(response, "INR 999")
        self.assertContains(response, "INR 9,999")
        self.assertNotContains(response, "INR 6,000")

    def test_profile_payload_normalizes_legacy_starter_plan_to_trial(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="legacyplan", password="pass12345")
        UserProfile.objects.create(
            user=user,
            subscription_plan="Starter",
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() + timedelta(days=1),
        )
        self.client.login(username="legacyplan", password="pass12345")

        response = self.client.get("/dashboard/profile-data/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["subscription_plan"], "Trial")

    def test_meta_app_config_forbids_staff_who_is_not_superuser(self):
        user_model = get_user_model()
        user_model.objects.create_user(username="metastaff", password="pass12345", is_staff=True)
        self.client.login(username="metastaff", password="pass12345")

        with self.settings(DEBUG=True):
            response = self.client.get("/dashboard/meta-app-config/")

        self.assertEqual(response.status_code, 403)

    def test_meta_app_config_rejects_foreign_host_and_control_chars(self):
        from dashboard.views import _validate_meta_config

        with self.settings(PUBLIC_BASE_URL="https://app.example.com"):
            self.assertTrue(_validate_meta_config("id", "sec", "https://evil.example.net/auth/meta/callback"))
            self.assertTrue(_validate_meta_config("id\tx", "sec", "https://app.example.com/auth/meta/callback"))
            self.assertTrue(_validate_meta_config("id", "se\u2028c", "https://app.example.com/auth/meta/callback"))
            self.assertEqual(_validate_meta_config("id", "s e c", "https://app.example.com/auth/meta/callback"), [])

    @patch("dashboard.views.MetaClient.debug_token")
    def test_token_health_hides_raw_meta_error(self, mock_debug_token):
        user = get_user_model().objects.create_user(username="leaky", password="pass12345")
        ConnectedAccount.objects.create(
            user=user, platform="facebook", page_id="p-leak", page_name="Leak", access_token="tok-leak", is_active=True
        )
        mock_debug_token.side_effect = MetaAPIError("connect failed https://graph/x?client_secret=SUPERSECRET")
        self.client.login(username="leaky", password="pass12345")

        response = self.client.get("/dashboard/token-health-status/")

        self.assertNotIn("SUPERSECRET", response.content.decode())

    def test_staff_user_with_expired_plan_is_not_paywalled(self):
        user = get_user_model().objects.create_user(username="expiredstaff", password="pass12345", is_staff=True)
        UserProfile.objects.create(
            user=user,
            subscription_plan="Trial",
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
            subscription_expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.client.login(username="expiredstaff", password="pass12345")

        response = self.client.get("/dashboard/accounts/")

        self.assertEqual(response.status_code, 200)

    def test_profile_save_clears_middleware_subscription_cache(self):
        user = get_user_model().objects.create_user(username="cachebust", password="pass12345")
        profile, _ = UserProfile.objects.get_or_create(user=user)
        cache.set(f"sub_profile:{user.pk}", "stale", 300)

        profile.save()

        self.assertIsNone(cache.get(f"sub_profile:{user.pk}"))


WEBHOOK_SECRET = "whsec_test"


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, RAZORPAY_CURRENCY="INR")
class RazorpayWebhookTests(TestCase):
    url = "/dashboard/razorpay/webhook/"

    def setUp(self):
        cache.clear()
        from dashboard.models import SubscriptionOrder

        self.user = get_user_model().objects.create_user(username="hookuser", password="pass12345")
        self.order = SubscriptionOrder.objects.create(
            user=self.user, order_id="order_hook_1", plan_key="monthly", billing_cycle="monthly",
            amount_paise=600000, currency="INR",
        )

    def _post(self, body: dict, secret: str = WEBHOOK_SECRET):
        raw = json.dumps(body).encode("utf-8")
        sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        return Client().post(self.url, data=raw, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=sig)

    def _captured(self, amount=600000, currency="INR", payment_id="pay_hook_1"):
        return {
            "event": "payment.captured",
            "payload": {"payment": {"entity": {
                "id": payment_id, "order_id": "order_hook_1", "amount": amount, "currency": currency, "status": "captured",
            }}},
        }

    def test_valid_captured_event_activates_once_and_replay_is_idempotent(self):
        response = self._post(self._captured())
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertIsNotNone(self.order.consumed_at)
        self.assertEqual(self.order.razorpay_payment_id, "pay_hook_1")
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual(profile.subscription_plan, "Monthly")
        first_expiry = profile.subscription_expires_on

        replay = self._post(self._captured())
        self.assertEqual(replay.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.subscription_expires_on, first_expiry)

    def test_bad_signature_is_rejected(self):
        response = self._post(self._captured(), secret="wrong")
        self.assertEqual(response.status_code, 400)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.consumed_at)

    def test_disabled_without_secret(self):
        with self.settings(RAZORPAY_WEBHOOK_SECRET=""):
            response = self._post(self._captured())
        self.assertEqual(response.status_code, 404)

    def test_amount_mismatch_does_not_activate(self):
        response = self._post(self._captured(amount=100))
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.consumed_at)

    def test_order_paid_event_activates(self):
        body = {
            "event": "order.paid",
            "payload": {
                "payment": {"entity": {"id": "pay_hook_2", "order_id": "order_hook_1", "amount": 600000, "currency": "INR"}},
                "order": {"entity": {"id": "order_hook_1", "amount_paid": 600000, "currency": "INR"}},
            },
        }
        self.assertEqual(self._post(body).status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.razorpay_payment_id, "pay_hook_2")

    def test_verify_after_webhook_reports_already_processed(self):
        self._post(self._captured())
        client = Client()
        client.login(username="hookuser", password="pass12345")
        secret = "secret_xyz"
        sig = hmac.new(secret.encode(), b"order_hook_1|pay_hook_1", hashlib.sha256).hexdigest()
        with self.settings(RAZORPAY_KEY_ID="rzp_test_abc", RAZORPAY_KEY_SECRET=secret):
            response = client.post(
                "/dashboard/subscription/verify-payment/",
                data=json.dumps({"razorpay_order_id": "order_hook_1", "razorpay_payment_id": "pay_hook_1", "razorpay_signature": sig}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["already_processed"])


class RazorpayErrorMessageTests(TestCase):
    @patch("dashboard.views.requests.post")
    def test_unreachable_razorpay_does_not_leak_exception(self, mock_post):
        import requests as _requests

        mock_post.side_effect = _requests.ConnectionError("https://api.razorpay.com secret_xyz")
        get_user_model().objects.create_user(username="leakpay", password="pass12345")
        self.client.login(username="leakpay", password="pass12345")
        with self.settings(RAZORPAY_KEY_ID="rzp_test_abc", RAZORPAY_KEY_SECRET="secret_xyz"):
            response = self.client.post(
                "/dashboard/subscription/create-order/",
                data=json.dumps({"plan": "monthly"}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("secret_xyz", response.json()["error"])

    @patch("dashboard.views.requests.post")
    def test_order_records_amount_and_currency_without_username_note(self, mock_post):
        from dashboard.models import SubscriptionOrder

        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"id": "order_amt_1", "amount": 600000, "currency": "INR"}
        get_user_model().objects.create_user(username="amtuser", password="pass12345")
        self.client.login(username="amtuser", password="pass12345")
        with self.settings(RAZORPAY_KEY_ID="rzp_test_abc", RAZORPAY_KEY_SECRET="secret_xyz", RAZORPAY_CURRENCY="INR"):
            self.client.post(
                "/dashboard/subscription/create-order/",
                data=json.dumps({"plan": "monthly"}),
                content_type="application/json",
            )
        order = SubscriptionOrder.objects.get(order_id="order_amt_1")
        self.assertEqual((order.amount_paise, order.currency), (600000, "INR"))
        self.assertNotIn("username", mock_post.call_args.kwargs["json"]["notes"])

    @patch("dashboard.views.requests.get")
    def test_verify_rejects_uncaptured_payment_when_capture_check_on(self, mock_get):
        from dashboard.models import SubscriptionOrder

        user = get_user_model().objects.create_user(username="authonly", password="pass12345")
        SubscriptionOrder.objects.create(user=user, order_id="order_auth_1", plan_key="monthly", billing_cycle="monthly")
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            "order_id": "order_auth_1", "status": "authorized", "amount": 600000, "currency": "INR",
        }
        self.client.login(username="authonly", password="pass12345")
        secret = "secret_xyz"
        sig = hmac.new(secret.encode(), b"order_auth_1|pay_auth_1", hashlib.sha256).hexdigest()
        with self.settings(RAZORPAY_KEY_ID="rzp_test_abc", RAZORPAY_KEY_SECRET=secret, RAZORPAY_VERIFY_CAPTURE=True):
            response = self.client.post(
                "/dashboard/subscription/verify-payment/",
                data=json.dumps({"razorpay_order_id": "order_auth_1", "razorpay_payment_id": "pay_auth_1", "razorpay_signature": sig}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(SubscriptionOrder.objects.get(order_id="order_auth_1").consumed_at)


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, RAZORPAY_CURRENCY="INR")
class RazorpayRefundWebhookTests(TestCase):
    url = "/dashboard/razorpay/webhook/"
    _post = RazorpayWebhookTests._post

    def setUp(self):
        cache.clear()
        from dashboard.models import SubscriptionOrder

        self.user = get_user_model().objects.create_user(username="refunduser", password="pass12345")
        self.order = SubscriptionOrder.objects.create(
            user=self.user, order_id="order_ref_1", plan_key="monthly", billing_cycle="monthly",
            amount_paise=600000, currency="INR", razorpay_payment_id="pay_ref_1",
            status=SubscriptionOrder.STATUS_VERIFIED, consumed_at=timezone.now(),
        )
        self.profile, _ = UserProfile.objects.get_or_create(user=self.user)
        self.profile.subscription_plan = "Monthly"
        # Bought five days ago, so pulling back one month lands before today.
        self.profile.subscription_expires_on = UserProfile._add_months(timezone.localdate() - timedelta(days=5), 1)
        self.profile.save()

    def _refund(self, refunded, refund_amount):
        return {
            "event": "refund.processed",
            "payload": {
                "refund": {"entity": {"id": "rfnd_1", "payment_id": "pay_ref_1", "amount": refund_amount}},
                "payment": {"entity": {
                    "id": "pay_ref_1", "order_id": "order_ref_1", "amount": 600000, "amount_refunded": refunded,
                }},
            },
        }

    def test_full_refund_revokes_access_and_replay_is_idempotent(self):
        self.assertEqual(self._post(self._refund(600000, 600000)).status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.subscription_expires_on, timezone.localdate() - timedelta(days=1))
        self.assertEqual(self.profile.subscription_status, UserProfile.SUBSCRIPTION_STATUS_EXPIRED)
        self.order.refresh_from_db()
        self.assertIsNotNone(self.order.refunded_at)

        # Pay again on top, then replay the same refund event: nothing more is pulled back.
        self.profile.subscription_expires_on = timezone.localdate() + timedelta(days=20)
        self.profile.save()
        self.assertEqual(self._post(self._refund(600000, 600000)).status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.subscription_expires_on, timezone.localdate() + timedelta(days=20))

    def test_partial_refund_does_not_revoke(self):
        expiry = self.profile.subscription_expires_on
        self.assertEqual(self._post(self._refund(100000, 100000)).status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.subscription_expires_on, expiry)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.refunded_at)

    def test_lost_dispute_only_pulls_back_one_term(self):
        self.profile.subscription_expires_on = timezone.localdate() + timedelta(days=90)
        self.profile.save()
        body = {
            "event": "payment.dispute.lost",
            "payload": {
                "payment": {"entity": {"id": "pay_ref_1", "order_id": "order_ref_1", "amount": 600000}},
                "dispute": {"entity": {"id": "disp_1", "payment_id": "pay_ref_1"}},
            },
        }
        self.assertEqual(self._post(body).status_code, 200)
        self.profile.refresh_from_db()
        today = timezone.localdate()
        unused = (UserProfile._add_months(today, 1) - today).days
        self.assertEqual(self.profile.subscription_expires_on, today + timedelta(days=90 - unused))
        self.assertEqual(self.profile.subscription_status, UserProfile.SUBSCRIPTION_STATUS_ACTIVE)

    def test_refund_of_used_up_old_order_keeps_newer_purchase(self):
        # Order bought two months ago (its term is over); user has since paid again.
        self.order.consumed_at = timezone.now() - timedelta(days=65)
        self.order.save()
        newer_expiry = timezone.localdate() + timedelta(days=25)
        self.profile.subscription_expires_on = newer_expiry
        self.profile.save()
        self.assertEqual(self._post(self._refund(600000, 600000)).status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.subscription_expires_on, newer_expiry)
        self.order.refresh_from_db()
        self.assertIsNotNone(self.order.refunded_at)


@override_settings(CONTROL_OWNER_EMAILS=["owner@example.com"])
class FullAccessPlanDisplayTests(TestCase):
    def setUp(self):
        cache.clear()
        self.today = timezone.localdate()

    def _expired_user(self, email):
        user = get_user_model().objects.create_user(username=email, email=email, password="pass12345")
        UserProfile.objects.create(
            user=user,
            subscription_plan="Trial",
            subscription_status=UserProfile.SUBSCRIPTION_STATUS_EXPIRED,
            subscription_expires_on=self.today - timedelta(days=30),
        )
        self.client.force_login(user)
        return user

    def test_owner_profile_data_shows_lifetime_and_keeps_stored_values(self):
        user = self._expired_user("owner@example.com")
        body = self.client.get("/dashboard/profile-data/").json()
        self.assertEqual(body["subscription_plan"], "Lifetime (owner)")
        self.assertEqual(body["subscription_status"], "active")
        self.assertIsNone(body["subscription_expires_on"])
        self.assertEqual(body["subscription_expires_label"], "Lifetime")
        self.assertTrue(body["full_access"])
        profile = UserProfile.objects.get(user=user)
        self.assertEqual(profile.subscription_plan, "Trial")
        self.assertEqual(profile.subscription_expires_on, self.today - timedelta(days=30))

    def test_granted_user_profile_data_shows_complimentary_until_grant_end(self):
        from control.models import AccessGrant

        end = self.today + timedelta(days=5)
        AccessGrant.objects.create(email="vip@example.com", expires_on=end)
        self._expired_user("vip@example.com")
        body = self.client.get("/dashboard/profile-data/").json()
        self.assertEqual(body["subscription_plan"], "Complimentary")
        self.assertEqual(body["subscription_status"], "active")
        self.assertEqual(body["subscription_expires_on"], end.isoformat())
        self.assertEqual(body["days_left"], 5)

    def test_subscription_hero_copy_for_full_access_and_regular_users(self):
        self._expired_user("owner@example.com")
        page = self.client.get("/dashboard/subscription/")
        self.assertContains(page, "You have full access")
        self.assertNotContains(page, "Choose the right plan")

        self._expired_user("regular@example.com")
        page = self.client.get("/dashboard/subscription/")
        self.assertContains(page, "Choose the right plan")
        self.assertNotContains(page, "You have full access")
