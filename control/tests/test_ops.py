from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from control.models import AuditLog
from core.constants import FACEBOOK, POST_STATUS_FAILED, POST_STATUS_PENDING, POST_STATUS_PUBLISHED
from dashboard.models import SubscriptionOrder
from integrations.models import ConnectedAccount, MetaUserToken
from publishing.models import CANCELLED, ScheduledPost

from .helpers import ControlTestCase


class OpsTestBase(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user(username="cust@example.com", email="cust@example.com", password="x")
        self.account = ConnectedAccount.objects.create(
            user=self.user, platform=FACEBOOK, page_id="111", page_name="Cust Page", access_token="tok",
        )

    def make_post(self, **kwargs):
        data = {"account": self.account, "platform": FACEBOOK, "message": "hello",
                "scheduled_for": timezone.now() - timedelta(hours=1)}
        data.update(kwargs)
        return ScheduledPost.objects.create(**data)


class DashboardTests(OpsTestBase):
    def test_empty_db_renders(self):
        ConnectedAccount.objects.all().delete()
        get_user_model().objects.all().delete()
        self.sign_in()
        response = self.client.get(reverse("control:home"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No panel activity yet.")

    def test_renders_with_data(self):
        UserProfile.objects.create(user=self.user)
        SubscriptionOrder.objects.create(user=self.user, order_id="o1", plan_key="monthly", billing_cycle="monthly",
                                         amount_paise=49900, status=SubscriptionOrder.STATUS_VERIFIED)
        failed = self.make_post()
        ScheduledPost.objects.filter(pk=failed.pk).update(status=POST_STATUS_FAILED, updated_at=timezone.now())
        AuditLog.objects.create(actor_email="owner.one@example.com", action="test.action", target="x")
        self.sign_in()
        response = self.client.get(reverse("control:home"))
        self.assertEqual(response.status_code, 200)
        kpi = response.context["kpi"]
        self.assertEqual(kpi["users_total"], 1)
        self.assertEqual(kpi["trials"], 1)
        self.assertEqual(kpi["revenue_month"], 499)
        self.assertEqual(kpi["failed_24h"], 1)
        self.assertEqual(kpi["accounts_healthy"], 1)
        self.assertEqual(response.context["chart"]["signups_total"], 1)
        self.assertEqual(response.context["chart"]["revenue_total"], 499)
        self.assertContains(response, "test.action")

    def test_requires_panel_session(self):
        response = self.client.get(reverse("control:home"))
        self.assertRedirects(response, reverse("control:login"), fetch_redirect_response=False)


class ConnectedAccountTests(OpsTestBase):
    def test_list(self):
        self.sign_in()
        response = self.client.get(reverse("control:connected"), {"q": "cust@"})
        self.assertContains(response, "Cust Page")
        self.assertContains(response, "cust@example.com")

    def test_resync_queues_existing_task_and_audits(self):
        MetaUserToken.objects.create(user=self.user, access_token="usertok")
        self.sign_in()
        with mock.patch("integrations.tasks.resync_page_tokens_task.delay") as delay:
            response = self.client.post(reverse("control:connected_resync", args=[self.account.pk]))
        self.assertEqual(response.status_code, 302)
        delay.assert_called_once()
        self.assertEqual(delay.call_args.args[0], self.user.pk)
        self.assertTrue(AuditLog.objects.filter(action="ops.account_resync", success=True).exists())

    def test_resync_sets_pending_before_enqueue_and_cache_error_still_queues(self):
        from django.core.cache import cache
        from integrations.sync_state import resync_cache_key

        token = MetaUserToken.objects.create(user=self.user, access_token="usertok")
        key = resync_cache_key(self.user.pk, token.generation)
        self.sign_in()
        seen = []
        with mock.patch("integrations.tasks.resync_page_tokens_task.delay", side_effect=lambda *a: seen.append(cache.get(key))):
            self.client.post(reverse("control:connected_resync", args=[self.account.pk]))
        self.assertEqual(seen, [{"status": "pending"}])
        with mock.patch("control.views_ops.cache.set", side_effect=ConnectionError("cache down")),                 mock.patch("integrations.tasks.resync_page_tokens_task.delay") as delay:
            self.client.post(reverse("control:connected_resync", args=[self.account.pk]))
        delay.assert_called_once()
        self.assertFalse(AuditLog.objects.filter(action="ops.account_resync", success=False).exists())

    def test_resync_without_user_token(self):
        self.sign_in()
        with mock.patch("integrations.tasks.resync_page_tokens_task.delay") as delay:
            self.client.post(reverse("control:connected_resync", args=[self.account.pk]))
        delay.assert_not_called()
        self.assertTrue(AuditLog.objects.filter(action="ops.account_resync", success=False).exists())

    def test_deactivate_needs_confirm_then_works(self):
        self.sign_in()
        url = reverse("control:connected_deactivate", args=[self.account.pk])
        self.client.post(url)
        self.account.refresh_from_db()
        self.assertTrue(self.account.is_active)
        self.client.post(url, {"confirm": "yes"})
        self.account.refresh_from_db()
        self.assertFalse(self.account.is_active)
        self.assertTrue(AuditLog.objects.filter(action="ops.account_deactivate", success=True).exists())

    def test_deactivate_needs_stepup(self):
        self.sign_in(stepup_age=10_000)
        response = self.client.post(reverse("control:connected_deactivate", args=[self.account.pk]), {"confirm": "yes"})
        self.assertRedirects(response, reverse("control:stepup"), fetch_redirect_response=False)
        self.account.refresh_from_db()
        self.assertTrue(self.account.is_active)
        self.assertFalse(AuditLog.objects.filter(action="ops.account_deactivate").exists())

    def test_get_on_action_is_rejected(self):
        self.sign_in()
        response = self.client.get(reverse("control:connected_deactivate", args=[self.account.pk]))
        self.assertEqual(response.status_code, 405)


class PostsTests(OpsTestBase):
    def test_list_filters_and_detail(self):
        post = self.make_post(error_message="Meta said no")
        self.sign_in()
        response = self.client.get(reverse("control:posts"), {"status": POST_STATUS_PENDING, "user": "cust"})
        self.assertContains(response, reverse("control:posts_detail", args=[post.pk]))
        response = self.client.get(reverse("control:posts"), {"status": POST_STATUS_FAILED})
        self.assertNotContains(response, reverse("control:posts_detail", args=[post.pk]))
        response = self.client.get(reverse("control:posts_detail", args=[post.pk]))
        self.assertContains(response, "Meta said no")

    def test_retry_failed_post_requeues_without_publishing(self):
        post = self.make_post()
        ScheduledPost.objects.filter(pk=post.pk).update(status=POST_STATUS_FAILED, attempt_count=3, error_message="x")
        self.sign_in()
        with mock.patch("publishing.tasks.publish_post_task.delay") as publish:
            self.client.post(reverse("control:posts_retry", args=[post.pk]))
        publish.assert_not_called()
        post.refresh_from_db()
        self.assertEqual(post.status, POST_STATUS_PENDING)
        self.assertEqual(post.attempt_count, 0)
        self.assertEqual(post.claim_generation, 1)
        self.assertTrue(AuditLog.objects.filter(action="ops.post_retry", success=True).exists())

    def test_retry_refuses_post_meta_accepted(self):
        post = self.make_post()
        ScheduledPost.objects.filter(pk=post.pk).update(status=POST_STATUS_FAILED, external_post_id="123_456")
        self.sign_in()
        self.client.post(reverse("control:posts_retry", args=[post.pk]))
        post.refresh_from_db()
        self.assertEqual(post.status, POST_STATUS_FAILED)
        self.assertTrue(AuditLog.objects.filter(action="ops.post_retry", success=False).exists())

    def test_retry_refuses_inactive_account(self):
        post = self.make_post()
        ScheduledPost.objects.filter(pk=post.pk).update(status=POST_STATUS_FAILED)
        ConnectedAccount.objects.filter(pk=self.account.pk).update(is_active=False)
        self.sign_in()
        self.client.post(reverse("control:posts_retry", args=[post.pk]))
        post.refresh_from_db()
        self.assertEqual(post.status, POST_STATUS_FAILED)

    def test_cancel_pending_post(self):
        post = self.make_post(scheduled_for=timezone.now() + timedelta(hours=2))
        self.sign_in()
        self.client.post(reverse("control:posts_cancel", args=[post.pk]))
        post.refresh_from_db()
        self.assertEqual(post.status, CANCELLED)
        self.assertTrue(AuditLog.objects.filter(action="ops.post_cancel", success=True).exists())

    def test_cancel_refuses_published_post(self):
        post = self.make_post()
        ScheduledPost.objects.filter(pk=post.pk).update(status=POST_STATUS_PUBLISHED)
        self.sign_in()
        self.client.post(reverse("control:posts_cancel", args=[post.pk]))
        post.refresh_from_db()
        self.assertEqual(post.status, POST_STATUS_PUBLISHED)

    def test_actions_need_stepup(self):
        post = self.make_post()
        self.sign_in(stepup_age=10_000)
        response = self.client.post(reverse("control:posts_cancel", args=[post.pk]))
        self.assertRedirects(response, reverse("control:stepup"), fetch_redirect_response=False)
        post.refresh_from_db()
        self.assertEqual(post.status, POST_STATUS_PENDING)


class SystemTests(OpsTestBase):
    def test_system_page_with_redis_and_celery_down(self):
        self.sign_in()
        with mock.patch("redis.Redis.from_url", side_effect=ConnectionError("refused")), \
                mock.patch("social_automation.celery.app.control.inspect", side_effect=OSError("broker down")):
            response = self.client.get(reverse("control:system"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Redis unavailable")
        self.assertContains(response, "Celery unavailable")
        self.assertContains(response, "process-due-posts-every-minute")
        self.assertTrue(response.context["pipeline"]["ok"])

    def test_probes_use_timeouts_and_single_ping(self):
        redis_client = mock.MagicMock()
        redis_client.ping.return_value = True
        redis_client.dbsize.return_value = 3
        redis_client.scan_iter.side_effect = lambda match, count: iter(["celery"] if match == "celery*" else [])
        redis_client.type.return_value = "list"
        redis_client.llen.return_value = 2
        with mock.patch("redis.Redis.from_url", return_value=redis_client) as from_url:
            from control.views_ops import _redis_status

            data = _redis_status()
        self.assertEqual(from_url.call_args.kwargs["socket_timeout"], 2)
        self.assertEqual(from_url.call_args.kwargs["socket_connect_timeout"], 2)
        self.assertEqual(data["keys"], [{"key": "celery", "type": "list", "size": 2}])

        inspector = mock.MagicMock()
        inspector.ping.return_value = {"w1": {"ok": "pong"}}
        inspector.active.return_value = {"w1": [{}, {}]}
        inspector.reserved.return_value = {}
        inspector.scheduled.return_value = None
        with mock.patch("social_automation.celery.app.control.inspect", return_value=inspector) as inspect:
            from control.views_ops import _celery_status

            data = _celery_status()
        self.assertEqual(inspect.call_args_list[0].kwargs, {"timeout": 1})
        self.assertEqual(inspect.call_args_list[1].kwargs["limit"], 1)
        self.assertEqual((data["worker_count"], data["active_task_counts"]), (1, {"w1": 2}))
