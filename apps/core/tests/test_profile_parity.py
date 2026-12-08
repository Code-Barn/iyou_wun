"""Phase 6: custodial pubkey self-heal, profile routing and curated deck card."""

import json
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.core.custodial_keys import ensure_custodial_keypair
from apps.core.identity import (
    decorate_author_identity,
    fetch_link_profile_by_did,
    get_ecosystem_pubkeys,
    hydrate_deck_from_link,
    resolve_author_identity,
)
from apps.core.models import UserLinkDeck, UserLinkItem
from apps.core.views import hex_to_npub

User = get_user_model()
STALE_HASH = "a1" * 32


class CustodialPubkeySyncTests(TestCase):
    def test_stale_did_hash_is_replaced_by_custodial_signing_pubkey(self):
        user = User.objects.create_user(username="did:web:iyou.me:user:sync")
        deck = UserLinkDeck.objects.create(
            user=user, handle="syncuser", display_name="Sync User", nostr_pubkey=STALE_HASH
        )
        pubkey = ensure_custodial_keypair(user)
        deck.refresh_from_db()
        self.assertNotEqual(pubkey, STALE_HASH)
        self.assertEqual(deck.nostr_pubkey, pubkey)
        self.assertEqual(deck.custodial_pubkey_hex, pubkey)
        self.assertIn(pubkey, get_ecosystem_pubkeys(force_refresh=True))
        identity = resolve_author_identity(pubkey)
        self.assertEqual(identity["display_name"], "Sync User")

    @patch("apps.core.views._broadcast_signed_event", return_value=["wss://relay.iyou.me"])
    def test_publish_endpoint_self_heals_pubkey_before_signing(self, _broadcast):
        user = User.objects.create_user(username="did:web:iyou.me:user:publishsync")
        deck = UserLinkDeck.objects.create(user=user, handle="pubsync", nostr_pubkey=STALE_HASH)
        self.client.force_login(user)
        session = self.client.session
        session["account_tier"] = "managed_free"
        session.save()
        response = self.client.post(
            reverse("api_publish_note"),
            data=json.dumps({"content": "hello", "kind": 1}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        event = response.json()["event"]
        deck.refresh_from_db()
        self.assertEqual(event["pubkey"], deck.nostr_pubkey)
        self.assertNotEqual(deck.nostr_pubkey, STALE_HASH)


class AuthorRoutingTests(TestCase):
    def test_decorated_author_url_uses_profile_npub(self):
        note = decorate_author_identity(
            {"pubkey": "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d",
             "content": "hello", "npub": ""}
        )
        self.assertTrue(note["author_url"].startswith("/profile/npub1"))
        self.assertFalse(note["author_url"].startswith("/@"))

    def test_client_card_builder_does_not_route_to_handle_urls(self):
        from django.conf import settings

        src = (settings.BASE_DIR / "static" / "js" / "feed_interactions.js").read_text()
        self.assertIn("function hexToNpub", src)
        self.assertNotIn('"/@" + routingId', src)
        self.assertIn('"/profile/" + encodeURIComponent(routingId)', src)


class CuratedDeckTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="did:web:iyou.me:user:curate")
        self.deck = UserLinkDeck.objects.create(
            user=self.user, handle="curator", display_name="Curated Person", nostr_pubkey="b2" * 32
        )
        self.items = [
            UserLinkItem.objects.create(user=self.user, title=f"Link {index}", url=f"https://example.com/{index}",
                                        is_featured=index < 2, order=index)
            for index in range(4)
        ]

    def test_profile_view_embeds_link_deck_capsule_and_omits_legacy_cards(self):
        npub = hex_to_npub(self.deck.nostr_pubkey)
        response = self.client.get(f"/profile/{npub}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="profile-link-deck-embed-wrap"')
        self.assertContains(response, 'id="profile-link-deck-iframe"')
        self.assertContains(response, 'src="https://link.iyou.me/@curator?embed=profile&host=wun"')
        self.assertContains(response, "iyou:link:resize")
        self.assertNotContains(response, "Curated Links")
        self.assertNotContains(response, "toggleAllDeckItems")
        self.assertNotContains(response, "Link Deck Summary Card")
        self.assertNotContains(response, "No public links in this deck yet.")

    def test_retired_api_deck_item_endpoints_return_410_delegated(self):
        self.client.force_login(self.user)
        expected = {
            "error": "delegated_to_iyou_link",
            "registrar_url": "https://link.iyou.me/manager",
        }
        get_resp = self.client.get(reverse("api_deck_items"))
        self.assertEqual(get_resp.status_code, 410)
        self.assertEqual(get_resp.json(), expected)

        post_resp = self.client.post(
            reverse("api_deck_items"),
            data=json.dumps({"title": "New Link", "url": "https://example.com/new"}),
            content_type="application/json",
        )
        self.assertEqual(post_resp.status_code, 410)
        self.assertEqual(post_resp.json(), expected)

        patch_resp = self.client.patch(
            reverse("api_deck_item_detail", kwargs={"pk": self.items[0].pk}),
            data=json.dumps({"is_featured": False}),
            content_type="application/json",
        )
        self.assertEqual(patch_resp.status_code, 410)
        self.assertEqual(patch_resp.json(), expected)

        reorder_resp = self.client.post(
            reverse("api_deck_reorder"),
            data=json.dumps({"item_ids": [self.items[0].pk]}),
            content_type="application/json",
        )
        self.assertEqual(reorder_resp.status_code, 410)
        self.assertEqual(reorder_resp.json(), expected)

    def test_at_handle_redirects_to_profile_and_uses_display_name(self):
        with patch("apps.core.views.relay_req", return_value={}):
            redirect_resp = self.client.get("/@curator")
            self.assertEqual(redirect_resp.status_code, 302)
            self.assertEqual(redirect_resp["Location"], "/profile/curator/")
            response = self.client.get("/@curator", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Curated Person")
        self.assertContains(response, 'src="https://link.iyou.me/@curator?embed=profile&host=wun"')
        self.assertNotContains(response, "Anonymous")


class LinkLookInheritanceAndSyncTests(TestCase):
    """Automatic avatar/banner/bio inheritance from iyou_link & one-click dashboard sync."""

    def setUp(self):
        cache.clear()
        self.did = "did:key:z6Mkinheritlook00000000000000000000000000000001"
        self.pk = "c3" * 32
        self.user = User.objects.create_user(username=self.did)
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            handle="inheritme",
            nostr_pubkey=self.pk,
            display_name="",
            headline="",
            avatar_url="",
            banner_url="",
        )
        self.remote_payload = {
            "handle": "inheritme",
            "nip05": "inheritme@iyou.me",
            "display_name": "Link Display Name",
            "bio": "Sovereign bio from iyou_link",
            "avatar_url": "https://cdn.iyou.me/link_avatar.png",
            "banner_url": "https://cdn.iyou.me/link_banner.png",
            "nostr_pubkey_hex": self.pk,
        }

    def tearDown(self):
        cache.clear()

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True, IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_fetch_link_profile_by_did_caches_hits_and_misses(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = self.remote_payload

        with patch("apps.core.identity.requests.get", return_value=mock_resp) as mock_get:
            first = fetch_link_profile_by_did(self.did)
            second = fetch_link_profile_by_did(self.did)
            self.assertEqual(mock_get.call_count, 1)
            self.assertEqual(first["avatar_url"], "https://cdn.iyou.me/link_avatar.png")
            self.assertEqual(second["banner_url"], "https://cdn.iyou.me/link_banner.png")
            self.assertEqual(second["bio"], "Sovereign bio from iyou_link")

            refreshed = fetch_link_profile_by_did(self.did, force_refresh=True)
            self.assertEqual(mock_get.call_count, 2)
            self.assertEqual(refreshed["display_name"], "Link Display Name")

        miss_did = "did:key:z6Mkmissingdeck00000000000000000000000000000002"
        not_found = MagicMock()
        not_found.status_code = 404
        with patch("apps.core.identity.requests.get", return_value=not_found) as mock_miss:
            self.assertIsNone(fetch_link_profile_by_did(miss_did))
            self.assertIsNone(fetch_link_profile_by_did(miss_did))
            self.assertEqual(mock_miss.call_count, 1)

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True, IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_hydrate_deck_from_link_fills_blanks_without_clobbering_local_overrides(self):
        self.deck.display_name = "Local WUN Name"
        self.deck.save(update_fields=["display_name"])

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = self.remote_payload

        with patch("apps.core.identity.requests.get", return_value=mock_resp):
            hydrate_deck_from_link(self.did, deck=self.deck)

        self.deck.refresh_from_db()
        self.assertEqual(self.deck.display_name, "Local WUN Name")
        self.assertEqual(self.deck.headline, "Sovereign bio from iyou_link")
        self.assertEqual(self.deck.avatar_url, "https://cdn.iyou.me/link_avatar.png")
        self.assertEqual(self.deck.banner_url, "https://cdn.iyou.me/link_banner.png")

    def test_profile_view_inherits_blank_fields_from_iyou_link(self):
        with (
            patch("apps.core.views.fetch_link_profile_by_did", return_value=self.remote_payload) as mock_fetch,
            patch("apps.core.views.relay_req", return_value={}),
        ):
            response = self.client.get("/profile/inheritme/")

        self.assertEqual(response.status_code, 200)
        mock_fetch.assert_called_once_with(self.did)
        self.assertContains(response, "Link Display Name")
        self.assertContains(response, "Sovereign bio from iyou_link")
        self.assertContains(response, "https://cdn.iyou.me/link_avatar.png")
        self.assertContains(response, "https://cdn.iyou.me/link_banner.png")

    def test_profile_view_local_wun_overrides_win_over_iyou_link(self):
        self.deck.display_name = "Custom WUN Persona"
        self.deck.headline = "Custom WUN Bio"
        self.deck.avatar_url = "https://cdn.iyou.me/wun_only_avatar.png"
        self.deck.banner_url = "https://cdn.iyou.me/wun_only_banner.png"
        self.deck.save()

        with (
            patch("apps.core.views.fetch_link_profile_by_did", return_value=self.remote_payload) as mock_fetch,
            patch("apps.core.views.relay_req", return_value={}),
        ):
            response = self.client.get("/profile/inheritme/")

        self.assertEqual(response.status_code, 200)
        mock_fetch.assert_not_called()
        self.assertContains(response, "Custom WUN Persona")
        self.assertContains(response, "Custom WUN Bio")
        self.assertContains(response, "https://cdn.iyou.me/wun_only_avatar.png")
        self.assertContains(response, "https://cdn.iyou.me/wun_only_banner.png")
        self.assertNotContains(response, "https://cdn.iyou.me/link_avatar.png")

    def test_profile_view_partial_override_merges_with_iyou_link(self):
        self.deck.display_name = "Custom WUN Name"
        self.deck.avatar_url = "https://cdn.iyou.me/wun_only_avatar.png"
        self.deck.save(update_fields=["display_name", "avatar_url"])

        with (
            patch("apps.core.views.fetch_link_profile_by_did", return_value=self.remote_payload),
            patch("apps.core.views.relay_req", return_value={}),
        ):
            response = self.client.get("/profile/inheritme/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Custom WUN Name")
        self.assertContains(response, "https://cdn.iyou.me/wun_only_avatar.png")
        self.assertContains(response, "Sovereign bio from iyou_link")
        self.assertContains(response, "https://cdn.iyou.me/link_banner.png")
        self.assertNotContains(response, "https://cdn.iyou.me/link_avatar.png")

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True, IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_profile_view_fails_open_when_iyou_link_times_out_or_500s(self):
        with (
            patch("apps.core.identity.requests.get", side_effect=TimeoutError("link down")),
            patch("apps.core.views.relay_req", return_value={}),
        ):
            resp_timeout = self.client.get("/profile/inheritme/")
        self.assertEqual(resp_timeout.status_code, 200)

        cache.clear()
        err_resp = MagicMock()
        err_resp.status_code = 500
        with (
            patch("apps.core.identity.requests.get", return_value=err_resp),
            patch("apps.core.views.relay_req", return_value={}),
        ):
            resp_500 = self.client.get("/profile/inheritme/")
        self.assertEqual(resp_500.status_code, 200)

    def test_api_sync_profile_from_link_updates_deck_and_session(self):
        self.deck.display_name = "Old WUN Name"
        self.deck.avatar_url = "https://cdn.iyou.me/old_avatar.png"
        self.deck.save(update_fields=["display_name", "avatar_url"])
        self.client.force_login(self.user)

        with patch("apps.core.views.fetch_link_profile_by_did", return_value=self.remote_payload) as mock_fetch:
            resp = self.client.post(reverse("api_sync_profile_from_link"))

        self.assertEqual(resp.status_code, 200)
        mock_fetch.assert_called_once_with(self.did, force_refresh=True)
        payload = resp.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["synced"]["display_name"], "Link Display Name")
        self.assertEqual(payload["synced"]["bio"], "Sovereign bio from iyou_link")
        self.assertEqual(payload["synced"]["avatar_url"], "https://cdn.iyou.me/link_avatar.png")
        self.assertEqual(payload["synced"]["banner_url"], "https://cdn.iyou.me/link_banner.png")

        self.deck.refresh_from_db()
        self.assertEqual(self.deck.display_name, "Link Display Name")
        self.assertEqual(self.deck.headline, "Sovereign bio from iyou_link")
        self.assertEqual(self.deck.avatar_url, "https://cdn.iyou.me/link_avatar.png")
        self.assertEqual(self.deck.banner_url, "https://cdn.iyou.me/link_banner.png")

        session = self.client.session
        self.assertEqual(session["user_avatar_url"], "https://cdn.iyou.me/link_avatar.png")
        self.assertEqual(session["user_display_name"], "Link Display Name")

    def test_api_sync_profile_from_link_returns_404_when_absent_and_405_on_get(self):
        self.client.force_login(self.user)
        get_resp = self.client.get(reverse("api_sync_profile_from_link"))
        self.assertEqual(get_resp.status_code, 405)

        with patch("apps.core.views.fetch_link_profile_by_did", return_value=None):
            post_resp = self.client.post(reverse("api_sync_profile_from_link"))
        self.assertEqual(post_resp.status_code, 404)
        self.assertFalse(post_resp.json()["ok"])

    def test_dashboard_renders_sync_look_from_link_button_and_caption(self):
        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get(reverse("dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="btn-sync-look-from-link"')
        self.assertContains(resp, "Sync Look from iyou_link")
        self.assertContains(resp, "Blank avatar, banner, and bio fields automatically inherit from your iyou_link card.")
        self.assertContains(resp, "/api/profile/sync-from-link/")

    def test_api_sync_profile_from_link_updates_handle_and_nip05_on_deck_and_session(self):
        self.client.force_login(self.user)
        updated_payload = {
            **self.remote_payload,
            "handle": "renamedcreator",
            "nip05": "renamedcreator@iyou.me",
        }
        with patch("apps.core.views.fetch_link_profile_by_did", return_value=updated_payload):
            resp = self.client.post(reverse("api_sync_profile_from_link"))

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["synced"]["handle"], "renamedcreator")
        self.assertEqual(payload["synced"]["nip05"], "renamedcreator@iyou.me")

        self.deck.refresh_from_db()
        self.assertEqual(self.deck.handle, "renamedcreator")
        self.assertEqual(self.deck.nip05, "renamedcreator@iyou.me")

        session = self.client.session
        self.assertEqual(session["user_handle"], "renamedcreator")
        self.assertEqual(session["user_nip05"], "renamedcreator@iyou.me")

    @override_settings(IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_dashboard_wires_origin_checked_iyou_link_profile_updated_postmessage_sync(self):
        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get(reverse("dashboard"))

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="link-deck-manager-iframe"')
        self.assertContains(resp, 'window.addEventListener("message"')
        self.assertContains(resp, "event.origin !== iyouLinkOrigin")
        self.assertContains(resp, '"https://link.iyou.me"')
        self.assertContains(resp, 'event.data.type !== "iyou:link:profile_updated"')
        self.assertContains(resp, "syncLookFromLink({ silent: true, fromIframe: true })")
        self.assertContains(resp, "/api/profile/sync-from-link/")
        self.assertContains(resp, 'window.dispatchEvent(new CustomEvent("meshProfileSync", { detail: detail }))')
        self.assertContains(resp, "Synced from iyou_link ✓")

    @override_settings(IYOU_LINK_BASE_URL="https://staging-link.iyou.me/")
    def test_dashboard_postmessage_origin_tracks_custom_iyou_link_base_url(self):
        from django.utils.html import escapejs

        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get(reverse("dashboard"))

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f'"{escapejs("https://staging-link.iyou.me")}"')
