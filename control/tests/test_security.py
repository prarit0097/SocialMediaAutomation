import io
from unittest import mock

from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import override_settings

from control import security, totp
from control.auth_views import check_code, is_control_state, new_backup_codes
from control.models import AuditLog, OwnerBackupCode, OwnerTOTP

from .helpers import OWNER, OWNER2, TEST_SETTINGS, UA, ControlTestCase, panel_url
from . import test_auth


def _now_code(secret):
    return totp._code_at(secret, totp.current_step())


class HardeningTests(ControlTestCase):
    def test_parallel_guesses_cannot_exceed_limit(self):
        # Attempts are counted BEFORE checking, so a burst can't all slip in under the limit.
        from django.test import RequestFactory

        req = RequestFactory().post("/", HTTP_USER_AGENT=UA)
        allowed = sum(security.consume_attempt(req, OWNER) for _ in range(20))
        self.assertEqual(allowed, 5)
        self.assertTrue(security.is_locked(req, OWNER))

    def test_cache_failure_fails_closed(self):
        from django.test import RequestFactory

        req = RequestFactory().post("/")
        with mock.patch("core.throttle.cache.add", side_effect=RuntimeError):
            self.assertFalse(security.consume_attempt(req, OWNER))
        with mock.patch("control.security.cache.get", side_effect=RuntimeError):
            self.assertTrue(security.is_locked(req, OWNER))

    def test_post_only_endpoints_hide_behind_ip_allowlist(self):
        with self.settings(CONTROL_IP_ALLOWLIST=["10.9.9.9"]):
            self.assertEqual(self.client.get(panel_url("signin/google/")).status_code, 404)
            self.assertEqual(self.client.get(panel_url("signout/")).status_code, 404)

    def test_extra_headers(self):
        resp = self.client.get(panel_url("signin/"))
        self.assertEqual(resp["Cross-Origin-Opener-Policy"], "same-origin")
        self.assertIn("camera=()", resp["Permissions-Policy"])
        self.assertEqual(resp["Referrer-Policy"], "no-referrer")
        self.assertIn("frame-ancestors 'none'", resp["Content-Security-Policy"])

    def test_is_control_state_survives_cache_errors(self):
        with mock.patch("control.auth_views.cache.get", side_effect=RuntimeError):
            self.assertFalse(is_control_state("abc"))

    def test_check_code_reports_method_and_blocks_replay(self):
        device = self.make_device()
        code = _now_code(device.secret)
        self.assertEqual(check_code(OWNER, code), "totp")
        self.assertEqual(check_code(OWNER, code), "")
        backup = new_backup_codes(OWNER)[0]
        self.assertEqual(check_code(OWNER, backup, allow_backup=False), "")
        self.assertEqual(check_code(OWNER, backup), "backup")
        self.assertEqual(check_code(OWNER, backup), "")

    def test_stale_device_row_cannot_reuse_step(self):
        # Simulates the race: another request already advanced last_used_step after we loaded the row.
        device = self.make_device()
        code = _now_code(device.secret)
        OwnerTOTP.objects.filter(pk=device.pk).update(last_used_step=totp.current_step() + 1)
        # verify() said yes against a stale copy of the row; the conditional UPDATE must still refuse.
        with mock.patch("control.auth_views.totp.verify", return_value=totp.current_step()):
            self.assertEqual(check_code(OWNER, code), "")

    def test_logout_rotates_session_key(self):
        self.sign_in()
        before = self.client.session.session_key
        self.client.post(panel_url("signout/"))
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertEqual(self.client.get(panel_url()).status_code, 302)

    def test_stepup_next_rejects_backslash_redirect(self):
        device = self.make_device()
        self.sign_in(stepup_age=10_000)
        session = self.client.session
        session["control_stepup_next"] = panel_url("\\\\evil.example.com")
        session.save()
        resp = self.client.post(panel_url("confirm/"), {"code": _now_code(device.secret)})
        self.assertEqual(resp.url, panel_url())

    def test_stepup_success_clears_failures(self):
        device = self.make_device()
        self.sign_in(stepup_age=10_000)
        self.client.post(panel_url("confirm/"), {"code": "000000"})
        self.client.post(panel_url("confirm/"), {"code": _now_code(device.secret)})
        self.assertEqual(cache.get(security.fail_key_email(OWNER)), None)
        self.assertTrue(AuditLog.objects.filter(action="stepup.ok", details__method="totp").exists())


