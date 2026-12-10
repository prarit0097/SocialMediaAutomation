from unittest import mock

from django.core.cache import cache
from django.template import Context, Template
from django.test import RequestFactory
from django.urls import reverse

from control.models import AuditLog, ContentOverride
from control.templatetags import sitetext
from control.views_texts import discover_keys

from .helpers import OWNER, ControlTestCase, panel_url


def set_text(key, value):
    ContentOverride.objects.update_or_create(key=f"text:{key}", defaults={"data": {"value": value}})
    sitetext.invalidate()


class SiteTextTagTests(ControlTestCase):
    def render(self, source, **ctx):
        request = RequestFactory().get("/")
        return Template("{% load sitetext %}" + source).render(Context({"request": request, **ctx}))

    def test_default_rendering_is_unchanged(self):
        self.assertEqual(self.render('<p>{% sitetext "x.a" %}Hi {{ n }} & co{% endsitetext %}</p>', n=3), "<p>Hi 3 & co</p>")
        self.assertEqual(self.render('<img alt="{% sitetext_value "x.alt" "A’s logo" %}">'), '<img alt="A’s logo">')

    def test_override_is_escaped_and_fills_only_known_placeholders(self):
        set_text("x.a", "<script>alert(1)</script>\n{n} days {request.method}")
        set_text("x.alt", '"><script>x</script>')
        out = self.render('{% sitetext "x.a" %}{{ n }} days{% endsitetext %}|{% sitetext_value "x.alt" "d" %}', n=7)
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;<br>7 days {request.method}", out)
        self.assertIn("&quot;&gt;&lt;script&gt;", out)

    def test_query_count_does_not_grow_with_tags(self):
        set_text("x.k0", "zero")
        many = "".join(f'{{% sitetext "x.k{i}" %}}d{i}{{% endsitetext %}}' for i in range(60))
        cache.clear()
        with self.assertNumQueries(1):
            out = self.render(many)
        self.assertTrue(out.startswith("zerod1d2"))
        with self.assertNumQueries(0):  # cached until the next edit
            self.render(many)


    def test_attribute_value_has_no_br(self):
        set_text("x.alt", "line one\r\nline two")
        self.assertEqual(self.render('<img alt="{% sitetext_value "x.alt" "d" %}">'), '<img alt="line one line two">')

    def test_stale_snapshot_cannot_outlive_invalidate(self):
        set_text("x.a", "old")
        self.assertEqual(sitetext.load_overrides()["x.a"], "old")
        stale_key = sitetext._data_key()
        ContentOverride.objects.filter(key="text:x.a").update(data={"value": "new"})
        sitetext.invalidate()
        cache.set(stale_key, {"x.a": "old"})  # a slow reader re-caching what it read before the edit
        self.assertEqual(sitetext.load_overrides()["x.a"], "new")

    def test_cache_error_still_reads_database(self):
        set_text("x.a", "from db")
        with mock.patch.object(sitetext.cache, "get", side_effect=ConnectionError("down")):
            self.assertEqual(sitetext.load_overrides(), {"x.a": "from db"})


class PublicPageTextTests(ControlTestCase):
    def test_landing_defaults_and_override(self):
        response = self.client.get(reverse("landing"))
        self.assertContains(response, '<h1 id="landing-title">Schedule Facebook and Instagram posts in one place</h1>', html=False)
        self.assertContains(response, "Try Postzyo free for ")
        set_text("landing.hero.title", "Brand <new> title")
        set_text("landing.hero.trial_note", "Free for {trial_days} days!")
        set_text("seo.landing.title", "Owner title")
        response = self.client.get(reverse("landing"))
        self.assertContains(response, '<h1 id="landing-title">Brand &lt;new&gt; title</h1>', html=False)
        self.assertNotContains(response, "Schedule Facebook and Instagram posts in one place")
        self.assertRegex(response.content.decode(), r"Free for \d+ days!")
        self.assertContains(response, "<title>Owner title</title>", html=False)

    def test_discovery_finds_keys_on_every_page(self):
        keys = discover_keys()
        self.assertEqual(keys["landing.hero.title"], "Schedule Facebook and Instagram posts in one place")
        self.assertEqual(keys["landing.hero.trial_note"], "Try Postzyo free for {trial_days} days. Sign up with Google.")
        for key in ("landing.hero.image_alt", "pricing.hero.title", "help.faq.q1", "login.title", "signup.title",
                    "assistant.welcome", "header.public.signup", "seo.landing.description"):
            self.assertIn(key, keys)


class TextsPanelTests(ControlTestCase):
    def test_requires_panel_session(self):
        self.assertEqual(self.client.get(panel_url("texts/")).status_code, 302)

    def test_list_and_search(self):
        self.sign_in()
        response = self.client.get(panel_url("texts/"))
        self.assertContains(response, "landing.hero.title")
        response = self.client.get(panel_url("texts/") + "?q=razorpay")
        self.assertContains(response, "help.faq.a3")
        self.assertNotContains(response, "landing.hero.title")

    def test_update_and_reset_are_audited(self):
        self.sign_in()
        response = self.client.post(panel_url("texts/save/"), {"key": "landing.hero.title", "value": "New title", "action": "save"})
        self.assertEqual(response.status_code, 302)
        row = ContentOverride.objects.get(key="text:landing.hero.title")
        self.assertEqual((row.data, row.updated_by), ({"value": "New title"}, OWNER))
        self.assertTrue(AuditLog.objects.filter(action="texts.update", target="landing.hero.title").exists())
        self.assertContains(self.client.get(reverse("landing")), "New title")

        self.client.post(panel_url("texts/save/"), {"key": "landing.hero.title", "action": "reset"})
        self.assertFalse(ContentOverride.objects.filter(key="text:landing.hero.title").exists())
        self.assertTrue(AuditLog.objects.filter(action="texts.reset", target="landing.hero.title").exists())
        self.assertContains(self.client.get(reverse("landing")), "Schedule Facebook and Instagram posts in one place")

    def test_unknown_key_rejected(self):
        self.sign_in()
        self.client.post(panel_url("texts/save/"), {"key": "nope.key", "value": "x"})
        self.assertFalse(ContentOverride.objects.exists())

    def test_stale_stepup_blocks_change(self):
        self.sign_in(stepup_age=10_000)
        response = self.client.post(panel_url("texts/save/"), {"key": "landing.hero.title", "value": "x"})
        self.assertRedirects(response, reverse("control:stepup"), fetch_redirect_response=False)
        self.assertFalse(ContentOverride.objects.exists())
