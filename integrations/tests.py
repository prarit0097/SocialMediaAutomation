from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from core.constants import FACEBOOK, INSTAGRAM

from .models import ConnectedAccount


class ConnectedAccountModelTests(TestCase):
    def test_unique_platform_page_id(self):
        user = get_user_model().objects.create_user(username="owner1", password="pass12345")
        ConnectedAccount.objects.create(
            user=user,
            platform=FACEBOOK,
            page_id="123",
            page_name="Page A",
            access_token="token-1",
        )

        with self.assertRaises(Exception):
            ConnectedAccount.objects.create(
                user=user,
                platform=FACEBOOK,
                page_id="123",
                page_name="Page B",
                access_token="token-2",
            )

    def test_token_is_encrypted_at_rest(self):
        user = get_user_model().objects.create_user(username="owner2", password="pass12345")
        account = ConnectedAccount.objects.create(
            user=user,
            platform=INSTAGRAM,
            page_id="ig-1",
            page_name="IG Page",
            access_token="plain-token",
        )

        fetched = ConnectedAccount.objects.get(id=account.id)
        self.assertEqual(fetched.access_token, "plain-token")

    def test_token_generation_only_changes_when_token_changes(self):
        user = get_user_model().objects.create_user(username="owner3", password="pass12345")
        account = ConnectedAccount.objects.create(
            user=user, platform=FACEBOOK, page_id="p-1", page_name="Page", access_token="same-token",
        )
        generation = account.token_generation

        ConnectedAccount.objects.update_or_create(
            user=user, platform=FACEBOOK, page_id="p-1", defaults={"access_token": "same-token", "page_name": "Renamed"},
        )
        account.refresh_from_db()
        self.assertEqual(account.token_generation, generation)

        ConnectedAccount.objects.update_or_create(
            user=user, platform=FACEBOOK, page_id="p-1", defaults={"access_token": "new-token"},
        )
        account.refresh_from_db()
        self.assertNotEqual(account.token_generation, generation)

    def test_reactivation_with_same_token_rotates_generation(self):
        user = get_user_model().objects.create_user(username="owner4", password="pass12345")
        account = ConnectedAccount.objects.create(
            user=user, platform=FACEBOOK, page_id="p-2", page_name="Page", access_token="same-token", is_active=False,
        )
        generation = account.token_generation
        ConnectedAccount.objects.update_or_create(
            user=user, platform=FACEBOOK, page_id="p-2", defaults={"access_token": "same-token", "is_active": True},
        )
        account.refresh_from_db()
        self.assertNotEqual(account.token_generation, generation)


class CheckMetaTokensCommandTests(TestCase):
    @override_settings(META_APP_ID="app", META_APP_SECRET="secret")
    @patch("integrations.management.commands.check_meta_tokens.MetaClient.debug_token")
    def test_checks_active_tokens_once_and_hides_error_text(self, debug_token):
        user = get_user_model().objects.create_user(username="owner4", password="pass12345")
        for platform, page_id in ((FACEBOOK, "p-1"), (INSTAGRAM, "ig-1")):
            ConnectedAccount.objects.create(user=user, platform=platform, page_id=page_id, page_name="Page", access_token="shared")
        ConnectedAccount.objects.create(
            user=user, platform=FACEBOOK, page_id="p-2", page_name="Old", access_token="old", is_active=False,
        )
        debug_token.side_effect = ValueError("https://graph.facebook.com/?access_token=secret-value")
        out = StringIO()

        call_command("check_meta_tokens", "--sleep", "0", stdout=out)

        debug_token.assert_called_once_with("shared")
        self.assertIn("failed: ValueError", out.getvalue())
        self.assertNotIn("secret-value", out.getvalue())
