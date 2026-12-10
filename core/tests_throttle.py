from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, override_settings

from .throttle import client_ip, is_login_locked, note_login_failure, reset_login_failures


class ClientIPTests(SimpleTestCase):
    @override_settings(TRUST_REVERSE_PROXY=True, TRUSTED_PROXY_HOPS=2)
    def test_two_proxies_select_client_from_the_trusted_suffix(self):
        for forwarded in ("192.0.2.20, 192.0.2.30", "192.0.2.10, 192.0.2.20, 192.0.2.30"):
            with self.subTest(forwarded=forwarded):
                request = RequestFactory().get("/", HTTP_X_FORWARDED_FOR=forwarded, REMOTE_ADDR="192.0.2.40")
                self.assertEqual(client_ip(request), "192.0.2.20")

    @override_settings(TRUST_REVERSE_PROXY=True, TRUSTED_PROXY_HOPS=2)
    def test_incomplete_forwarded_chain_uses_direct_peer(self):
        request = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="192.0.2.30", REMOTE_ADDR="192.0.2.40")
        self.assertEqual(client_ip(request), "192.0.2.40")

    @override_settings(TRUST_REVERSE_PROXY=False)
    def test_untrusted_proxy_settings_uses_direct_peer(self):
        request = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="192.0.2.20, 192.0.2.30", REMOTE_ADDR="192.0.2.40")
        self.assertEqual(client_ip(request), "192.0.2.40")


@override_settings(LOGIN_FAILURE_LIMIT=3, LOGIN_USER_FAILURE_LIMIT=3, LOGIN_FAILURE_WINDOW_SECONDS=900, TRUST_REVERSE_PROXY=False)
class LoginLockoutTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def _req(self, ip):
        return RequestFactory().post("/login/", REMOTE_ADDR=ip)

    def test_username_lock_applies_across_ips(self):
        for i in range(3):
            note_login_failure(self._req(f"192.0.2.{i + 1}"), "Victim")
        self.assertTrue(is_login_locked(self._req("192.0.2.99"), "victim"))
        self.assertFalse(is_login_locked(self._req("192.0.2.99"), "someone-else"))

    def test_ip_lock_applies_across_usernames(self):
        for i in range(3):
            note_login_failure(self._req("192.0.2.1"), f"user{i}")
        self.assertTrue(is_login_locked(self._req("192.0.2.1"), "fresh"))

    def test_reset_clears_only_that_username_and_ip(self):
        for _ in range(3):
            note_login_failure(self._req("192.0.2.1"), "alice")
            note_login_failure(self._req("192.0.2.2"), "bob")
        reset_login_failures(self._req("192.0.2.1"), "alice")
        self.assertFalse(is_login_locked(self._req("192.0.2.1"), "alice"))
        self.assertTrue(is_login_locked(self._req("192.0.2.3"), "bob"))
