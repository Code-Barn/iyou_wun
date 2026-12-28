import hashlib
import json
import re
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.core.identity import (
    apply_link_profile_to_user,
    has_custom_link_handle,
    hydrate_deck_from_link,
    is_placeholder_handle,
)
from apps.core.models import UserLinkDeck

User = get_user_model()

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    chars = []
    while n > 0:
        n, rem = divmod(n, 58)
        chars.append(_B58_ALPHABET[rem])
    pad = 0
    for byte in data:
        if byte == 0:
            pad += 1
        else:
            break
    return ("1" * pad) + "".join(reversed(chars))


def _generate_ed25519_did():
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    did = "did:key:z" + _b58encode(b"\xed\x01" + pub)
    return priv, did


def _sign_vp(priv, did: str, nonce: str) -> dict:
    vp_body = {
        "@context": ["https://www.w3.org/2018/credentials/v1"],
        "type": ["VerifiablePresentation"],
        "holder": did,
        "challenge": nonce,
        "verifiableCredential": [],
    }
    canonical = json.dumps(vp_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sig_hex = priv.sign(canonical).hex()
    return {
        **vp_body,
        "proof": {
            "type": "Ed25519Signature2020",
            "proofValue": sig_hex,
        },
    }


class PlaceholderHandleDetectionTest(TestCase):
    """Detect WUN deterministic <slug>_<8hex> placeholders without false positives."""

    def test_slug_hex8_placeholders_detected_with_and_without_did(self):
        did = "did:key:z6MkTestDadBodPersona1111111111111111111111111111"
        digest8 = hashlib.sha1(did.encode("utf-8")).hexdigest()[:8]
        generated_handle = f"dad_bod_{digest8}"

        self.assertTrue(is_placeholder_handle(generated_handle, did))
        self.assertTrue(is_placeholder_handle("dad_bod_f2b4c1f8", ""))
        self.assertTrue(is_placeholder_handle("@dad_bod_f2b4c1f8", ""))
        self.assertTrue(is_placeholder_handle("zork_muckerberg_7443c12a", ""))
        self.assertTrue(is_placeholder_handle("persona_12345678", ""))

        user = User.objects.create_user(username=did)
        deck = UserLinkDeck.objects.create(user=user, handle=generated_handle)
        self.assertFalse(has_custom_link_handle(deck))

    def test_real_claimed_handles_are_never_flagged_as_placeholders(self):
        did = "did:key:z6MkRealClaimedHandle2222222222222222222222222222"
        for real_handle in ("baddod13", "alice_20260101", "deadbeef_cafe", "iyou_builder"):
            self.assertFalse(is_placeholder_handle(real_handle, did), real_handle)
            self.assertFalse(is_placeholder_handle(real_handle, ""), real_handle)

        user = User.objects.create_user(username=did)
        deck = UserLinkDeck.objects.create(user=user, handle="baddod13")
        self.assertTrue(has_custom_link_handle(deck))


class PersonaSwitchAndDashboardReconciliationTest(TestCase):
    """Verify persona switch reconciles placeholder decks and dashboard never bleeds placeholders."""

    def _signed_switch(self, priv, target_did, persona_name, hydrated_payload):
        ch_resp = self.client.post(
            reverse("api_persona_switch_challenge"),
            data=json.dumps({"target_did": target_did, "level": 2}),
            content_type="application/json",
        )
        self.assertEqual(ch_resp.status_code, 200, ch_resp.content)
        nonce = ch_resp.json()["challenge"]
        vp = _sign_vp(priv, target_did, nonce)

        class _FakeLinkResp:
            status_code = 200 if hydrated_payload else 404

            def json(self):
                return hydrated_payload

        with patch("apps.core.persona_switch._requests.get", return_value=_FakeLinkResp()):
            return self.client.post(
                reverse("api_persona_switch"),
                data=json.dumps({
                    "target_did": target_did,
                    "did": target_did,
                    "level": 2,
                    "persona_name": persona_name,
                    "challenge": nonce,
                    "vp": vp,
                }),
                content_type="application/json",
            )

    def test_persona_switch_reconciles_existing_placeholder_deck_with_hydrated_handle(self):
        _, did1 = _generate_ed25519_did()
        priv2, did2 = _generate_ed25519_did()

        user1 = User.objects.create_user(username=did1)
        UserLinkDeck.objects.create(user=user1, handle="primary_real")
        self.client.force_login(user1)

        # Pre-existing target persona stuck on a local <slug>_<8hex> placeholder
        user2 = User.objects.create_user(username=did2)
        UserLinkDeck.objects.create(
            user=user2,
            handle="dad_bod_f2b4c1f8",
            display_name="DAD_BOD",
            nip05="dad_bod_f2b4c1f8@iyou.me",
        )

        resp = self._signed_switch(
            priv2,
            did2,
            persona_name="DAD_BOD",
            hydrated_payload={
                "handle": "baddod13",
                "display_name": "DAD_BOD",
                "avatar_url": "https://cdn.iyou.me/baddod13.png",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["handle"], "baddod13")

        deck2 = UserLinkDeck.objects.get(user=user2)
        self.assertEqual(deck2.handle, "baddod13")
        self.assertEqual(deck2.nip05, "baddod13@iyou.me")
        self.assertEqual(self.client.session.get("user_handle"), "baddod13")

    def test_persona_switch_never_returns_placeholder_when_unclaimed(self):
        _, did1 = _generate_ed25519_did()
        priv2, did2 = _generate_ed25519_did()

        user1 = User.objects.create_user(username=did1)
        self.client.force_login(user1)

        user2 = User.objects.create_user(username=did2)
        UserLinkDeck.objects.create(user=user2, handle="zork_muckerberg_7443c12a", display_name="Zork Muckerberg")

        resp = self._signed_switch(
            priv2,
            did2,
            persona_name="Zork Muckerberg",
            hydrated_payload={},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["handle"], "")

    def test_dashboard_renders_unclaimed_state_and_omits_iframe_handle_for_placeholder_deck(self):
        _, did = _generate_ed25519_did()
        user = User.objects.create_user(username=did)
        UserLinkDeck.objects.create(
            user=user,
            handle="dad_bod_f2b4c1f8",
            display_name="DAD_BOD",
            nip05="dad_bod_f2b4c1f8@iyou.me",
        )
        self.client.force_login(user)

        with patch("apps.core.identity.hydrate_deck_from_link", return_value=None):
            resp = self.client.get(reverse("dashboard"))

        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertNotIn("dad_bod_f2b4c1f8", html)
        self.assertIn("@unclaimed", html)
        self.assertIn("No @handle claimed yet", html)
        iframe_match = re.search(
            r'<iframe[^>]*id="link-deck-manager-iframe"[^>]*src="([^"]+)"',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(iframe_match, "Expected #link-deck-manager-iframe in dashboard HTML")
        iframe_src = iframe_match.group(1)
        self.assertTrue(iframe_src.endswith("/manager?embed=1"), iframe_src)
        self.assertNotIn("handle=", iframe_src)

    def test_dashboard_hydrates_claimed_handle_from_iyou_link_when_local_deck_is_placeholder(self):
        _, did = _generate_ed25519_did()
        user = User.objects.create_user(username=did)
        UserLinkDeck.objects.create(
            user=user,
            handle="dad_bod_f2b4c1f8",
            display_name="DAD_BOD",
        )
        self.client.force_login(user)

        def _fake_hydrate(target_did, deck=None, request=None):
            deck.handle = "baddod13"
            deck.nip05 = "baddod13@iyou.me"
            deck.save(update_fields=["handle", "nip05"])
            return {"handle": "baddod13"}

        with patch("apps.core.identity.hydrate_deck_from_link", side_effect=_fake_hydrate) as mock_hydrate:
            resp = self.client.get(reverse("dashboard"))

        self.assertEqual(resp.status_code, 200)
        mock_hydrate.assert_called_once()
        html = resp.content.decode("utf-8")
        self.assertIn("@baddod13", html)
        self.assertIn("baddod13@iyou.me", html)
        self.assertIn("/manager?embed=1&handle=baddod13", html)
        self.assertNotIn("dad_bod_f2b4c1f8", html)

    def test_dashboard_scrubs_placeholder_from_profile_name_and_preview_when_nostr_pubkey_set(self):
        """Regression: nostr_pubkey triggers fetch_profile_data(); blank or placeholder display_name must never bleed."""
        _, did = _generate_ed25519_did()
        pubkey_hex = "a" * 64
        user = User.objects.create_user(username=did)
        deck = UserLinkDeck.objects.create(
            user=user,
            handle="dad_bod_f2b4c1f8",
            display_name="",
            nostr_pubkey=pubkey_hex,
        )
        self.client.force_login(user)

        for stored_display in ("", "dad_bod_f2b4c1f8"):
            deck.display_name = stored_display
            deck.save(update_fields=["display_name"])

            with (
                patch("apps.core.identity.hydrate_deck_from_link", return_value={}),
                patch("apps.core.views.relay_req", return_value=[]),
            ):
                resp = self.client.get(reverse("dashboard"))

            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode("utf-8")
            self.assertNotIn("dad_bod_f2b4c1f8", html)

            input_match = re.search(r'<input[^>]*id="profileName"[^>]*value="([^"]*)"', html)
            self.assertIsNotNone(input_match, "Expected #profileName input")
            self.assertEqual(input_match.group(1), "")

            preview_match = re.search(
                r'<h3[^>]*id="previewDisplayName"[^>]*>(.*?)</h3>', html, re.DOTALL
            )
            self.assertIsNotNone(preview_match, "Expected #previewDisplayName heading")
            self.assertEqual(preview_match.group(1).strip(), "Anonymous")

    def test_dashboard_hydrates_before_fetch_profile_data_and_heals_placeholder_display_name(self):
        """Regression: hydrate_deck_from_link runs before fetch_profile_data and overwrites placeholder display_name."""
        _, did = _generate_ed25519_did()
        pubkey_hex = "b" * 64
        user = User.objects.create_user(username=did)
        UserLinkDeck.objects.create(
            user=user,
            handle="baddod13",
            display_name="dad_bod_f2b4c1f8",
            nostr_pubkey=pubkey_hex,
        )
        self.client.force_login(user)

        call_order = []

        def _fake_fetch_deck(target_did):
            call_order.append("hydrate")
            return {
                "handle": "baddod13",
                "nip05": "baddod13@iyou.me",
                "display_name": "DAD_BOD",
                "bio": "",
                "avatar_url": "",
                "banner_url": "",
                "nostr_pubkey_hex": pubkey_hex,
                "persona_level": 2,
            }

        def _fake_relay_req(*args, **kwargs):
            call_order.append("fetch_profile_data")
            return []

        with (
            patch("apps.core.identity.fetch_deck_by_did", side_effect=_fake_fetch_deck),
            patch("apps.core.views.relay_req", side_effect=_fake_relay_req),
        ):
            resp = self.client.get(reverse("dashboard"))

        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(len(call_order), 2)
        self.assertEqual(call_order[0], "hydrate")
        html = resp.content.decode("utf-8")
        self.assertNotIn("dad_bod_f2b4c1f8", html)
        input_match = re.search(r'<input[^>]*id="profileName"[^>]*value="([^"]*)"', html)
        self.assertIsNotNone(input_match)
        self.assertEqual(input_match.group(1), "DAD_BOD")
        preview_match = re.search(
            r'<h3[^>]*id="previewDisplayName"[^>]*>(.*?)</h3>', html, re.DOTALL
        )
        self.assertIsNotNone(preview_match)
        self.assertEqual(preview_match.group(1).strip(), "DAD_BOD")

    def test_apply_link_profile_and_hydrate_deck_overwrite_or_clear_placeholder_display_name(self):
        _, did1 = _generate_ed25519_did()
        user1 = User.objects.create_user(username=did1)
        deck1 = UserLinkDeck.objects.create(
            user=user1,
            handle="dad_bod_f2b4c1f8",
            display_name="dad_bod_f2b4c1f8",
        )
        apply_link_profile_to_user(
            user1,
            {
                "handle": "baddod13",
                "nip05": "baddod13@iyou.me",
                "display_name": "DAD_BOD",
                "bio": "",
                "avatar_url": "",
                "banner_url": "",
                "nostr_pubkey_hex": "",
            },
        )
        deck1.refresh_from_db()
        self.assertEqual(deck1.handle, "baddod13")
        self.assertEqual(deck1.display_name, "DAD_BOD")

        # When iyou_link has a real handle but blank display_name, clear poisoned placeholder
        _, did2 = _generate_ed25519_did()
        user2 = User.objects.create_user(username=did2)
        deck2 = UserLinkDeck.objects.create(
            user=user2,
            handle="dad_bod_f2b4c1f8",
            display_name="dad_bod_f2b4c1f8",
        )
        with patch(
            "apps.core.identity.fetch_deck_by_did",
            return_value={
                "handle": "baddod14",
                "nip05": "baddod14@iyou.me",
                "display_name": "",
                "bio": "",
                "avatar_url": "",
                "banner_url": "",
                "nostr_pubkey_hex": "",
                "persona_level": 2,
            },
        ):
            hydrate_deck_from_link(did2, deck=deck2)
        deck2.refresh_from_db()
        self.assertEqual(deck2.handle, "baddod14")
        self.assertEqual(deck2.display_name, "")

        # When iyou_link returns a real display_name, hydrate_deck_from_link overwrites placeholder
        deck2.display_name = "dad_bod_f2b4c1f8"
        deck2.save(update_fields=["display_name"])
        with patch(
            "apps.core.identity.fetch_deck_by_did",
            return_value={
                "handle": "baddod14",
                "nip05": "baddod14@iyou.me",
                "display_name": "Real Dad Bod",
                "bio": "",
                "avatar_url": "",
                "banner_url": "",
                "nostr_pubkey_hex": "",
                "persona_level": 2,
            },
        ):
            hydrate_deck_from_link(did2, deck=deck2)
        deck2.refresh_from_db()
        self.assertEqual(deck2.display_name, "Real Dad Bod")

    def test_ensure_wun_link_deck_seeds_clean_display_name_on_new_and_poisoned_decks(self):
        _, did1 = _generate_ed25519_did()
        priv2, did2 = _generate_ed25519_did()
        priv3, did3 = _generate_ed25519_did()

        user1 = User.objects.create_user(username=did1)
        self.client.force_login(user1)

        # 1. Brand-new unclaimed L2 persona gets clean display_name seeded from persona_name
        resp_new = self._signed_switch(
            priv2,
            did2,
            persona_name="DAD_BOD",
            hydrated_payload={},
        )
        self.assertEqual(resp_new.status_code, 200, resp_new.content)
        deck2 = UserLinkDeck.objects.get(user__username=did2)
        self.assertEqual(deck2.display_name, "DAD_BOD")
        self.assertFalse(is_placeholder_handle(deck2.display_name, username=did2))

        # 2. Existing deck with poisoned placeholder display_name gets scrubbed/replaced
        user3 = User.objects.create_user(username=did3)
        UserLinkDeck.objects.create(
            user=user3,
            handle="dad_bod_f2b4c1f8",
            display_name="dad_bod_f2b4c1f8",
        )
        resp_existing = self._signed_switch(
            priv3,
            did3,
            persona_name="DAD_BOD",
            hydrated_payload={"handle": "baddod13"},
        )
        self.assertEqual(resp_existing.status_code, 200, resp_existing.content)
        deck3 = UserLinkDeck.objects.get(user=user3)
        self.assertEqual(deck3.handle, "baddod13")
        self.assertEqual(deck3.display_name, "DAD_BOD")


class CanonicalBridgeParityAndExtensionTest(TestCase):
    """Ensure static/js/bridge_client.js stays byte-identical to docs/ecosystem_shared/bridge_client.js."""

    def test_bridge_client_byte_for_byte_parity_with_ecosystem_shared(self):
        live_path = settings.BASE_DIR / "static" / "js" / "bridge_client.js"
        canonical_path = settings.BASE_DIR / "docs" / "ecosystem_shared" / "bridge_client.js"
        self.assertTrue(live_path.exists())
        self.assertTrue(canonical_path.exists())
        self.assertEqual(live_path.read_bytes(), canonical_path.read_bytes())

    def test_base_template_loads_wun_bridge_ext_immediately_after_bridge_client(self):
        base_html = (settings.BASE_DIR / "templates" / "base.html").read_text()
        bridge_pos = base_html.find("js/bridge_client.js")
        ext_pos = base_html.find("js/wun_bridge_ext.js")
        self.assertGreater(bridge_pos, 0)
        self.assertGreater(ext_pos, bridge_pos)
