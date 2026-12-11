from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from core.constants import INSTAGRAM
from core.exceptions import MetaPermanentError
from integrations.models import ConnectedAccount

from .audit import normalize_handle, score_profile
from .festivals import festivals_between
from .models import BioPage, PublicAudit

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=dt_timezone.utc)


def _profile(posts=10, followers=1000, likes=40):
    media = [
        {
            "timestamp": (NOW - timedelta(days=2 * i, hours=i % 5)).strftime("%Y-%m-%dT%H:%M:%S+0000"),
            "like_count": likes + i,
            "comments_count": 3,
            "media_type": ["IMAGE", "VIDEO", "CAROUSEL_ALBUM"][i % 3],
            "media_product_type": "REELS" if i % 3 == 1 else "FEED",
            "caption": "A useful caption that is long enough to count properly #one #two #three",
            "permalink": f"https://www.instagram.com/p/{i}/",
        }
        for i in range(posts)
    ]
    return {
        "username": "brand",
        "name": "Brand",
        "biography": "We make things",
        "website": "https://brand.example",
        "followers_count": followers,
        "follows_count": 10,
        "media_count": 120,
        "media": {"data": media},
    }


class ScoreTests(TestCase):
    def test_healthy_profile_scores_well(self):
        report = score_profile(_profile(), now=NOW)
        self.assertGreaterEqual(report["score"], 70)
        self.assertEqual(sum(r["max"] for r in report["breakdown"]), 100)
        self.assertEqual(report["score"], round(sum(r["points"] for r in report["breakdown"])) or report["score"])
        self.assertEqual(len(report["best_days"]), 2)
        self.assertEqual(len(report["top_posts"]), 3)

    def test_empty_profile_is_safe(self):
        report = score_profile({"username": "x", "followers_count": 0}, now=NOW)
        self.assertLessEqual(report["score"], 10)
        self.assertEqual(report["best_days"], [])
        self.assertTrue(report["tips"])

    def test_hidden_likes_do_not_break_scoring(self):
        profile = _profile(posts=6)
        for row in profile["media"]["data"]:
            row.pop("like_count")
        report = score_profile(profile, now=NOW)
        self.assertIsNone(report["top_posts"][0]["likes"])

    def test_normalize_handle(self):
        self.assertEqual(normalize_handle(" @Brand.Name_1 "), "brand.name_1")
        self.assertEqual(normalize_handle("https://www.instagram.com/brand/?hl=en"), "brand")
        self.assertIsNone(normalize_handle("bad handle"))
        self.assertIsNone(normalize_handle("x){id}"))


@override_settings(CONTROL_OWNER_EMAILS=["owner@example.com"])
class AuditViewTests(TestCase):
    def setUp(self):
        cache.clear()
        owner = get_user_model().objects.create_user("owner", "owner@example.com", "pw")
        ConnectedAccount.objects.create(
            user=owner, platform=INSTAGRAM, page_id="p1", ig_user_id="ig1", page_name="Owner IG", access_token="tok"
        )

    @patch("growth.audit.MetaClient.fetch_business_discovery")
    def test_audit_flow_report_and_pdf(self, fetch):
        fetch.return_value = _profile()
        res = self.client.post(reverse("free_instagram_audit"), {"handle": "@Brand"})
        self.assertRedirects(res, reverse("free_instagram_audit_report", kwargs={"handle": "brand"}))
        self.assertEqual(fetch.call_args.args[:3], ("ig1", "tok", "brand"))

        page = self.client.get(reverse("free_instagram_audit_report", kwargs={"handle": "brand"}))
        self.assertContains(page, "@brand")
        self.assertContains(page, "Made with")

        pdf = self.client.get(reverse("free_instagram_audit_pdf", kwargs={"handle": "brand"}))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))

        # Second audit within the freshness window reuses the stored result.
        self.client.post(reverse("free_instagram_audit"), {"handle": "brand"})
        self.assertEqual(fetch.call_count, 1)

    @patch("growth.audit.MetaClient.fetch_business_discovery", side_effect=MetaPermanentError("not found"))
    def test_unknown_or_personal_account(self, _fetch):
        res = self.client.post(reverse("free_instagram_audit"), {"handle": "someone"})
        self.assertEqual(res.status_code, 422)
        self.assertContains(res, "Business or Creator", status_code=422)
        self.assertFalse(PublicAudit.objects.exists())

    @patch("growth.audit.MetaClient.fetch_business_discovery")
    def test_rate_limit_honeypot_and_validation(self, fetch):
        fetch.return_value = _profile()
        url = reverse("free_instagram_audit")
        self.assertEqual(self.client.post(url, {"handle": "bad handle!"}).status_code, 400)
        self.assertEqual(self.client.post(url, {"handle": "brand", "website": "spam"}).status_code, 400)
        codes = [self.client.post(url, {"handle": f"brand{i}"}).status_code for i in range(4)]
        self.assertEqual(codes[-1], 429)

    def test_no_owner_account_means_busy(self):
        ConnectedAccount.objects.all().update(is_active=False)
        res = self.client.post(reverse("free_instagram_audit"), {"handle": "brand"})
        self.assertEqual(res.status_code, 422)

    def test_unknown_report_404(self):
        self.assertEqual(self.client.get(reverse("free_instagram_audit_report", kwargs={"handle": "nobody"})).status_code, 404)

    def test_audit_page_is_public(self):
        self.assertEqual(self.client.get(reverse("free_instagram_audit")).status_code, 200)


class LinkInBioTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("bio", "bio@example.com", "pw", is_staff=True)
        self.client.force_login(self.user)

    def _post(self, **extra):
        data = {"slug": "MyBrand", "display_name": "My Brand", "bio": "Hi", "theme": "ocean", "is_published": "on",
                "link_title_0": "Shop", "link_url_0": "shop.example.com", "link_title_1": "", "link_url_1": ""}
        data.update(extra)
        return self.client.post(reverse("link_in_bio"), data)

    def test_create_and_view_public_page(self):
        res = self._post()
        self.assertEqual(res.status_code, 302)
        page = BioPage.objects.get(user=self.user)
        self.assertEqual(page.slug, "mybrand")
        self.assertEqual(page.links, [{"title": "Shop", "url": "https://shop.example.com"}])
        self.client.logout()
        public = self.client.get("/@mybrand/")
        self.assertContains(public, "https://shop.example.com")
        self.assertContains(public, "Made with Postzyo")

    def test_rejects_unsafe_links_and_taken_slug(self):
        res = self._post(link_url_0="javascript:alert(1)")
        self.assertEqual(res.status_code, 400)
        other = get_user_model().objects.create_user("o", "o@example.com", "pw")
        BioPage.objects.create(user=other, slug="taken", display_name="O")
        self.assertContains(self._post(slug="taken"), "taken", status_code=400)

    def test_hidden_page_404(self):
        self._post(is_published="")
        self.assertEqual(self.client.get("/@mybrand/").status_code, 404)

    def test_editor_renders(self):
        self.assertEqual(self.client.get(reverse("link_in_bio")).status_code, 200)

    def test_invalid_edit_keeps_live_address(self):
        self._post()
        res = self._post(slug="")  # used to crash building the share link from the bad slug
        self.assertEqual(res.status_code, 400)
        self.assertContains(res, "/@mybrand/", status_code=400)


class FestivalTests(TestCase):
    def test_window(self):
        names = [f["name"] for f in festivals_between(date(2027, 10, 25), 10)]
        self.assertIn("Diwali", names)
        self.assertNotIn("Dussehra", names)
