import json
from datetime import timedelta
from unittest.mock import patch
import requests

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import OperationalError
from django.http import JsonResponse
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from analytics.models import BulkInsightRefreshRun, InsightSnapshot
from analytics.ai_service import AIInsightsError
from analytics.services import _aggregate_recent_post_metric, build_comparison_rows, build_insight_response, build_post_stats_summary
from analytics.tasks import (
    DAILY_HEAVY_COLLECTION_MODE,
    _record_bulk_run_outcome,
    queue_daily_heavy_insight_refresh,
    refresh_account_insights_snapshot,
)
from analytics.views import _build_combined_response, _extract_error_message, _force_refresh_guard_payload
from core.constants import FACEBOOK, INSTAGRAM
from core.exceptions import MetaPermanentError, MetaTransientError
from core.services.meta_client import MetaClient
from integrations.models import ConnectedAccount
from publishing.models import BLOCKED, RETRY_WAIT, ScheduledPost


class AnalyticsApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="admin", password="pass12345")
        self.client.login(username="admin", password="pass12345")
        self.account = ConnectedAccount.objects.create(
            user=self.user,
            platform=FACEBOOK,
            page_id="111",
            page_name="Page",
            access_token="token",
        )

    @patch("analytics.services.MetaClient.fetch_facebook_published_posts_count")
    @patch("analytics.services.MetaClient.fetch_facebook_insights")
    def test_fetch_insights(self, mock_fetch, mock_posts_count):
        mock_fetch.return_value = [{"name": "page_impressions", "values": []}]
        mock_posts_count.return_value = 0
        response = self.client.get(f"/api/insights/{self.account.id}/?refresh=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["platform"], FACEBOOK)
        self.assertIn("insights", body)
        self.assertIn("summary", body)
        self.assertIn("published_posts", body)
        self.assertIn("posting_strategy_assist", body)
        self.assertIn("low_distribution_alerts", body)
        self.assertIn("early_engagement_monitor", body)

    @patch("analytics.tasks.fetch_and_store_insights", return_value={"snapshot_id": 2})
    @patch("analytics.views.fetch_and_store_insights")
    def test_manual_refresh_and_background_worker_share_account_lock(self, fetch, worker_fetch):
        def fetch_while_worker_attempts_refresh(*args, **kwargs):
            attempted = refresh_account_insights_snapshot.run(self.account.id, force=True)
            self.assertEqual(attempted["status"], "skipped_locked")
            return {"published_posts": []}

        fetch.side_effect = fetch_while_worker_attempts_refresh
        response = self.client.get(f"/api/insights/{self.account.id}/?refresh=1")
        self.assertEqual(response.status_code, 200)
        worker_fetch.assert_not_called()

    def test_instagram_refresh_guard_counts_due_retries_using_next_attempt_time(self):
        ig = ConnectedAccount.objects.create(
            user=self.user, platform=INSTAGRAM, page_id="ig", page_name="Instagram", access_token="token",
        )
        now = timezone.now()
        retry = ScheduledPost.objects.create(
            account=ig, platform=INSTAGRAM, media_url="https://example.test/photo.jpg", status=RETRY_WAIT,
            scheduled_for=now - timedelta(hours=1), next_attempt_at=now + timedelta(hours=1),
        )
        self.assertIsNone(_force_refresh_guard_payload(self.user))

        ScheduledPost.objects.filter(pk=retry.pk).update(next_attempt_at=now - timedelta(minutes=1))
        result = _force_refresh_guard_payload(self.user)
        self.assertIsNotNone(result)
        self.assertEqual(result["ig_due_soon"], 1)

    def test_overview_counts_waiting_delivery_legs(self):
        for status in (BLOCKED, RETRY_WAIT):
            ScheduledPost.objects.create(
                account=self.account, platform=FACEBOOK, status=status, scheduled_for=timezone.now(), message="queued",
            )

        response = self.client.get("/api/insights/overview/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["accounts"][0]["pending_count"], 2)

    def test_accounts_overview_returns_metrics(self):
        InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={"insights": [{"name": "followers_count", "values": [{"value": 1234}]}]},
        )
        response = self.client.get("/api/insights/overview/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 1)
        row = body["accounts"][0]
        self.assertEqual(row["account_id"], self.account.id)
        self.assertEqual(row["followers"], 1234)
        self.assertEqual(row["platform"], FACEBOOK)
        self.assertIn("health", row)
        self.assertIn("pending_count", row)

    def test_accounts_overview_scoped_and_change_and_robust(self):
        # Another user's account/snapshot must never appear (IDOR scoping).
        other = get_user_model().objects.create_user(username="other-ov", password="pass12345")
        other_account = ConnectedAccount.objects.create(
            user=other, platform=FACEBOOK, page_id="999", page_name="Other", access_token="t",
        )
        InsightSnapshot.objects.create(
            account=other_account, platform=FACEBOOK,
            payload={"insights": [{"name": "followers_count", "values": [{"value": 50}]}]},
        )

        # self.account: an 8-day-old prior (1000) + a latest (1200) whose insights list
        # also contains a non-dict element (must not 500 -> exercises the central guard).
        prior = InsightSnapshot.objects.create(
            account=self.account, platform=FACEBOOK,
            payload={"insights": [{"name": "followers_count", "values": [{"value": 1000}]}]},
        )
        InsightSnapshot.objects.filter(id=prior.id).update(fetched_at=timezone.now() - timedelta(days=8))
        InsightSnapshot.objects.create(
            account=self.account, platform=FACEBOOK,
            payload={"insights": ["junk", {"name": "followers_count", "values": [{"value": 1200}]}]},
        )

        response = self.client.get("/api/insights/overview/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 1)  # only the logged-in user's account
        row = body["accounts"][0]
        self.assertEqual(row["account_id"], self.account.id)
        self.assertEqual(row["followers"], 1200)
        self.assertEqual(row["follower_change_7d"], 200)

    def test_accounts_overview_metric_sources(self):
        # FB: engagement from page_post_engagements day-series; reach is Instagram-only
        # (None for FB) even if a legacy page_impressions_unique value is present.
        InsightSnapshot.objects.create(
            account=self.account, platform=FACEBOOK,
            payload={"insights": [
                {"name": "followers_count", "values": [{"value": 500}]},
                {"name": "page_post_engagements", "period": "day",
                 "values": [{"value": 2}, {"value": 1}, {"value": 0}, {"value": 0}, {"value": 0}, {"value": 0}, {"value": 0}]},
                {"name": "page_impressions_unique", "period": "day", "values": [{"value": 9}]},
            ]},
        )
        # IG: engagement must come from recent posts (NOT the all-time total_interactions),
        # reach from the day-series, last post from the real platform timestamp.
        ig = ConnectedAccount.objects.create(
            user=self.user, platform=INSTAGRAM, page_id="ig1", page_name="ig (IG)",
            ig_user_id="ig1", access_token="t",
        )
        recent = (timezone.now() - timedelta(days=2)).isoformat()
        old = (timezone.now() - timedelta(days=30)).isoformat()
        InsightSnapshot.objects.create(
            account=ig, platform=INSTAGRAM,
            payload={
                "insights": [
                    {"name": "followers_count", "values": [{"value": 800}]},
                    {"name": "reach", "period": "day",
                     "values": [{"value": 10}, {"value": 5}, {"value": 0}, {"value": 0}, {"value": 0}, {"value": 0}, {"value": 0}]},
                    {"name": "total_interactions", "period": "day", "total_value": {"value": 999999}},
                ],
                "published_posts": [
                    {"published_at": recent, "total_likes": 10, "total_comments": 5, "total_shares": 2, "total_saves": 1},
                    {"published_at": old, "total_likes": 100, "total_comments": 50},
                ],
            },
        )
        body = self.client.get("/api/insights/overview/").json()
        rows = {r["page_name"]: r for r in body["accounts"]}
        fb = rows["Page"]
        self.assertEqual(fb["engagement_7d"], 3)       # 2+1 from day-series
        self.assertIsNone(fb["reach_7d"])              # reach is Instagram-only (FB -> N/A)
        igr = rows["ig (IG)"]
        self.assertEqual(igr["reach_7d"], 15)          # 10+5
        self.assertEqual(igr["engagement_7d"], 18)     # recent post 10+5+2+1; old + 999999 ignored
        self.assertTrue(igr["last_post_at"].startswith(recent[:10]))  # real platform last post

    def test_accounts_overview_delta_guard_for_sparse_snapshots(self):
        # A prior snapshot far older than a week must not be reported as a "7D" change.
        old_prior = InsightSnapshot.objects.create(
            account=self.account, platform=FACEBOOK,
            payload={"insights": [{"name": "followers_count", "values": [{"value": 1000}]}]},
        )
        InsightSnapshot.objects.filter(id=old_prior.id).update(fetched_at=timezone.now() - timedelta(days=40))
        InsightSnapshot.objects.create(
            account=self.account, platform=FACEBOOK,
            payload={"insights": [{"name": "followers_count", "values": [{"value": 1500}]}]},
        )
        row = self.client.get("/api/insights/overview/").json()["accounts"][0]
        self.assertEqual(row["followers"], 1500)
        self.assertIsNone(row["follower_change_7d"])  # prior is 40d old -> not a 7D delta

    def test_accounts_overview_survives_malformed_post_timestamp(self):
        # A regex-valid but impossible date in untrusted Meta data must not 500 the page.
        ig = ConnectedAccount.objects.create(
            user=self.user, platform=INSTAGRAM, page_id="ig9", page_name="ig9 (IG)",
            ig_user_id="ig9", access_token="t",
        )
        InsightSnapshot.objects.create(
            account=ig, platform=INSTAGRAM,
            payload={
                "insights": [{"name": "followers_count", "values": [{"value": 10}]}],
                "published_posts": [{"published_at": "2026-02-30T10:00:00", "total_likes": 5}],
            },
        )
        resp = self.client.get("/api/insights/overview/")
        self.assertEqual(resp.status_code, 200)  # malformed date degrades, does not 500
        row = {r["page_name"]: r for r in resp.json()["accounts"]}["ig9 (IG)"]
        self.assertIsNone(row["last_post_at"])

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    @patch("analytics.views.fetch_and_store_insights")
    def test_fetch_insights_without_snapshot_returns_placeholder_and_queues_background_refresh(
        self,
        mock_fetch_and_store,
        mock_apply_async,
    ):
        response = self.client.get(f"/api/insights/{self.account.id}/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["pending_refresh"])
        self.assertIn("background", body["warning"].lower())
        self.assertEqual(body["insights"], [])
        self.assertEqual(body["published_posts"], [])
        mock_fetch_and_store.assert_not_called()
        mock_apply_async.assert_called_once_with(
            args=[self.account.id],
            kwargs={"force": False, "bulk_run_id": None},
            priority=2,
        )

    @patch("analytics.services.MetaClient.fetch_facebook_published_posts_count")
    @patch("analytics.services.MetaClient.fetch_facebook_insights")
    def test_scheduler_assist_endpoint_returns_profile_wise_strategy(self, mock_fetch, mock_posts_count):
        mock_fetch.return_value = [{"name": "page_impressions", "values": []}]
        mock_posts_count.return_value = 0

        InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={
                "insights": [],
                "published_posts": [
                    {
                        "id": "p1",
                        "message": "Short caption",
                        "published_at": (timezone.now() - timedelta(days=1)).isoformat(),
                        "total_views": 100,
                        "total_likes": 10,
                        "total_comments": 2,
                        "total_shares": 1,
                        "total_saves": 0,
                    },
                    {
                        "id": "p2",
                        "message": "Long caption " * 20,
                        "published_at": (timezone.now() - timedelta(days=2)).isoformat(),
                        "total_views": 40,
                        "total_likes": 3,
                        "total_comments": 0,
                        "total_shares": 0,
                        "total_saves": 0,
                    },
                ],
                "metadata": {},
            },
        )

        response = self.client.get(f"/api/insights/scheduler-assist/{self.account.id}/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["account_id"], self.account.id)
        self.assertIn("platforms", body)
        self.assertIn("facebook", body["platforms"])
        self.assertIn("best_time_slots", body["platforms"]["facebook"])

    @patch("analytics.services.MetaClient.fetch_facebook_published_posts_count")
    @patch("analytics.services.MetaClient.fetch_facebook_insights")
    def test_fetch_insights_meta_error_returns_json(self, mock_fetch, mock_posts_count):
        mock_fetch.side_effect = MetaPermanentError("invalid metric", status_code=400, payload={"error": {}})
        mock_posts_count.return_value = 0
        response = self.client.get(f"/api/insights/{self.account.id}/?refresh=1")
        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["error"], "Failed to fetch insights from Meta")

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_accounts_insights_queues_active_profiles(self, mock_apply_async):
        ConnectedAccount.objects.create(
            user=self.user,
            platform=FACEBOOK,
            page_id="active-no-token",
            page_name="No Token",
            access_token="",
            is_active=True,
        )
        ConnectedAccount.objects.create(
            user=self.user,
            platform=FACEBOOK,
            page_id="inactive-token",
            page_name="Inactive Token",
            access_token="token-2",
            is_active=False,
        )

        response = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["total_accounts"], 2)
        self.assertEqual(body["queued_count"], 1)
        self.assertEqual(body["skipped_no_token"], 1)
        self.assertEqual(body["enqueue_failed"], 0)
        self.assertTrue(body["has_active_run"])
        self.assertGreater(body["run_id"], 0)
        mock_apply_async.assert_called_once_with(
            args=[self.account.id],
            kwargs={"force": True, "bulk_run_id": body["run_id"]},
            priority=1,
        )

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_accounts_insights_returns_completed_when_nothing_queued(self, mock_apply_async):
        ConnectedAccount.objects.filter(id=self.account.id).update(access_token="")
        self.account.refresh_from_db()

        response = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["queued_count"], 0)
        self.assertEqual(body["status"], "completed")
        self.assertFalse(body["has_active_run"])
        self.assertIn("No profile refresh tasks were queued", body["message"])
        mock_apply_async.assert_not_called()

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_accounts_insights_blocks_duplicate_running_job(self, mock_apply_async):
        response1 = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(response1.status_code, 200)
        self.assertEqual(mock_apply_async.call_count, 1)

        response2 = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(response2.status_code, 409)
        body = response2.json()
        self.assertEqual(body["error"], "Force refresh already running")
        self.assertTrue(body["has_active_run"])
        self.assertEqual(mock_apply_async.call_count, 1)

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_blocked_when_meta_app_usage_high(self, mock_apply_async):
        cache.set("meta_usage:X-App-Usage", 95, timeout=300)

        response = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["error"], "Meta app usage too high")
        mock_apply_async.assert_not_called()

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_second_run_blocked_by_cooldown(self, mock_apply_async):
        # First run actually queues Meta work, which is what arms the cooldown.
        first = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["queued"], 1)

        # Finalize the run so the duplicate-run gate cannot mask the cooldown gate.
        BulkInsightRefreshRun.objects.filter(user=self.user).update(
            status=BulkInsightRefreshRun.STATUS_COMPLETED,
            finished_at=timezone.now(),
        )

        # Second run is refused by the per-user cooldown window.
        second = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second.json()["error"], "Force refresh on cooldown")

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_no_op_run_does_not_arm_cooldown(self, mock_apply_async):
        """A run that queued nothing must not lock the operator out for the cooldown window."""
        ConnectedAccount.objects.filter(id=self.account.id).update(access_token="")

        first = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["queued"], 0)
        self.assertEqual(first.json()["status"], "completed")
        self.assertIsNone(cache.get(f"force-refresh-all-cooldown:{self.user.id}"))

        # No Meta quota was spent, so an immediate retry must be allowed.
        ConnectedAccount.objects.filter(id=self.account.id).update(access_token="token")
        second = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["queued"], 1)

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_seeds_counters_before_dispatch(self, mock_apply_async):
        """queued_count/skipped_no_token must be persisted before the first task is sent.

        A task can report its outcome within milliseconds (e.g. a stale account lock makes
        it return immediately). If the run row still said queued_count=0 at that moment,
        _record_bulk_run_outcome() would finalize the run on the very first callback.
        """
        ConnectedAccount.objects.create(
            user=self.user,
            platform=FACEBOOK,
            page_id="seed-no-token",
            page_name="No Token",
            access_token="",
            is_active=True,
        )
        observed = {}

        def _capture(*args, **kwargs):
            run_id = kwargs["kwargs"]["bulk_run_id"]
            row = BulkInsightRefreshRun.objects.get(id=run_id)
            observed["queued_count"] = row.queued_count
            observed["skipped_no_token"] = row.skipped_no_token

        mock_apply_async.side_effect = _capture

        response = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(observed["queued_count"], 1)
        self.assertEqual(observed["skipped_no_token"], 1)

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_preserves_counters_written_during_dispatch(self, mock_apply_async):
        """Counters written by a task mid-dispatch must survive the post-dispatch save."""

        def _complete_immediately(*args, **kwargs):
            _record_bulk_run_outcome(kwargs["kwargs"]["bulk_run_id"], "stored")

        mock_apply_async.side_effect = _complete_immediately

        response = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        run = BulkInsightRefreshRun.objects.get(user=self.user)
        self.assertEqual(run.completed_count, 1)
        self.assertEqual(run.queued_count, 1)
        self.assertEqual(run.status, BulkInsightRefreshRun.STATUS_COMPLETED)
        self.assertIsNotNone(run.finished_at)
        self.assertFalse(response.json()["has_active_run"])

    def test_force_refresh_status_clears_accounts_cache_only_once_per_run(self):
        """The status endpoint is polled every 7s; it must not evict the accounts cache each time."""
        BulkInsightRefreshRun.objects.create(
            user=self.user,
            status=BulkInsightRefreshRun.STATUS_COMPLETED,
            total_accounts=1,
            queued_count=1,
            completed_count=1,
            finished_at=timezone.now(),
        )
        cache_key = f"accounts_list_v1:{self.user.id}"

        cache.set(cache_key, [{"id": 1}], timeout=300)
        self.assertEqual(self.client.get("/api/insights/force-refresh-all/status/").status_code, 200)
        self.assertIsNone(cache.get(cache_key))

        cache.set(cache_key, [{"id": 1}], timeout=300)
        self.assertEqual(self.client.get("/api/insights/force-refresh-all/status/").status_code, 200)
        self.assertIsNotNone(cache.get(cache_key))

    def test_force_refresh_status_does_not_finalize_run_from_skipped_accounts(self):
        """skipped_no_token / enqueue_failed rows never dispatch a task, so they must not
        count toward the queued_count completion threshold. With 1 queued + 1 skipped, the
        first status poll used to mark the run COMPLETED while the real task was still
        running — and that task's outcome was then dropped because the run had left RUNNING.
        """
        run = BulkInsightRefreshRun.objects.create(
            user=self.user,
            status=BulkInsightRefreshRun.STATUS_RUNNING,
            total_accounts=2,
            queued_count=1,
            skipped_no_token=1,
            completed_count=0,
            failed_count=0,
        )

        response = self.client.get("/api/insights/force-refresh-all/status/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["run_id"], run.id)
        self.assertEqual(body["status"], "running")
        self.assertTrue(body["has_active_run"])

        # The still-running task's outcome must land normally afterwards.
        _record_bulk_run_outcome(run.id, "stored")
        run.refresh_from_db()
        self.assertEqual(run.completed_count, 1)
        self.assertEqual(run.status, BulkInsightRefreshRun.STATUS_COMPLETED)
        self.assertIsNotNone(run.finished_at)

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_accounts_status_endpoint_returns_current_run(self, mock_apply_async):
        self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )
        response = self.client.get("/api/insights/force-refresh-all/status/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["has_active_run"])
        self.assertEqual(body["status"], "running")

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_accounts_blocks_when_instagram_due_posts_are_near(self, mock_apply_async):
        ig_account = ConnectedAccount.objects.create(
            user=self.user,
            platform=INSTAGRAM,
            page_id="17890009",
            page_name="IG Block",
            ig_user_id="17890009",
            access_token="token-ig",
        )
        from publishing.models import ScheduledPost

        ScheduledPost.objects.create(
            account=ig_account,
            platform=INSTAGRAM,
            message="due soon",
            media_url="https://example.com/a.mp4",
            scheduled_for=timezone.now() + timedelta(minutes=5),
            status="pending",
        )

        response = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertEqual(body["error"], "Instagram publishing window is busy")
        mock_apply_async.assert_not_called()

    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_accounts_allows_guard_override(self, mock_apply_async):
        ig_account = ConnectedAccount.objects.create(
            user=self.user,
            platform=INSTAGRAM,
            page_id="17895555",
            page_name="IG Override",
            ig_user_id="17895555",
            access_token="token-ig-override",
        )
        from publishing.models import ScheduledPost

        ScheduledPost.objects.create(
            account=ig_account,
            platform=INSTAGRAM,
            message="due soon",
            media_url="https://example.com/override.mp4",
            scheduled_for=timezone.now() + timedelta(minutes=5),
            status="pending",
        )

        response = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({"ignore_ig_guard": True}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("guard_ignored"))
        self.assertEqual(body["status"], "queued")
        self.assertGreaterEqual(mock_apply_async.call_count, 1)

    @patch("analytics.views.fetch_and_store_insights")
    @patch("analytics.views.refresh_account_insights_snapshot.apply_async")
    def test_force_refresh_all_accounts_uses_inline_fallback_when_queue_dispatch_fails(
        self,
        mock_apply_async,
        mock_fetch_and_store,
    ):
        mock_apply_async.side_effect = RuntimeError("broker unavailable")
        mock_fetch_and_store.return_value = {
            "account_id": self.account.id,
            "snapshot_id": 999,
            "platform": FACEBOOK,
        }

        response = self.client.post(
            "/api/insights/force-refresh-all/",
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        # Nothing reached Celery...
        self.assertEqual(body["queued"], 0)
        # ...but the inline-processed account still counts as one expected outcome, so the
        # run's completion threshold (completed+failed >= queued_count) stays correct.
        self.assertEqual(body["queued_count"], 1)
        self.assertEqual(body["inline_completed"], 1)
        self.assertEqual(body["inline_failed"], 0)
        self.assertEqual(body["queue_errors"], 1)
        self.assertEqual(body["unresolved_queue_errors"], 0)
        self.assertEqual(body["status"], "completed")
        self.assertFalse(body["has_active_run"])
        mock_fetch_and_store.assert_called_once()

    @patch("analytics.views._reconcile_bulk_run_progress", side_effect=OperationalError("database is locked"))
    def test_force_refresh_all_accounts_status_handles_database_lock(self, _mock_reconcile):
        run = BulkInsightRefreshRun.objects.create(
            user=self.user,
            status=BulkInsightRefreshRun.STATUS_RUNNING,
            total_accounts=2,
            queued_count=2,
        )
        response = self.client.get("/api/insights/force-refresh-all/status/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["run_id"], run.id)
        self.assertEqual(body["status"], "running")
        self.assertTrue(body.get("db_lock_contention"))

    @override_settings(BULK_REFRESH_STALE_MINUTES=10)
    def test_force_refresh_status_reconciles_stuck_run_from_snapshots(self):
        run = BulkInsightRefreshRun.objects.create(
            user=self.user,
            status=BulkInsightRefreshRun.STATUS_RUNNING,
            total_accounts=1,
            queued_count=1,
            completed_count=0,
            failed_count=0,
            skipped_no_token=0,
            enqueue_failed=0,
        )
        stale_started = timezone.now() - timedelta(minutes=20)
        BulkInsightRefreshRun.objects.filter(id=run.id).update(started_at=stale_started, updated_at=stale_started)

        snapshot = InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={"insights": [], "metadata": {"collection_mode": DAILY_HEAVY_COLLECTION_MODE}},
        )
        InsightSnapshot.objects.filter(id=snapshot.id).update(fetched_at=timezone.now() - timedelta(minutes=5))

        response = self.client.get("/api/insights/force-refresh-all/status/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "completed")
        self.assertFalse(body["has_active_run"])
        self.assertEqual(body["completed_count"], 1)
        self.assertTrue(body["auto_reconciled"])

    def test_force_refresh_status_reconcile_ignores_manual_snapshots(self):
        run = BulkInsightRefreshRun.objects.create(
            user=self.user, status=BulkInsightRefreshRun.STATUS_RUNNING, total_accounts=1, queued_count=1,
            completed_count=0, failed_count=0, skipped_no_token=0, enqueue_failed=0,
        )
        run_time = timezone.now() - timedelta(minutes=1)
        BulkInsightRefreshRun.objects.filter(id=run.id).update(started_at=run_time, updated_at=run_time)
        # A user's manual refresh (no daily_heavy metadata) is not a bulk-run outcome.
        InsightSnapshot.objects.create(account=self.account, platform=FACEBOOK, payload={"insights": [], "metadata": {}})

        body = self.client.get("/api/insights/force-refresh-all/status/").json()
        self.assertEqual(body["completed_count"], 0)
        self.assertEqual(body["status"], "running")

    def test_force_refresh_status_reconcile_ignores_other_users_snapshots(self):
        second_user = get_user_model().objects.create_user(username="other-force-refresh", password="pass12345")
        other_account = ConnectedAccount.objects.create(
            user=second_user,
            platform=FACEBOOK,
            page_id="other-acc-1",
            page_name="Other Account",
            access_token="other-token",
        )
        run = BulkInsightRefreshRun.objects.create(
            user=self.user,
            status=BulkInsightRefreshRun.STATUS_RUNNING,
            total_accounts=1,
            queued_count=1,
            completed_count=0,
            failed_count=0,
            skipped_no_token=0,
            enqueue_failed=0,
        )
        run_time = timezone.now() - timedelta(minutes=1)
        BulkInsightRefreshRun.objects.filter(id=run.id).update(started_at=run_time, updated_at=run_time)
        InsightSnapshot.objects.create(
            account=other_account,
            platform=FACEBOOK,
            payload={"insights": [], "metadata": {}},
        )

        response = self.client.get("/api/insights/force-refresh-all/status/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["run_id"], run.id)
        self.assertEqual(body["status"], "running")
        self.assertEqual(body["completed_count"], 0)

    @patch("analytics.views.fetch_and_store_insights")
    def test_force_refresh_fetches_stats_for_visible_posts(self, mock_fetch_and_store):
        mock_fetch_and_store.return_value = {
            "account_id": self.account.id,
            "page_id": self.account.page_id,
            "page_name": self.account.page_name,
            "platform": FACEBOOK,
            "insights": [],
            "summary": {"total_followers": 0, "total_following": 0, "total_post_share": 0},
            "published_posts": [],
            "snapshot_id": 1,
            "fetched_at": "2026-03-12T12:00:00+00:00",
            "cached": False,
        }

        response = self.client.get(f"/api/insights/{self.account.id}/?refresh=1")
        self.assertEqual(response.status_code, 200)
        mock_fetch_and_store.assert_called_once_with(
            self.account,
            include_post_stats=True,
            post_limit=20,
            post_stats_limit=20,
        )

    @patch("analytics.views.generate_profile_ai_insights")
    def test_ai_profile_insights_returns_structured_report(self, mock_generate):
        InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={
                "insights": [{"name": "followers_count", "values": [{"value": 1200}]}],
                "published_posts_count": 20,
                "published_posts": [
                    {
                        "id": "p1",
                        "message": "Sample post",
                        "published_at": timezone.now().isoformat(),
                        "total_views": 200,
                        "total_likes": 15,
                        "total_comments": 3,
                        "total_shares": 2,
                        "total_saves": 1,
                    }
                ],
                "metadata": {},
            },
        )
        mock_generate.return_value = {
            "executive_summary": "Growth is stable with room for better cadence.",
            "pros": ["Profile has consistent likes."],
            "cons": ["Comment rate is low."],
            "risks": [],
            "opportunities": ["Push more reels."],
            "posting_strategy": {
                "current_posting": "0.8/day",
                "recommended_posting": "1.5/day",
                "reasoning": "Increase frequency for distribution lift.",
            },
            "action_plan_7d": [],
            "kpi_growth_plan": [],
            "content_ideas": [],
        }

        response = self.client.post(
            f"/api/ai-insights/{self.account.id}/",
            data=json.dumps({"focus": "Increase comments", "force_refresh": False}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("analysis", body)
        self.assertEqual(body["analysis"]["executive_summary"], "Growth is stable with room for better cadence.")
        self.assertEqual(body["page_name"], self.account.page_name)

    @patch("analytics.views.generate_profile_ai_insights")
    def test_ai_profile_insights_handles_openai_errors(self, mock_generate):
        InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={
                "insights": [],
                "published_posts_count": 0,
                "published_posts": [],
                "metadata": {},
            },
        )
        mock_generate.side_effect = AIInsightsError("OPENAI_API_KEY is missing")

        response = self.client.post(
            f"/api/ai-insights/{self.account.id}/",
            data=json.dumps({"focus": ""}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["error"], "AI insights unavailable")
        # Provider error text is logged, never returned to the user.
        self.assertNotIn("OPENAI_API_KEY", body["details"])

    @patch("analytics.services._get_published_posts")
    @patch("analytics.services.MetaClient.fetch_facebook_published_posts_count")
    @patch("analytics.services.MetaClient.fetch_instagram_insights")
    @patch("analytics.services.MetaClient.fetch_facebook_insights")
    def test_fetch_insights_combines_linked_facebook_and_instagram(
        self,
        mock_fetch_fb,
        mock_fetch_ig,
        mock_posts_count,
        mock_published_posts,
    ):
        self.account.ig_user_id = "178400001"
        self.account.save(update_fields=["ig_user_id"])
        ig_account = ConnectedAccount.objects.create(
            user=self.user,
            platform=INSTAGRAM,
            page_id="178400001",
            page_name="Page (IG)",
            ig_user_id="178400001",
            access_token="token",
        )

        mock_fetch_fb.return_value = [{"name": "followers_count", "values": [{"value": 100}]}]
        mock_fetch_ig.return_value = [{"name": "follower_count", "values": [{"value": 50}]}]
        mock_posts_count.return_value = 12
        mock_published_posts.side_effect = [
            [{"id": "fb_post_1", "message": "fb", "media_url": None, "published_at": None, "scheduled_for": None}],
            [{"id": "ig_post_1", "message": "ig", "media_url": None, "published_at": None, "scheduled_for": None}],
        ]

        response = self.client.get(f"/api/insights/{self.account.id}/?refresh=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("combined"))
        self.assertEqual(body.get("platform"), "facebook+instagram")
        self.assertEqual(len(body.get("accounts", [])), 2)
        self.assertEqual(body["summary"]["facebook"]["total_followers"], 100)
        self.assertEqual(body["summary"]["instagram"]["total_followers"], 50)
        platforms = {row["platform"] for row in body.get("published_posts", [])}
        self.assertIn("facebook", platforms)
        self.assertIn("instagram", platforms)

    @patch("analytics.services._get_published_posts")
    @patch("analytics.services.MetaClient.fetch_facebook_published_posts_count")
    @patch("analytics.services.MetaClient.fetch_instagram_insights")
    @patch("analytics.services.MetaClient.fetch_facebook_insights")
    def test_instagram_summary_prefers_profile_level_followers_over_day_follower_count(
        self,
        mock_fetch_fb,
        mock_fetch_ig,
        mock_posts_count,
        mock_published_posts,
    ):
        self.account.ig_user_id = "178400001"
        self.account.save(update_fields=["ig_user_id"])
        ConnectedAccount.objects.create(
            user=self.user,
            platform=INSTAGRAM,
            page_id="178400001",
            page_name="Page (IG)",
            ig_user_id="178400001",
            access_token="token",
        )

        mock_fetch_fb.return_value = [{"name": "followers_count", "values": [{"value": 100}]}]
        mock_fetch_ig.return_value = [
            {"name": "follower_count", "values": [{"value": 0}]},
            {"name": "followers_count", "values": [{"value": 321}]},
        ]
        mock_posts_count.return_value = 5
        mock_published_posts.side_effect = [[], []]

        response = self.client.get(f"/api/insights/{self.account.id}/?refresh=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["summary"]["instagram"]["total_followers"], 321)

    def test_extract_error_message_sanitizes_html_payloads(self):
        response = JsonResponse(
            {
                "error": "Failed to fetch insights from Meta",
                "details": "<!DOCTYPE html><html><body>ngrok gateway error ERR_NGROK_3004</body></html>",
            },
            status=502,
        )

        message = _extract_error_message(response, "Linked instagram insights unavailable.")
        self.assertEqual(
            message,
            "Public media URL is unavailable through ngrok right now. Restart ngrok and refresh again.",
        )

    def test_facebook_total_following_does_not_reuse_fan_count(self):
        data = build_insight_response(
            account=self.account,
            platform=FACEBOOK,
            insights=[
                {"name": "followers_count", "values": [{"value": 146234}]},
                {"name": "fan_count", "values": [{"value": 146234}]},
            ],
            snapshot_id=1,
            fetched_at=None,
            cached=False,
            published_posts=[],
        )

        self.assertEqual(data["summary"]["total_followers"], 146234)
        self.assertEqual(data["summary"]["total_following"], 0)
        self.assertEqual(data["post_stats_summary"]["total_posts"], 0)

    def test_build_post_stats_summary_counts_live_cached_and_missing(self):
        summary = build_post_stats_summary(
            [
                {"id": "1", "total_likes": 10, "reason": None},
                {"id": "2", "total_likes": None, "reason": "Live post stats timed out; showing last cached stats."},
                {"id": "3", "total_likes": None, "reason": "Metric unavailable"},
            ]
        )

        self.assertEqual(summary["total_posts"], 3)
        self.assertEqual(summary["live_stats_posts"], 1)
        self.assertEqual(summary["cached_fallback_posts"], 1)
        self.assertEqual(summary["missing_stats_posts"], 1)

    def test_combined_published_posts_are_sorted_by_latest_published_at_first(self):
        combined = _build_combined_response(
            {
                "platform": "facebook",
                "account_id": 42,
                "page_id": "fb-page",
                "page_name": "FB Page",
                "published_posts": [
                    {"id": "fb-older", "published_at": "2026-03-12T10:53:26+00:00", "scheduled_for": None},
                ],
                "summary": {"total_followers": 1, "total_following": 0, "total_post_share": 1},
                "insights": [],
                "snapshot_id": 1,
                "fetched_at": "2026-03-12T11:00:00+00:00",
                "cached": False,
            },
            {
                "platform": "instagram",
                "account_id": 74,
                "page_id": "ig-page",
                "page_name": "IG Page",
                "published_posts": [
                    {"id": "ig-newer", "published_at": "2026-03-12T10:54:26+00:00", "scheduled_for": None},
                ],
                "summary": {"total_followers": 1, "total_following": 1, "total_post_share": 1},
                "insights": [],
                "snapshot_id": 2,
                "fetched_at": "2026-03-12T11:01:00+00:00",
                "cached": False,
            },
        )

        self.assertEqual([row["id"] for row in combined["published_posts"]], ["ig-newer", "fb-older"])
        self.assertIn("post_stats_summary", combined)

    def test_combined_published_posts_sort_handles_missing_publish_time(self):
        combined = _build_combined_response(
            {
                "platform": "facebook",
                "account_id": 42,
                "page_id": "fb-page",
                "page_name": "FB Page",
                "published_posts": [
                    {"id": "fb-missing", "published_at": None, "scheduled_for": None},
                ],
                "summary": {"total_followers": 1, "total_following": 0, "total_post_share": 1},
                "insights": [],
                "snapshot_id": 1,
                "fetched_at": None,
                "cached": False,
            },
            {
                "platform": "instagram",
                "account_id": 74,
                "page_id": "ig-page",
                "page_name": "IG Page",
                "published_posts": [
                    {"id": "ig-dated", "published_at": "2026-03-12T10:54:26+00:00", "scheduled_for": None},
                ],
                "summary": {"total_followers": 1, "total_following": 1, "total_post_share": 1},
                "insights": [],
                "snapshot_id": 2,
                "fetched_at": "2026-03-12T11:01:00+00:00",
                "cached": False,
            },
        )

        self.assertEqual([row["id"] for row in combined["published_posts"]], ["ig-dated", "fb-missing"])
        self.assertEqual(combined["fetched_at"], "2026-03-12T11:01:00+00:00")

    def test_build_comparison_rows_uses_verified_metric_windows(self):
        rows = build_comparison_rows(
            [
                {
                    "platform": "facebook",
                    "summary": {"total_followers": 146234, "total_following": 0, "total_post_share": 1852},
                    "insights": [
                        {"name": "page_impressions_unique", "period": "day", "values": [{"value": 100}, {"value": 200}]},
                        {"name": "page_posts_impressions", "period": "day", "values": [{"value": 300}, {"value": 400}]},
                        {"name": "page_post_engagements", "period": "day", "values": [{"value": 20}, {"value": 30}]},
                        {
                            "name": "page_actions_post_reactions_like_total",
                            "period": "day",
                            "values": [{"value": 7}, {"value": 11}],
                        },
                        {"name": "page_views_total", "period": "day", "values": [{"value": 12}, {"value": 8}]},
                        {"name": "page_follows", "period": "day", "values": [{"value": 144000}, {"value": 146000}]},
                    ],
                },
                {
                    "platform": "instagram",
                    "summary": {"total_followers": 4379, "total_following": 6, "total_post_share": 1106},
                    "insights": [
                        {"name": "reach", "period": "day", "values": [{"value": 5}, {"value": 10}]},
                        {"name": "profile_views", "period": "day", "total_value": {"value": 16}},
                        {"name": "accounts_engaged", "period": "day", "total_value": {"value": 78}},
                        {"name": "total_interactions", "period": "day", "total_value": {"value": 176}},
                        {"name": "likes", "period": "day", "total_value": {"value": 65}},
                        {"name": "comments", "period": "day", "total_value": {"value": 1}},
                        {"name": "shares", "period": "day", "total_value": {"value": 45}},
                        {"name": "views", "period": "day", "total_value": {"value": 2988}},
                        {"name": "saves", "period": "day", "total_value": {"value": 18}},
                        {"name": "follower_count", "period": "day", "values": [{"value": 0}, {"value": 3}]},
                        {"name": "follows_count", "period": "lifetime", "values": [{"value": 6}]},
                        {"name": "media_count", "period": "lifetime", "values": [{"value": 1106}]},
                    ],
                },
            ],
            [
                {
                    "platform": "facebook",
                    "published_at": (timezone.now() - timedelta(days=1)).isoformat(),
                    "total_likes": 9,
                    "total_comments": 4,
                    "total_shares": 5,
                },
                {
                    "platform": "instagram",
                    "published_at": (timezone.now() - timedelta(days=2)).isoformat(),
                    "total_likes": 30,
                    "total_comments": 2,
                    "total_shares": 4,
                    "total_saves": 6,
                },
            ],
        )

        indexed = {row["metric"]: row for row in rows}
        # FB reach/views metrics were removed by Meta -> N/A (not a stale/zero number).
        self.assertEqual(indexed["Total Reach (sum of daily)"]["facebook"], "N/A")
        self.assertEqual(indexed["Total Reach (sum of daily)"]["instagram"], 15)
        self.assertEqual(indexed["Total Profile Views"]["facebook"], 20)
        self.assertEqual(indexed["Total Accounts Engaged"]["facebook"], "N/A")
        self.assertEqual(indexed["Total Interactions"]["facebook"], 50)
        self.assertEqual(indexed["Total Likes"]["facebook"], 18)
        self.assertEqual(indexed["Total Comments"]["facebook"], 4)
        self.assertEqual(indexed["Total Shares"]["facebook"], 5)
        self.assertEqual(indexed["Total Views"]["facebook"], "N/A")
        self.assertEqual(indexed["Total Saves"]["facebook"], "N/A")
        self.assertEqual(indexed["Total Followers Count"]["facebook"], 2000)
        self.assertEqual(indexed["Total Follows Count"]["facebook"], 146000)
        self.assertEqual(indexed["Total Media Count"]["instagram"], 1106)
        # IG engagement now comes from posts in the 7-day window (NOT Meta's all-time
        # total_value), so it is a genuine 7-day figure comparable to FB.
        self.assertEqual(indexed["Total Likes"]["instagram"], 30)
        self.assertEqual(indexed["Total Comments"]["instagram"], 2)
        self.assertEqual(indexed["Total Shares"]["instagram"], 4)
        self.assertEqual(indexed["Total Saves"]["instagram"], 6)
        self.assertEqual(indexed["Total Interactions"]["instagram"], 42)  # 30+2+4+6
        self.assertEqual(indexed["Total Views"]["instagram"], "N/A")

    def test_aggregate_recent_post_metric_parses_utc_offset_without_colon(self):
        now = timezone.now()
        within_window = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S+0000")
        also_within_window = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S+0000")
        total_comments = _aggregate_recent_post_metric(
            [
                {
                    "platform": "facebook",
                    "published_at": within_window,
                    "total_comments": 4,
                },
                {
                    "platform": "facebook",
                    "published_at": also_within_window,
                    "total_comments": 2,
                },
            ],
            "facebook",
            "total_comments",
        )

        self.assertEqual(total_comments, 6)


class MetaClientTests(TestCase):
    @patch("core.services.meta_client.requests.get")
    def test_get_raises_transient_error_on_network_timeout(self, mock_get):
        mock_get.side_effect = requests.exceptions.ConnectTimeout("connect timeout")

        with self.assertRaises(MetaTransientError):
            MetaClient()._get("/test", {"access_token": "token"}, timeout=1)

    @patch.object(MetaClient, "_get_by_url")
    @patch.object(MetaClient, "_get")
    def test_fetch_facebook_published_posts_count_counts_all_pages(self, mock_get, mock_get_by_url):
        mock_get.return_value = {
            "data": [{"id": "1"}, {"id": "2"}],
            "paging": {"next": "https://graph.facebook.com/next-page"},
        }
        mock_get_by_url.return_value = {
            "data": [{"id": "3"}, {"id": "4"}, {"id": "5"}],
            "paging": {},
        }

        count = MetaClient().fetch_facebook_published_posts_count("page-1", "token")

        self.assertEqual(count, 5)

    @patch.object(MetaClient, "_get_by_url")
    @patch.object(MetaClient, "_get")
    def test_fetch_facebook_published_posts_falls_back_to_minimal_fields(self, mock_get, mock_get_by_url):
        def fake_get(path, params, timeout=20):
            self.assertEqual(path, "/page-1/published_posts")
            fields = str(params.get("fields") or "")
            if "attachments{" in fields:
                raise MetaPermanentError("unsupported rich fields", status_code=400, payload={})
            return {
                "data": [{"id": "fb-post-1", "created_time": "2026-03-18T08:00:00+0000"}],
                "paging": {},
            }

        mock_get.side_effect = fake_get
        mock_get_by_url.return_value = {"data": [], "paging": {}}

        rows = MetaClient().fetch_facebook_published_posts("page-1", "token", limit=10)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "fb-post-1")
        attempted_fields = [str(call.args[1].get("fields") or "") for call in mock_get.call_args_list]
        self.assertTrue(any("attachments{" in field for field in attempted_fields))
        self.assertTrue(any(field == "id,message,created_time,permalink_url,full_picture" for field in attempted_fields))

    @patch.object(MetaClient, "_get")
    def test_fetch_facebook_insights_requests_verified_metrics_with_7_day_window(self, mock_get):
        def fake_get(path, params, timeout=20):
            if path == "/page-1":
                return {"fan_count": 10, "followers_count": 20}
            return {
                "data": [
                    {
                        "name": params["metric"],
                        "period": params.get("period"),
                        "values": [{"value": 1}],
                    }
                ]
            }

        mock_get.side_effect = fake_get

        insights = MetaClient().fetch_facebook_insights("page-1", "token")

        names = [metric["name"] for metric in insights]
        # Removed by Meta — must NOT be requested anymore (they aborted/ wasted the fetch).
        self.assertNotIn("page_impressions_unique", names)
        self.assertNotIn("page_posts_impressions", names)
        # Still-valid metrics.
        self.assertIn("page_post_engagements", names)
        self.assertIn("page_actions_post_reactions_like_total", names)
        self.assertIn("page_views_total", names)
        self.assertIn("page_follows", names)
        self.assertIn("fan_count", names)
        self.assertIn("followers_count", names)

        insight_calls = [call for call in mock_get.call_args_list if call.args[0] == "/page-1/insights"]
        self.assertTrue(insight_calls)
        for call in insight_calls:
            params = call.args[1]
            self.assertEqual(params["period"], "day")
            self.assertIn("since", params)
            self.assertIn("until", params)

    @patch.object(MetaClient, "_get")
    def test_fetch_instagram_insights_requests_7_day_window(self, mock_get):
        def fake_get(path, params, timeout=20):
            if path == "/ig-1":
                return {"followers_count": 4379, "follows_count": 6, "media_count": 1106}
            return {"data": []}

        mock_get.side_effect = fake_get

        MetaClient().fetch_instagram_insights("ig-1", "token")

        insight_calls = [call for call in mock_get.call_args_list if call.args[0] == "/ig-1/insights"]
        self.assertTrue(insight_calls)
        self.assertTrue(any("since" in call.args[1] and "until" in call.args[1] for call in insight_calls))


@override_settings(
    CELERY_TIMEZONE="Asia/Kolkata",
    DAILY_INSIGHTS_POST_LIMIT=100,
    DAILY_INSIGHTS_POST_STATS_LIMIT=40,
)
class AnalyticsAutomationTaskTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="analytics-auto", password="pass12345")
        self.account = ConnectedAccount.objects.create(
            user=self.user,
            platform=FACEBOOK,
            page_id="auto-1",
            page_name="Auto Page",
            access_token="token",
        )
        self.blank_token_account = ConnectedAccount.objects.create(
            user=self.user,
            platform=INSTAGRAM,
            page_id="auto-2",
            page_name="Blank Token",
            access_token="",
        )

    @patch("analytics.tasks.refresh_account_insights_snapshot.apply_async")
    def test_queue_daily_heavy_refresh_enqueues_accounts_without_snapshot(self, mock_apply_async):
        result = queue_daily_heavy_insight_refresh()

        self.assertEqual(result["total_accounts"], 2)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["skipped"], 1)
        mock_apply_async.assert_called_once_with(args=[self.account.id], kwargs={"force": False}, priority=1)

    @patch("analytics.tasks.refresh_account_insights_snapshot.apply_async")
    def test_queue_daily_heavy_refresh_skips_existing_daily_heavy_snapshot(self, mock_apply_async):
        snapshot = InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={"metadata": {"collection_mode": DAILY_HEAVY_COLLECTION_MODE}},
        )
        snapshot.fetched_at = timezone.now()
        snapshot.save(update_fields=["fetched_at"])

        result = queue_daily_heavy_insight_refresh()

        self.assertEqual(result["queued"], 0)
        self.assertEqual(result["skipped"], 2)
        mock_apply_async.assert_not_called()

    @patch("analytics.tasks.refresh_account_insights_snapshot.apply_async")
    def test_queue_daily_heavy_refresh_force_requeues_snapshot_but_still_skips_blank_token(self, mock_apply_async):
        snapshot = InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={"metadata": {"collection_mode": DAILY_HEAVY_COLLECTION_MODE}},
        )
        snapshot.fetched_at = timezone.now()
        snapshot.save(update_fields=["fetched_at"])

        result = queue_daily_heavy_insight_refresh(force=True)

        self.assertEqual(result["total_accounts"], 2)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertTrue(result["forced"])
        mock_apply_async.assert_called_once_with(args=[self.account.id], kwargs={"force": True}, priority=1)

    @patch("analytics.tasks.fetch_and_store_insights")
    def test_refresh_account_insights_snapshot_uses_heavy_limits_and_metadata(self, mock_fetch):
        mock_fetch.return_value = {"snapshot_id": 77}

        task_result = refresh_account_insights_snapshot.apply(args=[self.account.id], kwargs={"force": False}).result

        self.assertEqual(task_result["status"], "stored")
        self.assertEqual(task_result["snapshot_id"], 77)
        mock_fetch.assert_called_once()
        args = mock_fetch.call_args.args
        kwargs = mock_fetch.call_args.kwargs
        self.assertEqual(args[0].id, self.account.id)
        self.assertTrue(kwargs["include_post_stats"])
        self.assertEqual(kwargs["post_limit"], 100)
        self.assertEqual(kwargs["post_stats_limit"], 40)
        self.assertEqual(kwargs["payload_metadata"]["collection_mode"], DAILY_HEAVY_COLLECTION_MODE)
        self.assertEqual(kwargs["payload_metadata"]["collection_source"], "celery_beat")
        self.assertEqual(kwargs["payload_metadata"]["collection_timezone"], "Asia/Kolkata")

    def test_refresh_account_insights_snapshot_skips_when_lock_exists(self):
        from analytics.refresh_lock import acquire_insight_refresh

        acquire_insight_refresh(self.account.id, self.user.id)

        task_result = refresh_account_insights_snapshot.apply(args=[self.account.id], kwargs={"force": False}).result

        self.assertEqual(task_result["status"], "skipped_locked")

    def test_expired_refresh_owner_cannot_release_successor_lock(self):
        from analytics.refresh_lock import acquire_insight_refresh, release_insight_refresh

        first = acquire_insight_refresh(self.account.id, self.user.id)
        self.assertIsNotNone(first)
        ConnectedAccount.objects.filter(pk=self.account.id).update(
            insight_refresh_expires_at=timezone.now() - timedelta(seconds=1),
        )
        second = acquire_insight_refresh(self.account.id, self.user.id)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)

        release_insight_refresh(self.account.id, first)

        self.assertIsNone(acquire_insight_refresh(self.account.id, self.user.id))
        release_insight_refresh(self.account.id, second)
        self.assertIsNotNone(acquire_insight_refresh(self.account.id, self.user.id))

    @patch("analytics.tasks.refresh_account_insights_snapshot.apply_async")
    @patch("analytics.tasks.fetch_and_store_insights")
    def test_oauth_failure_inactivates_the_account_and_stops_the_next_nightly_pull(self, fetch, enqueue):
        fetch.side_effect = MetaPermanentError("Expired", payload={"error": {"code": 190}})

        refresh_account_insights_snapshot.run(self.account.id, force=True)
        self.account.refresh_from_db()
        self.assertFalse(self.account.is_active)
        self.assertEqual(queue_daily_heavy_insight_refresh(force=True)["queued"], 0)
        enqueue.assert_not_called()

    @patch("analytics.tasks.fetch_and_store_insights")
    def test_inactive_account_is_skipped_when_a_queued_refresh_starts(self, fetch):
        ConnectedAccount.objects.filter(pk=self.account.pk).update(is_active=False)

        result = refresh_account_insights_snapshot.run(self.account.pk, force=True)

        self.assertEqual(result["status"], "skipped_inactive")
        fetch.assert_not_called()

    @patch("analytics.tasks.fetch_and_store_insights")
    def test_late_oauth_error_preserves_a_reconnected_account(self, fetch):
        def fail_after_reconnect(*args, **kwargs):
            ConnectedAccount.objects.filter(pk=self.account.pk).update(access_token="rotated")
            raise MetaPermanentError("Expired", payload={"error": {"code": 190}})

        fetch.side_effect = fail_after_reconnect
        refresh_account_insights_snapshot.run(self.account.pk, force=True)

        self.account.refresh_from_db()
        self.assertEqual(self.account.access_token, "rotated")
        self.assertTrue(self.account.is_active)

    def test_record_bulk_run_outcome_marks_completed_with_errors_when_enqueue_failed_exists(self):
        run = BulkInsightRefreshRun.objects.create(
            user=self.user,
            status=BulkInsightRefreshRun.STATUS_RUNNING,
            total_accounts=1,
            queued_count=1,
            enqueue_failed=1,
            completed_count=0,
            failed_count=0,
        )

        _record_bulk_run_outcome(run.id, "stored")
        run.refresh_from_db()

        self.assertEqual(run.completed_count, 1)
        self.assertEqual(run.status, BulkInsightRefreshRun.STATUS_COMPLETED_WITH_ERRORS)
        self.assertIsNotNone(run.finished_at)

    @patch("analytics.services._get_published_posts")
    @patch("analytics.services.MetaClient.fetch_facebook_published_posts_count")
    @patch("analytics.services.MetaClient.fetch_facebook_insights")
    def test_fetch_and_store_insights_persists_snapshot_metadata(self, mock_fetch_insights, mock_posts_count, mock_posts):
        mock_fetch_insights.return_value = [{"name": "followers_count", "values": [{"value": 5}]}]
        mock_posts_count.return_value = 1
        mock_posts.return_value = []

        from analytics.services import fetch_and_store_insights

        result = fetch_and_store_insights(
            self.account,
            payload_metadata={"collection_mode": DAILY_HEAVY_COLLECTION_MODE, "collection_source": "test"},
        )

        snapshot = InsightSnapshot.objects.get(id=result["snapshot_id"])
        self.assertEqual(snapshot.payload["metadata"]["collection_mode"], DAILY_HEAVY_COLLECTION_MODE)
        self.assertEqual(snapshot.payload["metadata"]["collection_source"], "test")

    def test_meta_app_over_budget_reads_cached_usage(self):
        from core.services.meta_client import meta_app_over_budget, meta_app_usage_peak

        self.assertIsNone(meta_app_usage_peak())
        self.assertFalse(meta_app_over_budget())

        cache.set("meta_usage:X-App-Usage", 100, timeout=60)
        self.assertEqual(meta_app_usage_peak(), 100.0)
        self.assertTrue(meta_app_over_budget())          # default stop threshold = 100
        self.assertFalse(meta_app_over_budget(stop_pct=101))

    def test_prune_insight_snapshots_keeps_latest_n_per_account(self):
        from analytics.tasks import prune_insight_snapshots

        base = timezone.now() - timedelta(days=30)
        created_ids = []
        for i in range(5):
            snap = InsightSnapshot.objects.create(
                account=self.account, platform=FACEBOOK, payload={"i": i}
            )
            InsightSnapshot.objects.filter(id=snap.id).update(fetched_at=base + timedelta(days=i))
            created_ids.append(snap.id)

        result = prune_insight_snapshots.apply(kwargs={"retention_per_account": 2}).result

        self.assertEqual(result["deleted"], 3)
        self.assertEqual(result["keep_per_account"], 2)
        remaining = set(
            InsightSnapshot.objects.filter(account=self.account).values_list("id", flat=True)
        )
        # The two newest (days 3 and 4) are retained.
        self.assertEqual(remaining, {created_ids[3], created_ids[4]})

    def test_prune_insight_snapshots_never_deletes_recent_rows(self):
        from analytics.tasks import prune_insight_snapshots

        ids = []
        for days_ago in (20, 10, 8, 1):
            snap = InsightSnapshot.objects.create(account=self.account, platform=FACEBOOK, payload={})
            InsightSnapshot.objects.filter(id=snap.id).update(fetched_at=timezone.now() - timedelta(days=days_ago))
            ids.append(snap.id)

        result = prune_insight_snapshots.apply(kwargs={"retention_per_account": 1}).result

        # Only the 20-day-old row goes: rows <15 days old feed the 7-day follower change.
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(set(InsightSnapshot.objects.values_list("id", flat=True)), set(ids[1:]))

    @override_settings(CELERY_TIMEZONE="Asia/Kolkata")
    @patch("analytics.tasks.refresh_account_insights_snapshot.apply_async")
    def test_queue_daily_heavy_refresh_uses_local_day_window(self, mock_apply_async):
        from datetime import datetime, timezone as dt_timezone

        # 00:30 IST on Jan 10 == 19:00 UTC on Jan 9. A snapshot at 10:00 UTC Jan 9 is
        # "yesterday" locally, so the account must be queued again.
        now = datetime(2026, 1, 9, 19, 0, tzinfo=dt_timezone.utc)
        snap = InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={"metadata": {"collection_mode": DAILY_HEAVY_COLLECTION_MODE}},
        )
        InsightSnapshot.objects.filter(id=snap.id).update(fetched_at=datetime(2026, 1, 9, 10, 0, tzinfo=dt_timezone.utc))

        with patch("django.utils.timezone.now", return_value=now):
            result = queue_daily_heavy_insight_refresh()

        self.assertEqual(result["queued"], 1)
        mock_apply_async.assert_called_once_with(args=[self.account.id], kwargs={"force": False}, priority=1)


