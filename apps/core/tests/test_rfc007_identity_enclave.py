"""RFC-007 (OMNI-IDENTITY-ENCLAVE-V1) Phase 3 regression & compliance tests.

Covers:
1. Zero Ed25519 -> Nostr mis-derivation across ProfileView, api_profile_notes,
   Dashboard, Notifications, Gallery, Bookmarks, LinkDeck, NIP-05, and
   get_ecosystem_pubkeys().
2. resolve_author_did() accurately resolving real Secp256k1 UserLinkDeck keys.
3. Unified author decoration in api_profile_notes (Kind 1/6/1063/30023,
   newest Kind 0 wins, UserLinkDeck overrides Kind 0).
4. user_identity context processor emitting enclave_protocol_identifiers
   (Nostr npub synced vs unlinked) and URL-safe enclave_profile_slug.
5. Mocked OIDC login hydrating UserLinkDeck + session from iyou_link by-did
   (and failing open on timeout/404).
6. Trust Lens RFC-007 lexicon, universal selectors, blocked handling, and
   zero Web Storage invariant.
"""

import json
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.core.auth import MyOIDCAuthenticationBackend
from apps.core.context_processors import user_identity
from apps.core.did_kit import b58encode, did_to_pubkey
from apps.core.identity import get_ecosystem_pubkeys
from apps.core.models import UserLinkDeck
from apps.core.views import hex_to_npub, resolve_author_did

User = get_user_model()

ED25519_BYTES_HEX = "e3209edcf5b8f82aa6db74747585f1ae642f9a2e5eb73b9a69697c051a23d97a"
SOVEREIGN_DID = "did:key:z" + b58encode(bytes([0xED, 0x01]) + bytes.fromhex(ED25519_BYTES_HEX))
SECP256K1_HEX = "4072dc50d7c58ce839e8bbcd842b2357efc8634e538c19eb82e9e0e650e051d5"
SECP256K1_NPUB = hex_to_npub(SECP256K1_HEX)
ED25519_FAKE_NPUB = hex_to_npub(ED25519_BYTES_HEX)


