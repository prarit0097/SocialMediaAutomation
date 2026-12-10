from datetime import timedelta
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.utils import OperationalError
from django.test import Client, TestCase
from django.utils import timezone
from unittest.mock import patch
from uuid import uuid4

from analytics.models import InsightSnapshot
from publishing.models import ScheduledPost
from integrations.models import ConnectedAccount, MetaUserToken
from core.exceptions import MetaAPIError


class IntegrationsViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="admin", password="pass12345")
        self.client.login(username="admin", password="pass12345")

    def test_meta_callback_returns_json_when_oauth_error_present(self):
        response = self.client.get(
            "/auth/meta/callback",
            {"error": "access_denied", "error_description": "User denied permission"},
        )
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(body["error"], "Meta OAuth failed")
        self.assertIn("User denied permission", body["details"])

    def test_accounts_sync_status_default_payload(self):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="1",
            page_name="Page 1",
            access_token="token",
        )
        response = self.client.get("/api/accounts/sync-status/")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["meta_pages_synced"], 1)
        self.assertEqual(payload["facebook_connected_total"], 1)
        self.assertIsNotNone(payload["synced_at"])

    def test_accounts_sync_status_reads_cached_sync(self):
        cache.set(
            f"meta_last_sync:{self.user.id}",
            {
                "meta_pages_synced": 41,
                "facebook_connected_total": 10,
                "instagram_connected_total": 2,
                "token_target_ids_count": 41,
                "warning": "Meta returned fewer pages than token target_ids.",
                "synced_at": "2026-03-11T04:00:00+00:00",
            },
            timeout=60,
        )
        response = self.client.get("/api/accounts/sync-status/")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["meta_pages_synced"], 41)
        self.assertEqual(payload["facebook_connected_total"], 10)
        self.assertEqual(payload["token_target_ids_count"], 41)

    def test_list_accounts_includes_latest_post_time_from_snapshot(self):
        account = ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="1",
            page_name="Page 1",
            access_token="token",
        )
        newer = (timezone.now() - timedelta(hours=2)).isoformat()
        older = (timezone.now() - timedelta(hours=6)).isoformat()
        InsightSnapshot.objects.create(
            account=account,
            platform="facebook",
            payload={
                "published_posts": [
                    {"published_at": older},
                    {"published_at": newer},
                ]
            },
        )

        response = self.client.get("/api/accounts/")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        row = next(item for item in payload if item["id"] == account.id)
        self.assertEqual(row["last_post_at"], newer)
        self.assertFalse(row["last_post_is_stale"])

    @patch("integrations.views.get_recent_sync_time")
    def test_list_accounts_resolves_sync_time_once_for_many_accounts(self, mock_sync_time):
        # Regression: recent_sync_time is account-independent and must be resolved once,
        # not once per account (the N+1 that made the accounts page slow).
        mock_sync_time.return_value = timezone.now()
        for i in range(5):
            ConnectedAccount.objects.create(
                user=self.user, platform="facebook", page_id=str(100 + i),
                page_name=f"Page {i}", access_token="token",
            )
        response = self.client.get("/api/accounts/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 5)
        self.assertEqual(mock_sync_time.call_count, 1)  # one lookup, not one per account

    def test_list_accounts_uses_latest_snapshot_for_higher_account_ids(self):
        older_account = ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="1",
            page_name="Older Account",
            access_token="token",
        )
        target_account = ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="2",
            page_name="Target Account",
            access_token="token",
        )
        target_latest = (timezone.now() - timedelta(hours=1)).isoformat()

        for day_offset in range(10):
            InsightSnapshot.objects.create(
                account=older_account,
                platform="facebook",
                payload={
                    "published_posts": [
                        {"published_at": (timezone.now() - timedelta(days=day_offset + 2)).isoformat()},
                    ]
                },
            )

        InsightSnapshot.objects.create(
            account=target_account,
            platform="facebook",
            payload={
                "published_posts": [
                    {"published_at": target_latest},
                ]
            },
        )

        response = self.client.get("/api/accounts/")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        row = next(item for item in payload if item["id"] == target_account.id)
        self.assertEqual(row["last_post_at"], target_latest)
        self.assertFalse(row["last_post_is_stale"])

    def test_list_accounts_falls_back_to_latest_published_scheduled_post(self):
        account = ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="1",
            page_name="Page 1",
            access_token="token",
        )
        post = ScheduledPost.objects.create(
            account=account,
            platform="facebook",
            message="hello",
            scheduled_for=timezone.now() - timedelta(hours=30),
            media_url="https://example.com/test.jpg",
            status="published",
            published_at=timezone.now() - timedelta(hours=30),
        )

        response = self.client.get("/api/accounts/")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        row = next(item for item in payload if item["id"] == account.id)
        self.assertEqual(row["last_post_at"], post.published_at.isoformat())
        self.assertTrue(row["last_post_is_stale"])

    def test_list_accounts_staleness_is_token_expiry_based_not_sync_recency(self):
        # Business-Manager case: a page not returned by /me/accounts in the latest reconnect
        # (old updated_at) but with a valid token must NOT be flagged stale (it's connected
        # via catalog discovery) — the old reconnect-recency rule false-flagged these.
        bm = ConnectedAccount.objects.create(
            user=self.user, platform="facebook", page_id="1", page_name="BM Page", access_token="token",
        )
        ConnectedAccount.objects.filter(id=bm.id).update(updated_at=timezone.now() - timedelta(hours=2))
        # A genuinely expired stored token -> stale.
        expired = ConnectedAccount.objects.create(
            user=self.user, platform="facebook", page_id="2", page_name="Expired Page",
            access_token="token", token_expires_at=timezone.now() - timedelta(days=1),
        )
        cache.set(f"meta_last_sync:{self.user.id}", {"synced_at": timezone.now().isoformat()}, timeout=600)

        payload = self.client.get("/api/accounts/").json()
        bm_row = next(item for item in payload if item["id"] == bm.id)
        self.assertFalse(bm_row["is_sync_stale"])
        self.assertEqual(bm_row["sync_state"], "current")
        exp_row = next(item for item in payload if item["id"] == expired.id)
        self.assertTrue(exp_row["is_sync_stale"])
        self.assertEqual(exp_row["sync_state"], "token_expired")

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_meta_pages_catalog_includes_catalog_only_rows(self, mock_debug_token, mock_get):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="10",
            page_name="Connected Page",
            access_token="token",
        )
        cache.set(f"meta_user_access_token:{self.user.id}", "user-token", timeout=600)
        mock_debug_token.return_value = {
            "data": {
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["10", "20"]},
                ]
            }
        }
        mock_get.return_value = {"id": "20", "name": "Catalog Page"}

        response = self.client.get("/api/accounts/meta-pages/")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["connected_pages"], 1)
        self.assertEqual(payload["total_pages"], 2)
        statuses = {row["page_id"]: row["status"] for row in payload["rows"]}
        self.assertEqual(statuses["10"], "connected")
        self.assertEqual(statuses["20"], "catalog-only")
        connectability = {row["page_id"]: row.get("connectability") for row in payload["rows"]}
        self.assertEqual(connectability["10"], "connected")
        self.assertEqual(connectability["20"], "not_connectable")
        reasons = {row["page_id"]: row.get("reason", "") for row in payload["rows"]}
        self.assertIn("token", reasons["10"].lower())
        self.assertTrue(len(reasons["20"]) > 0)

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_meta_pages_catalog_auto_syncs_connectable_facebook_page(self, mock_debug_token, mock_get):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="10",
            page_name="Connected Page",
            access_token="token",
        )
        cache.set(f"meta_user_access_token:{self.user.id}", "user-token", timeout=600)
        mock_debug_token.return_value = {
            "data": {
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["10", "58"]},
                ]
            }
        }
        mock_get.return_value = {
            "id": "58",
            "name": "Riya Arora",
            "access_token": "page-token-58",
            "picture": {"data": {"url": "https://example.com/pic.jpg"}},
        }

        response = self.client.get("/api/accounts/meta-pages/?refresh=1")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        by_id = {row["page_id"]: row for row in payload["rows"]}
        self.assertEqual(by_id["58"]["status"], "connected")
        self.assertEqual(by_id["58"]["connectability"], "connected")
        self.assertIn("synced", by_id["58"]["reason"].lower())

        synced = ConnectedAccount.objects.get(platform="facebook", page_id="58")
        self.assertEqual(synced.page_name, "Riya Arora")

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_meta_pages_catalog_auto_syncs_connectable_instagram_profile(self, mock_debug_token, mock_get):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="10",
            page_name="BodyByte",
            access_token="token",
            ig_user_id="17841479977081188",
        )
        cache.set(f"meta_user_access_token:{self.user.id}", "user-token", timeout=600)
        mock_debug_token.return_value = {
            "data": {
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["10", "17841479977081188"]},
                ]
            }
        }
        mock_get.return_value = {
            "id": "17841479977081188",
            "username": "bodybyte",
            "profile_picture_url": "https://example.com/ig.jpg",
        }

        response = self.client.get("/api/accounts/meta-pages/?refresh=1")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        by_id = {row["page_id"]: row for row in payload["rows"]}
        self.assertEqual(by_id["17841479977081188"]["status"], "connected")
        self.assertEqual(by_id["17841479977081188"]["connectability"], "connected")

        synced = ConnectedAccount.objects.get(platform="instagram", page_id="17841479977081188")
        self.assertEqual(synced.page_name, "bodybyte (IG)")
        self.assertEqual(synced.access_token, "token")

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_meta_pages_catalog_handles_sqlite_lock_gracefully(self, mock_debug_token, mock_get):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="10",
            page_name="Connected Page",
            access_token="token",
        )
        cache.set(f"meta_user_access_token:{self.user.id}", "user-token", timeout=600)
        mock_debug_token.return_value = {
            "data": {
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["10", "58"]},
                ]
            }
        }
        mock_get.return_value = {
            "id": "58",
            "name": "Riya Arora",
            "access_token": "page-token-58",
            "picture": {"data": {"url": "https://example.com/pic.jpg"}},
        }

        with patch.object(ConnectedAccount.objects, "update_or_create", side_effect=OperationalError("database is locked")):
            response = self.client.get("/api/accounts/meta-pages/?refresh=1")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        by_id = {row["page_id"]: row for row in payload["rows"]}
        self.assertEqual(by_id["58"]["status"], "catalog-only")
        self.assertEqual(by_id["58"]["connectability"], "connectable")
        self.assertIn("database is busy", by_id["58"]["reason"])

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_meta_pages_catalog_does_not_use_global_user_token_fallback(self, mock_debug_token, mock_get):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="10",
            page_name="Connected Page",
            access_token="token",
        )
        cache.set("meta_user_access_token:global", "global-user-token", timeout=600)

        mock_debug_token.return_value = {
            "data": {
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["10", "58"]},
                ]
            }
        }
        mock_get.return_value = {
            "id": "58",
            "name": "Global Token Page",
            "access_token": "page-token-58",
        }

        response = self.client.get("/api/accounts/meta-pages/?refresh=1")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        by_id = {row["page_id"]: row for row in payload["rows"]}
        self.assertEqual(by_id["58"]["status"], "catalog-only")
        self.assertEqual(by_id["58"]["connectability"], "connectable")
        self.assertIn("Connect Facebook + Instagram", by_id["58"]["reason"])
        self.assertFalse(any("global-user-token" in str(call) for call in mock_get.call_args_list))
        self.assertFalse(MetaUserToken.objects.filter(user=self.user).exists())

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_meta_pages_catalog_uses_session_user_token_fallback(self, mock_debug_token, mock_get):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="10",
            page_name="Connected Page",
            access_token="token",
        )
        session = self.client.session
        session["meta_user_access_token"] = "session-user-token"
        session.save()

        mock_debug_token.return_value = {
            "data": {
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["10", "58"]},
                ]
            }
        }
        mock_get.return_value = {
            "id": "58",
            "name": "Session Token Page",
            "access_token": "page-token-58",
        }

        response = self.client.get("/api/accounts/meta-pages/?refresh=1")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        by_id = {row["page_id"]: row for row in payload["rows"]}
        self.assertEqual(by_id["58"]["status"], "connected")
        self.assertEqual(by_id["58"]["connectability"], "connected")
        self.assertTrue(any("session-user-token" in str(call) for call in mock_get.call_args_list))
        self.assertTrue(MetaUserToken.objects.filter(user=self.user).exists())

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_meta_pages_catalog_uses_db_user_token_fallback(self, mock_debug_token, mock_get):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="10",
            page_name="Connected Page",
            access_token="token",
        )
        MetaUserToken.objects.create(user=self.user, access_token="db-user-token")

        mock_debug_token.return_value = {
            "data": {
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["10", "58"]},
                ]
            }
        }
        mock_get.return_value = {
            "id": "58",
            "name": "DB Token Page",
            "access_token": "page-token-58",
        }

        response = self.client.get("/api/accounts/meta-pages/?refresh=1")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        by_id = {row["page_id"]: row for row in payload["rows"]}
        self.assertEqual(by_id["58"]["status"], "connected")
        self.assertEqual(by_id["58"]["connectability"], "connected")
        self.assertTrue(any("db-user-token" in str(call) for call in mock_get.call_args_list))

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_old_catalog_lookup_cannot_reactivate_a_profile_after_reconnect(self, debug, get):
        ConnectedAccount.objects.create(
            user=self.user, platform="facebook", page_id="seed", page_name="Seed", access_token="seed-token",
        )
        revoked = ConnectedAccount.objects.create(
            user=self.user, platform="facebook", page_id="revoked", page_name="Revoked", access_token="old",
            is_active=False,
        )
        MetaUserToken.objects.create(user=self.user, access_token="old-user-token")
        debug.return_value = {
            "data": {"granular_scopes": [{"scope": "pages_show_list", "target_ids": ["revoked"]}]},
        }

        def finish_stale_lookup(path, params):
            MetaUserToken.objects.filter(user=self.user).update(access_token="new-user-token", generation=uuid4())
            return {"id": "revoked", "name": "Revoked", "access_token": "old-response"}

        get.side_effect = finish_stale_lookup
        response = self.client.get("/api/accounts/meta-pages/?refresh=1")

        self.assertEqual(response.status_code, 200)
        revoked.refresh_from_db()
        self.assertFalse(revoked.is_active)
        self.assertEqual(revoked.access_token, "old")

    @patch("integrations.views.MetaClient._get")
    @patch("integrations.views.MetaClient.debug_token")
    def test_meta_pages_catalog_shows_reconnect_hint_when_user_token_missing(self, mock_debug_token, mock_get):
        ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="10",
            page_name="Connected Page",
            access_token="token",
        )
        mock_debug_token.return_value = {
            "data": {
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["10", "58"]},
                ]
            }
        }
        mock_get.side_effect = MetaAPIError("lookup failed")

        response = self.client.get("/api/accounts/meta-pages/?refresh=1")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        by_id = {row["page_id"]: row for row in payload["rows"]}
        self.assertEqual(by_id["58"]["status"], "catalog-only")
        self.assertEqual(by_id["58"]["connectability"], "connectable")
        self.assertIn("Connect Facebook + Instagram", by_id["58"]["reason"])

    @patch("integrations.views.MetaClient.exchange_user_token_for_long_lived", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.debug_token")
    @patch("integrations.views.MetaClient.get_managed_pages")
    @patch("integrations.views.MetaClient.exchange_code_for_token")
    def test_meta_callback_deactivates_accounts_missing_from_latest_reconnect(
        self,
        mock_exchange,
        mock_pages,
        mock_debug_token,
        _exchange_long_lived,
    ):
        old_fb = ConnectedAccount.objects.create(
            user=self.user,
            platform="facebook",
            page_id="old-fb",
            page_name="Old FB",
            access_token="old-token",
        )
        old_ig = ConnectedAccount.objects.create(
            user=self.user,
            platform="instagram",
            page_id="old-ig",
            page_name="Old IG",
            ig_user_id="old-ig",
            access_token="old-token",
        )
        cache.set(f"meta_oauth_state:state123", {"user_id": self.user.id}, timeout=600)
        cache.set(f"meta_pages_catalog:{self.user.id}", {"total_pages": 99, "connected_pages": 0, "rows": []}, timeout=600)
        mock_exchange.return_value = {"access_token": "user-token"}
        mock_pages.return_value = [
            {
                "id": "new-fb",
                "name": "New FB",
                "access_token": "new-token",
                "instagram_business_account": {"id": "new-ig"},
            }
        ]
        mock_debug_token.return_value = {
            "data": {
                "is_valid": True,
                "scopes": ["pages_show_list", "pages_manage_posts", "instagram_basic", "instagram_content_publish"],
                "granular_scopes": [
                    {"scope": "pages_show_list", "target_ids": ["new-fb"]},
                    {"scope": "instagram_basic", "target_ids": ["new-ig"]},
                ],
            },
        }

        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "state123"})

        self.assertEqual(response.status_code, 302)
        old_fb.refresh_from_db()
        old_ig.refresh_from_db()
        self.assertFalse(old_fb.is_active)
        self.assertFalse(old_ig.is_active)
        self.assertTrue(ConnectedAccount.objects.filter(platform="facebook", page_id="new-fb").exists())
        self.assertTrue(ConnectedAccount.objects.filter(platform="instagram", page_id="new-ig").exists())
        self.assertTrue(bool(self.client.session.get("meta_user_access_token")))
        self.assertIsNone(cache.get(f"meta_pages_catalog:{self.user.id}"))
        self.assertTrue(MetaUserToken.objects.filter(user=self.user).exists())

    @patch("integrations.views.MetaClient.exchange_user_token_for_long_lived", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.exchange_code_for_token", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.get_managed_pages")
    @patch("integrations.views.MetaClient.debug_token", side_effect=MetaAPIError("Inventory temporarily unavailable"))
    def test_failed_inventory_preserves_business_manager_profiles(self, _debug, pages, _exchange, _long_lived):
        business_page = ConnectedAccount.objects.create(
            user=self.user, platform="facebook", page_id="business", page_name="Business", access_token="previous",
        )
        pages.return_value = [{"id": "direct", "name": "Direct", "access_token": "fresh"}]
        cache.set("meta_oauth_state:partial", {"user_id": self.user.id}, timeout=600)

        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "partial"})

        self.assertEqual(response.status_code, 302)
        business_page.refresh_from_db()
        self.assertTrue(business_page.is_active)
        self.assertEqual(business_page.access_token, "previous")
        self.assertTrue(self.client.get("/api/accounts/sync-status/").json()["warning"])

    @patch("integrations.views.MetaClient.exchange_code_for_token", side_effect=MetaAPIError("bad code"))
    def test_meta_callback_code_exchange_error_returns_reconnect_error(self, _exchange):
        cache.set("meta_oauth_state:bad", {"user_id": self.user.id}, timeout=600)
        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "bad"})
        self.assertEqual(response.status_code, 502)
        self.assertIn("Reconnect", response.json()["error"])

    @patch("integrations.views.MetaClient.exchange_user_token_for_long_lived", side_effect=MetaAPIError("down"))
    @patch("integrations.views.MetaClient.exchange_code_for_token", return_value={"access_token": "short-token"})
    def test_meta_callback_long_lived_failure_does_not_store_short_token(self, _exchange, _long_lived):
        cache.set("meta_oauth_state:short", {"user_id": self.user.id}, timeout=600)
        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "short"})
        self.assertEqual(response.status_code, 502)
        self.assertFalse(MetaUserToken.objects.filter(user=self.user).exists())

    @patch("integrations.views.cache.delete", return_value=False)
    @patch("integrations.views.MetaClient.exchange_code_for_token")
    def test_meta_callback_rejects_state_already_consumed(self, exchange, _delete):
        cache.set("meta_oauth_state:raced", {"user_id": self.user.id}, timeout=600)
        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "raced"})
        self.assertEqual(response.status_code, 400)
        exchange.assert_not_called()

    @patch("integrations.views.MetaClient.exchange_user_token_for_long_lived", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.exchange_code_for_token", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.get_managed_pages", return_value=[])
    @patch("integrations.views.MetaClient.debug_token", return_value={"data": {"is_valid": True, "scopes": []}})
    def test_confirmed_empty_grant_inventory_deactivates_only_the_reconnecting_owners_accounts(
        self, debug, _pages, _exchange, _long_lived,
    ):
        account = ConnectedAccount.objects.create(
            user=self.user, platform="facebook", page_id="shared", page_name="Mine", access_token="previous",
        )
        other = get_user_model().objects.create_user(username="other")
        other_account = ConnectedAccount.objects.create(
            user=other, platform="facebook", page_id="shared", page_name="Theirs", access_token="theirs",
        )
        cache.set("meta_oauth_state:empty", {"user_id": self.user.id}, timeout=600)

        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "empty"})

        self.assertEqual(response.status_code, 302)
        account.refresh_from_db()
        other_account.refresh_from_db()
        self.assertFalse(account.is_active)
        self.assertTrue(other_account.is_active)
        self.assertEqual(self.client.get("/api/accounts/sync-status/").json()["facebook_connected_total"], 0)
        debug.assert_called_once_with("user-token")

    @patch("integrations.views.MetaClient.exchange_user_token_for_long_lived", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.exchange_code_for_token", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.get_managed_pages", return_value=[
        {"id": "direct", "name": "Direct", "access_token": "page-token"},
    ])
    @patch("integrations.views.MetaClient.debug_token", return_value={
        "data": {
            "is_valid": True,
            "scopes": ["pages_show_list", "pages_read_engagement"],
            "granular_scopes": [{"scope": "pages_show_list", "target_ids": ["direct", "business"]}],
        },
    })
    def test_partial_page_listing_keeps_granted_business_page_and_surfaces_missing_publish_permission(
        self, _debug, _pages, _exchange, _long_lived,
    ):
        business_page = ConnectedAccount.objects.create(
            user=self.user, platform="facebook", page_id="business", page_name="Business", access_token="previous",
        )
        cache.set("meta_oauth_state:business", {"user_id": self.user.id}, timeout=600)

        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "business"})

        self.assertEqual(response.status_code, 302)
        business_page.refresh_from_db()
        self.assertTrue(business_page.is_active)
        self.assertIs(business_page.publishing_permission_granted, False)
        status = self.client.get("/api/accounts/sync-status/").json()
        self.assertIn("pages_manage_posts", status["missing_permissions"])
        self.assertEqual(status["resync_status"], "pending")

    @patch("integrations.views.MetaClient.exchange_user_token_for_long_lived", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.exchange_code_for_token", return_value={"access_token": "user-token"})
    @patch("integrations.views.MetaClient.get_managed_pages", return_value=[
        {"id": "retained", "name": "Retained", "access_token": "page-token", "instagram_business_account": {"id": "revoked-ig"}},
    ])
    @patch("integrations.views.MetaClient.debug_token", return_value={
        "data": {
            "is_valid": True,
            "scopes": ["pages_show_list", "instagram_basic", "instagram_content_publish"],
            "granular_scopes": [
                {"scope": "pages_show_list", "target_ids": ["retained"]},
                {"scope": "instagram_basic", "target_ids": []},
            ],
        },
    })
    def test_instagram_grant_revocation_keeps_the_linked_facebook_page(self, _debug, _pages, _exchange, _long_lived):
        instagram = ConnectedAccount.objects.create(
            user=self.user, platform="instagram", page_id="revoked-ig", page_name="Instagram", access_token="previous",
        )
        cache.set("meta_oauth_state:ig-revoked", {"user_id": self.user.id}, timeout=600)

        response = self.client.get("/auth/meta/callback", {"code": "abc", "state": "ig-revoked"})

        self.assertEqual(response.status_code, 302)
        instagram.refresh_from_db()
        self.assertFalse(instagram.is_active)
        self.assertTrue(ConnectedAccount.objects.filter(user=self.user, platform="facebook", is_active=True).exists())