class PublishedPostsStatsFallbackTests(TestCase):
    def setUp(self):
        self.account = ConnectedAccount.objects.create(
            user=get_user_model().objects.create_user(username="fallback-owner", password="pass12345"),
            platform=FACEBOOK,
            page_id="fb-page-1",
            page_name="Fallback Page",
            access_token="token",
        )
        InsightSnapshot.objects.create(
            account=self.account,
            platform=FACEBOOK,
            payload={
                "insights": [],
                "published_posts": [
                    {
                        "id": "fb_post_1",
                        "total_views": 777,
                        "total_likes": 88,
                        "total_comments": 9,
                        "total_shares": 5,
                        "total_saves": 0,
                    }
                ],
                "metadata": {},
            },
        )

    @patch("analytics.services.MetaClient.fetch_facebook_post_stats")
    @patch("analytics.services.MetaClient.fetch_facebook_published_posts")
    def test_get_published_posts_uses_cached_stats_when_live_fetch_times_out(self, mock_posts, mock_stats):
        mock_posts.return_value = [
            {
                "id": "fb_post_1",
                "message": "test",
                "created_time": "2026-03-14T04:00:00+0000",
                "attachments": {"data": [{}]},
            }
        ]
        mock_stats.side_effect = MetaTransientError("Connection to graph.facebook.com timed out.")

        from analytics.services import _get_published_posts

        rows = _get_published_posts(self.account, include_post_stats=True, limit=1, stats_limit=1)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "fb_post_1")
        self.assertEqual(rows[0]["total_views"], 777)
        self.assertEqual(rows[0]["total_likes"], 88)
        self.assertEqual(rows[0]["total_comments"], 9)
        self.assertEqual(rows[0]["total_shares"], 5)
        self.assertIn("showing last cached stats", str(rows[0].get("reason", "")).lower())


