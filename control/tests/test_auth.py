import base64
import json
import time
from unittest import mock

from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from control import security, totp
from control.auth_views import check_code, new_backup_codes
from control.models import AuditLog, OwnerTOTP

from .helpers import OWNER, TEST_SETTINGS, UA, ControlTestCase, panel_url


def _id_token(**claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"x.{body}.sig"


class TotpTests(ControlTestCase):
    def test_rfc6238_vector(self):
        secret = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual(totp._code_at(secret, 59 // 30), "287082")

    def test_replay_is_rejected(self):
        secret = totp.new_secret()
        code = totp._code_at(secret, totp.current_step())
        step = totp.verify(secret, code)
        self.assertIsNotNone(step)
        self.assertIsNone(totp.verify(secret, code, last_used_step=step))

    def test_backup_code_is_single_use(self):
        self.make_device()
        codes = new_backup_codes(OWNER)
        self.assertTrue(check_code(OWNER, codes[0]))
        self.assertFalse(check_code(OWNER, codes[0]))


class PanelGateTests(ControlTestCase):
    def test_anonymous_is_sent_to_signin(self):
        resp = self.client.get(panel_url())
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, panel_url("signin/"))

    def test_owner_session_opens_dashboard_with_hardened_headers(self):
        self.sign_in()
        resp = self.client.get(panel_url())
        self.assertEqual(resp.status_code, 200)
        self.assertIn("no-store", resp["Cache-Control"])
        self.assertEqual(resp["X-Frame-Options"], "DENY")
        self.assertIn("noindex", resp["X-Robots-Tag"])

    def test_session_for_non_owner_is_rejected(self):
        self.sign_in("someone@else.com")
        self.assertEqual(self.client.get(panel_url()).status_code, 302)

    def test_other_browser_cannot_reuse_session(self):
        self.sign_in()
        self.assertEqual(self.client.get(panel_url(), HTTP_USER_AGENT="other-browser").status_code, 302)

    def test_idle_timeout(self):
        self.sign_in()
        session = self.client.session
        data = session[security.SESSION_KEY]
        data["last_seen"] -= 10_000
        session[security.SESSION_KEY] = data
        session.save()
        self.assertEqual(self.client.get(panel_url()).status_code, 302)

    def test_ip_allowlist_hides_panel(self):
        with self.settings(CONTROL_IP_ALLOWLIST=["10.9.9.9"]):
            self.sign_in()
            self.assertEqual(self.client.get(panel_url()).status_code, 404)
            self.assertEqual(self.client.get(panel_url("signin/")).status_code, 404)

    def test_stock_admin_is_gone(self):
        self.assertEqual(self.client.get("/admin/").status_code, 404)


@override_settings(
    GOOGLE_OAUTH_CLIENT_ID="cid",
    GOOGLE_OAUTH_CLIENT_SECRET="sec",
    GOOGLE_OAUTH_REDIRECT_URI="http://testserver/signup/google/callback/",
    CONTROL_GOOGLE_MAX_AGE=300,
    **TEST_SETTINGS,
)
class GoogleFlowTests(ControlTestCase):
    def _start(self):
        resp = self.client.post(panel_url("signin/google/"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("max_age=", resp.url)
        state = self.client.session["google_oauth_state"]
        nonce = cache.get(f"google_oauth_state:{state}")["nonce"]
        return state, nonce

    def _callback(self, state, claims):
        token_resp = mock.Mock(status_code=200, content=b"x")
        token_resp.json.return_value = {"id_token": _id_token(**claims)}
        with mock.patch("control.auth_views.requests.post", return_value=token_resp):
            return self.client.get("/signup/google/callback/", {"code": "c", "state": state})

    def _claims(self, nonce, **over):
        base = {
            "iss": "https://accounts.google.com", "aud": "cid", "exp": time.time() + 600, "nonce": nonce,
            "email": OWNER, "email_verified": True, "auth_time": time.time(),
        }
        base.update(over)
        return base

    def test_owner_goes_to_enrollment_then_code(self):
        state, nonce = self._start()
        resp = self._callback(state, self._claims(nonce))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, panel_url("signin/code/"))
        resp = self.client.get(resp.url)
        self.assertEqual(resp.url, panel_url("signin/setup/"))
        page = self.client.get(resp.url)
        device = OwnerTOTP.objects.get(email=OWNER)
        self.assertContains(page, device.secret)
        done = self.client.post(panel_url("signin/setup/"), {"code": totp._code_at(device.secret, totp.current_step())})
        self.assertEqual(done.status_code, 200)
        self.assertContains(done, "backup codes")
        self.assertEqual(self.client.get(panel_url()).status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="login.success", actor_email=OWNER).exists())

    def test_non_owner_is_denied_and_logged(self):
        state, nonce = self._start()
        resp = self._callback(state, self._claims(nonce, email="intruder@example.net"))
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(AuditLog.objects.filter(action="login.denied", success=False).exists())
        self.assertEqual(self.client.get(panel_url()).status_code, 302)

    def test_bad_tokens_are_denied(self):
        for over in ({"email_verified": False}, {"nonce": "bad"}, {"aud": "other"}, {"auth_time": time.time() - 3600}):
            cache.clear()
            state, nonce = self._start()
            claims = self._claims(nonce)
            claims.update(over)
            self.assertEqual(self._callback(state, claims).status_code, 403, over)

    def test_wrong_codes_lock_out(self):
        device = self.make_device()
        state, nonce = self._start()
        self._callback(state, self._claims(nonce))
        for _ in range(5):
            self.client.post(panel_url("signin/code/"), {"code": "000000"})
        good = totp._code_at(device.secret, totp.current_step())
        resp = self.client.post(panel_url("signin/code/"), {"code": good})
        self.assertContains(resp, "Too many attempts")
        self.assertEqual(self.client.get(panel_url()).status_code, 302)

    def test_regular_signup_flow_is_untouched(self):
        resp = self.client.get("/signup/google/callback/", {"code": "c", "state": "not-a-panel-state"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/signup/", resp.url)


class GoogleOldSessionTests(GoogleFlowTests):
    """Default (max_age off): an owner whose Google sign-in is hours old still gets to the code step."""

    def test_old_google_sign_in_is_accepted_when_max_age_is_off(self):
        with self.settings(CONTROL_GOOGLE_MAX_AGE=0):
            resp = self.client.post(panel_url("signin/google/"))
            self.assertNotIn("max_age=", resp.url)
            state = self.client.session["google_oauth_state"]
            nonce = cache.get(f"google_oauth_state:{state}")["nonce"]
            resp = self._callback(state, self._claims(nonce, auth_time=time.time() - 86400))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, panel_url("signin/code/"))


class StepUpTests(ControlTestCase):
    def test_stale_stepup_redirects_post_to_confirm(self):
        @security.stepup_required
        def sensitive(request):
            return HttpResponse("done")

        self.sign_in(stepup_age=10_000)
        request = RequestFactory().post(panel_url("x/"), HTTP_USER_AGENT=UA)
        request.session = self.client.session
        resp = sensitive(request)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, panel_url("confirm/"))

        self.sign_in()
        request.session = self.client.session
        self.assertEqual(sensitive(request).content, b"done")


class StepUpReplayTests(ControlTestCase):
    def test_interrupted_post_is_offered_again_after_the_code(self):
        device = self.make_device()
        self.sign_in(stepup_age=10_000)
        session = self.client.session
        session["control_stepup_next"] = panel_url("users/1/action/")
        from core.fields import encrypt_text

        session["control_stepup_replay"] = encrypt_text(json.dumps([["action", "extend"], ["days", "30"]]))
        session.save()
        code = totp._code_at(device.secret, totp.current_step())
        resp = self.client.post(panel_url("confirm/"), {"code": code})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f'action="{panel_url("users/1/action/")}"')
        self.assertContains(resp, 'name="days" value="30"')
        self.assertNotIn("control_stepup_replay", self.client.session)