@override_settings(
    GOOGLE_OAUTH_CLIENT_ID="cid",
    GOOGLE_OAUTH_CLIENT_SECRET="sec",
    GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/",
    CONTROL_GOOGLE_MAX_AGE=300,
    **TEST_SETTINGS,
)
class SignInHardeningTests(test_auth.GoogleFlowTests):
    """Reuses the Google flow helpers; the inherited flow tests run again here too."""

    def test_pending_session_is_bound_to_browser(self):
        self.make_device()
        state, nonce = self._start()
        self._callback(state, self._claims(nonce))
        resp = self.client.get(panel_url("signin/code/"), HTTP_USER_AGENT="other-browser")
        self.assertEqual(resp.url, panel_url("signin/"))

    def test_garbage_claims_are_denied_not_crashing(self):
        state, nonce = self._start()
        self.assertEqual(self._callback(state, self._claims(nonce, exp="soon", auth_time="x")).status_code, 403)

    def test_state_cannot_be_replayed(self):
        self.make_device()
        state, nonce = self._start()
        self._callback(state, self._claims(nonce))
        self.assertEqual(self._callback(state, self._claims(nonce)).status_code, 302)  # handed to the public flow
        self.assertFalse(is_control_state(state))

    def test_confirmed_device_blocks_reenrollment_via_google(self):
        device = self.make_device()
        state, nonce = self._start()
        self._callback(state, self._claims(nonce))
        self.assertEqual(self.client.get(panel_url("signin/setup/")).url, panel_url("signin/code/"))
        self.client.post(panel_url("signin/setup/"), {"code": _now_code(totp.new_secret())})
        self.assertEqual(OwnerTOTP.objects.get(email=OWNER).secret, device.secret)
        self.assertEqual(self.client.get(panel_url()).status_code, 302)

    def test_backup_code_login_is_audited(self):
        self.make_device()
        backup = new_backup_codes(OWNER)[0]
        state, nonce = self._start()
        self._callback(state, self._claims(nonce))
        self.client.post(panel_url("signin/code/"), {"code": backup})
        self.assertTrue(AuditLog.objects.filter(action="login.success", details__method="backup").exists())


class SecurityPageTests(ControlTestCase):
    def test_page_shows_status(self):
        self.make_device()
        new_backup_codes(OWNER)
        self.sign_in()
        resp = self.client.get(panel_url("security/"))
        self.assertContains(resp, "10 left")
        self.assertContains(resp, "Effective security settings")

    def test_regenerate_needs_stepup(self):
        self.make_device()
        self.sign_in(stepup_age=10_000)
        resp = self.client.post(panel_url("security/"), {"action": "regen_codes"})
        self.assertEqual(resp.url, panel_url("confirm/"))
        self.assertEqual(OwnerBackupCode.objects.count(), 0)

    def test_regenerate_shows_codes_once_and_replaces_old(self):
        self.make_device()
        old = new_backup_codes(OWNER)
        self.sign_in()
        resp = self.client.post(panel_url("security/"), {"action": "regen_codes"})
        self.assertEqual(len(resp.context["codes"]), 10)
        self.assertFalse(check_code(OWNER, old[0]))
        self.assertTrue(check_code(OWNER, resp.context["codes"][0]))
        self.assertNotContains(self.client.get(panel_url("security/")), resp.context["codes"][1])

    def test_reenroll_needs_current_device_code(self):
        device = self.make_device()
        backup = new_backup_codes(OWNER)[0]
        self.sign_in()
        for bad in ("000000", backup):
            self.client.post(panel_url("security/"), {"action": "reenroll_start", "current_code": bad})
        self.assertNotIn("control_reenroll", self.client.session)
        # Without a started re-enrollment, confirm does nothing.
        self.client.post(panel_url("security/"), {"action": "reenroll_confirm", "code": "123456"})
        self.assertEqual(OwnerTOTP.objects.get(email=OWNER).secret, device.secret)

    def test_reenroll_flow_replaces_device_and_signs_out_others(self):
        device = self.make_device()
        other = self.client_class()
        other.defaults["HTTP_USER_AGENT"] = UA
        mine = self.client
        self.client = other
        self.sign_in()
        self.client = mine
        self.sign_in()

        resp = self.client.post(panel_url("security/"), {"action": "reenroll_start", "current_code": _now_code(device.secret)})
        new_secret = resp.context["reenroll"]["secret"]
        self.assertNotEqual(new_secret, device.secret)
        self.assertEqual(OwnerTOTP.objects.get(email=OWNER).secret, device.secret)  # old one still active

        resp = self.client.post(panel_url("security/"), {"action": "reenroll_confirm", "code": _now_code(new_secret)})
        self.assertTrue(resp.context["reenrolled"])
        self.assertEqual(OwnerTOTP.objects.get(email=OWNER).secret, new_secret)
        self.assertEqual(self.client.get(panel_url()).status_code, 200)
        self.assertEqual(other.get(panel_url()).status_code, 302)

    def test_signout_everywhere_keeps_this_browser_only(self):
        other = self.client_class()
        other.defaults["HTTP_USER_AGENT"] = UA
        mine = self.client
        self.client = other
        self.sign_in()
        self.client = mine
        self.sign_in()
        self.client.post(panel_url("security/"), {"action": "signout_all"})
        self.assertEqual(self.client.get(panel_url()).status_code, 200)
        self.assertEqual(other.get(panel_url()).status_code, 302)

    def test_signout_is_per_owner(self):
        other = self.client_class()
        other.defaults["HTTP_USER_AGENT"] = UA
        mine = self.client
        self.client = other
        self.sign_in(OWNER2)
        self.client = mine
        self.sign_in()
        self.client.post(panel_url("security/"), {"action": "signout_all"})
        self.assertEqual(other.get(panel_url()).status_code, 200)

    def test_lockouts_listed_and_unlocked(self):
        self.sign_in()
        cache.set(security.fail_key_email(OWNER), 9, 600)
        cache.set(security.fail_key_ip("203.0.113.7"), 9, 600)
        AuditLog.objects.create(action="login.denied", success=False, ip="203.0.113.7")
        resp = self.client.get(panel_url("security/"))
        self.assertContains(resp, "203.0.113.7")
        self.assertContains(resp, "Locked")
        self.client.post(panel_url("security/"), {"action": "unlock", "kind": "ip", "value": "203.0.113.7"})
        self.client.post(panel_url("security/"), {"action": "unlock", "kind": "email", "value": OWNER})
        self.assertIsNone(cache.get(security.fail_key_ip("203.0.113.7")))
        self.assertIsNone(cache.get(security.fail_key_email(OWNER)))

    def test_unlock_rejects_unknown_kinds(self):
        self.sign_in()
        cache.set("other_key", 1, 600)
        self.client.post(panel_url("security/"), {"action": "unlock", "kind": "raw", "value": "other_key"})
        self.assertEqual(cache.get("other_key"), 1)


class AuditPageTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        AuditLog.objects.create(actor_email=OWNER, action="users.delete", target="a@example.com")
        AuditLog.objects.create(actor_email="x@example.net", action="login.denied", target="=HYPERLINK(1)", success=False)

    def test_requires_panel_session(self):
        self.assertEqual(self.client.get(panel_url("audit/")).status_code, 302)

    def test_filters(self):
        self.sign_in()
        rows = lambda **q: list(self.client.get(panel_url("audit/"), q).context["page"])  # noqa: E731
        self.assertEqual([r.action for r in rows(action="login.")], ["login.denied"])
        self.assertEqual([r.action for r in rows(success="yes", actor=OWNER)], ["users.delete"])
        self.assertEqual([r.action for r in rows(q="a@example")], ["users.delete"])
        self.assertEqual(rows(since="2999-01-01"), [])
        self.assertEqual(len(rows(since="2000-01-01", until="2999-01-01")), 2)
        self.assertEqual(len(rows(since="garbage")), 2)

    def test_pagination(self):
        AuditLog.objects.bulk_create([AuditLog(action="bulk.x") for _ in range(60)])
        self.sign_in()
        page2 = self.client.get(panel_url("audit/"), {"action": "bulk.", "page": 2}).context["page"]
        self.assertEqual(len(page2), 10)

    def test_csv_export_escapes_formulas_and_is_audited(self):
        self.sign_in()
        resp = self.client.get(panel_url("audit/"), {"export": "csv", "success": "no"})
        body = resp.content.decode()
        self.assertIn("'=HYPERLINK(1)", body)
        self.assertNotIn("users.delete", body)
        self.assertTrue(AuditLog.objects.filter(action="audit.export", success=True).exists())

    def test_no_way_to_change_entries(self):
        self.sign_in()
        count = AuditLog.objects.count()
        self.assertEqual(self.client.post(panel_url("audit/"), {"delete": "1"}).status_code, 405)
        self.assertEqual(AuditLog.objects.count(), count)


class CommandTests(ControlTestCase):
    def test_control_url(self):
        out = io.StringIO()
        call_command("control_url", stdout=out)
        self.assertTrue(out.getvalue().strip().endswith(panel_url("signin/")))

    def test_reset_totp(self):
        self.make_device()
        new_backup_codes(OWNER)
        self.sign_in()
        call_command("control_reset_totp", OWNER.upper(), stdout=io.StringIO())
        self.assertFalse(OwnerTOTP.objects.filter(email=OWNER).exists())
        self.assertFalse(OwnerBackupCode.objects.filter(email=OWNER).exists())
        self.assertTrue(AuditLog.objects.filter(actor_email="server", action="security.totp_reset", target=OWNER).exists())
        self.assertEqual(self.client.get(panel_url()).status_code, 302)  # existing sessions ended

    def test_reset_totp_rejects_non_owner(self):
        with self.assertRaises(CommandError):
            call_command("control_reset_totp", "someone@example.net", stdout=io.StringIO())

    def test_unlock(self):
        cache.set(security.fail_key_email(OWNER), 9, 600)
        cache.set(security.fail_key_ip("198.51.100.4"), 9, 600)
        call_command("control_unlock", stdout=io.StringIO())
        self.assertIsNone(cache.get(security.fail_key_email(OWNER)))
        cache.set(security.fail_key_ip("198.51.100.4"), 9, 600)
        call_command("control_unlock", "--ip", "198.51.100.4", stdout=io.StringIO())
        self.assertIsNone(cache.get(security.fail_key_ip("198.51.100.4")))
        self.assertTrue(AuditLog.objects.filter(actor_email="server", action="security.unlock").exists())