class AIProviderConfigTests(TestCase):
    def test_default_provider_is_openai(self):
        from analytics.ai_service import _resolve_ai_config

        cfg = _resolve_ai_config()
        self.assertEqual(cfg["provider"], "openai")
        self.assertIn("openai.com", cfg["base_url"])

    @override_settings(
        AI_PROVIDER="openrouter",
        OPENROUTER_API_KEY="test-key",
        OPENROUTER_MODEL="deepseek/deepseek-chat",
    )
    def test_openrouter_provider_resolves(self):
        from analytics.ai_service import _resolve_ai_config, active_ai_model

        cfg = _resolve_ai_config()
        self.assertEqual(cfg["provider"], "openrouter")
        self.assertEqual(cfg["key"], "test-key")
        self.assertEqual(cfg["model"], "deepseek/deepseek-chat")
        self.assertIn("openrouter.ai", cfg["base_url"])
        self.assertEqual(cfg["extra_headers"].get("X-Title"), "Postzyo")
        self.assertEqual(active_ai_model(), "deepseek/deepseek-chat")

    @override_settings(OPENAI_API_KEY="test-key")
    @patch("analytics.ai_service.requests.post")
    def test_provider_error_payload_shapes_do_not_crash(self, mock_post):
        from analytics.ai_service import _openai_json_completion

        for body, expected in (({"error": "quota exceeded"}, "quota exceeded"),
                               ({"error": ["bad"]}, "['bad']"),
                               ([1, 2], "[1, 2]"),
                               ({"error": {"message": "nope"}}, "nope")):
            mock_post.return_value.status_code = 429
            mock_post.return_value.json.return_value = body
            with self.assertRaises(AIInsightsError) as ctx:
                _openai_json_completion("s", "u")
            self.assertEqual(str(ctx.exception), expected)

    @override_settings(AI_PROVIDER="openai", OPENAI_API_KEY="test-key", OPENAI_MAX_TOKENS=900)
    @patch("analytics.ai_service.requests.post")
    def test_openai_payload_uses_reasoning_model_params(self, mock_post):
        from analytics.ai_service import _openai_json_completion

        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        self.assertEqual(_openai_json_completion("s", "u"), {"ok": True})
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["max_completion_tokens"], 900)
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("temperature", payload)