@override_settings(IYOU_LINK_BY_DID_ENABLED=False)
class ZeroEd25519FallbackTests(TestCase):
    """RFC-007 §2.2: Never derive Nostr pubkeys/npubs from Ed25519 did:key bytes."""

    def setUp(self):
        self.user = User.objects.create_user(username=SOVEREIGN_DID)
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            handle="sovereign_rfc7",
            display_name="Sovereign RFC7",
            nostr_pubkey="",
            is_public=True,
        )

    def test_profile_view_keyless_ed25519_deck_has_empty_pubkey_and_skips_relay(self):
        with patch("apps.core.views.relay_req", side_effect=AssertionError("must not query relays")):
            resp = self.client.get("/profile/sovereign_rfc7/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["target_pubkey_hex"], "")
        self.assertEqual(resp.context["target_npub"], "")
        self.assertTrue(resp.context["no_nostr_key"])
        self.assertFalse(resp.context["hydrate_profile"])
        self.assertNotContains(resp, ED25519_BYTES_HEX)
        self.assertNotContains(resp, ED25519_FAKE_NPUB)

    def test_api_profile_notes_keyless_ed25519_deck_returns_deck_only_200(self):
        with patch("apps.core.views.relay_req", side_effect=AssertionError("must not query relays")):
            resp = self.client.get("/api/profile/sovereign_rfc7/notes/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["notes"], [])
        self.assertTrue(data["deck_only"])

    def test_dashboard_derives_user_npub_from_secp256k1_never_ed25519(self):
        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get(reverse("dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["user_pubkey"], "")
        self.assertEqual(resp.context["user_npub"], "")
        self.assertNotContains(resp, ED25519_FAKE_NPUB)

        # Once Secp256k1 key is synced, Dashboard renders the real Secp256k1 npub
        self.deck.nostr_pubkey = SECP256K1_HEX
        self.deck.save(update_fields=["nostr_pubkey"])
        with patch("apps.core.views.relay_req", return_value={}):
            resp2 = self.client.get(reverse("dashboard"))
        self.assertEqual(resp2.context["user_pubkey"], SECP256K1_HEX)
        self.assertEqual(resp2.context["user_npub"], SECP256K1_NPUB)

    def test_notifications_view_never_uses_ed25519_npub(self):
        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get(reverse("notifications"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["user_npub"], "")

        self.deck.nostr_pubkey = SECP256K1_HEX
        self.deck.save(update_fields=["nostr_pubkey"])
        with patch("apps.core.views.relay_req", return_value={}):
            resp2 = self.client.get(reverse("notifications"))
        self.assertEqual(resp2.context["user_npub"], SECP256K1_NPUB)

    def test_gallery_view_uses_effective_secp256k1_pubkey_not_ed25519(self):
        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get(reverse("gallery"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["user_pubkey"], "")
        self.assertNotEqual(resp.context["user_pubkey"], did_to_pubkey(SOVEREIGN_DID))

        self.deck.nostr_pubkey = SECP256K1_HEX
        self.deck.save(update_fields=["nostr_pubkey"])
        with patch("apps.core.views.relay_req", return_value={}):
            resp2 = self.client.get(reverse("gallery"))
        self.assertEqual(resp2.context["user_pubkey"], SECP256K1_HEX)

    def test_bookmarks_view_skips_ed25519_kind10004_query_when_unsynced(self):
        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}) as mock_relay:
            resp = self.client.get(reverse("bookmarks"))
        self.assertEqual(resp.status_code, 200)
        for call in mock_relay.call_args_list:
            filt = call[0][0] if call[0] else {}
            self.assertNotIn(ED25519_BYTES_HEX, filt.get("authors", []))

    def test_link_deck_view_never_falls_back_to_ed25519_pubkey(self):
        with patch("apps.core.views.relay_req", return_value={}):
            redirect_resp = self.client.get("/@sovereign_rfc7")
            self.assertEqual(redirect_resp.status_code, 302)
            self.assertEqual(redirect_resp["Location"], "/profile/sovereign_rfc7/")

            json_resp = self.client.get("/@sovereign_rfc7?format=json")
            self.assertEqual(json_resp.status_code, 200)
            payload = json_resp.json()
            self.assertEqual(payload["handle"], "sovereign_rfc7")
            self.assertEqual(payload["profile_url"], "/profile/sovereign_rfc7/")
            self.assertEqual(payload["link_deck_url"], "https://link.iyou.me/@sovereign_rfc7")
            self.assertNotIn(ED25519_BYTES_HEX, json_resp.content.decode())
            self.assertNotIn(ED25519_FAKE_NPUB, json_resp.content.decode())

            resp = self.client.get("/@sovereign_rfc7", follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["hex_pubkey"], "")
        self.assertNotContains(resp, ED25519_FAKE_NPUB)

    def test_nip05_never_emits_ed25519_fallback_key(self):
        resp = self.client.get("/.well-known/nostr.json?name=sovereign_rfc7")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["names"], {})

        self.deck.nostr_pubkey = SECP256K1_HEX
        self.deck.save(update_fields=["nostr_pubkey"])
        resp2 = self.client.get("/.well-known/nostr.json?name=sovereign_rfc7")
        self.assertEqual(resp2.json()["names"]["sovereign_rfc7"], SECP256K1_HEX)

    def test_get_ecosystem_pubkeys_excludes_ed25519_bytes(self):
        self.assertEqual(get_ecosystem_pubkeys(force_refresh=True), set())
        self.deck.nostr_pubkey = SECP256K1_HEX
        self.deck.save(update_fields=["nostr_pubkey"])
        keys = get_ecosystem_pubkeys(force_refresh=True)
        self.assertEqual(keys, {SECP256K1_HEX})
        self.assertNotIn(ED25519_BYTES_HEX, keys)

    def test_resolve_author_did_resolves_secp256k1_deck_and_rejects_ed25519(self):
        self.deck.nostr_pubkey = SECP256K1_HEX
        self.deck.save(update_fields=["nostr_pubkey"])
        self.assertEqual(resolve_author_did(SECP256K1_HEX), SOVEREIGN_DID)
        self.assertEqual(resolve_author_did(ED25519_BYTES_HEX), "")


@override_settings(IYOU_LINK_BY_DID_ENABLED=False)
class UnifiedProfileAuthorHydrationTests(TestCase):
    """Deliverable 3: api_profile_notes matches Feed/Thread decoration & exposes candidates."""

    def setUp(self):
        self.user = User.objects.create_user(username=SOVEREIGN_DID)
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            handle="zork_rfc7",
            display_name="Zork Sovereign",
            avatar_url="https://cdn.iyou.me/zork.png",
            nostr_pubkey=SECP256K1_HEX,
            is_public=True,
        )

    def test_api_profile_notes_decorates_kind1_and_kind1063_with_deck_identity(self):
        note_k1 = {
            "id": "a1" * 32,
            "pubkey": SECP256K1_HEX,
            "kind": 1,
            "created_at": 1700000100,
            "content": "hello unified profile",
            "tags": [],
        }
        note_k1063 = {
            "id": "b2" * 32,
            "pubkey": SECP256K1_HEX,
            "kind": 1063,
            "created_at": 1700000050,
            "content": "media post",
            "tags": [["url", "https://cdn.iyou.me/photo.jpg"], ["m", "image/jpeg"]],
        }
        k0_old = {
            "id": "c1" * 32,
            "pubkey": SECP256K1_HEX,
            "kind": 0,
            "created_at": 1600000000,
            "content": json.dumps({"name": "Old Name", "display_name": "Old Display"}),
        }
        k0_new = {
            "id": "c2" * 32,
            "pubkey": SECP256K1_HEX,
            "kind": 0,
            "created_at": 1700000200,
            "content": json.dumps({"name": "Relay Name", "display_name": "Relay Display"}),
        }

        with patch("apps.core.views.relay_req", side_effect=[[note_k1, note_k1063], [k0_old, k0_new]]) as mock_relay:
            resp = self.client.get("/api/profile/zork_rfc7/notes/")

        self.assertEqual(resp.status_code, 200)
        first_filter = mock_relay.call_args_list[0][0][0]
        self.assertEqual(first_filter["kinds"], [1, 6, 1063, 30023])

        notes = resp.json()["notes"]
        self.assertEqual(len(notes), 2)
        for n in notes:
            # UserLinkDeck overrides Kind 0 consistently
            self.assertEqual(n["author_display_name"], "Zork Sovereign")
            self.assertEqual(n["author_handle"], "zork_rfc7")
            self.assertEqual(n["author_did"], SOVEREIGN_DID)
            self.assertEqual(n["author_avatar"], "https://cdn.iyou.me/zork.png")
            self.assertEqual(n["author_url"], f"/profile/{SECP256K1_NPUB}/")
            self.assertTrue(n["is_ecosystem_member"])
            self.assertTrue(n["is_iyou_native"])
            self.assertTrue(n["is_sovereign"])

    def test_profile_view_exposes_data_author_candidates_attribute(self):
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get("/profile/zork_rfc7/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "data-author-candidates=")
        self.assertContains(resp, SECP256K1_HEX)


class ContextProcessorEnclaveContractTests(TestCase):
    """Deliverable 4: user_identity emits RFC-007 enclave_protocol_identifiers & slug."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user(username=SOVEREIGN_DID)
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            handle="enclave_peer",
            display_name="Enclave Peer",
            nip05="enclave_peer@iyou.me",
            nostr_pubkey="",
        )

    def _run_processor(self, session=None):
        req = self.factory.get("/feed")
        req.user = self.user
        req.session = session if session is not None else {}
        return user_identity(req)

    def test_unlinked_nostr_protocol_row_and_url_safe_slug(self):
        ctx = self._run_processor()
        self.assertEqual(ctx["enclave_profile_slug"], "enclave_peer")
        self.assertNotIn(" ", ctx["enclave_profile_slug"])
        rows = ctx["enclave_protocol_identifiers"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "nostr")
        self.assertEqual(rows[0]["label"], "Nostr (npub)")
        self.assertEqual(rows[0]["status"], "unlinked")
        self.assertFalse(rows[0]["copyable"])
        self.assertIn("iyou_home", rows[0]["hint"])

    def test_synced_nostr_protocol_row_renders_in_enclave_partial(self):
        self.deck.nostr_pubkey = SECP256K1_HEX
        self.deck.save(update_fields=["nostr_pubkey"])
        ctx = self._run_processor()
        rows = ctx["enclave_protocol_identifiers"]
        self.assertEqual(rows[0]["status"], "synced")
        self.assertEqual(rows[0]["value"], SECP256K1_NPUB)
        self.assertTrue(rows[0]["copyable"])

        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get(reverse("dashboard"))
        self.assertContains(resp, 'id="persona-identity-nostr"')
        self.assertContains(resp, SECP256K1_NPUB)
        self.assertContains(resp, 'id="persona-public-profile-link"')
        self.assertContains(resp, "https://wun.iyou.me/enclave_peer")

    def test_slug_falls_back_to_did_never_spaced_label_when_no_handle(self):
        self.deck.delete()
        ctx = self._run_processor()
        self.assertEqual(ctx["enclave_profile_slug"], SOVEREIGN_DID)
        self.assertNotIn("Primary Identity", ctx["enclave_profile_slug"])


class OIDCAndLinkByDidHydrationTests(TestCase):
    """Deliverable 2 & 1: OIDC login + profile resolution hydrate from iyou_link by-did."""

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True, IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_oidc_login_hydrates_deck_and_session_from_iyou_link(self):
        factory = RequestFactory()
        request = factory.get("/oidc/callback/")
        request.session = {}

        backend = MyOIDCAuthenticationBackend()
        backend.request = request

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "handle": "hydrated_alice",
            "nip05": "hydrated_alice@iyou.me",
            "display_name": "Hydrated Alice",
            "avatar_url": "https://cdn.iyou.me/alice.png",
            "nostr_pubkey_hex": SECP256K1_HEX,
            "persona_level": 1,
        }

        with patch("apps.core.identity.requests.get", return_value=mock_resp) as mock_get:
            user = backend.create_user({"sub": SOVEREIGN_DID, "derivation_level": 1})

        mock_get.assert_called_once()
        called_url = mock_get.call_args[0][0]
        self.assertIn(f"https://link.iyou.me/api/deck/by-did/{SOVEREIGN_DID}/", called_url)
        self.assertEqual(mock_get.call_args[1]["timeout"], 1.5)

        deck = UserLinkDeck.objects.get(user=user)
        self.assertEqual(deck.nostr_pubkey, SECP256K1_HEX)
        self.assertEqual(deck.nip05, "hydrated_alice@iyou.me")
        self.assertEqual(deck.display_name, "Hydrated Alice")
        self.assertEqual(deck.avatar_url, "https://cdn.iyou.me/alice.png")

        self.assertEqual(request.session["user_did"], SOVEREIGN_DID)
        self.assertEqual(request.session["derivation_level"], 1)
        self.assertEqual(request.session["nostr_pubkey_hex"], SECP256K1_HEX)
        self.assertEqual(request.session["user_handle"], "hydrated_alice")
        self.assertEqual(request.session["user_nip05"], "hydrated_alice@iyou.me")
        self.assertIn("identity_hydrated_at", request.session)

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True, IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_oidc_login_fails_open_on_link_timeout(self):
        factory = RequestFactory()
        request = factory.get("/oidc/callback/")
        request.session = {}

        backend = MyOIDCAuthenticationBackend()
        backend.request = request

        with patch("apps.core.identity.requests.get", side_effect=TimeoutError("link down")):
            user = backend.create_user({"sub": SOVEREIGN_DID})

        self.assertEqual(user.username, SOVEREIGN_DID)
        self.assertEqual(request.session["user_did"], SOVEREIGN_DID)
        self.assertEqual(request.session["derivation_level"], 1)
        self.assertNotIn("nostr_pubkey_hex", request.session)

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True, IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_profile_resolution_backfills_blank_deck_from_iyou_link_by_did(self):
        from apps.core.views import _resolve_profile_candidates

        user = User.objects.create_user(username=SOVEREIGN_DID)
        deck = UserLinkDeck.objects.create(user=user, handle="late_sync", nostr_pubkey="")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"nostr_pubkey_hex": SECP256K1_HEX}

        with patch("apps.core.identity.requests.get", return_value=mock_resp):
            _carried, _u, _d, hex_pk, candidates = _resolve_profile_candidates("late_sync")

        deck.refresh_from_db()
        self.assertEqual(deck.nostr_pubkey, SECP256K1_HEX)
        self.assertEqual(hex_pk, SECP256K1_HEX)
        self.assertEqual(candidates, [SECP256K1_HEX])


class TrustLensAndBridgeRFC007ContractTests(TestCase):
    """Deliverable 4 & 2 static source guards for trust_lens.js and bridge_client.js."""

    def test_trust_lens_rfc007_lexicon_selectors_and_zero_storage(self):
        src = (settings.BASE_DIR / "static" / "js" / "trust_lens.js").read_text()
        self.assertIn("Inner Circle", src)
        self.assertIn("Trusted Alliance", src)
        self.assertIn("Peer", src)
        self.assertIn("data-trust-did", src)
        self.assertIn("data-trust-pubkey", src)
        self.assertIn("data-trust-blocked", src)
        self.assertIn("trustLensBlocked", src)
        self.assertIn("trustLensUpdated", src)
        self.assertIn(".author-badge-slot", src)
        # Strict RFC-007 §7 invariant: zero Web Storage usage in executable code
        code_only = "\n".join(
            line for line in src.splitlines() if not line.lstrip().startswith(("*", "//", "/*"))
        )
        self.assertNotIn("localStorage", code_only)
        self.assertNotIn("sessionStorage", code_only)

    def test_bridge_client_syncs_l1_and_l2_plus_sovereign_personas_never_l0(self):
        src = (settings.BASE_DIR / "static" / "js" / "bridge_client.js").read_text()
        self.assertIn("profLevel >= 1", src)
        self.assertIn("isSessionMatch", src)
