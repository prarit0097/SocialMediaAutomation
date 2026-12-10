from django.utils import timezone

from control.models import AuditLog, ContentOverride

from .helpers import ControlTestCase, panel_url

BUILTIN = "schedule-facebook-instagram-posts"


def article_post(**extra):
    data = {
        "title": "Edited guide title",
        "description": "Edited description",
        "image": "dashboard/landing/calendar-desktop.webp",
        "image_url": "",
        "image_alt": "Edited alt text",
        "image_caption": "Edited caption",
        "published": "2026-12-01",
        "sections": "## First step\nDo this.\n\nThen that.\n## Second step\nFinish.",
    }
    data.update(extra)
    return data


class LegalTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.sign_in()

    def post_legal(self, **extra):
        data = {
            "eyebrow": "Legal | Privacy",
            "title": "Panel Privacy Policy",
            "last_updated": "11 December 2026",
            "intro": "Panel intro",
            "sections": "## Panel heading\nPoint one\nPoint <script>alert(1)</script>\n## Second\nAnother point",
            "action": "save",
        }
        data.update(extra)
        return self.client.post(panel_url("legal/privacy_policy/"), data)

    def test_list_and_editor_render_builtin(self):
        self.assertContains(self.client.get(panel_url("legal/")), "Terms of Service")
        resp = self.client.get(panel_url("legal/terms/"))
        self.assertContains(resp, "## ")
        self.assertEqual(self.client.get(panel_url("legal/nope/")).status_code, 404)

    def test_override_renders_escaped_and_reset_restores(self):
        self.assertEqual(self.post_legal().status_code, 302)
        page = self.client.get("/privacy-policy/")
        self.assertContains(page, "Panel Privacy Policy")
        self.assertContains(page, "Point one")
        self.assertContains(page, "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotContains(page, "<script>alert(1)")
        self.assertNotContains(page, "Information We Collect")
        self.assertTrue(AuditLog.objects.filter(action="legal.update", target="legal:privacy_policy").exists())

        self.client.post(panel_url("legal/privacy_policy/"), {"action": "reset", "confirm": "yes"})
        self.assertFalse(ContentOverride.objects.filter(key="legal:privacy_policy").exists())
        self.assertContains(self.client.get("/privacy-policy/"), "Information We Collect")
        self.assertTrue(AuditLog.objects.filter(action="legal.reset").exists())

    def test_preview_does_not_save_and_bad_sections_rejected(self):
        resp = self.post_legal(action="preview")
        self.assertContains(resp, "Preview (not saved)")
        self.assertFalse(ContentOverride.objects.exists())
        resp = self.post_legal(sections="no heading here")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "## ")
        self.assertFalse(ContentOverride.objects.exists())

    def test_change_needs_fresh_stepup(self):
        self.sign_in(stepup_age=10_000)
        resp = self.post_legal()
        self.assertEqual(resp.url, panel_url("confirm/"))
        self.assertFalse(ContentOverride.objects.exists())


class BlogTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.sign_in()

    def test_edit_builtin_shows_on_article_index_and_sitemap(self):
        resp = self.client.post(panel_url(f"blog/{BUILTIN}/edit/"), article_post(title="Edited <b>guide</b>"))
        self.assertEqual(resp.status_code, 302)
        page = self.client.get(f"/blog/{BUILTIN}/")
        self.assertContains(page, "Edited &lt;b&gt;guide&lt;/b&gt;")
        self.assertContains(page, "<p>Do this.</p>", html=True)
        self.assertContains(page, "calendar-desktop.webp")
        self.assertContains(self.client.get("/blog/"), "Edited &lt;b&gt;guide&lt;/b&gt;")
        self.assertContains(self.client.get("/sitemap.xml"), "2026-12-01")
        self.assertTrue(AuditLog.objects.filter(action="blog.update", target=f"blog:{BUILTIN}").exists())

    def test_hide_404s_and_leaves_sitemap_and_related(self):
        self.client.post(panel_url(f"blog/{BUILTIN}/action/"), {"action": "hide"})
        self.assertEqual(self.client.get(f"/blog/{BUILTIN}/").status_code, 404)
        self.assertNotContains(self.client.get("/sitemap.xml"), f"/blog/{BUILTIN}/")
        self.assertNotContains(self.client.get("/blog/"), f"/blog/{BUILTIN}/")
        # text-only guide lists this one as related; it must drop the hidden link
        self.assertNotContains(self.client.get("/blog/schedule-text-only-facebook-page-post/"), f"/blog/{BUILTIN}/")
        self.assertTrue(AuditLog.objects.filter(action="blog.hide").exists())
        self.client.post(panel_url(f"blog/{BUILTIN}/action/"), {"action": "unhide"})
        self.assertEqual(self.client.get(f"/blog/{BUILTIN}/").status_code, 200)

    def test_new_article_appears_then_delete(self):
        resp = self.client.post(panel_url("blog/new/"), article_post(slug="panel-guide", title="Panel guide"))
        self.assertEqual(resp.status_code, 302)
        self.assertContains(self.client.get("/blog/panel-guide/"), "Panel guide")
        self.assertContains(self.client.get("/blog/"), "/blog/panel-guide/")
        self.assertContains(self.client.get("/sitemap.xml"), "/blog/panel-guide/")
        self.assertTrue(AuditLog.objects.filter(action="blog.create", target="blog:panel-guide").exists())

        dup = self.client.post(panel_url("blog/new/"), article_post(slug=BUILTIN))
        self.assertContains(dup, "already exists")
        bad = self.client.post(panel_url("blog/new/"), article_post(slug="Bad slug!"))
        self.assertEqual(bad.status_code, 200)

        self.client.post(panel_url("blog/panel-guide/action/"), {"action": "delete", "confirm": "yes"})
        self.assertEqual(self.client.get("/blog/panel-guide/").status_code, 404)
        self.assertTrue(AuditLog.objects.filter(action="blog.delete").exists())

    def test_builtin_cannot_be_deleted_only_reset(self):
        self.client.post(panel_url(f"blog/{BUILTIN}/edit/"), article_post())
        resp = self.client.post(panel_url(f"blog/{BUILTIN}/action/"), {"action": "delete", "confirm": "yes"})
        self.assertEqual(resp.status_code, 404)
        self.client.post(panel_url(f"blog/{BUILTIN}/action/"), {"action": "reset", "confirm": "yes"})
        self.assertNotContains(self.client.get(f"/blog/{BUILTIN}/"), "Edited guide title")

    def test_image_url_must_be_https(self):
        resp = self.client.post(panel_url(f"blog/{BUILTIN}/edit/"), article_post(image="", image_url="javascript:alert(1)"))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ContentOverride.objects.exists())
        self.client.post(panel_url(f"blog/{BUILTIN}/edit/"), article_post(image="", image_url="https://cdn.example.com/a.png"))
        self.assertContains(self.client.get(f"/blog/{BUILTIN}/"), 'src="https://cdn.example.com/a.png"')

    def test_change_needs_fresh_stepup(self):
        self.sign_in(stepup_age=10_000)
        resp = self.client.post(panel_url(f"blog/{BUILTIN}/action/"), {"action": "hide"})
        self.assertEqual(resp.url, panel_url("confirm/"))
        self.assertFalse(ContentOverride.objects.exists())

    def test_list_pages_render(self):
        self.assertContains(self.client.get(panel_url("blog/")), BUILTIN)
        self.assertContains(self.client.get(panel_url("blog/new/")), "New guide")
        self.assertContains(self.client.get(panel_url(f"blog/{BUILTIN}/edit/")), "## Connect the Page")


class PublicContentQueryAndSeoTests(ControlTestCase):
    def test_blog_article_reads_overrides_once(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(f"/blog/{BUILTIN}/").status_code, 200)
        blog_reads = [q for q in ctx.captured_queries if "contentoverride" in q["sql"] and "blog:" in q["sql"]]
        self.assertEqual(len(blog_reads), 1)

    def test_sitemap_lastmod_uses_newer_legal_edit(self):
        ContentOverride.objects.create(key="legal:terms", data={"title": "T"})
        body = self.client.get("/sitemap.xml").content.decode()
        today = timezone.localdate().isoformat()
        self.assertRegex(body, rf"/terms/</loc>\s*<lastmod>{today}</lastmod>")
        self.assertRegex(body, r"/privacy-policy/</loc>\s*<lastmod>2026-03-19</lastmod>")

    def test_json_ld_description_follows_seo_override(self):
        from control.templatetags import sitetext

        ContentOverride.objects.create(key="text:seo.landing.description", data={"value": "Owner description"})
        sitetext.invalidate()
        page = self.client.get("/").content.decode()
        self.assertIn('"description": "Owner description"', page)
        self.assertIn('content="Owner description"', page)