class AnalyticsAuditFixTests(TestCase):
    def setUp(self):
        cache.clear()

    @override_settings(AI_DAILY_LIMIT_PER_USER=2)
    def test_ai_daily_quota_blocks_after_limit(self):
        from analytics.ai_service import consume_ai_daily_quota

        self.assertTrue(consume_ai_daily_quota(7))
        self.assertTrue(consume_ai_daily_quota(7))
        self.assertFalse(consume_ai_daily_quota(7))
        self.assertTrue(consume_ai_daily_quota(8))  # per user

    def test_refund_gives_back_a_failed_call(self):
        from analytics.ai_service import consume_ai_daily_quota, refund_ai_daily_quota

        with self.settings(AI_DAILY_LIMIT_PER_USER=1):
            self.assertTrue(consume_ai_daily_quota(9))
            refund_ai_daily_quota(9)
            self.assertTrue(consume_ai_daily_quota(9))
            self.assertFalse(consume_ai_daily_quota(9))

    @override_settings(AI_DAILY_LIMIT_PER_USER=0)
    def test_ai_profile_insights_returns_429_over_daily_limit(self):
        user = get_user_model().objects.create_user(username="ai-cap", password="pass12345")
        account = ConnectedAccount.objects.create(
            user=user, platform=FACEBOOK, page_id="cap-1", page_name="Cap", access_token="t"
        )
        InsightSnapshot.objects.create(account=account, platform=FACEBOOK, payload={"insights": []})
        client = Client()
        client.login(username="ai-cap", password="pass12345")
        with patch("analytics.views.generate_profile_ai_insights") as mock_generate:
            response = client.post(f"/api/ai-insights/{account.id}/", data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 429)
        mock_generate.assert_not_called()

    def test_comparison_rows_keep_real_zero_values(self):
        recent = (timezone.now() - timedelta(days=1)).isoformat()
        rows = build_comparison_rows(
            [
                {"platform": FACEBOOK, "summary": {}, "insights": [
                    {"name": "page_actions_post_reactions_like_total", "values": [{"value": 0}]}]},
                {"platform": INSTAGRAM, "summary": {}, "insights": []},
            ],
            [
                {"platform": "facebook", "published_at": recent, "total_likes": 9},
                {"platform": "instagram", "published_at": recent, "total_likes": 0,
                 "total_comments": 0, "total_shares": 0, "total_saves": 0},
            ],
        )
        indexed = {row["metric"]: row for row in rows}
        self.assertEqual(indexed["Total Likes"]["facebook"], 0)  # real 0, no fallback to 9
        self.assertEqual(indexed["Total Interactions"]["instagram"], 0)  # not "N/A"

    @override_settings(CELERY_TIMEZONE="Asia/Kolkata")
    def test_best_time_slot_bucketed_in_local_zone(self):
        from datetime import datetime, timezone as dt_timezone

        from analytics.views import _weekday_slot

        # 20:00 UTC Monday == 01:30 IST Tuesday.
        self.assertEqual(_weekday_slot(datetime(2026, 1, 5, 20, 0, tzinfo=dt_timezone.utc)), ("Tue", "00:00-02:00"))

    def test_top_posts_sent_to_ai_have_no_media_url(self):
        from analytics.views import _top_posts_snapshot

        rows = _top_posts_snapshot([{"id": 1, "message": "hi", "media_url": "https://x/y.jpg", "likes": 1}])
        self.assertNotIn("media_url", rows[0])
