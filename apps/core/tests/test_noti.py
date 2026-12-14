# Copyright (C) 2026 David Byers dba Byers Brands
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Unit tests for Phase 4B-2: canonical Layer 1 iyou_noti bell & Path A pubkey sync."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.core import noti_client
from apps.core.auth import MyOIDCAuthenticationBackend
from apps.core.auth_pkce import PKCEOIDCAuthenticationCallbackView
from apps.core.models import UserLinkDeck

UserModel = get_user_model()

VALID_SECP256K1_HEX = "a1" * 32
VALID_SECP256K1_UPPER = ("B2" * 32)
TEST_BELL_SECRET = "test-bell-signing-secret-phase-4b2"
TEST_DID_KEY = "did:key:z6Mknotitestuser000000000000000000000000000001"
TEST_DID_WEB = "did:web:iyou.me:users:notitest1"


def _decode_bell_token(token: str, secret: str) -> dict:
    payload_b64, sig_b64 = token.split(".", 1)
    expected_sig = base64.urlsafe_b64encode(
        hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    ).rstrip(b"=").decode("ascii")
    assert hmac.compare_digest(sig_b64, expected_sig), "HMAC-SHA256 signature mismatch"
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    return json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))


class Layer1NotificationBellHeaderTests(TestCase):
    def setUp(self):
        self.user = UserModel.objects.create_user(username=TEST_DID_KEY)
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            handle="notipilot",
            display_name="Noti Pilot",
            nostr_pubkey=VALID_SECP256K1_HEX,
        )

    @override_settings(
        NOTI_BASE_URL="https://noti.iyou.me",
        NOTI_BELL_TOKEN_SECRET=TEST_BELL_SECRET,
        IYOU_LINK_BY_DID_ENABLED=False,
    )
    def test_header_renders_canonical_bell_with_token_for_l1_session(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["derivation_level"] = 1
        session["active_persona_level"] = 1
        session.save()

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")

        self.assertIn('id="notification-bell-btn"', body)
        self.assertIn('id="notification-bell-badge"', body)
        self.assertIn('id="notification-drawer"', body)
        # Exactly one canonical #notification-drawer (no duplicate legacy drawer)
        self.assertEqual(body.count('id="notification-drawer"'), 1)
        self.assertNotIn('id="notification-drawer-backdrop"', body)
        self.assertNotIn("toggleNotificationDrawer()", body)
        self.assertIn('data-noti-base-url="https://noti.iyou.me"', body)
        self.assertIn(f'data-noti-did="{TEST_DID_KEY}"', body)
        self.assertIn("notification_bell.js", body)
        self.assertIn("has-mobile-bottom-nav", body)

        token = response.context["noti_bell_token"]
        self.assertTrue(token)
        self.assertIn(f'data-noti-token="{token}"', body)
        self.assertTrue(response.context["noti_enabled"])

        decoded = _decode_bell_token(token, TEST_BELL_SECRET)
        self.assertEqual(decoded["did"], TEST_DID_KEY)
        self.assertEqual(decoded["level"], 1)

    @override_settings(
        NOTI_BASE_URL="https://noti.iyou.me",
        NOTI_BELL_TOKEN_SECRET=TEST_BELL_SECRET,
        IYOU_LINK_BY_DID_ENABLED=False,
    )
    def test_header_renders_bell_token_with_level_for_l2_session(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["derivation_level"] = 2
        session["active_persona_level"] = 2
        session.save()

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        token = response.context["noti_bell_token"]
        self.assertTrue(token)
        self.assertContains(response, f'data-noti-token="{token}"')
        decoded = _decode_bell_token(token, TEST_BELL_SECRET)
        self.assertEqual(decoded["did"], TEST_DID_KEY)
        self.assertEqual(decoded["level"], 2)

    @override_settings(
        NOTI_BASE_URL="https://noti.iyou.me",
        NOTI_BELL_TOKEN_SECRET=TEST_BELL_SECRET,
        IYOU_LINK_BY_DID_ENABLED=False,
    )
    def test_header_omits_bell_and_token_for_anonymous_session(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["noti_bell_token"], "")
        self.assertEqual(response.context["noti_active_did"], "")
        self.assertFalse(response.context["noti_enabled"])
        self.assertNotContains(response, 'id="notification-bell-btn"')

    @override_settings(
        NOTI_BASE_URL="https://noti.iyou.me",
        NOTI_BELL_TOKEN_SECRET=TEST_BELL_SECRET,
        IYOU_LINK_BY_DID_ENABLED=False,
    )
    def test_header_fails_closed_and_omits_token_for_l0_session(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["derivation_level"] = 0
        session["active_persona_level"] = 0
        session.save()

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["noti_bell_token"], "")
        self.assertEqual(response.context["noti_active_did"], "")
        self.assertFalse(response.context["noti_enabled"])
        self.assertContains(response, 'data-noti-token=""')
        self.assertContains(response, 'data-noti-did=""')

    @override_settings(
        NOTI_BASE_URL="https://noti.iyou.me",
        NOTI_BELL_TOKEN_SECRET=TEST_BELL_SECRET,
        IYOU_LINK_BY_DID_ENABLED=False,
    )
    def test_header_fails_closed_for_root_anchor_flag(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["derivation_level"] = 1
        session["is_root_anchor"] = True
        session.save()

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["noti_bell_token"], "")
        self.assertFalse(response.context["noti_enabled"])

    @override_settings(
        NOTI_BASE_URL="https://noti.iyou.me",
        NOTI_BELL_TOKEN_SECRET=TEST_BELL_SECRET,
    )
    def test_noti_client_stdlib_fallback_matches_shared_module_without_docs(self):
        factory = RequestFactory()
        req = factory.get("/")
        req.user = self.user
        req.session = {"derivation_level": 2}

        with patch.object(noti_client, "_shared", None):
            ctx = noti_client.noti_header_context(req)
            self.assertTrue(ctx["noti_enabled"])
            self.assertEqual(ctx["noti_base_url"], "https://noti.iyou.me")
            self.assertEqual(ctx["noti_active_did"], TEST_DID_KEY)
            decoded = _decode_bell_token(ctx["noti_bell_token"], TEST_BELL_SECRET)
            self.assertEqual(decoded["did"], TEST_DID_KEY)
            self.assertEqual(decoded["level"], 2)

            # L0 must still fail closed in fallback mode
            req_l0 = factory.get("/")
            req_l0.user = self.user
            req_l0.session = {"derivation_level": 0}
            ctx_l0 = noti_client.noti_header_context(req_l0)
            self.assertFalse(ctx_l0["noti_enabled"])
            self.assertEqual(ctx_l0["noti_bell_token"], "")


class PathANostrPubkeySyncTests(TestCase):
    def setUp(self):
        self.user = UserModel.objects.create_user(username=TEST_DID_KEY)
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            handle="syncpilot",
            display_name="Sync Pilot",
            nostr_pubkey="",
        )

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True)
    def test_sync_from_link_invokes_sync_noti_identity_for_valid_64_hex_pubkey(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["derivation_level"] = 2
        session["active_persona_level"] = 2
        session.save()

        link_payload = {
            "handle": "syncpilot",
            "display_name": "Sync Pilot",
            "bio": "Hello",
            "avatar_url": "",
            "banner_url": "",
            "nip05": "syncpilot@iyou.me",
            "nostr_pubkey_hex": VALID_SECP256K1_UPPER,
        }

        with (
            patch("apps.core.views.fetch_link_profile_by_did", return_value=link_payload),
            patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync,
        ):
            resp = self.client.post(reverse("api_sync_profile_from_link"))

        self.assertEqual(resp.status_code, 200)
        self.deck.refresh_from_db()
        self.assertEqual(self.deck.nostr_pubkey, VALID_SECP256K1_UPPER.lower())
        mock_sync.assert_called_once_with(
            did=TEST_DID_KEY,
            nostr_pubkey_hex=VALID_SECP256K1_UPPER.lower(),
            derivation_level=2,
            async_send=True,
        )

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True)
    def test_sync_from_link_skips_invalid_or_blank_pubkey_never_derives_ed25519(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["derivation_level"] = 1
        session.save()

        for bad_pubkey in ("", "   ", "not-hex", "a1" * 31, "z" * 64, TEST_DID_KEY):
            with self.subTest(bad_pubkey=bad_pubkey):
                link_payload = {
                    "handle": "syncpilot",
                    "display_name": "Sync Pilot",
                    "bio": "",
                    "avatar_url": "",
                    "banner_url": "",
                    "nip05": "",
                    "nostr_pubkey_hex": bad_pubkey,
                }
                with (
                    patch("apps.core.views.fetch_link_profile_by_did", return_value=link_payload),
                    patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync,
                ):
                    resp = self.client.post(reverse("api_sync_profile_from_link"))

                self.assertEqual(resp.status_code, 200)
                mock_sync.assert_not_called()

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True)
    def test_sync_from_link_skips_l0_session(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["derivation_level"] = 0
        session["active_persona_level"] = 0
        session.save()

        link_payload = {
            "handle": "syncpilot",
            "display_name": "Sync Pilot",
            "bio": "",
            "avatar_url": "",
            "banner_url": "",
            "nip05": "",
            "nostr_pubkey_hex": VALID_SECP256K1_HEX,
        }

        with (
            patch("apps.core.views.fetch_link_profile_by_did", return_value=link_payload),
            patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync,
        ):
            resp = self.client.post(reverse("api_sync_profile_from_link"))

        self.assertEqual(resp.status_code, 200)
        mock_sync.assert_not_called()

    @override_settings(IYOU_LINK_BY_DID_ENABLED=False)
    def test_oidc_login_syncs_explicit_nostr_pubkey_for_l1_and_skips_l0(self):
        factory = RequestFactory()
        backend = MyOIDCAuthenticationBackend()

        # L1 sovereign login with explicit Secp256k1 pubkey -> synced once asynchronously
        req_l1 = factory.get("/oidc/callback/")
        req_l1.session = {}
        backend.request = req_l1
        claims_l1 = {
            "sub": TEST_DID_KEY,
            "derivation_level": 1,
            "nostr_pubkey_hex": VALID_SECP256K1_HEX,
        }
        with patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync:
            backend.update_user(self.user, claims_l1)

        mock_sync.assert_called_once_with(
            did=TEST_DID_KEY,
            nostr_pubkey_hex=VALID_SECP256K1_HEX,
            derivation_level=1,
            async_send=True,
        )

        # L0 Root Anchor login -> fail-closed, never synced and session keeps level 0
        req_l0 = factory.get("/oidc/callback/")
        req_l0.session = {}
        backend.request = req_l0
        claims_l0 = {
            "sub": TEST_DID_KEY,
            "derivation_level": 0,
            "nostr_pubkey_hex": VALID_SECP256K1_HEX,
        }
        with patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync_l0:
            backend.update_user(self.user, claims_l0)

        mock_sync_l0.assert_not_called()
        self.assertEqual(req_l0.session.get("derivation_level"), 0)

    @override_settings(IYOU_LINK_BY_DID_ENABLED=False)
    def test_oidc_login_without_explicit_pubkey_does_not_derive_from_ed25519_did(self):
        user_no_pk = UserModel.objects.create_user(
            username="did:key:z6Mknotitestnopk000000000000000000000000000002"
        )
        factory = RequestFactory()
        req = factory.get("/oidc/callback/")
        req.session = {}
        backend = MyOIDCAuthenticationBackend()
        backend.request = req

        with patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync:
            backend.update_user(user_no_pk, {"sub": user_no_pk.username, "derivation_level": 1})

        mock_sync.assert_not_called()

    @override_settings(IYOU_LINK_ONBOARDING_ENABLED=False)
    def test_oidc_callback_login_success_syncs_deck_pubkey(self):
        self.deck.nostr_pubkey = VALID_SECP256K1_HEX
        self.deck.save(update_fields=["nostr_pubkey"])

        factory = RequestFactory()
        req = factory.get("/oidc/callback/")
        req.session = {"derivation_level": 2}
        req.user = self.user

        view = PKCEOIDCAuthenticationCallbackView()
        view.request = req
        view.user = self.user

        with (
            patch("mozilla_django_oidc.views.OIDCAuthenticationCallbackView.login_success", return_value=None),
            patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync,
        ):
            view.login_success()

        mock_sync.assert_called_once_with(
            did=TEST_DID_KEY,
            nostr_pubkey_hex=VALID_SECP256K1_HEX,
            derivation_level=2,
            async_send=True,
        )

    def test_api_sync_keys_invokes_sync_noti_identity_for_l1_and_skips_l0(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["derivation_level"] = 2
        session["active_persona_level"] = 2
        session.save()

        with patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync:
            resp = self.client.post(
                reverse("api_sync_keys"),
                data=json.dumps({"nostr_pubkey_hex": VALID_SECP256K1_HEX}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        mock_sync.assert_called_once_with(
            did=TEST_DID_KEY,
            nostr_pubkey_hex=VALID_SECP256K1_HEX,
            derivation_level=2,
            async_send=True,
        )

        # Level 0 must be skipped
        session = self.client.session
        session["derivation_level"] = 0
        session["active_persona_level"] = 0
        session.save()

        with patch("apps.core.noti_client.sync_noti_identity", return_value=True) as mock_sync_l0:
            resp = self.client.post(
                reverse("api_sync_keys"),
                data=json.dumps({"nostr_pubkey_hex": VALID_SECP256K1_HEX}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        mock_sync_l0.assert_not_called()
