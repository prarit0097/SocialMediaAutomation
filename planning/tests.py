import json
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from analytics.ai_service import AIInsightsError
from analytics.models import InsightSnapshot
from integrations.models import ConnectedAccount
from planning.models import CalendarContentItem, ContentTag


class PlanningApiTests(TestCase):
    def setUp(self):
        self.client = Client()
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="planner", password="pass12345")
        self.client.login(username="planner", password="pass12345")

    def test_create_tag_and_list(self):
        create_res = self.client.post(
            reverse("create_planning_tag"),
            data=json.dumps({"name": "Education", "category": "pillar"}),
            content_type="application/json",
        )
        self.assertEqual(create_res.status_code, 201)

        list_res = self.client.get(reverse("planning_tags"))
        self.assertEqual(list_res.status_code, 200)
        self.assertEqual(len(list_res.json()["tags"]), 1)

    def test_create_calendar_item_and_get_month(self):
        tag = ContentTag.objects.create(owner=self.user, name="Promo", slug="promo", category="pillar")
        create_res = self.client.post(
            reverse("create_calendar_item"),
            data=json.dumps(
                {
                    "title": "March Campaign",
                    "start_at": "2026-03-20T10:30:00",
                    "platform": "both",
                    "status": "draft",
                    "tag_ids": [tag.id],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(create_res.status_code, 201)

        month_res = self.client.get(reverse("planning_calendar_items") + "?month=2026-03")
        self.assertEqual(month_res.status_code, 200)
        self.assertEqual(len(month_res.json()["items"]), 1)

    def test_update_calendar_item_start_at(self):
        item = CalendarContentItem.objects.create(
            owner=self.user,
            title="Move me",
            start_at=timezone.make_aware(datetime(2026, 3, 21, 9, 0, 0)),
            platform="facebook",
            status="draft",
        )
        update_res = self.client.patch(
            reverse("update_calendar_item", args=[item.id]),
            data=json.dumps({"start_at": "2026-03-25T14:00:00"}),
            content_type="application/json",
        )
        self.assertEqual(update_res.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.start_at.day, 25)

    def test_calendar_items_rejects_invalid_month(self):
        response = self.client.get(reverse("planning_calendar_items") + "?month=2026-13")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "month must be YYYY-MM")

    def test_create_calendar_item_rejects_other_users_connected_account(self):
        other_user = get_user_model().objects.create_user(username="planner2", password="pass12345")
        other_account = ConnectedAccount.objects.create(
            user=other_user,
            platform="facebook",
            page_id="fb-other",
            page_name="Other Page",
            access_token="token",
        )

        response = self.client.post(
            reverse("create_calendar_item"),
            data=json.dumps(
                {
                    "title": "Unauthorized account usage",
                    "start_at": "2026-03-20T10:30:00",
                    "platform": "facebook",
                    "connected_account_id": other_account.id,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "connected_account_id is invalid for this user")

    def test_update_calendar_item_returns_404_for_other_users_item(self):
        other_user = get_user_model().objects.create_user(username="planner3", password="pass12345")
        other_item = CalendarContentItem.objects.create(
            owner=other_user,
            title="Other item",
            start_at=timezone.make_aware(datetime(2026, 3, 22, 9, 0, 0)),
            platform="facebook",
            status="draft",
        )

        response = self.client.patch(
            reverse("update_calendar_item", args=[other_item.id]),
            data=json.dumps({"title": "Try hijack"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "Item not found")

    def test_delete_calendar_item(self):
        item = CalendarContentItem.objects.create(
            owner=self.user,
            title="Remove me",
            start_at=timezone.make_aware(datetime(2026, 3, 22, 9, 0, 0)),
            platform="facebook",
            status="draft",
        )
        response = self.client.delete(reverse("update_calendar_item", args=[item.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "deleted_id": item.id})
        self.assertFalse(CalendarContentItem.objects.filter(id=item.id).exists())

    def test_delete_calendar_item_is_owner_scoped(self):
        other_user = get_user_model().objects.create_user(username="planner5", password="pass12345")
        other_item = CalendarContentItem.objects.create(
            owner=other_user,
            title="Not yours",
            start_at=timezone.make_aware(datetime(2026, 3, 22, 9, 0, 0)),
            platform="facebook",
            status="draft",
        )
        response = self.client.delete(reverse("update_calendar_item", args=[other_item.id]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(CalendarContentItem.objects.filter(id=other_item.id).exists())

    def test_delete_calendar_item_requires_csrf(self):
        item = CalendarContentItem.objects.create(
            owner=self.user,
            title="Keep me",
            start_at=timezone.make_aware(datetime(2026, 3, 22, 9, 0, 0)),
            platform="facebook",
            status="draft",
        )
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        response = csrf_client.delete(reverse("update_calendar_item", args=[item.id]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(CalendarContentItem.objects.filter(id=item.id).exists())

    @patch("planning.views.generate_content_calendar_plan")
    def test_generate_ai_calendar_plan_ignores_other_users_account_context(self, mock_generate):
        other_user = get_user_model().objects.create_user(username="planner4", password="pass12345")
        other_account = ConnectedAccount.objects.create(
            user=other_user,
            platform="facebook",
            page_id="fb-other-ctx",
            page_name="Other Context",
            access_token="token",
            is_active=True,
        )
        mock_generate.return_value = {
            "strategy_summary": "Keep cadence steady.",
            "calendar_items": [],
        }

        response = self.client.post(
            reverse("generate_ai_calendar_plan"),
            data=json.dumps(
                {
                    "niche": "Ayurveda",
                    "goal": "Increase reach",
                    "platform": "facebook",
                    "duration_days": 7,
                    "account_id": other_account.id,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["account_context"], {})
        self.assertEqual(mock_generate.call_args.args[0]["account_context"], {})

    @patch("planning.views.generate_content_calendar_plan")
    def test_generate_ai_calendar_plan_returns_rows(self, mock_generate):
        mock_generate.return_value = {
            "strategy_summary": "Use reels + education mix.",
            "cadence_recommendation": "Post daily.",
            "best_time_recommendation": "Tue 10:00-12:00",
            "calendar_items": [
                {
                    "day_label": "Day 1",
                    "post_type": "reel",
                    "platform": "instagram",
                    "topic": "Ayurveda morning routine",
                    "hook": "Start your day right",
                    "cta": "Save this routine.",
                    "best_time_window": "Tue 10:00-12:00",
                    "goal": "Reach",
                }
            ],
        }

        response = self.client.post(
            reverse("generate_ai_calendar_plan"),
            data=json.dumps(
                {
                    "niche": "Ayurveda",
                    "goal": "Increase reach",
                    "platform": "instagram",
                    "duration_days": 7,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("plan", body)
        self.assertEqual(body["plan"]["calendar_items"][0]["post_type"], "reel")

    def _post(self, name, body):
        return self.client.post(reverse(name), data=json.dumps(body), content_type="application/json")

    def test_rejects_garbage_ids(self):
        base = {"title": "T", "start_at": "2026-03-20T10:30:00"}
        self.assertEqual(self._post("create_calendar_item", {**base, "connected_account_id": "abc"}).status_code, 400)
        self.assertEqual(self._post("create_calendar_item", {**base, "tag_ids": ["x"]}).status_code, 400)
        self.assertEqual(
            self._post("generate_ai_calendar_plan", {"niche": "n", "account_id": {"a": 1}}).status_code, 400
        )
        item = CalendarContentItem.objects.create(owner=self.user, title="t", start_at=timezone.now())
        res = self._post_item_update(item, {"tag_ids": "1,2"})
        self.assertEqual(res.status_code, 400)

    def _post_item_update(self, item, body):
        return self.client.post(
            reverse("update_calendar_item", args=[item.id]), data=json.dumps(body), content_type="application/json"
        )

    def test_tag_and_title_validation(self):
        self.assertEqual(self._post("create_planning_tag", {"name": "x" * 81}).status_code, 400)
        self.assertEqual(self._post("create_planning_tag", {"name": "a", "color": "red"}).status_code, 400)
        self.assertEqual(self._post("create_planning_tag", {"name": "a", "color": "#abc"}).status_code, 201)
        self.assertEqual(self._post("create_planning_tag", {"name": "a", "color": "#AABBCC"}).status_code, 409)
        self.assertEqual(
            self._post("create_calendar_item", {"title": "x" * 141, "start_at": "2026-03-20T10:30:00"}).status_code, 400
        )
        item = CalendarContentItem.objects.create(owner=self.user, title="t", start_at=timezone.now())
        self.assertEqual(self._post_item_update(item, {"title": "x" * 141}).status_code, 400)

    def test_unicode_tag_name_gets_non_empty_slug(self):
        self.assertTrue(ContentTag.objects.create(owner=self.user, name="आयुर्वेद").slug.startswith("आय"))
        self.assertTrue(ContentTag.objects.create(owner=self.user, name="!!!").slug)

    @override_settings(CELERY_TIMEZONE="Asia/Kolkata")
    def test_month_window_uses_local_zone(self):
        # 2026-03-31 20:00 UTC is 01:30 IST on April 1 -> belongs to April.
        CalendarContentItem.objects.create(
            owner=self.user, title="edge", start_at=datetime(2026, 3, 31, 20, 0, tzinfo=dt_timezone.utc)
        )
        march = self.client.get(reverse("planning_calendar_items") + "?month=2026-03").json()["items"]
        april = self.client.get(reverse("planning_calendar_items") + "?month=2026-04").json()["items"]
        self.assertEqual((len(march), len(april)), (0, 1))

    @patch("planning.views.generate_content_calendar_plan")
    def test_ai_plan_hides_provider_error_and_uses_snapshot_summary(self, mock_generate):
        cache.clear()
        account = ConnectedAccount.objects.create(
            user=self.user, platform="facebook", page_id="fb-sum", page_name="Sum", access_token="t", is_active=True
        )
        InsightSnapshot.objects.create(
            account=account,
            platform="facebook",
            payload={"insights": [{"name": "followers_count", "values": [{"value": 1234}]}], "published_posts": []},
        )
        mock_generate.side_effect = AIInsightsError("sk-secret provider detail")
        res = self._post("generate_ai_calendar_plan", {"niche": "n", "account_id": str(account.id)})
        self.assertEqual(res.status_code, 502)
        self.assertNotIn("sk-secret", res.content.decode())
        self.assertEqual(mock_generate.call_args.args[0]["account_context"]["summary"]["total_followers"], 1234)

    @override_settings(AI_DAILY_LIMIT_PER_USER=0)
    @patch("planning.views.generate_content_calendar_plan")
    def test_ai_plan_daily_cap_returns_429(self, mock_generate):
        cache.clear()
        self.assertEqual(self._post("generate_ai_calendar_plan", {"niche": "n"}).status_code, 429)
        mock_generate.assert_not_called()

    @patch("analytics.ai_service._openai_json_completion")
    def test_one_click_30_day_plan_saves_drafts_with_festivals(self, mock_ai):
        cache.clear()
        mock_ai.return_value = {
            "strategy_summary": "s",
            "calendar_items": [
                {"post_type": "reel", "platform": "instagram", "topic": f"Topic {i}", "caption": "Line one\nLine two",
                 "hashtags": ["ayurveda", "#wellness", "ayurveda"], "post_time": "08:30" if i == 0 else "bad"}
                for i in range(30)
            ],
        }
        with patch("planning.views.timezone.localdate", return_value=datetime(2027, 10, 20).date()):
            res = self._post(
                "generate_ai_calendar_plan",
                {"niche": "Ayurveda", "duration_days": 30, "language": "Hinglish", "save_to_calendar": True},
            )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        rows = body["plan"]["calendar_items"]
        self.assertEqual(len(rows), 30)
        self.assertEqual(rows[0]["date"], "2027-10-21")
        self.assertEqual(rows[0]["hashtags"], "#ayurveda #wellness")
        self.assertEqual((rows[0]["post_time"], rows[1]["post_time"]), ("08:30", "19:00"))
        self.assertEqual(next(r for r in rows if r["date"] == "2027-10-29")["festival"], "Diwali")
        self.assertIn("Hinglish", mock_ai.call_args.args[1])
        self.assertIn("Diwali", mock_ai.call_args.args[1])
        self.assertEqual(len(body["saved_item_ids"]), 30)
        diwali = CalendarContentItem.objects.get(owner=self.user, title__startswith="Diwali")
        self.assertEqual(diwali.status, "draft")
        self.assertIn("#ayurveda", diwali.caption)

    def test_ai_plan_rejects_unknown_language(self):
        self.assertEqual(self._post("generate_ai_calendar_plan", {"niche": "n", "language": "Klingon"}).status_code, 400)
