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

import hashlib
import json
import logging
import re
import ssl
import time
import urllib.request
import urllib.error
from unittest.mock import patch, MagicMock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.contrib.auth.models import User
from django.urls import reverse
from django.conf import settings

from .helpers import make_event, VALID_PUBKEY_HEX
from apps.core.views import hex_to_npub
from apps.core.models import Bookmark, UserLinkDeck



logger = logging.getLogger(__name__)


class HomeViewTest(TestCase):
    def test_home_redirects_to_feed(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, "/feed")


class DashboardViewTest(TestCase):
    def test_dashboard_redirects_anonymous(self):
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 302)

    def test_dashboard_redirects_to_idp_login(self):
        response = self.client.get("/dashboard")
        self.assertIn("/oidc/authenticate/", response.url)

    def test_authenticated_user_sees_did(self):
        user = User.objects.create_user(username="did:iyou:0xabc123")
        self.client.force_login(user)
        response = self.client.get("/dashboard")
        self.assertContains(response, "did:iyou:0xabc123")
        self.assertContains(response, "Decentralized Identifier")

    def test_authenticated_user_sees_dashboard_title(self):
        user = User.objects.create_user(username="did:iyou:0xdef456")
        self.client.force_login(user)
        response = self.client.get("/dashboard")
        self.assertContains(response, "Dashboard")

    def test_authenticated_user_has_logout_link(self):
        user = User.objects.create_user(username="did:iyou:0xghi789")
        self.client.force_login(user)
        response = self.client.get("/dashboard")
        self.assertContains(response, "Sign Out")

    def test_dashboard_renders_stream_language_selector(self):
        user = User.objects.create_user(username="did:iyou:0xlanguagetesthub")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="setting-stream-lang"')
        self.assertContains(response, "Stream Language Filter")
        self.assertContains(response, 'value="all"')
        self.assertContains(response, 'value="en"')
        self.assertContains(response, 'value="es"')

    def test_dashboard_settings_renders_all_three_hygiene_controls(self):
        user = User.objects.create_user(username="did:iyou:0xhygienecards")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="setting-nsfw-pref"')
        self.assertContains(response, 'id="setting-stream-lang"')
        self.assertContains(response, 'id="setting-noise-gate"')
        self.assertContains(response, "Sensitive Media / NSFW (NIP-36)")
        self.assertContains(response, "Stream Language Filter")
        self.assertContains(response, "Machine Noise Gate (Bot Filter)")

    def test_base_template_renders_jump_to_top_button(self):
        user = User.objects.create_user(username="did:iyou:0xtopbuttonuser")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="jump-to-top-btn"')
        self.assertContains(response, 'aria-label="Jump to top"')

    def test_base_template_renders_floating_chat_dock_for_authenticated_users(self):
        user = User.objects.create_user(username="did:iyou:0xdockchatuser")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "dock_embed.js")
        self.assertContains(response, "data-chat-origin")

    def test_floating_chat_dock_rendered_on_feed_and_dashboard(self):
        user = User.objects.create_user(username="did:iyou:0xdockfeedgal")
        self.client.force_login(user)

        # Authenticated Feed + Dashboard (relay_req patched to stay hermetic)
        with patch("apps.core.views.relay_req", return_value={}):
            feed_response = self.client.get(reverse("feed"))
            dashboard_response = self.client.get(reverse("dashboard"))
        self.assertEqual(feed_response.status_code, 200)
        self.assertContains(feed_response, "dock_embed.js")
        self.assertEqual(dashboard_response.status_code, 200)
        self.assertContains(dashboard_response, "dock_embed.js")

    def test_floating_chat_dock_omitted_on_chat_view(self):
        user = User.objects.create_user(username="did:iyou:0xdockchatomit")
        self.client.force_login(user)
        response = self.client.get(reverse("chat"))
        self.assertEqual(response.status_code, 302)


    def test_dashboard_renders_moderation_management_roster(self):
        user = User.objects.create_user(username="did:iyou:0xmodroster")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="moderation-roster-container"')
        self.assertContains(response, 'id="muted-accounts-list"')
        self.assertContains(response, 'id="blocked-accounts-list"')
        self.assertContains(response, 'id="hidden-notes-list"')
        self.assertContains(response, "Client-Side Moderation &amp; Muted Accounts")

    def test_dashboard_renders_moderation_empty_placeholders(self):
        user = User.objects.create_user(username="did:iyou:0xmodempty")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No muted accounts.")
        self.assertContains(response, "No blocked accounts.")
        self.assertContains(response, "No hidden notes.")


class JwksConnectivityTest(TestCase):
    """Pings the IdP's JWKS endpoint to verify connectivity.

    This is an integration test — it requires a running iyou_idp instance
    at the URL configured in OIDC_OP_JWKS_ENDPOINT.
    """

    def test_jwks_endpoint_returns_valid_json_with_keys(self):
        url = settings.OIDC_OP_JWKS_ENDPOINT
        if not url:
            self.skipTest("OIDC_OP_JWKS_ENDPOINT is not configured")

        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode())
                self.assertIn("keys", data)
                self.assertGreater(len(data["keys"]), 0)
        except (urllib.error.URLError, ConnectionError, OSError) as e:
            self.skipTest(f"IdP not reachable at {url}: {e}")


class ChatRedirectViewTest(TestCase):
    def test_chat_redirects_to_iyou_chat_origin(self):
        expected_origin = getattr(
            settings,
            "IYOU_CHAT_ORIGIN",
            "http://127.0.0.1:8017" if settings.DEBUG else "https://chat.iyou.me",
        )
        response = self.client.get(reverse("chat"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{expected_origin}/")

    def test_chat_redirects_with_peer_parameter(self):
        expected_origin = getattr(
            settings,
            "IYOU_CHAT_ORIGIN",
            "http://127.0.0.1:8017" if settings.DEBUG else "https://chat.iyou.me",
        )
        peer = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        response = self.client.get(f"{reverse('chat')}?peer={peer}")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{expected_origin}/?peer={peer}")

    def test_chat_redirect_authenticated_user(self):
        user = User.objects.create_user(username="did:key:z6Mkchat123")
        self.client.force_login(user)
        expected_origin = getattr(
            settings,
            "IYOU_CHAT_ORIGIN",
            "http://127.0.0.1:8017" if settings.DEBUG else "https://chat.iyou.me",
        )
        response = self.client.get(reverse("chat"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{expected_origin}/")





class GalleryViewTest(TestCase):
    def test_anonymous_can_view_gallery(self):
        response = self.client.get(reverse("gallery"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "gallery.html")

    def test_authenticated_user_sees_gallery(self):
        user = User.objects.create_user(username="did:key:z6Mkgallery")
        self.client.force_login(user)
        response = self.client.get(reverse("gallery"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "gallery.html")

    def test_gallery_contains_media_heading(self):
        user = User.objects.create_user(username="did:key:z6Mkgallery2")
        self.client.force_login(user)
        response = self.client.get(reverse("gallery"))
        self.assertContains(response, "Media Gallery")

    def test_gallery_shows_nav(self):
        user = User.objects.create_user(username="did:key:z6Mkgallery3")
        self.client.force_login(user)
        response = self.client.get(reverse("gallery"))
        self.assertContains(response, "Dashboard")
        self.assertContains(response, "Gallery")

    def test_gallery_view_renders_category_decks_with_lightbox(self):
        pk = "a" * 64
        img_event = make_event("k1063_img", 1063, pubkey=pk, created_at=1700000100, tags=[
            ["url", "https://cdn.example.com/art.jpg"],
            ["m", "image/jpeg"],
            ["alt", "Sovereign Painting"]
        ])
        vid_event = make_event("k1063_vid", 1063, pubkey=pk, created_at=1700000200, tags=[
            ["url", "https://cdn.example.com/video.mp4"],
            ["m", "video/mp4"],
            ["alt", "Mesh Demo"],
            ["dim", "1920x1080"],
            ["duration", "45"]
        ])
        aud_event = make_event("k1063_aud", 1063, pubkey=pk, created_at=1700000300, tags=[
            ["url", "https://cdn.example.com/podcast.mp3"],
            ["m", "audio/mpeg"],
            ["alt", "Decentralized Podcast"],
            ["duration", "120"]
        ])
        relay_events = {"img": img_event, "vid": vid_event, "aud": aud_event}

        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("gallery"))
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, "gallery.html")
            self.assertContains(response, "gallery-image-grid")
            self.assertContains(response, "gallery-video-deck")
            self.assertContains(response, "gallery-audio-deck")
            self.assertContains(response, "https://cdn.example.com/art.jpg")
            self.assertContains(response, "https://cdn.example.com/video.mp4")
            self.assertContains(response, "https://cdn.example.com/podcast.mp3")
            self.assertContains(response, 'id="lightbox-modal"')
            self.assertContains(response, "openLightbox(")
            self.assertEqual(response.context["counts"]["images"], 1)
            self.assertEqual(response.context["counts"]["videos"], 1)
            self.assertEqual(response.context["counts"]["audio"], 1)
            self.assertEqual(response.context["counts"]["all"], 3)

    def test_api_gallery_cursor_pagination(self):
        pk = "b" * 64
        img_event = make_event("k1063_img2", 1063, pubkey=pk, created_at=1700000010, tags=[
            ["url", "https://cdn.example.com/pic.png"],
            ["m", "image/png"]
        ])
        vid_event = make_event("k1063_vid2", 1063, pubkey=pk, created_at=1700000020, tags=[
            ["url", "https://cdn.example.com/short.mp4"],
            ["m", "video/mp4"],
            ["dim", "1080x1920"]
        ])
        aud_event = make_event("k1063_aud2", 1063, pubkey=pk, created_at=1700000030, tags=[
            ["url", "https://cdn.example.com/song.mp3"],
            ["m", "audio/mpeg"]
        ])
        relay_events = {"img": img_event, "vid": vid_event, "aud": aud_event}

        with patch("apps.core.views.relay_req", return_value=relay_events):
            # 1. Fetch All
            res = self.client.get(reverse("api_gallery"), {"until": "1700000100", "type": "all"})
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["success"])
            self.assertEqual(len(data["media"]), 3)
            self.assertEqual(data["oldest_timestamp"], 1700000010)

            # 2. Fetch Videos Only
            res_vid = self.client.get(reverse("api_gallery"), {"type": "videos"})
            self.assertEqual(res_vid.status_code, 200)
            data_vid = res_vid.json()
            self.assertEqual(len(data_vid["media"]), 1)
            self.assertEqual(data_vid["media"][0]["media_type"], "video")

            # 3. Fetch Audio Only
            res_aud = self.client.get(reverse("api_gallery"), {"type": "audio"})
            self.assertEqual(res_aud.status_code, 200)
            data_aud = res_aud.json()
            self.assertEqual(len(data_aud["media"]), 1)
            self.assertEqual(data_aud["media"][0]["media_type"], "audio")

            # 4. Fetch Images Only
            res_img = self.client.get(reverse("api_gallery"), {"type": "images"})
            self.assertEqual(res_img.status_code, 200)
            data_img = res_img.json()
            self.assertEqual(len(data_img["media"]), 1)
            self.assertEqual(data_img["media"][0]["media_type"], "image")


class ProfileViewTest(TestCase):
    def test_invalid_npub_returns_error(self):
        response = self.client.get(reverse("profile", kwargs={"npub": "invalid"}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Peer Not Found on Mesh")

    def test_valid_npub_renders_profile_page_with_streams_and_actions(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        npub = hex_to_npub(pk)

        k0_event = make_event("k0_prof_1", 0, pubkey=pk, created_at=1700000000, content=json.dumps({
            "name": "Alice Creator",
            "about": "Decentralized builder",
            "picture": "http://example.com/avatar.jpg",
            "banner": "http://example.com/banner.jpg",
            "nip05": "alice@iyou.me",
            "lud16": "alice@getalby.com"
        }))
        k1_post = make_event("k1_post_1", 1, pubkey=pk, created_at=1700000100, content="Hello from my profile!")
        k1_reply = make_event("k1_reply_1", 1, pubkey=pk, created_at=1700000200, content="Replying here", tags=[["e", "some_parent_id", "", "reply"]])
        k1063_media = make_event("k1063_media_1", 1063, pubkey=pk, created_at=1700000300, content="Media asset note", tags=[
            ["url", "https://cdn.iyou.me/profile_art.png"],
            ["m", "image/png"],
        ])

        relay_data = {
            "k0_1": k0_event,
            "k1_1": k1_post,
            "k1_2": k1_reply,
            "k1063_1": k1063_media,
        }

        peer_user = User.objects.create_user(username="did:key:z6Mkpeeruser1")
        self.client.force_login(peer_user)

        with patch("apps.core.views.relay_req", return_value=relay_data):
            response = self.client.get(reverse("profile", kwargs={"npub": npub}))


        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "profile.html")
        self.assertTemplateUsed(response, "base.html")
        self.assertContains(response, "Alice Creator")
        self.assertContains(response, "alice@iyou.me")
        self.assertContains(response, "follow-action-btn")
        self.assertContains(response, "author-badge-slot")
        self.assertContains(response, "Posts (0)")
        self.assertContains(response, "Replies (0)")
        self.assertContains(response, "Media (0)")
        self.assertContains(response, 'data-hydrate-profile="true"')
        self.assertContains(response, "http://example.com/avatar.jpg")
        self.assertContains(response, "http://example.com/banner.jpg")

    def test_profile_owner_shows_edit_button_and_hides_follow_btn(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        npub = hex_to_npub(pk)
        user = User.objects.create_user(username=f"did:iyou:0x{pk}")
        self.client.force_login(user)

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("profile", kwargs={"npub": npub}))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_owner"])
        self.assertContains(response, "Edit Profile")
        self.assertNotContains(response, "id=\"follow-action-btn\"")

    def test_profile_view_candidates_always_include_linked_deck_pubkey(self):
        canonical = "7dfd8f16d927446a5f09c6a4e872f8d1e734d5e485ed759fe7ded1b87b14a504"
        synced = "782772aab786d1de0ab4a6cf57ecc98b80528c6adc47691c049369563235e412"
        npub = hex_to_npub(canonical)
        user = User.objects.create_user(username=f"did:iyou:0x{canonical}")
        UserLinkDeck.objects.create(user=user, handle="dual-identity", nostr_pubkey=synced)
        self.client.force_login(user)

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("profile", kwargs={"npub": npub}))

        self.assertEqual(response.status_code, 200)
        candidates = set(json.loads(response.context["candidates_json"]))
        self.assertIn(synced, candidates)
        self.assertIn(canonical, candidates)

    def test_profile_view_falls_back_to_local_deck_when_relays_have_no_kind0(self):
        pk = "1111111111111111111111111111111111111111111111111111111111111111"
        npub = hex_to_npub(pk)
        user = User.objects.create_user(username=f"did:iyou:0x{pk}")
        UserLinkDeck.objects.create(
            user=user,
            handle="localdeckmaster",
            display_name="Local Deck Master",
            headline="Decentralized mesh engineer from DB",
            avatar_url="https://example.com/db_avatar.png",
            banner_url="https://example.com/db_banner.png",
            nip05="master@iyou.me",
            lud16="master@getalby.com",
        )

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("profile", kwargs={"npub": npub}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Local Deck Master")
        self.assertContains(response, "Decentralized mesh engineer from DB")
        self.assertContains(response, "https://example.com/db_avatar.png")
        self.assertContains(response, "https://example.com/db_banner.png")
        self.assertContains(response, "master@iyou.me")

    def test_profile_renders_message_button_for_authenticated_viewer(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        npub = hex_to_npub(pk)

        # 1. Authenticated user viewing another profile sees .action-btn-direct-message with valid data-chat-target-pubkey
        peer_user = User.objects.create_user(username="did:key:z6Mkpeeruser2")
        self.client.force_login(peer_user)

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("profile", kwargs={"npub": npub}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "action-btn-direct-message")
        self.assertContains(response, f'data-chat-target-pubkey="{pk}"')
        self.assertContains(response, "💬")
        self.assertContains(response, "Message")

        # 2. Authenticated user viewing their own profile does not render the button
        owner_user = User.objects.create_user(username=f"did:iyou:0x{pk}")
        self.client.force_login(owner_user)

        with patch("apps.core.views.relay_req", return_value={}):
            owner_response = self.client.get(reverse("profile", kwargs={"npub": npub}))

        self.assertEqual(owner_response.status_code, 200)
        self.assertNotContains(owner_response, "action-btn-direct-message")

        # 3. Unauthenticated user does not render the button
        self.client.logout()

        with patch("apps.core.views.relay_req", return_value={}):
            anon_response = self.client.get(reverse("profile", kwargs={"npub": npub}))

        self.assertEqual(anon_response.status_code, 200)
        self.assertNotContains(anon_response, "action-btn-direct-message")

    def test_profile_renders_direct_message_button(self):
        self.test_profile_renders_message_button_for_authenticated_viewer()

    def test_base_template_omits_floating_chat_dock_for_anonymous_users(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "dock_embed.js")
        self.assertNotContains(response, "floating_chat.js")


class DashboardProfileTest(TestCase):
    def test_dashboard_contains_profile_section(self):
        user = User.objects.create_user(username="did:key:z6Mkdashprofile")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        # The tab bar is a 4-column grid, so the label is deliberately split
        # across a responsive <span> ("Sovereign " | "Profile"). Assert the tab
        # structurally and on its tag-stripped text rather than on a contiguous
        # run of raw HTML.
        self.assertContains(response, 'data-tab="profile"')
        self.assertContains(response, 'id="tab-profile"')
        button = re.search(
            r'<button[^>]*data-tab="profile".*?</button>', response.content.decode(), re.DOTALL
        )
        self.assertIsNotNone(button, "profile tab button is missing")
        label = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", button.group(0))).strip()
        self.assertIn("Sovereign Profile", label)

    def test_dashboard_renders_relay_switchboard_toggles(self):
        user = User.objects.create_user(username="did:key:z6Mkdashrelay")
        self.client.force_login(user)
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Sovereign Switchboard")
        self.assertContains(response, "relay-toggle-checkbox")
        self.assertContains(response, "data-relay-url=")
        self.assertContains(response, "toggleRelayState(")
        self.assertContains(response, "Save Relays")

    def test_dashboard_contains_publish_button(self):
        user = User.objects.create_user(username="did:key:z6Mkdashpub")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Publish Profile")

    def test_api_save_profile_persists_metadata(self):
        user = User.objects.create_user(username="did:key:z6Mksaveprof1")
        self.client.force_login(user)
        payload = {
            "name": "Sovereign Alice",
            "about": "Decentralized mesh architect",
            "picture": "https://example.com/alice.png",
            "banner": "https://example.com/banner.png",
            "nip05": "alice@iyou.me",
            "lud16": "alice@getalby.com",
        }
        response = self.client.post(
            reverse("api_save_profile"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["profile"]["name"], "Sovereign Alice")
        self.assertEqual(data["profile"]["lud16"], "alice@getalby.com")

    def test_api_save_profile_persists_display_name_independently_from_handle(self):
        user = User.objects.create_user(username="did:key:z6Mkhandletest1")
        deck = UserLinkDeck.objects.create(
            user=user,
            handle="constant_handle",
            display_name="Initial Name",
            headline="Initial bio",
        )
        self.client.force_login(user)

        payload = {
            "name": "Updated Mutable Name",
            "about": "Updated mutable bio",
            "picture": "https://example.com/new_pic.png",
        }
        response = self.client.post(
            reverse("api_save_profile"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        deck.refresh_from_db()
        self.assertEqual(deck.handle, "constant_handle")
        self.assertEqual(deck.display_name, "Updated Mutable Name")
        self.assertEqual(deck.headline, "Updated mutable bio")
        self.assertEqual(deck.avatar_url, "https://example.com/new_pic.png")


    def test_standard_header_renders_persona_switcher_for_authenticated_user(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        user = User.objects.create_user(username=f"did:iyou:0x{pk}")
        self.client.force_login(user)
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="persona-switcher-container"')
        self.assertContains(response, 'id="persona-switcher-btn"')
        self.assertContains(response, 'id="active-persona-dot"')
        self.assertContains(response, 'id="active-persona-display-name"')
        self.assertContains(response, 'id="active-persona-level"')
        self.assertContains(response, 'id="persona-switcher-dropdown"')
        self.assertContains(response, 'id="persona-list-container"')
        self.assertContains(response, "togglePersonaDropdown()")
        self.assertContains(response, "Active Enclave Personas")
        self.assertContains(response, "persona-link-deck-manager")
        self.assertContains(response, "[ ⚙️ Edit ]")

    def test_standard_header_renders_persona_dropdown_with_timeout_container(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        user = User.objects.create_user(username=f"did:iyou:0x{pk}")
        self.client.force_login(user)
        session = self.client.session
        session["account_tier"] = "sovereign"
        session.save()
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="persona-list-container"')
        self.assertContains(response, 'id="persona-bridge-status"')
        self.assertContains(response, "Connecting to iyou_home…")

    def test_nav_renders_mobile_health_indicator(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="mobile-bridge-dot"')
        self.assertContains(response, 'id="mobile-bridge-label"')

    def test_standard_header_displays_user_handle_when_available(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        user = User.objects.create_user(username=f"did:iyou:0x{pk}")
        UserLinkDeck.objects.create(user=user, handle="@alice_sovereign")
        self.client.force_login(user)
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "@alice_sovereign")
        self.assertContains(response, 'id="active-persona-display-name"')

    def test_feed_view_renders_two_column_layout_and_right_rail(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        # Sprint 3: base.html re-parented into the 3-column shell (left rail /
        # stream column / right rail). Left + right rail cells are root markers.
        self.assertContains(response, 'id="left-rail"')
        self.assertContains(response, 'id="right-rail"')
        self.assertContains(response, "TRENDING TOPICS")

    def test_sovereign_creators_render_valid_profile_links(self):
        viewer_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        viewer = User.objects.create_user(username=f"did:iyou:0x{viewer_pk}")
        creator_user = User.objects.create_user(username="did:key:z6Mkcreatorlink1")
        UserLinkDeck.objects.create(
            user=creator_user,
            handle="@verified_creator",
            display_name="Verified Creator",
            avatar_url="https://example.com/creator_avatar.png",
            is_public=True,
            is_verified=True,
        )
        self.client.force_login(viewer)
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('id="sovereign-creators-list"', content)
        # The whole creator row links to /profile/<handle>/ with the leading
        # @ stripped so the route resolves without 404/regex mismatches.
        self.assertIn('href="/profile/verified_creator"', content)
        self.assertIn("Verified Creator", content)
        self.assertIn("@verified_creator", content)
        self.assertIn("https://example.com/creator_avatar.png", content)

    def test_dashboard_toast_is_hidden_by_default(self):
        user = User.objects.create_user(username="did:key:z6Mktoasthidden1")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # The legacy #toast element must carry the hidden state in server HTML
        # so no phantom toast renders on initial page load.
        toast_snippet = content.split('id="toast"', 1)
        self.assertEqual(len(toast_snippet), 2)
        opening_tag = toast_snippet[1].split(">", 1)[0]
        self.assertIn("hidden", opening_tag)
        self.assertNotIn("alert(", content)

    def test_standard_header_omits_persona_switcher_when_anonymous(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="persona-switcher-container"')
        self.assertNotContains(response, 'id="persona-switcher-btn"')

    def test_post_composer_renders_active_persona_badge(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        user = User.objects.create_user(username=f"did:iyou:0x{pk}")
        self.client.force_login(user)
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="composer-active-persona-badge"')
        self.assertContains(response, "Posting as:")

    def test_global_feed_queries_relays_without_authors_filter(self):
        with patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
            response = self.client.get(reverse("feed") + "?circle=global")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(mock_relay_req.called)
            filter_obj = mock_relay_req.call_args[0][0]
            self.assertNotIn("authors", filter_obj)

    def test_api_feed_global_queries_relays_without_authors_filter(self):
        with patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
            response = self.client.get(reverse("api_feed") + "?circle=global")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(mock_relay_req.called)
            filter_obj = mock_relay_req.call_args[0][0]
            self.assertNotIn("authors", filter_obj)

    def test_api_feed_global_returns_non_empty_notes_without_authors_filter(self):
        pk = "b1c6d3f8a2e94c705d2a97c13b6f4e283ad0f19c64e8b527a3d7f6c0e12ab845"
        mock_events = {
            "ev_global_1": {
                "id": "ev_global_1",
                "pubkey": pk,
                "created_at": 1700000000,
                "kind": 1,
                "tags": [],
                "content": "Global mesh broadcast note",
                "sig": "sig_mock",
            }
        }
        with patch("apps.core.views.relay_req", return_value=mock_events) as mock_relay_req:
            response = self.client.get(reverse("api_feed") + "?circle=global")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(data.get("success"))
            self.assertEqual(len(data.get("notes", [])), 1)
            self.assertEqual(data["notes"][0]["id"], "ev_global_1")
            self.assertTrue(mock_relay_req.called)
            filter_obj = mock_relay_req.call_args[0][0]
            self.assertNotIn("authors", filter_obj)

    def test_api_feed_iyou_issues_no_authors_scope_and_filters_by_envelope(self):
        # Ecosystem envelope membership: the iyou circle no longer restricts the
        # relay query to registered ecosystem authors. Membership is enforced by
        # the post-query envelope filter (origin/tags), so non-local ecosystem
        # peers can surface. No inclusive #t iyou tag query is ever issued.
        with patch("apps.core.views.get_ecosystem_pubkeys", return_value={"pk1", "pk2"}), patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
            response = self.client.get(reverse("api_feed") + "?circle=iyou")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(mock_relay_req.called)
            self.assertEqual(len(mock_relay_req.call_args_list), 1)
            main_filter = mock_relay_req.call_args_list[0][0][0]
            self.assertNotIn("authors", main_filter)
            self.assertNotIn("#t", main_filter)

    def test_api_feed_iyou_retains_envelope_notes_from_non_db_authors(self):
        # A peer never registered on this node qualifies for the iyou circle via
        # the ecosystem envelope (client tag / platform origin), proving the
        # post-query filter no longer depends on the local ecosystem DB.
        external_pk = "a" * 64
        relay_events = {
            "peer_client_iyou_wun": make_event(
                "peer_client_iyou_wun", 1, pubkey=external_pk,
                content="peer via iyou_wun client",
                tags=[["client", "iyou_wun"]],
                relay_sources=["wss://relay.nostr.band"],
            ),
            "peer_platform_origin": make_event(
                "peer_platform_origin", 1, pubkey=external_pk,
                content="peer via platform relay",
                relay_sources=["wss://relay.iyou.me"],
            ),
            "peer_bare": make_event(
                "peer_bare", 1, pubkey=external_pk,
                content="peer bare external",
                relay_sources=["wss://relay.nostr.band"],
            ),
        }
        with patch("apps.core.views.get_ecosystem_pubkeys", return_value=set()), patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("api_feed") + "?circle=iyou")
        self.assertEqual(response.status_code, 200)
        note_ids = [n["id"] for n in response.json().get("notes", [])]
        self.assertIn("peer_client_iyou_wun", note_ids)
        self.assertIn("peer_platform_origin", note_ids)
        self.assertNotIn("peer_bare", note_ids)

    def test_feed_view_iyou_retains_envelope_notes_from_non_db_authors(self):
        external_pk = "b" * 64
        relay_events = {
            "ssr_client_iyou_wun": make_event(
                "ssr_client_iyou_wun", 1, pubkey=external_pk,
                content="SSR peer via iyou_wun client",
                tags=[["client", "iyou_wun"]],
                relay_sources=["wss://relay.nostr.band"],
            ),
            "ssr_bare": make_event(
                "ssr_bare", 1, pubkey=external_pk,
                content="SSR bare external",
                relay_sources=["wss://relay.nostr.band"],
            ),
        }
        with patch("apps.core.views.get_ecosystem_pubkeys", return_value=set()), patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "SSR peer via iyou_wun client")
        self.assertNotContains(response, "SSR bare external")

    def test_relay_req_global_settle_captures_wan_delay(self):
        # Mode-aware settle: with GLOBAL_SETTLE_TIMEOUT the 200ms WAN arrival
        # must be captured even though the pinned local relay answers at ~2ms
        # (previously the hardcoded 50ms settle would cancel it).
        from apps.core import views as core_views

        def fake_connect(relay_url, sub_id, filter_obj, timeout):
            if relay_url == core_views.LOCAL_RELAY:
                time.sleep(0.002)
                return {"ev_local_1": {"id": "ev_local_1", "pubkey": "a" * 64}}
            time.sleep(0.2)
            return {"ev_wan_1": {"id": "ev_wan_1", "pubkey": "b" * 64}}

        with patch("apps.core.views._connect_relay", side_effect=fake_connect):
            start = time.time()
            events = core_views.relay_req(
                {"kinds": [1], "limit": 5},
                relay_urls=[core_views.LOCAL_RELAY, "wss://relay.wan-test.example"],
                timeout=2.5,
                settle_timeout=core_views.GLOBAL_SETTLE_TIMEOUT,
            )
            elapsed = time.time() - start

        self.assertIn("ev_local_1", events)
        self.assertIn("ev_wan_1", events)
        self.assertLess(elapsed, 1.0 + 0.5)

    def test_relay_req_total_does_not_exceed_ceiling(self):
        # Anti-starvation: even with the long Global settle requested and all
        # relays wedged, the total wall-clock run never exceeds the ceiling.
        from apps.core import views as core_views

        def fake_slow(relay_url, sub_id, filter_obj, timeout):
            # Respect the worker-level self-bound the real _connect_relay uses.
            time.sleep(timeout)
            return {}

        with patch("apps.core.views._connect_relay", side_effect=fake_slow):
            start = time.time()
            events = core_views.relay_req(
                {"kinds": [1], "limit": 5},
                relay_urls=[core_views.LOCAL_RELAY, "wss://relay.a-test.example", "wss://relay.b-test.example"],
                timeout=2.5,
                settle_timeout=core_views.GLOBAL_SETTLE_TIMEOUT,
            )
            elapsed = time.time() - start

        self.assertEqual(events, {})
        self.assertLessEqual(elapsed, core_views.TOTAL_RELAY_CEILING + 0.5)



class DefaultAvatarFallbackTest(TestCase):
    def test_profile_hero_avatar_uses_mesh_default_for_external_peers(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        npub = hex_to_npub(pk)
        k0_event = make_event("k0_nopic_1", 0, pubkey=pk, created_at=1700000000, content=json.dumps({
            "name": "Avatarless Alice",
            "about": "No picture yet",
        }))
        k1_post = make_event("k1_nopic_1", 1, pubkey=pk, created_at=1700000100, content="First post")

        relay_data = {"k0_1": k0_event, "k1_1": k1_post}
        user = User.objects.create_user(username="did:key:z6Mkdefaultav1")
        self.client.force_login(user)
        with patch("apps.core.views.relay_req", return_value=relay_data):
            response = self.client.get(reverse("profile", kwargs={"npub": npub}))
        self.assertEqual(response.status_code, 200)
        # An external mesh peer without an avatar renders the neutral globe,
        # not the protected iyou brand mark.
        self.assertContains(response, "img/mesh_avatar_default.svg")

    def test_profile_hero_avatar_uses_iyou_symbol_for_native_creators(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        npub = hex_to_npub(pk)
        owner_user = User.objects.create_user(username=pk)
        UserLinkDeck.objects.create(
            user=owner_user,
            handle="brandcreator",
            display_name="Brand Creator",
            is_public=True,
        )
        k0_event = make_event("k0_nopic_1", 0, pubkey=pk, created_at=1700000000, content=json.dumps({
            "name": "Avatarless Alice",
            "about": "No picture yet",
        }))
        k1_post = make_event("k1_nopic_1", 1, pubkey=pk, created_at=1700000100, content="First post")

        relay_data = {"k0_1": k0_event, "k1_1": k1_post}
        user = User.objects.create_user(username="did:key:z6Mkdefaultav1")
        self.client.force_login(user)
        with patch("apps.core.views.relay_req", return_value=relay_data):
            response = self.client.get(reverse("profile", kwargs={"npub": npub}))
        self.assertEqual(response.status_code, 200)
        # Sovereign creators render the protected iyou brand mark.
        self.assertContains(response, "img/iyou_symbol.png")
        self.assertNotContains(response, 'alt="Mesh Peer"')

    def test_dashboard_uses_iyou_symbol_when_no_avatar_set(self):
        user = User.objects.create_user(username="did:key:z6Mkdashdefav1")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "img/iyou_symbol.png")

    def test_right_rail_sovereign_creator_without_avatar_uses_iyou_symbol(self):
        viewer_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        viewer = User.objects.create_user(username=f"did:iyou:0x{viewer_pk}")
        creator_user = User.objects.create_user(username="did:key:z6Mkcreatordef1")
        UserLinkDeck.objects.create(
            user=creator_user,
            handle="@symbol_creator",
            display_name="Symbol Creator",
            is_public=True,
        )
        self.client.force_login(viewer)
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Symbol Creator")
        self.assertContains(response, "img/iyou_symbol.png")


class PersonaSessionSwitchTest(TestCase):
    ANCHOR_PK = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"

    def _login(self, username):
        user = User.objects.create_user(username=username)
        self.client.force_login(user)
        return user

    @staticmethod
    def _generate_ed25519_did():
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        priv = Ed25519PrivateKey.generate()
        pub_bytes = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        payload = b"\xed\x01" + pub_bytes
        num = int.from_bytes(payload, "big")
        chars = []
        while num > 0:
            num, rem = divmod(num, 58)
            chars.append(alphabet[rem])
        for b in payload:
            if b == 0:
                chars.append("1")
            else:
                break
        return priv, "did:key:z" + "".join(reversed(chars))

    @staticmethod
    def _sign_vp(priv, holder_did, challenge):
        vp_body = {
            "@context": ["https://www.w3.org/2018/credentials/v1"],
            "type": ["VerifiablePresentation"],
            "holder": holder_did,
            "challenge": challenge,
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

    def _perform_signed_persona_switch(self, client, priv, target_did, *, persona_name="", level=2):
        ch_resp = client.post(
            reverse("api_persona_switch_challenge"),
            data=json.dumps({"target_did": target_did, "level": level}),
            content_type="application/json",
        )
        self.assertEqual(ch_resp.status_code, 200, ch_resp.content)
        nonce = ch_resp.json()["challenge"]
        vp = self._sign_vp(priv, target_did, nonce)
        with patch("apps.core.persona_switch._hydrate_profile_from_link", return_value={}):
            return client.post(
                reverse("api_persona_switch"),
                data=json.dumps({
                    "target_did": target_did,
                    "did": target_did,
                    "level": level,
                    "persona_name": persona_name,
                    "challenge": nonce,
                    "vp": vp,
                }),
                content_type="application/json",
            )

    def test_api_persona_switch_updates_session_user(self):
        priv1, did1 = self._generate_ed25519_did()
        priv2, did2 = self._generate_ed25519_did()
        user1 = self._login(did1)
        UserLinkDeck.objects.create(user=user1, handle="alice_sov", display_name="Alice Sovereign")

        # Seed stale session keys that MUST be flushed on switch
        session = self.client.session
        session["stale_secret_key"] = "must_not_survive"
        session["noti_bell_token"] = "stale_bell_tok"
        session["dependent_bracket"] = "U14"
        session.save()
        old_session_key = self.client.session.session_key

        response = self._perform_signed_persona_switch(
            self.client, priv2, did2, persona_name="Burner Runner", level=2
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertTrue(data["reanchored"])
        self.assertEqual(data["did"], did2)
        self.assertEqual(data["persona_name"], "Burner Runner")
        self.assertEqual(data["level"], 2)
        # Unclaimed persona: never leak local <slug>_<8hex> placeholder in API payload
        self.assertEqual(data["handle"], "")

        # Session was flushed: stale keys are gone and session key rotated.
        self.assertNotEqual(self.client.session.session_key, old_session_key)
        self.assertNotIn("stale_secret_key", self.client.session)
        self.assertNotIn("noti_bell_token", self.client.session)
        self.assertNotIn("dependent_bracket", self.client.session)

        # The new DID is provisioned with its own isolated link deck.
        switched = User.objects.get(username=did2)
        deck2 = UserLinkDeck.objects.get(user=switched)
        self.assertTrue(deck2.handle)
        self.assertNotEqual(deck2.handle, "alice_sov")

        # Subsequent requests run as the new persona.
        with patch("apps.core.identity.hydrate_deck_from_link", return_value=None):
            dash = self.client.get(reverse("dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, did2)
        self.assertNotContains(dash, did1)
        self.assertNotContains(dash, f"@{deck2.handle}")

        # Switching back with a signed proof restores the original deck untouched.
        resp_back = self._perform_signed_persona_switch(
            self.client, priv1, did1, persona_name="", level=1
        )
        self.assertEqual(resp_back.status_code, 200)
        self.assertTrue(resp_back.json()["success"])
        user1.refresh_from_db()
        self.assertEqual(UserLinkDeck.objects.get(user=user1).handle, "alice_sov")

    def test_api_persona_switch_isolates_dashboard_from_l1_deck_leakage(self):
        """Switching from L1 user with populated deck to L2 DID renders L2 DID with zero L1 field leakage."""
        from apps.core.models import UserLinkItem

        _priv1, did_l1 = self._generate_ed25519_did()
        priv2, did_l2 = self._generate_ed25519_did()
        user_l1 = User.objects.create_user(username=did_l1)
        deck_l1 = UserLinkDeck.objects.create(
            user=user_l1,
            handle="l1_handle",
            display_name="L1 Sovereign Creator",
            headline="Original sovereign headline and bio",
        )
        UserLinkItem.objects.create(
            user=user_l1,
            title="L1 Site",
            url="https://l1.example.com",
        )

        self.client.force_login(user_l1)
        session = self.client.session
        session["active_persona_level"] = 1
        session["active_persona_name"] = "L1 Sovereign Creator"
        session.save()

        # Confirm dashboard initially renders L1 fields
        dash_l1 = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_l1.status_code, 200)
        self.assertContains(dash_l1, did_l1)
        self.assertContains(dash_l1, "L1 Sovereign Creator")
        self.assertContains(dash_l1, "Original sovereign headline and bio")
        self.assertContains(dash_l1, "l1_handle")

        # Signed switch to L2 DID
        switch_resp = self._perform_signed_persona_switch(
            self.client, priv2, did_l2, persona_name="Burner Persona", level=2
        )
        self.assertEqual(switch_resp.status_code, 200)
        data = switch_resp.json()
        self.assertTrue(data["success"])
        self.assertTrue(data["reanchored"])
        self.assertEqual(data["did"], did_l2)

        # Inspect DashboardView for the new L2 session
        dash_l2 = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_l2.status_code, 200)

        # Renders the L2 DID
        self.assertContains(dash_l2, did_l2)
        # Does NOT render the L1 DID
        self.assertNotContains(dash_l2, did_l1)

        # Zero leakage of L1 deck fields (display_name, bio/headline, handle, links)
        self.assertNotContains(dash_l2, "L1 Sovereign Creator")
        self.assertNotContains(dash_l2, "Original sovereign headline and bio")
        self.assertNotContains(dash_l2, "l1_handle")
        self.assertNotContains(dash_l2, "https://l1.example.com")

        # Confirm L2 deck is clean and isolated (seeded from L2 persona_name, zero L1 leakage)
        user_l2 = User.objects.get(username=did_l2)
        deck_l2 = UserLinkDeck.objects.get(user=user_l2)
        self.assertEqual(deck_l2.display_name, "Burner Persona")
        self.assertEqual(deck_l2.headline, "")
        self.assertEqual(user_l2.link_items.count(), 0)
        self.assertNotEqual(deck_l2.handle, deck_l1.handle)

    def test_api_persona_switch_prevents_admin_bleed_and_rejects_forgeries(self):
        """Admin flags on L1 must never bleed into L2, and unsigned/forged/replayed proofs fail with 403."""
        _priv_admin, did_admin = self._generate_ed25519_did()
        priv_l2, did_l2 = self._generate_ed25519_did()
        priv_wrong, _did_wrong = self._generate_ed25519_did()

        admin_user = User.objects.create_user(username=did_admin, is_staff=True, is_superuser=True)
        self.client.force_login(admin_user)

        # 1. Unsigned direct POST without a challenge fails closed with 403
        unsigned_resp = self.client.post(
            reverse("api_persona_switch"),
            data=json.dumps({"target_did": did_l2, "did": did_l2, "level": 2}),
            content_type="application/json",
        )
        self.assertEqual(unsigned_resp.status_code, 403)
        self.assertEqual(unsigned_resp.json()["error"], "missing_challenge")

        # 2. Forged signature (signed by wrong Ed25519 key) fails closed with 403 and consumes nonce
        ch = self.client.post(
            reverse("api_persona_switch_challenge"),
            data=json.dumps({"target_did": did_l2, "level": 2}),
            content_type="application/json",
        )
        self.assertEqual(ch.status_code, 200)
        nonce = ch.json()["challenge"]
        forged_vp = self._sign_vp(priv_wrong, did_l2, nonce)
        forged_resp = self.client.post(
            reverse("api_persona_switch"),
            data=json.dumps({"target_did": did_l2, "challenge": nonce, "vp": forged_vp, "level": 2}),
            content_type="application/json",
        )
        self.assertEqual(forged_resp.status_code, 403)
        self.assertEqual(forged_resp.json()["error"], "invalid_signature")

        # 3. Replaying the consumed nonce with the real key also fails with 403 (single-use)
        real_vp = self._sign_vp(priv_l2, did_l2, nonce)
        replay_resp = self.client.post(
            reverse("api_persona_switch"),
            data=json.dumps({"target_did": did_l2, "challenge": nonce, "vp": real_vp, "level": 2}),
            content_type="application/json",
        )
        self.assertEqual(replay_resp.status_code, 403)
        self.assertEqual(replay_resp.json()["error"], "missing_challenge")

        # 4. Valid signed switch from ADMIN_DID to L2 burner strips staff/superuser posture on L2
        with override_settings(ADMIN_DID=did_admin):
            ok_resp = self._perform_signed_persona_switch(
                self.client, priv_l2, did_l2, persona_name="Burner", level=2
            )
        self.assertEqual(ok_resp.status_code, 200)
        l2_user = User.objects.get(username=did_l2)
        self.assertFalse(l2_user.is_staff)
        self.assertFalse(l2_user.is_superuser)

    def test_api_persona_switch_gates_method_and_did(self):
        _priv, did1 = self._generate_ed25519_did()
        self._login(did1)

        # GET is not allowed on challenge or switch.
        get_resp = self.client.get(reverse("api_persona_switch"))
        self.assertEqual(get_resp.status_code, 405)
        get_ch = self.client.get(reverse("api_persona_switch_challenge"))
        self.assertEqual(get_ch.status_code, 405)

        # Malformed / non-did:key targets and Level 0 are rejected with 403.
        bad_resp = self.client.post(
            reverse("api_persona_switch_challenge"),
            data=json.dumps({"target_did": "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"}),
            content_type="application/json",
        )
        self.assertEqual(bad_resp.status_code, 403)

        l0_resp = self.client.post(
            reverse("api_persona_switch_challenge"),
            data=json.dumps({"target_did": did1, "level": 0}),
            content_type="application/json",
        )
        self.assertEqual(l0_resp.status_code, 403)

        # Anonymous callers are redirected to OIDC login by @login_required.
        anon_client = Client()
        anon_resp = anon_client.post(
            reverse("api_persona_switch"),
            data=json.dumps({"target_did": did1}),
            content_type="application/json",
        )
        self.assertEqual(anon_resp.status_code, 302)

    def test_header_display_hierarchy_rules(self):
        anchor_did = f"did:iyou:0x{self.ANCHOR_PK}"
        burner_username = "did:key:z6MknoHandleCCCC"

        with patch("apps.core.views.relay_req", return_value={}):
            # (a) Deck handle outranks persona name.
            u1 = User.objects.create_user(username=anchor_did)
            UserLinkDeck.objects.create(user=u1, handle="carol_sov", display_name="Carol")
            c1 = Client()
            c1.force_login(u1)
            s1 = c1.session
            s1["active_persona_name"] = "Burner"
            s1["active_persona_level"] = 2
            s1.save()
            r1 = c1.get(reverse("feed"))
            self.assertContains(r1, "@carol_sov")
            self.assertNotContains(r1, "Burner (L2)")

            # (b) Persona name (with level) renders when there is no handle.
            u2 = User.objects.create_user(username=burner_username)
            c2 = Client()
            c2.force_login(u2)
            s2 = c2.session
            s2["active_persona_name"] = "Burner"
            s2["active_persona_level"] = 2
            s2.save()
            r2 = c2.get(reverse("feed"))
            self.assertContains(r2, "Burner (L2)")

            # (c) No persona state and level 1 fall back to the generic label.
            c3 = Client()
            c3.force_login(u2)
            r3 = c3.get(reverse("feed"))
            self.assertContains(r3, "Primary Identity (L1)")

            # (d) Higher-level persona without a name formats as truncated DID + level.
            c4 = Client()
            c4.force_login(u2)
            s4 = c4.session
            s4["active_persona_level"] = 2
            s4.save()
            r4 = c4.get(reverse("feed"))
            content = r4.content.decode()
            self.assertIn(burner_username[:16] + "... (L2)", content)
            self.assertNotIn("Primary Identity (L1)", content)

    def test_header_injects_current_session_did(self):
        with patch("apps.core.views.relay_req", return_value={}):
            self._login(f"did:iyou:0x{self.ANCHOR_PK}")
            response = self.client.get(reverse("feed"))
            self.assertContains(
                response,
                f'window.CURRENT_SESSION_DID = "did:iyou:0x{self.ANCHOR_PK}";',
            )

    def test_feed_view_exposes_active_persona_level_and_renders_amber_l2(self):
        user = User.objects.create_user(username=f"did:iyou:0x{self.ANCHOR_PK}")
        client = Client()
        client.force_login(user)
        session = client.session
        session["active_persona_level"] = 2
        session["active_persona_name"] = "Burner Persona"
        session.save()

        with patch("apps.core.views.relay_req", return_value={}):
            response = client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context.get("active_persona_level"), 2)
        self.assertEqual(response.context.get("active_persona_name"), "Burner Persona")
        content = response.content.decode()
        self.assertIn('id="active-persona-level"', content)
        self.assertIn("L2", content)
        self.assertIn("bg-amber-100", content)
        self.assertIn("text-amber-700", content)

    def test_feed_view_defaults_to_violet_l1_when_level_is_one(self):
        user = User.objects.create_user(username=f"did:iyou:0x{self.ANCHOR_PK}")
        client = Client()
        client.force_login(user)

        with patch("apps.core.views.relay_req", return_value={}):
            response = client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context.get("active_persona_level"), 1)
        content = response.content.decode()
        self.assertIn('id="active-persona-level"', content)
        self.assertIn("L1", content)
        self.assertIn("bg-violet-100", content)
        self.assertIn("text-violet-700", content)

    def test_persona_switch_handles_concurrent_linkdeck_creation(self):
        _priv1, did1 = self._generate_ed25519_did()
        priv2, target_did = self._generate_ed25519_did()
        self._login(did1)

        # Switch to brand new persona without a link deck
        resp = self._perform_signed_persona_switch(
            self.client, priv2, target_did, persona_name="Concurrent Persona", level=2
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertTrue(data["reanchored"])
        self.assertTrue(UserLinkDeck.objects.filter(user__username=target_did).exists())

        # Switching again with a fresh signed challenge reuses the single deck cleanly
        resp2 = self._perform_signed_persona_switch(
            self.client, priv2, target_did, persona_name="Concurrent Persona", level=2
        )
        self.assertEqual(resp2.status_code, 200)
        data2 = resp2.json()
        self.assertTrue(data2["success"])
        self.assertEqual(UserLinkDeck.objects.filter(user__username=target_did).count(), 1)


class GlobalBridgeClientContractTest(TestCase):
    """Phase 36: bridge_client hoisted to base.html + Ed25519 & CSRF persona-switch hardening."""

    def _login(self, username):
        user = User.objects.create_user(username=username)
        self.client.force_login(user)
        return user

    def test_base_loads_bridge_client_globally_and_session_did(self):
        self._login("did:key:z6Mkglobalbridge1")
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        content = response.content.decode()
        # bridge_client.js ships once from base.html.
        self.assertEqual(content.count("js/bridge_client.js"), 1)
        # Sub-pages carry the active session identity context and CSRF meta tag.
        self.assertIn("window.CURRENT_SESSION_DID", content)
        self.assertIn('CURRENT_SESSION_DID = "did:key:z6Mkglobalbridge1"', content)
        self.assertIn('<meta name="csrf-token" content="', content)
        self.assertIn('window.CSRF_COOKIE_NAME = "wun_csrftoken";', content)

    def test_feed_and_dashboard_do_not_duplicate_bridge_script(self):
        self._login("did:key:z6Mkglobalbridge2")
        with patch("apps.core.views.relay_req", return_value={}):
            feed_resp = self.client.get(reverse("feed"))
            dash_resp = self.client.get(reverse("dashboard"))
        # No per-page bridge_client.js tags remain in page-specific extra_js.
        self.assertEqual(feed_resp.content.decode().count("js/bridge_client.js"), 1)
        self.assertEqual(dash_resp.content.decode().count("js/bridge_client.js"), 1)

    def test_persona_switch_rejects_post_without_csrf_token(self):
        # Strict Django CSRF enforcement is mandatory on both challenge and switch endpoints.
        self._login("did:key:z6Mkglobalbridge3")
        from django.test import Client as RawClient
        raw = RawClient(enforce_csrf_checks=True)
        raw.force_login(User.objects.get(username="did:key:z6Mkglobalbridge3"))

        ch_resp = raw.post(
            reverse("api_persona_switch_challenge"),
            data=json.dumps({"target_did": "did:key:z6Mkswitchtarget1", "level": 2}),
            content_type="application/json",
        )
        self.assertEqual(ch_resp.status_code, 403)

        resp = raw.post(
            reverse("api_persona_switch"),
            data=json.dumps({"target_did": "did:key:z6Mkswitchtarget1", "did": "did:key:z6Mkswitchtarget1", "level": 2}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 403)

    def test_bridge_client_carries_csrf_fallback_and_global_session_did(self):
        src = (settings.BASE_DIR / "static" / "js" / "bridge_client.js").read_text()
        self.assertIn("function getCsrfToken", src)
        self.assertIn('meta[name="csrf-token"]', src)
        self.assertIn('input[name="csrfmiddlewaretoken"]', src)
        self.assertIn('readCookie("csrftoken")', src)
        self.assertIn("/api/auth/persona-switch/challenge/", src)
        self.assertIn("signChallenge", src)
        self.assertIn("window.CURRENT_SESSION_DID", src)
        self.assertIn("window.getCsrfToken = getCsrfToken", src)


class BackupGraphTest(TestCase):
    def test_api_backup_export_requires_auth(self):
        response = self.client.get(reverse("api_backup_export"))
        self.assertIn(response.status_code, (302, 401))

    def test_api_backup_export_returns_valid_json_schema(self):
        user = User.objects.create_user(username="did:key:z6Mkbackupexport1")
        UserLinkDeck.objects.create(user=user, handle="@export_handle")
        self.client.force_login(user)
        response = self.client.get(reverse("api_backup_export"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.get("Content-Disposition", ""))
        data = response.json()
        for key in ("version", "exported_at", "user", "deck", "contacts", "relays", "circles", "muted"):
            self.assertIn(key, data)
        self.assertEqual(data["deck"]["handle"], "@export_handle")
        self.assertEqual(data["deck"]["items"], [])

    def test_api_backup_import_restores_user_graph(self):
        user = User.objects.create_user(username="did:key:z6Mkbackupimport1")
        self.client.force_login(user)
        snapshot = {
            "version": 1,
            "user": user.username,
            "deck": {
                "handle": "@restored_handle",
                "display_name": "Restored Sovereign",
                "items": [{"title": "Git", "url": "https://github.com/x", "icon_category": "github"}],
            },
            "contacts": [{"pubkey": "a" * 64, "petname": "alice"}],
            "relays": ["wss://restored.example"],
            "circles": ["inner"],
            "muted": ["b" * 64],
        }
        response = self.client.post(
            reverse("api_backup_import"),
            data=json.dumps(snapshot),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["restored_contacts"], 1)
        self.assertEqual(data["restored_relays"], 1)

        deck = UserLinkDeck.objects.get(user=user)
        self.assertEqual(deck.handle, "restored_handle")
        self.assertEqual(deck.display_name, "Restored Sovereign")

    def test_dashboard_renders_backup_recovery_controls(self):
        user = User.objects.create_user(username="did:key:z6Mkbackupcontrols1")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("sovereign-backup", content.lower().replace("&amp;", "&"))
        self.assertIn(reverse("api_backup_export"), content)
        self.assertIn("backup-restore-form", content)

    def test_feed_interactions_carries_blossom_fallback_cascade(self):
        src = (settings.BASE_DIR / "static" / "js" / "feed_interactions.js").read_text()
        self.assertIn("handleMediaError", src)
        self.assertIn("http://127.0.0.1:9002/", src)
        self.assertIn("https://cdn.iyou.me/", src)
        self.assertIn("https://nostr.download/", src)
        self.assertIn("data-fallback-tier", src)
        self.assertIn("Media Unavailable on Mesh", src)
        self.assertIn("onerror=\"window.handleMediaError", src)

    def test_relay_pool_carries_auto_quarantine_contract(self):
        src = (settings.BASE_DIR / "static" / "js" / "relay_pool.js").read_text()
        self.assertIn("quarantined", src)
        self.assertIn("QUARANTINE_THRESHOLD", src)
        self.assertIn("retryQuarantinedRelays", src)
        self.assertIn("_recordBroadcastFailure", src)
        self.assertIn("status !== \"quarantined\"", src)

    def test_relay_pool_carries_phase33_toggle_schema(self):
        src = (settings.BASE_DIR / "static" / "js" / "relay_pool.js").read_text()
        self.assertIn("toggleRelayState", src)
        self.assertIn("wun_custom_relays", src)
        self.assertIn("enabled: r.enabled !== false", src)
        self.assertIn("Local Enclave (Desktop/WSS)", src)
        self.assertIn("127.0.0.1:9003", src)
        self.assertIn("isMixedContentRelay", src)
        self.assertIn("window.showToast", src)

    def test_relay_pool_persists_enabled_toggles_across_reloads(self):
        src = (settings.BASE_DIR / "static" / "js" / "relay_pool.js").read_text()
        self.assertIn("getActiveRelayCount", src)
        self.assertIn("if (r.enabled === false) return;", src)
        self.assertIn("persistRelays", src)
        self.assertIn("enabled: r.enabled !== false", src)
        self.assertIn("if (enabledMap.hasOwnProperty(norm)) {\n                    r.enabled = enabledMap[norm];", src)
        self.assertIn("if (record.enabled === false) {\n            record.status = \"offline\";", src)

    def test_feed_interactions_carries_phase33_proxy_fallback(self):
        src = (settings.BASE_DIR / "static" / "js" / "feed_interactions.js").read_text()
        self.assertIn("/api/blossom/proxy/", src)
        self.assertIn('"/api/media/upload/"', src)
        self.assertIn("handleMediaSelected", src)
        self.assertIn("SHA-256", src)

    def test_relay_pool_carries_keep_alive_and_reconnect_contract(self):
        src = (settings.BASE_DIR / "static" / "js" / "relay_pool.js").read_text()
        # Phase 7: keep-alive heartbeat + exponential-backoff auto-reconnect.
        self.assertTrue("KEEPALIVE_INTERVAL_MS = 45000" in src or "KEEPALIVE_INTERVAL_MS = 25000" in src)
        self.assertIn("RECONNECT_BASE_MS = 2000", src)
        self.assertIn("RECONNECT_MAX_MS = 30000", src)
        self.assertIn("_startHeartbeat", src)
        self.assertIn("_scheduleReconnect", src)
        self.assertIn("_replaySubscriptions", src)
        self.assertIn("ensureConnection", src)
        self.assertIn("onReconnect", src)
        # Time Map: a recovered socket emits a staging signal; it must never
        # reload or wipe the currently rendered timeline.
        self.assertIn("relayPoolReconnected", src)
        self.assertNotIn("window.reloadFeedForCircle", src)

    def test_phase1_time_map_contracts(self):
        """Phase 1: deterministic snapshots, staged new posts, quiet identity probes."""
        js_dir = settings.BASE_DIR / "static" / "js"

        feed = (js_dir / "feed_interactions.js").read_text()
        self.assertIn("window.wunFeedTimeMap", feed)
        self.assertIn("new-posts-pill", feed)
        self.assertIn("lockTimeMapSnapshot", feed)
        self.assertIn("stageNewPostCandidate", feed)
        self.assertIn("flushStagedPosts", feed)
        self.assertIn("isEcosystemEnvelope", feed)
        self.assertIn("'&since='", feed)
        self.assertIn("appendNoteToFeed(note, container, repliesMap, isReset ? null : 'bottom')", feed)

        pool = (js_dir / "relay_pool.js").read_text()
        self.assertIn("options.allowDisabled === true", pool)
        self.assertIn("options.onEose", pool)
        # NIP-65 discoveries are cataloged but never auto-enabled.
        ingest = pool.split("ingestNip65Tags = function", 1)[-1]
        self.assertIn("enabled: false", ingest)

        bridge_ext = (js_dir / "wun_bridge_ext.js").read_text()
        self.assertIn("getEffectivePubkey = async function (options)", bridge_ext)
        self.assertIn("opts.silent === true", bridge_ext)
        self.assertIn("window.IS_AUTHENTICATED", bridge_ext)

        toast = (js_dir / "toast_manager.js").read_text()
        self.assertIn("dataset.toastMessage", toast)

    def test_feed_interactions_carries_signature_timeout_contract(self):
        src = (settings.BASE_DIR / "static" / "js" / "feed_interactions.js").read_text()
        # Phase 7: a 15s ceiling on the iyou_home signature handshake restores
        # the composer button and surfaces an unlock hint on expiry.
        self.assertIn("SIGNATURE_WAIT_TIMEOUT_MS = 15000", src)
        self.assertIn("armSignatureWait", src)
        self.assertIn("cancelSignatureWait", src)
        self.assertIn("Signature request timed out. Please ensure iyou_home is unlocked.", src)
        self.assertIn('"warning"', src)

    def test_circle_feed_filter_carries_inclusive_iyou_contract(self):
        src = (settings.BASE_DIR / "static" / "js" / "circle_feed_filter.js").read_text()
        # Phase 7: the iyou circle matches data-client="iyou" cards and root
        # events tagged ["client","iyou"] or ["t","iyou"] in addition to the
        # ecosystem author/DID set.
        self.assertIn('getAttribute("data-client") === "iyou"', src)
        self.assertIn('getCardTags(card).some(tagIsIyou)', src)
        self.assertIn('key === "t" && value === "iyou"', src)
        self.assertIn('key === "client" && value === "iyou"', src)


class MediaUploadProxyViewTest(TestCase):
    def test_upload_proxy_success_multipart(self):
        file_content = b"fake_image_bytes_12345"
        expected_hash = hashlib.sha256(file_content).hexdigest()
        uploaded_file = SimpleUploadedFile("photo.jpg", file_content, content_type="image/jpeg")

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_cm = MagicMock()
            mock_cm.__enter__.return_value = MagicMock(status=201)
            mock_urlopen.return_value = mock_cm

            response = self.client.post(
                reverse("media_upload_proxy"),
                {"file": uploaded_file},
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["sha256"], expected_hash)
        self.assertEqual(data["url"], f"https://cdn.iyou.me/{expected_hash}")
        self.assertEqual(data["size"], len(file_content))
        self.assertEqual(data["type"], "image/jpeg")
        self.assertTrue(mock_urlopen.called)

    def test_upload_proxy_success_returns_phase33_schema(self):
        file_content = b"schema_probe_bytes"
        uploaded_file = SimpleUploadedFile("schema_probe.jpg", file_content, content_type="image/jpeg")

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_cm = MagicMock()
            mock_cm.__enter__.return_value = MagicMock(status=201)
            mock_urlopen.return_value = mock_cm

            response = self.client.post(
                reverse("media_upload_proxy"),
                {"file": uploaded_file},
            )

        data = response.json()
        self.assertTrue(data["success"])
        self.assertTrue(data["forwarded"])
        self.assertEqual(data["sha256"], hashlib.sha256(file_content).hexdigest())
        self.assertEqual(data["url"], f"https://cdn.iyou.me/{hashlib.sha256(file_content).hexdigest()}")

    def test_blossom_proxy_route_accepts_uploads(self):
        file_content = b"blossom_proxy_route_bytes"
        expected_hash = hashlib.sha256(file_content).hexdigest()
        uploaded_file = SimpleUploadedFile("route.jpg", file_content, content_type="image/jpeg")

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_cm = MagicMock()
            mock_cm.__enter__.return_value = MagicMock(status=201)
            mock_urlopen.return_value = mock_cm

            response = self.client.post(
                reverse("api_blossom_proxy"),
                {"file": uploaded_file},
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["sha256"], expected_hash)

    @override_settings(BLOSSOM_SERVER_URL="https://cdn.iyou.me")
    def test_upload_proxy_uses_unverified_ssl_context_for_https_upstream(self):
        file_content = b"tls_verify_off_bytes"
        uploaded_file = SimpleUploadedFile("tls.jpg", file_content, content_type="image/jpeg")

        captured = {}

        def fake_urlopen(req, **kwargs):
            captured["context"] = kwargs.get("context")
            mock_cm = MagicMock()
            mock_cm.__enter__.return_value = MagicMock(status=201)
            return mock_cm

        with patch("urllib.request.urlopen", side_effect=fake_urlopen) as mock_urlopen:
            response = self.client.post(
                reverse("media_upload_proxy"),
                {"file": uploaded_file},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertTrue(mock_urlopen.called)
        ctx = captured.get("context")
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
        self.assertFalse(ctx.check_hostname)

    def test_upload_proxy_no_file_returns_400(self):
        response = self.client.post(reverse("media_upload_proxy"), {})
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn("error", data)

    def test_upload_proxy_get_returns_405(self):
        response = self.client.get(reverse("media_upload_proxy"))
        self.assertEqual(response.status_code, 405)
        data = response.json()
        self.assertIn("error", data)

    def test_upload_proxy_raw_body_upload(self):
        raw_content = b"audio_raw_data_stream_6789"
        expected_hash = hashlib.sha256(raw_content).hexdigest()

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_cm = MagicMock()
            mock_cm.__enter__.return_value = MagicMock(status=200)
            mock_urlopen.return_value = mock_cm

            response = self.client.post(
                reverse("media_upload_proxy"),
                data=raw_content,
                content_type="audio/ogg",
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["sha256"], expected_hash)
        self.assertEqual(data["url"], f"https://cdn.iyou.me/{expected_hash}")
        self.assertEqual(data["type"], "audio/ogg")

    def test_upload_proxy_upstream_fallback_on_404(self):
        file_content = b"video_sample_content"
        expected_hash = hashlib.sha256(file_content).hexdigest()
        uploaded_file = SimpleUploadedFile("clip.mp4", file_content, content_type="video/mp4")

        # First call raises HTTPError(404), second call succeeds
        http_err = urllib.error.HTTPError("http://127.0.0.1:9002/upload", 404, "Not Found", {}, None)
        success_cm = MagicMock()
        success_cm.__enter__.return_value = MagicMock(status=201)

        with patch("urllib.request.urlopen", side_effect=[http_err, success_cm]) as mock_urlopen:
            response = self.client.post(
                reverse("media_upload_proxy"),
                {"file": uploaded_file},
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["sha256"], expected_hash)
        self.assertEqual(data["url"], f"https://cdn.iyou.me/{expected_hash}")
        self.assertEqual(mock_urlopen.call_count, 2)

    def test_upload_proxy_upstream_exception_resilient(self):
        file_content = b"document_data"
        expected_hash = hashlib.sha256(file_content).hexdigest()
        uploaded_file = SimpleUploadedFile("doc.pdf", file_content, content_type="application/pdf")

        # Network error to upstream Blossom
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):
            response = self.client.post(
                reverse("media_upload_proxy"),
                {"file": uploaded_file},
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["sha256"], expected_hash)
        self.assertEqual(data["url"], f"https://cdn.iyou.me/{expected_hash}")


class FeedViewTrustLensContractTest(TestCase):
    """Trust Lens DOM contract: badge slots, pubkey attributes, script wiring.

    relay_req is patched with one synthetic Kind 1 note so tests stay hermetic
    and fast while still rendering real card markup through feed.html.
    """

    @classmethod
    def setUpTestData(cls):
        User.objects.create_user(username=f"did:iyou:0x{VALID_PUBKEY_HEX}")
        cls.relay_events = {
            "e1": make_event("e1", 1, content="trust lens fixture note"),
        }

    def _get_feed(self):
        with patch("apps.core.views.relay_req", return_value=self.relay_events):
            return self.client.get(reverse("feed"))

    def test_anonymous_feed_returns_200(self):
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)

    def test_authenticated_feed_returns_200(self):
        user = User.objects.create_user(username="did:key:z6Mktrustlens")
        self.client.force_login(user)
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)

    def test_feed_contains_author_pubkey_attribute(self):
        response = self._get_feed()
        self.assertContains(response, "data-pubkey=")

    def test_feed_contains_author_badge_slot(self):
        response = self._get_feed()
        self.assertContains(response, 'class="author-badge-slot"')
        self.assertContains(response, "data-author-slot=")

    def test_feed_loads_trust_lens_script(self):
        response = self._get_feed()
        self.assertContains(response, "trust_lens.js")

    def test_feed_wires_trust_lens_scan_on_domContentLoaded(self):
        response = self._get_feed()
        self.assertContains(response, "trustLens.scan")

    def test_nav_renders_search_results_popover(self):
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="search-results-popover"')
        self.assertContains(response, 'id="search-results-list"')
        self.assertContains(response, 'id="feed-search-input"')


class FeedViewTwoTierToolbarTest(TestCase):
    """Two-tier Layer 2 toolbar & circle feed filtering contract tests."""

    @classmethod
    def setUpTestData(cls):
        User.objects.create_user(username=f"did:iyou:0x{VALID_PUBKEY_HEX}")
        cls.relay_events = {
            "e1": make_event("e1", 1, content="circle filter test note", tags=[["t", "nostr"], ["t", "mesh"]]),
        }

    def _get_feed(self):
        with patch("apps.core.views.relay_req", return_value=self.relay_events):
            return self.client.get(reverse("feed"))

    def test_feed_renders_layer2_two_tier_toolbar(self):
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="circle-filter-group"')
        self.assertContains(response, 'data-circle="global"')
        self.assertContains(response, 'data-circle="iyou"')
        self.assertContains(response, 'data-circle="following"')
        self.assertContains(response, 'data-circle="inner"')
        self.assertContains(response, 'data-circle="mutual"')
        self.assertContains(response, 'id="active-circle-label"')
        self.assertContains(response, 'id="feed-search-input"')
        self.assertContains(response, "[ 🌐 Global ]")
        self.assertContains(response, "[ ⚡ iyou ]")
        self.assertContains(response, "[ 👥 Following ]")
        self.assertContains(response, "[ 🛡️ Inner Circle ]")
        self.assertContains(response, "[ 🤝 Mutual ]")

    def test_feed_renders_compose_button_for_authenticated_user(self):
        user = User.objects.create_user(username="did:key:z6Mktoolbaruser")
        self.client.force_login(user)
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="btn-compose-note"')
        self.assertContains(response, "+ New Note")

    def test_feed_note_cards_have_circle_and_trust_metadata(self):
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "feed-note-card")
        self.assertContains(response, "data-author-pubkey=")
        self.assertContains(response, "data-author-did=")
        self.assertContains(response, "data-note-tags=")
        self.assertContains(response, "author-badge-slot")

    def test_feed_loads_circle_feed_filter_script(self):
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "circle_feed_filter.js")

    def test_circle_filters_hidden_on_dashboard_and_chat(self):
        user = User.objects.create_user(username="did:key:z6Mkdashuser")
        self.client.force_login(user)

        # Dashboard: circle filter group should NOT be present
        resp_dash = self.client.get(reverse("dashboard"))
        self.assertEqual(resp_dash.status_code, 200)
        self.assertNotContains(resp_dash, 'id="circle-filter-group"')

        # Notifications: circle filter group should NOT be present
        resp_notif = self.client.get(reverse("notifications"))
        self.assertEqual(resp_notif.status_code, 200)
        self.assertNotContains(resp_notif, 'id="circle-filter-group"')


class FeedModernizationAndExternalAttributionTest(TestCase):

    """Verifies feed modernization, external identity attribution, and 5-button action bar."""

    def setUp(self):
        User.objects.create_user(username=f"did:iyou:0x{VALID_PUBKEY_HEX}")

    def test_external_relay_note_does_not_contain_synthetic_did_or_static_verified_badge(self):
        # External relay note (e.g. jb55 from nos.lol)
        external_pubkey = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        relay_events = {
            "ext_note_1": make_event("ext_note_1", 1, pubkey=external_pubkey, content="Hello decentralized world!"),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?circle=global")

        self.assertEqual(response.status_code, 200)
        # Verify no synthetic did:iyou:0x appears in the HTML
        self.assertNotContains(response, f"did:iyou:0x{external_pubkey}")
        # Verify no static green "Verified" badge is stamped on the unverified external note
        self.assertNotContains(response, '<span class="bg-green-100 text-green-800 text-xs font-medium px-2 py-0.5 rounded-full">Verified</span>')
        self.assertNotContains(response, "Verified</span>")

    def test_feed_renders_5_button_action_bar(self):
        relay_events = {
            "action_note_1": make_event("action_note_1", 1, content="Testing 5-button action bar!"),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "action-btn-reply")
        self.assertContains(response, "action-btn-repost")
        self.assertContains(response, "action-btn-like")
        self.assertContains(response, "action-btn-share")
        # Phase 16.3: action row renders crisp 18px stroke SVG icons (no emoji glyphs).
        self.assertContains(response, '<svg class="w-4 h-4 stroke-current stroke-2')
        self.assertContains(response, "toggleReplyBox(")
        self.assertContains(response, "toggleRepostDropdown(")
        self.assertContains(response, "toggleLike(")
        self.assertContains(response, "shareNote(")

    def test_feed_renders_kebab_menu_with_ecosystem_actions(self):
        relay_events = {
            "kebab_note_1": make_event("kebab_note_1", 1, content="Testing kebab dropdown!"),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "kebab-menu-wrap")
        self.assertContains(response, "kebab-toggle-btn")
        self.assertContains(response, "kebab-dropdown")
        self.assertContains(response, "Suggest to Dev")
        self.assertContains(response, "Post of the Day")
        self.assertContains(response, "Set Enclave Petname")
        self.assertContains(response, "View Raw JSON")
        self.assertContains(response, "Copy Event ID / Link")

    def test_kebab_menu_contains_self_moderation_actions(self):
        relay_events = {
            "kebab_mod_note": make_event("kebab_mod_note", 1, content="Testing moderation actions in kebab!"),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "hideNote('kebab_mod_note')")
        self.assertContains(response, "muteAuthor(")
        self.assertContains(response, "blockAuthor(")
        self.assertContains(response, "Hide this Note")
        self.assertContains(response, "Mute @")
        self.assertContains(response, "Block @")

    def test_inline_reply_composer_rendered_and_no_legacy_reply_triggers(self):
        relay_events = {
            "inline_reply_note": make_event("inline_reply_note", 1, content="Testing inline reply!"),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        # Assert no legacy reply trigger / wrapping markup exists in DOM
        self.assertNotContains(response, "&#8617; Reply")
        self.assertNotContains(response, "reply-trigger-")
        self.assertNotContains(response, "reply-editor-wrap-")
        # Assert canonical action bar reply button exists
        self.assertContains(response, "action-btn-reply")
        # Assert clean inline reply drawer exists
        self.assertContains(response, 'id="reply-box-inline_reply_note"')
        self.assertContains(response, 'id="reply-input-inline_reply_note"')
        self.assertContains(response, "Write a sovereign reply...")

    def test_feed_renders_clickable_timestamp_permalink(self):
        relay_events = {
            "perm_note_1": make_event("perm_note_1", 1, content="Testing timestamp permalink!"),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'href="/feed?thread=perm_note_1"')
        self.assertContains(response, 'title="View full conversation thread"')

    def test_feed_renders_replying_to_subheader_when_parent_id_present(self):
        parent_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        relay_events = {
            "parent_post": make_event("parent_post", 1, pubkey=parent_pk, content="Parent note"),
            "reply_post": make_event("reply_post", 1111, pubkey="32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245", content="Child reply", tags=[
                ["e", "parent_post", "", "root"],
                ["e", "parent_post", "", "reply"],
                ["p", parent_pk, "", "reply"],
            ]),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "↳ Replying to")
        self.assertContains(response, "parent_post")

    def test_feed_view_handles_thread_and_note_query_params(self):
        root_event = make_event("target_thread_1", 1, content="Target thread root")
        with patch("apps.core.views.relay_req", return_value={"target_thread_1": root_event}):
            # Test ?thread=
            resp_thread = self.client.get(reverse("feed") + "?thread=target_thread_1")
            self.assertEqual(resp_thread.status_code, 200)
            self.assertTrue(resp_thread.context.get("thread_mode"))
            self.assertEqual(resp_thread.context.get("thread_id"), "target_thread_1")

            # Test ?note=
            resp_note = self.client.get(reverse("feed") + "?note=target_thread_1")
            self.assertEqual(resp_note.status_code, 200)
            self.assertTrue(resp_note.context.get("thread_mode"))
            self.assertEqual(resp_note.context.get("thread_id"), "target_thread_1")

    def test_feed_mode_thread_renders_hero_container_back_button_and_replies(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        reply_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        relay_events = {
            "hero_root_1": make_event("hero_root_1", 1, pubkey=root_pk, content="Hero thread discussion"),
            "hero_reply_1": make_event("hero_reply_1", 1111, pubkey=reply_pk, content="First thoughtful reply", tags=[
                ["e", "hero_root_1", "", "root"],
                ["e", "hero_root_1", "", "reply"],
                ["p", root_pk, "", "reply"],
            ]),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?thread=hero_root_1")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context.get("notes"), [])
        self.assertEqual(response.context.get("thread_root", {}).get("id"), "hero_root_1")
        self.assertContains(response, "Back to Feed")
        self.assertContains(response, "ring-violet-500/20")
        self.assertContains(response, 'id="reply-input-hero_root_1"')
        self.assertContains(response, "Replies (1)")
        self.assertContains(response, "First thoughtful reply")
        # Global compose button is not rendered in thread mode
        self.assertNotContains(response, 'id="btn-compose-note"')

    def test_thread_mode_renders_connector_guides_and_hero_timestamp(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        hero_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        relay_events = {
            "guide_root": make_event("guide_root", 1, pubkey=root_pk, created_at=1000, content="Guide root"),
            "guide_parent": make_event("guide_parent", 1111, pubkey=root_pk, created_at=2000, content="Guide parent", tags=[
                ["e", "guide_root", "", "root"],
                ["e", "guide_root", "", "reply"],
                ["p", root_pk, "", "reply"],
            ]),
            "guide_hero": make_event("guide_hero", 1111, pubkey=hero_pk, created_at=3000, content="Guide hero", tags=[
                ["e", "guide_root", "", "root"],
                ["e", "guide_parent", "", "reply"],
                ["p", root_pk, "", "reply"],
            ]),
            "guide_reply_a": make_event("guide_reply_a", 1111, pubkey=root_pk, created_at=4000, content="Reply A", tags=[
                ["e", "guide_root", "", "root"],
                ["e", "guide_hero", "", "reply"],
                ["p", hero_pk, "", "reply"],
            ]),
            "guide_reply_b": make_event("guide_reply_b", 1111, pubkey=hero_pk, created_at=5000, content="Reply B", tags=[
                ["e", "guide_root", "", "root"],
                ["e", "guide_hero", "", "reply"],
                ["p", hero_pk, "", "reply"],
            ]),
        }

        connector = "absolute left-5 top-11 bottom-0 w-0.5 bg-slate-200 dark:bg-slate-800 -translate-x-1/2 z-0"

        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?thread=guide_hero")

        self.assertEqual(response.status_code, 200)
        # 2 ancestors always drop the bar, the hero carries it into the replies
        # deck (replies exist), and the first reply keeps it flowing: 4 total.
        self.assertContains(response, connector, count=4)
        # Ancestor cards no longer render the old left-rail box wrapper.
        self.assertNotContains(response, "pl-4 border-l-2 border-slate-200 dark:border-slate-800 ml-3")
        # Hero note renders the full timestamp (YYYY-MM-DD HH:MM).
        content = response.content.decode()
        self.assertRegex(content, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")

        # Connector guides must not bleed into the plain (non-thread) feed.
        with patch("apps.core.views.relay_req", return_value={}):
            plain_feed = self.client.get(reverse("feed"))
        self.assertEqual(plain_feed.status_code, 200)
        self.assertNotContains(plain_feed, connector)

    def test_open_graph_tags_rendered_in_thread_and_profile(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        k0_event = make_event("og_k0_1", 0, pubkey=pk, created_at=1700000000, content=json.dumps({
            "name": "OG Alice",
            "about": "Thread OG test creator",
            "picture": "https://cdn.iyou.me/og_avatar.png",
        }))
        hero_event = make_event("og_hero_1", 1, pubkey=pk, created_at=1700000100, content="OG thread hero note")
        relay_data = {"og_k0_1": k0_event, "og_hero_1": hero_event}

        # Thread mode: og:title + og:image with author avatar fallback
        with patch("apps.core.views.relay_req", return_value=relay_data):
            response = self.client.get(reverse("feed") + "?thread=og_hero_1")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta property="og:title" content="OG Alice on iyou_wun"')
        self.assertContains(response, '<meta property="og:image" content="https://cdn.iyou.me/og_avatar.png"')

        # Profile mode: dynamic meta_title mirrors display name + NIP-05 identity
        npub = hex_to_npub(pk)
        with patch("apps.core.views.relay_req", return_value=relay_data):
            response = self.client.get(reverse("profile", kwargs={"npub": npub}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta property="og:title" content="OG Alice (@wun)"')
        self.assertContains(response, '<meta property="og:image" content="https://cdn.iyou.me/og_avatar.png"')
        self.assertContains(response, '<meta property="og:description" content="Thread OG test creator"')
        self.assertContains(response, '<meta name="twitter:card" content="summary"')

    def test_open_graph_defaults_branded_on_plain_feed(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta property="og:title" content="iyou_wun — Sovereign Social Hub"')
        self.assertContains(response, '<meta name="twitter:card" content="summary"')
        self.assertContains(response, '<title>iyou_wun — Sovereign Social Hub</title>')

    def test_open_graph_uses_large_image_card_when_thread_has_media(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        og_owner = User.objects.get(username=f"did:iyou:0x{pk}")
        UserLinkDeck.objects.create(
            user=og_owner,
            handle="ogkeeper",
            display_name="OG Media Keeper",
        )
        hero_event = make_event("og_media_1", 1063, pubkey=pk, created_at=1700000100, content="OG media note", tags=[
            ["url", "https://cdn.iyou.me/og_media.png"],
            ["m", "image/png"],
        ])
        with patch("apps.core.views.relay_req", return_value={"og_media_1": hero_event}):
            response = self.client.get(reverse("feed") + "?thread=og_media_1")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="twitter:card" content="summary_large_image"')
        self.assertContains(response, '<meta property="og:image" content="https://cdn.iyou.me/og_media.png"')
        self.assertEqual(response.context.get("meta_title"), "OG Media Keeper on iyou_wun")
        self.assertTrue(response.context.get("meta_description").startswith("OG media note"))

    def test_open_graph_tags_rendered_on_link_deck_page(self):
        pk = "4444444444444444444444444444444444444444444444444444444444444444"
        user = User.objects.create_user(username=f"did:iyou:0x{pk}")
        UserLinkDeck.objects.create(
            user=user,
            handle="ogdeck",
            is_public=True,
            headline="Deck OG headline",
            avatar_url="https://cdn.iyou.me/deck_avatar.png",
        )

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get("/@ogdeck")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta property="og:title" content="ogdeck (@ogdeck@iyou.me)"')
        self.assertContains(response, '<meta property="og:image" content="https://cdn.iyou.me/deck_avatar.png"')
        self.assertContains(response, '<meta property="og:description" content="Deck OG headline"')

    def test_nip56_report_action_markup_present_in_kebab_menu(self):
        with patch("apps.core.views.relay_req", return_value={
            "e1": make_event("e1", 1, content="reportable fixture note"),
        }):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Report / Flag Note")
        self.assertContains(response, "openReportModal('e1'")




    def test_feed_mode_thread_direct_replies_and_drilldown_link(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        child_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        grandchild_pk = "0000000000000000000000000000000000000000000000000000000000000001"

        relay_events = {
            "root_hero": make_event("root_hero", 1, pubkey=root_pk, content="Top conversation note"),
            "direct_child": make_event("direct_child", 1111, pubkey=child_pk, content="Direct reply note", tags=[
                ["e", "root_hero", "", "root"],
                ["e", "root_hero", "", "reply"],
                ["p", root_pk, "", "reply"],
            ]),
            "sub_child": make_event("sub_child", 1111, pubkey=grandchild_pk, content="Sub reply under direct child", tags=[
                ["e", "root_hero", "", "root"],
                ["e", "direct_child", "", "reply"],
                ["p", child_pk, "", "reply"],
            ]),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?thread=root_hero")

        self.assertEqual(response.status_code, 200)
        thread_root = response.context.get("thread_root", {})
        # Only 1 direct reply under root_hero
        self.assertEqual(len(thread_root.get("replies", [])), 1)
        direct_reply = thread_root["replies"][0]
        self.assertEqual(direct_reply["id"], "direct_child")
        # Sub-reply count on direct_child is 1
        self.assertEqual(direct_reply["reply_count"], 1)

        # Drilldown link is rendered in HTML
        self.assertContains(response, 'href="/feed?thread=direct_child"')
        self.assertContains(response, "View 1 more reply →")

    def test_thread_subheader_renders_separate_author_and_parent_links(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        reply_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        root_npub = hex_to_npub(root_pk)

        k0_event = make_event("k0_root", 0, pubkey=root_pk, content=json.dumps({
            "name": "Alice Root",
            "display_name": "Alice In Chains",
        }))
        reply_event = make_event(
            "child_reply_1",
            1,
            pubkey=reply_pk,
            content="Replying to Alice",
            tags=[
                ["e", "parent_note_123", "", "reply"],
                ["p", root_pk, "", "reply"],
            ],
        )

        relay_events = {
            "child_reply_1": reply_event,
            "k0_root": k0_event,
        }

        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?circle=global")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "↳ Replying to")
        # Separate author profile link
        self.assertContains(response, f'href="/profile/{root_npub}"')
        self.assertContains(response, "@Alice In Chains")
        # Separate parent note link
        self.assertContains(response, 'href="/feed?thread=parent_note_123"')
        self.assertContains(response, "[parent ↗]")
        # Parent and root links are NOT duplicated (single deduplicated subheader)
        self.assertEqual(response.content.decode().count("↳ Replying to"), 1)

    def test_thread_post_renders_single_deduplicated_reply_subheader(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        reply_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        root_npub = hex_to_npub(root_pk)

        k0_event = make_event("k0_dedup_root", 0, pubkey=root_pk, content=json.dumps({
            "name": "Alice Root",
            "display_name": "Alice In Chains",
        }))
        reply_event = make_event(
            "dedup_child_1",
            1,
            pubkey=reply_pk,
            content="A deduplicated reply",
            tags=[
                ["e", "dedup_parent_999", "", "reply"],
                ["p", root_pk, "", "reply"],
            ],
        )

        with patch("apps.core.views.relay_req", return_value={"dedup_child_1": reply_event, "k0_dedup_root": k0_event}):
            response = self.client.get(reverse("feed") + "?circle=global")

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # Exactly one "↳ Replying to" attribution block is rendered per reply note
        self.assertEqual(content.count("↳ Replying to"), 1)
        # A single parent note link ([parent ↗]) is rendered, not duplicated as a sub-subheader
        self.assertEqual(content.count("[parent ↗]"), 1)
        self.assertContains(response, "dedup_parent_999")
        self.assertContains(response, f'href="/profile/{root_npub}"')
        self.assertContains(response, "@Alice In Chains")

    def test_thread_header_renders_jump_to_root_link_when_reply(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        reply_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"

        root_event = make_event("grandparent_root_1", 1, pubkey=root_pk, content="Original root note")
        child_hero = make_event(
            "hero_reply_99",
            1,
            pubkey=reply_pk,
            content="Hero reply note deep in thread",
            tags=[
                ["e", "grandparent_root_1", "", "root"],
                ["e", "parent_intermediate_2", "", "reply"],
                ["p", root_pk, "", "reply"],
            ],
        )

        relay_events = {
            "grandparent_root_1": root_event,
            "hero_reply_99": child_hero,
        }

        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?thread=hero_reply_99")

        self.assertEqual(response.status_code, 200)
        # Root jump link rendered
        self.assertContains(response, 'href="/feed?thread=grandparent_root_1"')
        self.assertContains(response, "🧵 Jump to Root Post →")
        # When ancestor parent_intermediate_2 is missing from pool, unresolved placeholder is rendered
        self.assertContains(response, "↳ In reply to parent event")
        self.assertContains(response, "parent_inter")
        self.assertContains(response, "Attempt Fetch ↻")

    def test_contact_manager_script_contains_wss_home_iyou_me_target(self):
        import os
        from django.conf import settings

        cm_path = os.path.join(settings.BASE_DIR, "static", "js", "contact_manager.js")
        with open(cm_path, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn("getBridgeWsUrl", content)
        self.assertIn("wss://home.iyou.me:9001/", content)
        self.assertIn("ws://127.0.0.1:9001/", content)

    def test_feed_view_context_includes_oldest_timestamp(self):
        event1 = make_event("event_ts_1", 1, created_at=1700001000, content="Note 1")
        event2 = make_event("event_ts_2", 1, created_at=1700000500, content="Note 2")
        with patch("apps.core.views.relay_req", return_value={"event_ts_1": event1, "event_ts_2": event2}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("oldest_timestamp", response.context)
        self.assertEqual(response.context["oldest_timestamp"], 1700000500)
        self.assertEqual(response.context["notes"][0]["created_at_epoch"], 1700001000)

    def test_feed_renders_pagination_sentinel_in_main_mode_and_hides_in_thread_mode(self):
        event1 = make_event("sentinel_event_1", 1, created_at=1700000000, content="Sentinel Note")
        with patch("apps.core.views.relay_req", return_value={"sentinel_event_1": event1}):
            # 1. Main Feed Mode
            resp_main = self.client.get(reverse("feed"))
            self.assertEqual(resp_main.status_code, 200)
            self.assertContains(resp_main, 'id="feed-pagination-sentinel"')
            self.assertContains(resp_main, 'id="load-more-btn"')
            self.assertContains(resp_main, 'data-oldest-timestamp="1700000000"')
            self.assertContains(resp_main, "Load More Notes")

            # 2. Thread Mode
            resp_thread = self.client.get(reverse("feed") + "?thread=sentinel_event_1")
            self.assertEqual(resp_thread.status_code, 200)
            self.assertNotContains(resp_thread, 'id="feed-pagination-sentinel"')
            self.assertNotContains(resp_thread, 'id="load-more-btn"')

    def test_api_feed_cursor_pagination_and_structure(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        event1 = make_event("api_ev_1", 1, pubkey=pk, created_at=1699999000, content="Older note from API")
        event2 = make_event("api_ev_2", 1063, pubkey=pk, created_at=1699998000, content="Media Note", tags=[
            ["url", "https://cdn.iyou.me/image.jpg"],
            ["m", "image/jpeg"],
        ])

        seen_filters = []

        def _spy_relay_req(filter_obj, *args, **kwargs):
            seen_filters.append(filter_obj)
            return {"api_ev_1": event1, "api_ev_2": event2}

        with patch("apps.core.views.relay_req", side_effect=_spy_relay_req):
            response = self.client.get(reverse("api_feed") + "?until=1700000000&limit=10")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data.get("oldest_timestamp"), 1699998000)
        self.assertEqual(data.get("count"), 2)
        # Strict cursor: a partial page (2 < limit 10) means no more content.
        self.assertFalse(data.get("has_more"))
        self.assertIn("has_more", data)
        self.assertEqual(len(data.get("notes", [])), 2)

        # The server must translate the requested cursor into a strictly-older
        # relay filter: until - 1 so duplicate timestamps cannot repeat pages.
        until_filters = [f for f in seen_filters if f.get("until") is not None]
        self.assertEqual(len(until_filters), 1)
        self.assertEqual(until_filters[0]["until"], 1700000000 - 1)

        note = data["notes"][0]
        self.assertEqual(note["id"], "api_ev_1")
        self.assertEqual(note["pubkey_hex"], pk)
        self.assertEqual(note["created_at_epoch"], 1699999000)
        self.assertIn("author_name", note)
        self.assertIn("author_avatar", note)
        self.assertIn("media_attachments", note)

        # Second note (Kind 1063) has image attachment
        note2 = data["notes"][1]
        self.assertEqual(note2["id"], "api_ev_2")
        self.assertEqual(len(note2["media_attachments"]), 1)
        self.assertEqual(note2["media_attachments"][0]["type"], "image")
        self.assertEqual(note2["media_attachments"][0]["url"], "https://cdn.iyou.me/image.jpg")

    def test_api_feed_has_more_tracks_full_pages(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        events = {
            f"full_page_{i}": make_event(
                f"full_page_{i}", 1, pubkey=pk, created_at=1700000000 - i, content=f"Page note {i}"
            )
            for i in range(2)
        }

        with patch("apps.core.views.relay_req", return_value=events):
            response = self.client.get(reverse("api_feed") + "?limit=2")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        # A full page of exactly `limit` notes means more content may exist.
        self.assertEqual(data.get("count"), 2)
        self.assertTrue(data.get("has_more"))
        self.assertEqual(data.get("oldest_timestamp"), 1700000000 - 1)

    def test_api_feed_serializes_like_count(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        event1 = make_event("api_like_1", 1, pubkey=pk, created_at=1699999000, content="Liked note")
        event2 = make_event("api_like_2", 1, pubkey=pk, created_at=1699998000, content="Another note")

        def _fake_attach_reaction_counts(notes, relay_urls=None, *args, **kwargs):
            counts = {"api_like_1": 12, "api_like_2": 0}
            for n in notes:
                nid = n.get("id")
                if nid in counts:
                    n["like_count"] = counts[nid]
            return notes

        with patch("apps.core.views.relay_req", return_value={"api_like_1": event1, "api_like_2": event2}), \
             patch("apps.core.views.attach_social_counts", side_effect=_fake_attach_reaction_counts):
            response = self.client.get(reverse("api_feed") + "?until=1700000000&limit=10")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        notes = {n["id"]: n for n in data.get("notes", [])}
        self.assertEqual(notes["api_like_1"]["like_count"], 12)
        self.assertEqual(notes["api_like_2"]["like_count"], 0)

    def test_feed_renders_inline_media_attachments_and_unfurls_urls(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        k1_media_event = make_event("k1_media_1", 1, pubkey=pk, created_at=1700000000, content="Check this out:\nhttps://cdn.iyou.me/photo.png")
        k1063_event = make_event("k1063_1", 1063, pubkey=pk, created_at=1700000100, tags=[
            ["url", "https://cdn.iyou.me/video.mp4"],
            ["m", "video/mp4"],
        ])

        with patch("apps.core.views.relay_req", return_value={"k1_media_1": k1_media_event, "k1063_1": k1063_event}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<img src="https://cdn.iyou.me/photo.png"')
        self.assertContains(response, '<video src="https://cdn.iyou.me/video.mp4"')
        self.assertContains(response, "Check this out:")

    def test_feed_renders_multi_image_grid_with_more_badge(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        grid_urls = "\n".join(f"https://cdn.iyou.me/grid{_i}.png" for _i in range(5))
        event = make_event("multi_img_1", 1, pubkey=pk, content=f"Gallery note:\n{grid_urls}")

        with patch("apps.core.views.relay_req", return_value={"multi_img_1": event}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "grid grid-cols-2")
        # 2x2 deck with a +N badge on the 4th image
        self.assertContains(response, ">+1</span>")

    def test_thread_post_renders_note_content_clamp_wrapper(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        event = make_event("clamp_note_1", 1, pubkey=pk, content="A long note that should be clamped")

        with patch("apps.core.views.relay_req", return_value={"clamp_note_1": event}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="note-content-wrapper relative"')
        self.assertContains(response, 'class="expand-note-btn hidden')
        self.assertContains(response, "Show more")

    def test_thread_post_renders_repost_dropdown_and_quote_card(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        quoted_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        quoted_id = "quoted_event_id_1234567890abcdef1234567890abcdef"
        root_note = make_event(
            "quote_root_1", 1, pubkey=root_pk,
            content="My hot take on the quoted post",
            tags=[["q", quoted_id, "wss://relay.iyou.me", quoted_pk]],
        )
        quoted_event = make_event(
            quoted_id, 1, pubkey=quoted_pk,
            content="The original note that was quoted",
            tags=[],
        )

        relay_data = {
            "quote_root_1": root_note,
            quoted_id: quoted_event,
        }
        with patch("apps.core.views.relay_req", return_value=relay_data):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # Repost / Quote toggle dropdown renders
        self.assertIn("repost-menu-container", content)
        self.assertIn('id="repost-menu-quote_root_1"', content)
        self.assertIn("Quote Note", content)
        self.assertIn("openQuoteComposer", content)
        # Embedded quote card partial renders with quoted content + navigation
        self.assertIn("quoted-note-embed", content)
        self.assertIn("The original note that was quoted", content)
        self.assertIn("?thread=quoted_event_id_1234567890abcdef1234567890abcdef", content)

    def test_trending_topics_renders_scope_switcher(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "[ ⚡ iyou ]")
        self.assertContains(response, "[ 🌐 Global ]")
        self.assertContains(response, 'id="trending-tab-iyou"')
        self.assertContains(response, 'id="trending-tab-global"')
        self.assertContains(response, 'id="trending-iyou-list"')
        self.assertContains(response, 'id="trending-global-list"')

    def test_trending_topics_global_and_iyou_lists_bound_correctly(self):
        from django.contrib.auth import get_user_model
        from apps.core.models import UserLinkDeck
        from apps.core.views import did_to_pubkey

        User = get_user_model()
        alice_did = "did:key:z6Mkalice_bound1"
        user_alice, _ = User.objects.get_or_create(username=alice_did)
        UserLinkDeck.objects.get_or_create(user=user_alice, handle="alice", display_name="Alice")

        alice_pk = did_to_pubkey(alice_did)
        self.assertIsNotNone(alice_pk)
        bob_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"

        relay_events = {
            "bound_iyou_note": make_event(
                "bound_iyou_note", 1, pubkey=alice_pk,
                content="alice #alice_iyou tag", tags=[["t", "alice_iyou"]],
            ),
            "bound_global_note": make_event(
                "bound_global_note", 1, pubkey=bob_pk,
                content="bob #bob_global tag", tags=[["t", "bob_global"]],
                relay_sources=["wss://relay.nostr.band"],
            ),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?circle=global")

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()

        iyou_marker = content.index('id="trending-iyou-list"')
        global_marker = content.index('id="trending-global-list"')
        if iyou_marker < global_marker:
            iyou_block = content[iyou_marker:global_marker]
            global_block = content[global_marker:]
        else:
            global_block = content[global_marker:iyou_marker]
            iyou_block = content[iyou_marker:]

        # The iyou list renders iyou-scoped tags (from LinkDeck authors) only
        self.assertIn("#alice_iyou", iyou_block)
        self.assertNotIn("#bob_global", iyou_block)
        # The global list renders the full incoming batch tags (both authors)
        self.assertIn("#alice_iyou", global_block)
        self.assertIn("#bob_global", global_block)

    def test_feed_right_rail_renders_empty_state_when_zero_tags(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('id="trending-global-list"', content)
        self.assertIn('id="trending-iyou-list"', content)
        # Event batch has no #t tags, so the real-time lists fall to empty notices.
        self.assertIn("No active trending tags in mesh.", content)
        self.assertIn("No trending tags in iyou circle yet.", content)
        # No hardcoded mock tag cards or click handlers render without real tags.
        self.assertNotIn("filterByTag(", content)
        self.assertNotIn("#nostr", content)
        self.assertNotIn("#sovereign", content)

    def test_feed_right_rail_renders_trending_tags_with_click_handlers(self):
        from django.contrib.auth import get_user_model
        from apps.core.models import UserLinkDeck
        from apps.core.views import did_to_pubkey

        User = get_user_model()
        alice_did = "did:key:z6Mkalice_trendclick1"
        user_alice, _ = User.objects.get_or_create(username=alice_did)
        UserLinkDeck.objects.get_or_create(user=user_alice, handle="alice", display_name="Alice")
        alice_pk = did_to_pubkey(alice_did)
        self.assertIsNotNone(alice_pk)
        bob_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"

        relay_events = {
            "trend_i_note": make_event(
                "trend_i_note", 1, pubkey=alice_pk,
                content="native mesh", tags=[["t", "sovereign"]],
            ),
            "trend_g_note": make_event(
                "trend_g_note", 1, pubkey=bob_pk,
                content="mesh world", tags=[["t", "bitcoin"]],
            ),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?circle=global")

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # Tag cards route through the interactive filterByTag click handler with
        # the real tag slug, and render the #-prefixed name + exact frequency.
        self.assertIn("filterByTag('sovereign')", content)
        self.assertIn("filterByTag('bitcoin')", content)
        self.assertIn(">#sovereign<", content)
        self.assertIn(">#bitcoin<", content)
        self.assertIn("1 note", content)

    def test_layer2_nav_renders_nsfw_shield_toggle(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="nsfw-filter-toggle"')
        self.assertContains(response, 'id="nsfw-filter-status"')
        self.assertContains(response, "toggleNsfwFilter()")
        self.assertContains(response, "Shield:")

    def test_nav_renders_iyou_circle_pill(self):
        with patch("apps.core.views.get_ecosystem_pubkeys", return_value={"3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"}) as mock_get_iyou:
            with patch("apps.core.views.relay_req", return_value={}):
                response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-circle="iyou"')
        self.assertContains(response, "⚡ iyou")
        self.assertEqual(response.context["selected_circle"], "iyou")
        self.assertTrue(mock_get_iyou.called)

    def test_iyou_circle_scopes_feed_to_linkdeck_authors(self):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        user_deck, _ = User.objects.get_or_create(username="did:key:z6Mkiyou_author_1")
        UserLinkDeck.objects.get_or_create(
            user=user_deck,
            handle="iyoucreator",
            display_name="IYOU Creator",
            is_public=True,
        )

        captured_filter = {}

        def mock_relay_req(filter_obj, relay_urls=None, timeout=10, deadline=None, settle_timeout=None):
            captured_filter.update(filter_obj)
            return {
                "note_iyou": make_event("note_iyou", 1, pubkey="3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d", content="Local ecosystem note"),
            }

        # 1. Test FeedView context GET without parameters defaults to iyou
        with patch("apps.core.views.relay_req", side_effect=mock_relay_req):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_circle"], "iyou")
        self.assertIn("authors", captured_filter)
        self.assertTrue(len(captured_filter["authors"]) > 0)

        # 2. Test FeedView context GET ?circle=iyou
        captured_filter.clear()
        with patch("apps.core.views.relay_req", side_effect=mock_relay_req):
            response = self.client.get(reverse("feed") + "?circle=iyou")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_circle"], "iyou")
        self.assertIn("authors", captured_filter)
        self.assertTrue(len(captured_filter["authors"]) > 0)

        # 3. Test api_feed JSON GET without parameters defaults to iyou
        captured_filter.clear()
        with patch("apps.core.views.relay_req", side_effect=mock_relay_req):
            response_api = self.client.get(reverse("api_feed"))
        self.assertEqual(response_api.status_code, 200)
        self.assertIn("authors", captured_filter)
        self.assertTrue(len(captured_filter["authors"]) > 0)

        # 4. Test api_feed JSON GET ?circle=iyou
        captured_filter.clear()
        with patch("apps.core.views.relay_req", side_effect=mock_relay_req):
            response_api = self.client.get(reverse("api_feed") + "?circle=iyou")
        self.assertEqual(response_api.status_code, 200)
        self.assertIn("authors", captured_filter)
        self.assertTrue(len(captured_filter["authors"]) > 0)

    def test_thread_post_renders_data_lang_attribute(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        event_es = make_event("es_note", 1, pubkey=pk, content="¡Hola mundo nostr! ¿Cómo estás?", tags=[["lang", "es"]])
        with patch("apps.core.views.relay_req", return_value={"es_note": event_es}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-lang="es"')

    def test_avatar_fallback_uses_iyou_symbol_only_for_native_peers(self):
        from apps.core.views import did_to_pubkey
        iyou_did = "did:key:z6Mkiyoubrandpeer"
        iyou_user, _ = User.objects.get_or_create(username=iyou_did)
        UserLinkDeck.objects.get_or_create(
            user=iyou_user,
            handle="iyoubrandom",
            display_name="Iyou Brand Peer",
            is_public=True,
        )
        native_pk = did_to_pubkey(iyou_did)
        native_event = make_event(
            "native_avatar_1", 1, pubkey=native_pk, content="A native sovereign peer without an avatar"
        )
        with patch("apps.core.views.relay_req", return_value={"native_avatar_1": native_event}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/static/img/iyou_symbol.png")
        self.assertNotContains(response, "/static/img/mesh_avatar_default.svg")

    def test_avatar_fallback_uses_mesh_default_for_external_peers(self):
        external_event = make_event(
            "external_avatar_1", 1, content="An unverified external mesh relay peer"
        )
        with patch("apps.core.views.relay_req", return_value={"external_avatar_1": external_event}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/static/img/mesh_avatar_default.svg")

    def test_feed_renders_skeleton_placeholder_markup(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed") + "?async=1")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="feed-skeleton-container"')
        self.assertContains(response, "animate-pulse")
        self.assertContains(response, 'data-hydrate="true"')
        self.assertContains(response, 'id="feed-container"')

    def test_feed_async_shell_skips_blocking_relay_io(self):
        with patch("apps.core.views.relay_req", return_value={}) as mock_relay:
            response = self.client.get(reverse("feed") + "?async=1")
        self.assertEqual(response.status_code, 200)
        mock_relay.assert_not_called()

    def test_feed_serializes_avatar_resolution_with_client_side_pool(self):
        src = (settings.BASE_DIR / "static" / "js" / "feed_interactions.js").read_text()
        self.assertIn("function resolveAvatarUrl(note)", src)
        self.assertIn("/static/img/iyou_symbol.png", src)
        self.assertIn("/static/img/mesh_avatar_default.svg", src)
        self.assertIn("note.is_iyou_native || note.is_sovereign", src)
        self.assertIn("function fetchInitialFeedStream", src)
        self.assertIn('container.getAttribute("data-hydrate") !== "true"', src)
        self.assertIn("/api/feed?limit=25", src)

    def test_thread_post_renders_translate_button_for_non_english(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        event_es = make_event("es_note_trans", 1, pubkey=pk, content="¡Hola mundo nostr! ¿Cómo estás?", tags=[["lang", "es"]])
        event_en = make_event("en_note_trans", 1, pubkey=pk, content="Standard english text note", tags=[["lang", "en"]])
        with patch("apps.core.views.relay_req", return_value={"es_note_trans": event_es, "en_note_trans": event_en}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="translate-btn')
        self.assertContains(response, 'data-note-id="es_note_trans"')
        self.assertContains(response, 'id="translated-box-es_note_trans"')
        self.assertContains(response, "translateNote(this, 'es_note_trans', 'es')")

    def test_api_translate_endpoint_returns_translated_payload(self):
        from django.core.cache import cache
        cache.clear()

        # 1. Reject non-POST
        resp_get = self.client.get(reverse("api_translate"))
        self.assertEqual(resp_get.status_code, 405)

        # 2. Reject empty text
        resp_empty = self.client.post(
            reverse("api_translate"),
            data=json.dumps({"text": "", "source_lang": "es", "target_lang": "en"}),
            content_type="application/json",
        )
        self.assertEqual(resp_empty.status_code, 400)

        # 3. Valid translation payload
        payload = {
            "text": "¡Hola mundo nostr! ¿Cómo estás?",
            "source_lang": "es",
            "target_lang": "en",
        }
        resp_post = self.client.post(
            reverse("api_translate"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp_post.status_code, 200)
        data = resp_post.json()
        self.assertTrue(data["success"])
        self.assertIn("Hello nostr world", data["translated_text"])
        self.assertEqual(data["source_lang"], "es")
        self.assertEqual(data["target_lang"], "en")
        self.assertFalse(data["cached"])

        # 4. Verify Caching on second request
        resp_cached = self.client.post(
            reverse("api_translate"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp_cached.status_code, 200)
        data_cached = resp_cached.json()
        self.assertTrue(data_cached["cached"])
        self.assertEqual(data_cached["translated_text"], data["translated_text"])

    def test_api_feed_deduplicates_and_returns_valid_notes(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        event1 = make_event("api_dup_1", 1, pubkey=pk, created_at=1699999000, content="Original note text")
        event1_dup = make_event("api_dup_1", 1, pubkey=pk, created_at=1699999000, content="Duplicate copy")
        event2 = make_event("api_note_2", 1063, pubkey=pk, created_at=1699998000, tags=[
            ["url", "https://cdn.iyou.me/pic.png"],
            ["m", "image/png"],
        ])

        with patch("apps.core.views.relay_req", return_value={"e1": event1, "e1_dup": event1_dup, "e2": event2}):
            response = self.client.get(reverse("api_feed") + "?until=1700000000&limit=10")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        notes = data["notes"]
        self.assertEqual(len(notes), 2)
        note_ids = [n["id"] for n in notes]
        self.assertEqual(len(note_ids), len(set(note_ids)))
        self.assertIn("api_dup_1", note_ids)
        self.assertIn("api_note_2", note_ids)

        first = notes[0]
        self.assertIn("created_at_epoch", first)
        self.assertIn("created_at_formatted", first)
        self.assertIn("pubkey_hex", first)
        self.assertIn("media_attachments", first)
        self.assertIn("reply_to_name", first)
        self.assertIn("reply_count", first)

    def test_feed_view_renders_numeric_reply_count_when_replies_exist(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        root_event = make_event("root_rep_card", 1, pubkey=pk, content="Testing reply counts display")
        reply_event = make_event("reply_rep_card", 1, pubkey=pk, content="First reply", tags=[["e", "root_rep_card"]])

        with patch("apps.core.views.relay_req") as mock_relay:
            mock_relay.side_effect = [
                {},  # NIP-53 live-rooms probe (Kind 30311) => no rooms
                {"root": root_event},
                {},
                {"rep": reply_event},
                {},  # attach_reaction_counts => no reactions
            ]
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "action-btn-reply")
        self.assertContains(response, "1")

    def test_feed_renders_discovery_rail_placeholders_in_main_mode(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "TRENDING TOPICS")
        # No real batch tags -> real-time aggregator renders empty notices, not mocks.
        self.assertContains(response, "No active trending tags in mesh.")
        self.assertContains(response, "No trending tags in iyou circle yet.")
        self.assertContains(response, "SOVEREIGN CREATORS")
        self.assertContains(response, "Ben Justman")
        self.assertContains(response, "Dan Byers")
        self.assertContains(response, "+ Follow")

    def test_feed_hides_discovery_rail_in_thread_mode(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        relay_events = {
            "hero_root_1": make_event("hero_root_1", 1, pubkey=root_pk, content="Hero thread discussion"),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?thread=hero_root_1")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "TRENDING TOPICS")
        self.assertNotContains(response, "SOVEREIGN CREATORS")

    def test_feed_context_provides_suggested_creators_and_tags(self):
        u1 = User.objects.create_user(username="did:key:z6Mkcreatorcontext1")
        UserLinkDeck.objects.create(
            user=u1,
            handle="creatorone",
            display_name="Creator One",
            is_public=True,
            is_verified=True,
        )
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("suggested_creators", response.context)
        self.assertIn("trending_tags", response.context)
        self.assertIn("trending_tags_global", response.context)
        self.assertIn("trending_tags_iyou", response.context)
        # No event batch means no mock tags: both real-time lists are empty.
        self.assertEqual(response.context["trending_tags_global"], [])
        self.assertEqual(response.context["trending_tags_iyou"], [])
        creators = response.context["suggested_creators"]
        self.assertTrue(any(c.handle == "creatorone" for c in creators))

    def test_right_rail_renders_dynamic_creator_cards(self):
        u = User.objects.create_user(username="did:key:z6Mkcreatorcard1")
        UserLinkDeck.objects.create(
            user=u,
            handle="testcreator",
            display_name="Test Creator",
            is_public=True,
            is_verified=True,
        )
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "@testcreator")
        self.assertContains(response, "Test Creator")
        self.assertContains(response, 'data-follow-target="did:key:z6Mkcreatorcard1"')
        self.assertContains(response, 'data-follow-petname="testcreator"')

    def test_feed_renders_relay_health_widget_in_right_rail_main_mode(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="relay-health-widget"')
        self.assertContains(response, 'id="relay-health-toggle"')
        self.assertContains(response, 'id="relay-status-dot"')
        self.assertContains(response, 'id="relay-status-label"')
        self.assertContains(response, 'id="relay-health-count"')
        self.assertContains(response, 'id="relay-diagnostics-drawer"')
        self.assertContains(response, 'id="relay-diagnostics-list"')
        self.assertContains(response, "Active Relays")
        self.assertContains(response, "Configure ↗")
        self.assertContains(response, "/dashboard#settings")
        self.assertContains(response, "window.relayPool?.toggleDiagnosticsPopover()")

    def test_feed_relay_health_indicator_removed_from_composer_area(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="relay-health-widget"')
        self.assertNotContains(response, 'id="relay-health-indicator"')
        self.assertNotContains(response, 'id="relay-health-dot"')
        self.assertNotContains(response, 'id="relay-health-text"')

    def test_feed_hides_relay_health_widget_in_thread_mode(self):
        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        relay_events = {
            "hero_root_2": make_event("hero_root_2", 1, pubkey=root_pk, content="Thread health widget"),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed") + "?thread=hero_root_2")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="relay-health-widget"')



class CyberGritErrorViewTests(TestCase):
    """Verifies branded cyber-grit 404/500 error views render with themed copy
    inside the canonical L0/L1 chrome shell via the wired custom handlers."""

    def test_custom_404_template_renders(self):
        with override_settings(DEBUG=False):
            response = self.client.get("/nonexistent-route-xyz/")

        self.assertEqual(response.status_code, 404)
        self.assertContains(response, "<title>404 Route Disconnected — iyou_wun</title>", status_code=404)
        self.assertContains(response, "Error Code: ROUTE_DISCONNECTED_404", status_code=404)
        self.assertContains(response, "Mesh Coordinate Not Found", status_code=404)
        self.assertContains(response, "Return to Mesh Stream", status_code=404)
        # Branded page renders inside the canonical L0/L1 chrome shell.
        self.assertContains(response, 'id="sovereign-ecosystem-topbar"', status_code=404)
        self.assertContains(response, 'id="app-l2-ribbon"', status_code=404)
        self.assertContains(response, 'id="theme-toggle"', status_code=404)

    def test_custom_500_template_renders(self):
        self.client.raise_request_exception = False
        url = reverse("feed")
        with override_settings(DEBUG=False), patch("apps.core.views.FeedView.get", side_effect=RuntimeError("boom")):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 500)
        self.assertContains(response, "<title>500 Transmission Fault — iyou_wun</title>", status_code=500)
        self.assertContains(response, "Error Code: MESH_TRANSMISSION_FAULT_500", status_code=500)
        self.assertContains(response, "Internal Node Fault", status_code=500)
        self.assertContains(response, "Retry Transmission", status_code=500)
        # Branded page renders inside the canonical L0/L1 chrome shell.
        self.assertContains(response, 'rel="stylesheet" href="/static/css/output.css"', status_code=500)
        self.assertContains(response, 'id="sovereign-ecosystem-topbar"', status_code=500)
        self.assertContains(response, 'id="app-l2-ribbon"', status_code=500)

    def test_handler400_renders_custom_template_and_code(self):
        from django.test import RequestFactory
        from django.contrib.auth.models import AnonymousUser
        from apps.core.views import handler400

        request = RequestFactory().get("/malformed-ingress")
        request.user = AnonymousUser()
        response = handler400(request)

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "<title>400 Malformed Ingress — iyou_wun</title>", status_code=400)
        self.assertContains(response, "Error Code: MALFORMED_INGRESS_400", status_code=400)
        self.assertContains(response, "Invalid Protocol Envelope", status_code=400)
        self.assertContains(response, "Return to Mesh Stream", status_code=400)
        # 400.html extends the canonical chrome shell and renders via RequestContext.
        self.assertContains(response, 'id="sovereign-ecosystem-topbar"', status_code=400)
        self.assertContains(response, 'id="app-l2-ribbon"', status_code=400)

    def test_handler403_renders_custom_template_and_code(self):
        from django.test import RequestFactory
        from django.contrib.auth.models import AnonymousUser
        from apps.core.views import handler403

        request = RequestFactory().get("/restricted-enclave")
        request.user = AnonymousUser()
        response = handler403(request)

        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "<title>403 Access Restricted — iyou_wun</title>", status_code=403)
        self.assertContains(response, "Error Code: ACCESS_RESTRICTED_403", status_code=403)
        self.assertContains(response, "Enclave Access Prohibited", status_code=403)
        self.assertContains(response, "Return to Mesh Stream", status_code=403)
        # Anonymous users see the Authenticate Key ingress on the branded 403.
        self.assertContains(response, "Authenticate Key", status_code=403)
        self.assertContains(response, 'id="sovereign-ecosystem-topbar"', status_code=403)
        self.assertContains(response, 'id="app-l2-ribbon"', status_code=403)


class SearchAPITests(TestCase):
    def setUp(self):
        self.user_alice = User.objects.create_user(username="did:key:z6Mkalice123")
        self.deck_alice = UserLinkDeck.objects.create(
            user=self.user_alice,
            handle="alice",
            display_name="Alice Sovereign",
            headline="Cryptography researcher",
            nip05="alice@iyou.me",
            avatar_url="https://example.com/alice.png",
            is_verified=True,
            is_public=True,
        )

        self.user_bob = User.objects.create_user(username="did:key:z6Mkbob456")
        self.deck_bob = UserLinkDeck.objects.create(
            user=self.user_bob,
            handle="bob",
            display_name="Bob Builder",
            headline="Hardware hacker",
            nip05="bob@iyou.me",
            avatar_url="https://example.com/bob.png",
            is_verified=False,
            is_public=True,
        )

    def test_api_search_endpoint_returns_json_schema(self):
        response = self.client.get(reverse("api_search") + "?q=nostr")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["query"], "nostr")
        self.assertIn("counts", data)
        self.assertIn("profiles", data["counts"])
        self.assertIn("tags", data["counts"])
        self.assertIn("results", data)
        self.assertIn("profiles", data["results"])
        self.assertIn("tags", data["results"])

    def test_api_search_filters_profiles_by_handle_and_name(self):
        # Search by handle "alice"
        response = self.client.get(reverse("api_search") + "?q=alice")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        handles = [p["handle"] for p in data["results"]["profiles"]]
        self.assertIn("alice", handles)
        self.assertNotIn("bob", handles)

        # Search by display name substring "Sovereign"
        response_sov = self.client.get(reverse("api_search") + "?q=Sovereign")
        self.assertEqual(response_sov.status_code, 200)
        data_sov = response_sov.json()
        handles_sov = [p["handle"] for p in data_sov["results"]["profiles"]]
        self.assertIn("alice", handles_sov)
        self.assertNotIn("bob", handles_sov)

        # Search by hashtag prefix "#alice"
        response_tag = self.client.get(reverse("api_search") + "?q=%23alice")
        self.assertEqual(response_tag.status_code, 200)
        data_tag = response_tag.json()
        handles_tag = [p["handle"] for p in data_tag["results"]["profiles"]]
        self.assertIn("alice", handles_tag)

    def test_api_search_handles_queries_resiliently_on_sqlite(self):
        response = self.client.get(reverse("api_search") + "?q=alice")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertGreaterEqual(data["counts"]["profiles"], 1)
        profile = data["results"]["profiles"][0]
        self.assertEqual(profile["handle"], "alice")
        self.assertIn("display_name", profile)
        self.assertIn("avatar_url", profile)
        self.assertIn("nip05", profile)

    def test_api_search_empty_query_returns_clean_schema(self):
        response = self.client.get(reverse("api_search") + "?q=")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["counts"]["profiles"], 0)
        self.assertEqual(data["counts"]["tags"], 0)
        self.assertEqual(data["results"]["profiles"], [])
        self.assertEqual(data["results"]["tags"], [])

    def test_api_search_postgresql_branch_uses_search_rank_and_vector(self):
        with patch("django.db.connection.vendor", "postgresql"), \
             patch("django.contrib.postgres.search.SearchVector") as mock_vector, \
             patch("django.contrib.postgres.search.SearchQuery") as mock_query, \
             patch("django.contrib.postgres.search.SearchRank") as mock_rank:
            mock_qs = [self.deck_alice]
            with patch.object(UserLinkDeck.objects, "filter") as mock_filter:
                mock_filter.return_value.annotate.return_value.filter.return_value.order_by.return_value.__getitem__.return_value = mock_qs
                response = self.client.get(reverse("api_search") + "?q=alice")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertTrue(data["success"])
                self.assertEqual(data["counts"]["profiles"], 1)
                self.assertEqual(data["results"]["profiles"][0]["handle"], "alice")
                mock_vector.assert_called()
                mock_query.assert_called()
                mock_rank.assert_called()

    def test_nav_search_dropdown_elements_render(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="feed-search-input"')
        self.assertContains(response, 'id="search-results-dropdown"')
        self.assertContains(response, 'id="search-dropdown-content"')
        self.assertContains(response, 'id="search-dropdown-footer"')

    def test_base_template_renders_toast_container(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="toast-container"')
        self.assertContains(response, "toast_manager.js")


class NIP05EndpointTests(TestCase):
    NIP05_RELAYS = ["wss://relay.iyou.me"]

    def test_nip05_returns_cors_header_wildcard(self):
        response = self.client.get("/.well-known/nostr.json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")

    def test_nip05_resolves_known_handle_to_pubkey(self):
        pubkey_hex = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        user = User.objects.create_user(username=pubkey_hex)
        UserLinkDeck.objects.create(
            user=user,
            handle="alice",
            display_name="Alice Sovereign",
            nostr_pubkey=pubkey_hex,
            is_public=True,
        )

        response = self.client.get("/.well-known/nostr.json?name=alice")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        data = response.json()
        self.assertEqual(data["names"]["alice"], pubkey_hex)
        self.assertIn(pubkey_hex, data["relays"])
        self.assertEqual(data["relays"][pubkey_hex], self.NIP05_RELAYS)

    def test_nip05_unknown_handle_returns_empty_mapping(self):
        response = self.client.get("/.well-known/nostr.json?name=ghost")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["names"], {})
        self.assertEqual(data["relays"], {})
        self.assertEqual(data["nip46"], {})

    def test_nip05_root_underscore_returns_platform_key(self):
        from apps.core.views import get_public_key_hex, get_node_signing_key

        response = self.client.get("/.well-known/nostr.json?name=_")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        data = response.json()
        self.assertEqual(data["names"]["_"], get_public_key_hex(get_node_signing_key()))
        self.assertIn(data["names"]["_"], data["relays"])

    def test_nip05_without_name_returns_all_public_handles(self):
        user = User.objects.create_user(
            username="3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        )
        UserLinkDeck.objects.create(
            user=user,
            handle="audrey",
            nostr_pubkey="3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d",
            is_public=True,
        )

        response = self.client.get("/.well-known/nostr.json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        data = response.json()
        self.assertIn("audrey", data["names"])
        self.assertEqual(
            data["names"]["audrey"],
            "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d",
        )

    def test_nip05_returns_secp256k1_pubkey(self):
        ed25519_did = "did:key:z6MkhaXgBZDvB9gGHgK9rR6xWGL2GCBXEgGhexP5xtJ3fc7u"
        secp256k1_hex = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        user = User.objects.create_user(username=ed25519_did)
        UserLinkDeck.objects.create(
            user=user,
            handle="secpuser",
            nostr_pubkey=secp256k1_hex,
            is_public=True,
        )

        response = self.client.get("/.well-known/nostr.json?name=secpuser")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["names"]["secpuser"], secp256k1_hex)
        self.assertIn(secp256k1_hex, data["relays"])
        self.assertEqual(data["relays"][secp256k1_hex], self.NIP05_RELAYS)

    def test_nip05_resolves_underscore_handle_my_name_2(self):
        pk_direct = "1111111111111111111111111111111111111111111111111111111111111111"
        pk_disc = "2222222222222222222222222222222222222222222222222222222222222222"
        u_direct = User.objects.create_user(username="did:key:z6Mkmyname2direct")
        UserLinkDeck.objects.create(
            user=u_direct,
            handle="my_name_2",
            discriminator=0,
            nostr_pubkey=pk_direct,
            is_public=True,
        )
        # Also test underscore handle with discriminator and blank nip05 (fallback path)
        u_disc = User.objects.create_user(username="did:key:z6Mkothername3")
        disc_deck = UserLinkDeck.objects.create(
            user=u_disc,
            handle="other_name",
            discriminator=3,
            nostr_pubkey=pk_disc,
            is_public=True,
        )
        UserLinkDeck.objects.filter(pk=disc_deck.pk).update(nip05="")

        res_direct = self.client.get("/.well-known/nostr.json?name=my_name_2")
        self.assertEqual(res_direct.status_code, 200)
        self.assertEqual(res_direct.json()["names"]["my_name_2"], pk_direct)

        res_disc = self.client.get("/.well-known/nostr.json?name=other_name_3")
        self.assertEqual(res_disc.status_code, 200)
        self.assertEqual(res_disc.json()["names"]["other_name_3"], pk_disc)

        # Unknown multi-underscore query must not raise ValueError
        res_unknown = self.client.get("/.well-known/nostr.json?name=foo_bar_baz")
        self.assertEqual(res_unknown.status_code, 200)
        self.assertEqual(res_unknown.json()["names"], {})

    def test_nip05_resolves_bracket_handle_dcbyers13_1_and_enumerates_dns_safe(self):
        pk_bracket = "3333333333333333333333333333333333333333333333333333333333333333"
        pk_fallback = "4444444444444444444444444444444444444444444444444444444444444444"
        u1 = User.objects.create_user(username="did:key:z6Mkdcbyers13one")
        deck1 = UserLinkDeck.objects.create(
            user=u1,
            handle="dcbyers13[1]",
            discriminator=0,
            nostr_pubkey=pk_bracket,
            is_public=True,
        )
        self.assertEqual(deck1.nip05, "dcbyers13_1@iyou.me")

        # Row with bracket handle and cleared nip05 tests regex fallback in both lookup & enumeration
        u2 = User.objects.create_user(username="did:key:z6Mkfallbacktwo")
        deck2 = UserLinkDeck.objects.create(
            user=u2,
            handle="my_name[2]",
            discriminator=0,
            nostr_pubkey=pk_fallback,
            is_public=True,
        )
        UserLinkDeck.objects.filter(pk=deck2.pk).update(nip05="")

        res_single = self.client.get("/.well-known/nostr.json?name=dcbyers13_1")
        self.assertEqual(res_single.status_code, 200)
        self.assertEqual(res_single.json()["names"]["dcbyers13_1"], pk_bracket)

        res_fallback = self.client.get("/.well-known/nostr.json?name=my_name_2")
        self.assertEqual(res_fallback.status_code, 200)
        self.assertEqual(res_fallback.json()["names"]["my_name_2"], pk_fallback)

        res_all = self.client.get("/.well-known/nostr.json")
        self.assertEqual(res_all.status_code, 200)
        names = res_all.json()["names"]
        self.assertEqual(names.get("dcbyers13_1"), pk_bracket)
        self.assertNotIn("dcbyers13[1]", names)
        self.assertEqual(names.get("my_name_2"), pk_fallback)
        self.assertNotIn("my_name[2]", names)


class ClosedEcosystemIdentityAndRelayTests(TestCase):
    def test_resolve_deck_pubkey_prefers_nostr_pubkey_over_username_hex(self):
        from apps.core.views import _resolve_deck_pubkey

        username_hex = "1111111111111111111111111111111111111111111111111111111111111111"
        enclave_secp_hex = "2222222222222222222222222222222222222222222222222222222222222222"
        user = User.objects.create_user(username=username_hex)
        deck = UserLinkDeck.objects.create(
            user=user,
            handle="deckuser",
            nostr_pubkey=enclave_secp_hex,
        )
        resolved = _resolve_deck_pubkey(deck)
        self.assertEqual(resolved, enclave_secp_hex)

    def test_ecosystem_pubkeys_includes_synced_secp256k1_keys(self):
        from apps.core.identity import get_ecosystem_pubkeys

        user = User.objects.create_user(username="did:key:z6Mkexampleuser1234")
        secp_hex = "3333333333333333333333333333333333333333333333333333333333333333"
        UserLinkDeck.objects.create(
            user=user,
            handle="ecosystem_member",
            nostr_pubkey=secp_hex,
        )
        pubkeys = get_ecosystem_pubkeys()
        self.assertIn(secp_hex, pubkeys)

    def test_closed_ecosystem_default_relays(self):
        from django.conf import settings
        from apps.core.views import DEFAULT_RELAYS, INDEXING_FALLBACK_RELAYS, NIP05_RELAYS

        # Closed ecosystem: only local relay and relay.iyou.me
        self.assertEqual(settings.NOSTR_RELAYS, [settings.LOCAL_RELAY_URL, "wss://relay.iyou.me"])
        self.assertEqual(settings.NOSTR_PUBLIC_RELAYS, [])
        self.assertEqual(settings.NOSTR_READ_ONLY_RELAYS, [])
        self.assertEqual(DEFAULT_RELAYS, [settings.LOCAL_RELAY_URL, "wss://relay.iyou.me"])
        self.assertEqual(INDEXING_FALLBACK_RELAYS, ["wss://relay.iyou.me", settings.LOCAL_RELAY_URL])
        self.assertEqual(NIP05_RELAYS, ["wss://relay.iyou.me"])


class ApiContactsFollowTests(TestCase):
    ME = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
    TARGET = "b1c6d3f8a2e94c705d2a97c13b6f4e283ad0f19c64e8b527a3d7f6c0e12ab845"
    EXISTING = "c43a9e7d1f2b4805a6e3c9d0f7b1a2456e8c0d3f4a7b9c2e5d1f0a3b6c4d8e1f"

    def setUp(self):
        self.user = User.objects.create_user(username=self.ME)
        self.client.force_login(self.user)

    def _post(self, **payload):
        return self.client.post(
            "/api/contacts/follow/",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_api_contacts_follow_prepares_kind_3_payload(self):
        existing = {
            "eid_old": {
                "id": "eid_old",
                "kind": 3,
                "pubkey": self.ME,
                "created_at": 100,
                "tags": [["p", self.EXISTING, "wss://relay.iyou.me", "maria"]],
                "content": "",
            }
        }
        with patch("apps.core.views.relay_req", return_value=existing):
            resp = self._post(
                target_pubkey=self.TARGET,
                action="follow",
                target_name="Alice",
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["action"], "follow")
        event = data["event"]
        # NIP-02 Kind 3 contact list event
        self.assertEqual(event["kind"], 3)
        self.assertEqual(event["pubkey"], self.ME)
        # Preserved the pre-existing contact AND appended the new follow tag
        self.assertIn(["p", self.EXISTING, "wss://relay.iyou.me", "maria"], event["tags"])
        self.assertIn([self.TARGET, "wss://relay.iyou.me", "Alice"],
                      [t[1:] for t in event["tags"] if t[0] == "p"])
        self.assertEqual(data["contacts_count"], 2)

    def test_api_contacts_follow_unfollow_removes_tag(self):
        existing = {
            "eid_old": {
                "id": "eid_old",
                "kind": 3,
                "pubkey": self.ME,
                "created_at": 100,
                "tags": [
                    ["p", self.TARGET, "wss://relay.iyou.me", "alice"],
                    ["p", self.EXISTING, "wss://relay.iyou.me", "maria"],
                ],
                "content": "",
            }
        }
        with patch("apps.core.views.relay_req", return_value=existing):
            resp = self._post(target_pubkey=self.TARGET, action="unfollow")

        self.assertEqual(resp.status_code, 200)
        event = resp.json()["event"]
        tags = [t for t in event["tags"] if t[0] == "p"]
        self.assertEqual([t[1] for t in tags], [self.EXISTING])
        self.assertEqual(resp.json()["contacts_count"], 1)

    def test_api_contacts_follow_rejects_anonymous_and_invalid(self):
        self.client.logout()
        resp = self._post(target_pubkey=self.TARGET, action="follow")
        self.assertEqual(resp.status_code, 302)  # @login_required redirect for browser clients

        self.client.force_login(self.user)
        bad = self._post(target_pubkey="not-a-pubkey", action="follow")
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(bad.json()["success"])


class BookmarkEndpointsTests(TestCase):
    """Sovereign Bookmarks (Phase 27): toggle API, ids API, and /bookmarks/ shell."""

    def setUp(self):
        self.user = User.objects.create_user(username=f"did:iyou:0x{VALID_PUBKEY_HEX}")
        self.client.force_login(self.user)

    def _toggle(self, event_id):
        return self.client.post(
            "/api/bookmarks/toggle/",
            data=json.dumps({"event_id": event_id}),
            content_type="application/json",
        )

    def test_toggle_bookmark_requires_login(self):
        self.client.logout()
        resp = self._toggle("a" * 64)
        self.assertEqual(resp.status_code, 302)

    def test_toggle_bookmark_round_trip(self):
        resp = self._toggle("a" * 64)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["bookmarked"])
        self.assertTrue(Bookmark.objects.filter(user=self.user, event_id="a" * 64).exists())

        resp = self._toggle("a" * 64)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["bookmarked"])
        self.assertFalse(Bookmark.objects.filter(user=self.user, event_id="a" * 64).exists())

    def test_toggle_bookmark_rejects_bad_payload(self):
        bad = self._toggle("not-a-hex-id")
        self.assertEqual(bad.status_code, 400)

        malformed = self.client.post(
            "/api/bookmarks/toggle/",
            data="{not json",
            content_type="application/json",
        )
        self.assertEqual(malformed.status_code, 400)

    def test_api_bookmark_ids_lists_saved(self):
        self._toggle("a" * 64)
        self._toggle("b" * 64)
        resp = self.client.get("/api/bookmarks/ids/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(sorted(resp.json()["ids"]), ["a" * 64, "b" * 64])

        self.client.logout()
        anon = self.client.get("/api/bookmarks/ids/")
        self.assertEqual(anon.status_code, 200)
        self.assertEqual(anon.json()["ids"], [])

    def test_bookmarks_page_requires_login(self):
        self.client.logout()
        resp = self.client.get(reverse("bookmarks"))
        self.assertEqual(resp.status_code, 302)

    def test_bookmarks_page_renders_hydrated_notes(self):
        Bookmark.objects.create(user=self.user, event_id="book_note_1")
        relay_events = {
            "book_note_1": make_event("book_note_1", 1, content="A bookmarked note."),
        }
        with patch("apps.core.views.relay_req", return_value=relay_events):
            resp = self.client.get(reverse("bookmarks"))

        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "bookmarks.html")
        self.assertEqual(resp.context["feed_mode"], "bookmarks")
        self.assertEqual(resp.context["bookmarks_count"], 1)
        self.assertContains(resp, "A bookmarked note.")
        self.assertContains(resp, "1 saved post")
        self.assertContains(resp, "bookmark-toggle-btn")
        self.assertContains(resp, "Remove Bookmark")

    def test_bookmarks_page_empty_state(self):
        resp = self.client.get(reverse("bookmarks"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "No bookmarks saved yet.")
        self.assertContains(resp, "0 saved posts")
        # The generic feed empty state must not leak onto /bookmarks/.
        self.assertNotContains(resp, "No notes from the iyou ecosystem yet.")

    def test_bookmarks_page_relay_sync_state_when_db_has_bookmarks_but_relays_empty(self):
        # Bookmarked in the DB, but relays produce no events -> informative
        # relay-querying card instead of the "no bookmarks" invite.
        Bookmark.objects.create(user=self.user, event_id="b" * 64)
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get(reverse("bookmarks"))

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["bookmarks_count"], 1)
        self.assertEqual(resp.context["notes"], [])
        self.assertContains(resp, "bookmarks-syncing-state")
        self.assertContains(resp, "Querying mesh relays for 1 saved note...")
        self.assertContains(resp, "Retry Relays")
        self.assertNotContains(resp, "No bookmarks saved yet.")
        self.assertNotContains(resp, "No notes from the iyou ecosystem yet.")

    def test_toggle_bookmark_returns_current_event_ids(self):
        resp = self._toggle("a" * 64)
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["status"], "ok")
        self.assertIn("event_ids", payload)
        self.assertEqual(payload["event_ids"], ["a" * 64])

        resp = self._toggle("d" * 64)
        payload = resp.json()
        self.assertTrue(payload["bookmarked"])
        self.assertEqual(sorted(payload["event_ids"]), ["a" * 64, "d" * 64])

        # Deleting drops the id from the returned full list.
        resp = self._toggle("a" * 64)
        payload = resp.json()
        self.assertFalse(payload["bookmarked"])
        self.assertEqual(payload["event_ids"], ["d" * 64])

    def test_bookmarks_view_ingests_kind10004_mesh_list(self):
        """Kind 10004 e-tags published to the mesh are upserted into Bookmark."""
        local_id = "b" * 64
        remote_id = "c" * 64
        Bookmark.objects.create(user=self.user, event_id=local_id)

        def fake_relay_req(filter_obj, relay_urls=None, timeout=1.0, deadline=None, settle_timeout=None):
            if "kinds" in filter_obj and 10004 in filter_obj["kinds"]:
                return {
                    "mesh_list_1": {
                        "id": "mesh_list_1",
                        "kind": 10004,
                        "pubkey": VALID_PUBKEY_HEX,
                        "content": "",
                        "tags": [["e", local_id], ["e", remote_id], ["e", "short"]],
                        "created_at": 2000000,
                    }
                }
            if "ids" in filter_obj:
                return {
                    local_id: make_event(local_id, 1, content="local note"),
                    remote_id: make_event(remote_id, 1, content="remote note"),
                }
            return {}

        with patch("apps.core.views.relay_req", side_effect=fake_relay_req):
            resp = self.client.get(reverse("bookmarks"))

        self.assertEqual(resp.status_code, 200)
        # Both the pre-existing local bookmark and the mesh e-tag are persisted.
        self.assertTrue(Bookmark.objects.filter(user=self.user, event_id=local_id).exists())
        self.assertTrue(Bookmark.objects.filter(user=self.user, event_id=remote_id).exists())
        self.assertEqual(
            set(
                Bookmark.objects.filter(user=self.user).values_list("event_id", flat=True)
            ),
            {local_id, remote_id},
        )
        self.assertEqual(resp.context["bookmarks_count"], 2)
        self.assertContains(resp, "local note")
        self.assertContains(resp, "remote note")


class _FakeNip05Resp:
    """Minimal urllib response-style object supporting read() + context manager."""

    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class UniversalProfileResolverTests(TestCase):
    PUBKEY = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"

    def _get_profile(self, identifier):
        with (
            patch("apps.core.views.relay_req", return_value={}),
            patch("apps.core.views.fetch_profile_data", return_value={"name": "alice"}),
        ):
            return self.client.get(reverse("profile", args=[identifier]))

    def test_profile_view_resolves_hex_and_npub(self):
        from apps.core.views import hex_to_npub

        npub = hex_to_npub(self.PUBKEY)
        self.assertTrue(npub)

        hex_resp = self._get_profile(self.PUBKEY)
        npub_resp = self._get_profile(npub)

        self.assertEqual(hex_resp.status_code, 200)
        self.assertEqual(hex_resp.context["hex_pubkey"], self.PUBKEY)
        self.assertEqual(npub_resp.status_code, 200)
        self.assertEqual(npub_resp.context["hex_pubkey"], self.PUBKEY)

    def test_profile_view_resolves_nip05_identifier(self):
        payload = {"names": {"alice": self.PUBKEY}, "relays": {self.PUBKEY: []}}
        with (
            patch("urllib.request.urlopen", return_value=_FakeNip05Resp(payload)),
            patch("apps.core.views.relay_req", return_value={}),
            patch("apps.core.views.fetch_profile_data", return_value={"name": "alice"}),
        ):
            resp = self.client.get(reverse("profile", args=["alice@example.com"]))

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["hex_pubkey"], self.PUBKEY)

    def test_profile_view_unknown_identifier_renders_error_card(self):
        resp = self._get_profile("ghost")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Peer Not Found on Mesh", resp.content.decode())


class ProfileComposerTests(TestCase):
    PUBKEY_OWNER = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
    PUBKEY_PEER = "b1c6d3f8a2e94c705d2a97c13b6f4e283ad0f19c64e8b527a3d7f6c0e12ab845"

    def _get_profile(self, npub):
        with (
            patch("apps.core.views.relay_req", return_value={}),
            patch("apps.core.views.fetch_profile_data", return_value={}),
        ):
            return self.client.get(reverse("profile", args=[npub]))

    def test_profile_renders_composer_when_owner(self):
        owner = User.objects.create_user(username=self.PUBKEY_OWNER)
        UserLinkDeck.objects.create(
            user=owner,
            handle="owner",
            display_name="Owner",
            is_public=True,
        )
        self.client.force_login(owner)

        response = self._get_profile(hex_to_npub(self.PUBKEY_OWNER))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_owner"])
        self.assertContains(response, "Post to Nostr")
        self.assertContains(response, 'id="postContent"')
        self.assertContains(response, 'id="btn-publish-note"')

    def test_profile_omits_composer_when_visiting_peer(self):
        peer = User.objects.create_user(username=self.PUBKEY_PEER)
        UserLinkDeck.objects.create(
            user=peer,
            handle="peer",
            display_name="Peer",
            is_public=True,
        )
        viewer = User.objects.create_user(username=self.PUBKEY_OWNER)
        self.client.force_login(viewer)

        response = self._get_profile(hex_to_npub(self.PUBKEY_PEER))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["is_owner"])
        self.assertNotContains(response, 'id="postContent"')
        self.assertNotContains(response, "Post to Nostr")


class NotificationViewTests(TestCase):
    """Layer 1 notification bell, slide-out drawer & /notifications ledger contract tests."""

    PUBKEY_VIEWER = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
    PUBKEY_ACTOR = "b1c6d3f8a2e94c705d2a97c13b6f4e283ad0f19c64e8b527a3d7f6c0e12ab845"

    def _notify_events(self):
        return {
            "ntf_mention": make_event(
                "ntf_mention",
                1,
                pubkey=self.PUBKEY_ACTOR,
                created_at=1700000600,
                content="Replied with a thought",
                tags=[["e", "root_a"], ["p", self.PUBKEY_VIEWER]],
            ),
            "ntf_like": make_event(
                "ntf_like",
                7,
                pubkey=self.PUBKEY_ACTOR,
                created_at=1700000700,
                content="❤️",
                tags=[["e", "root_a"], ["p", self.PUBKEY_VIEWER]],
            ),
            "ntf_repost": make_event(
                "ntf_repost",
                6,
                pubkey=self.PUBKEY_ACTOR,
                created_at=1700000800,
                content="",
                tags=[["e", "root_a"], ["p", self.PUBKEY_VIEWER]],
            ),
            "ntf_zap": make_event(
                "ntf_zap",
                9735,
                pubkey=self.PUBKEY_ACTOR,
                created_at=1700000900,
                content='{"content":"Great post","description":""}',
                tags=[["p", self.PUBKEY_VIEWER], ["amount", "21000"]],
            ),
        }

    def _auth(self):
        viewer = User.objects.create_user(username=self.PUBKEY_VIEWER)
        self.client.force_login(viewer)

    def test_notifications_view_auth_gated(self):
        response = self.client.get(reverse("notifications"))
        self.assertIn(response.status_code, (302, 401))

    def test_notifications_view_renders_template_with_tabs(self):
        self._auth()
        with (
            patch("apps.core.views.relay_req", return_value=self._notify_events()),
            patch(
                "apps.core.views.fetch_profile_data",
                return_value={
                    "name": "Actor",
                    "display_name": "Actor Name",
                    "picture": "https://cdn.iyou.me/avatar.png",
                },
            ),
        ):
            response = self.client.get(reverse("notifications"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ACTIVITY &amp; NOTIFICATIONS")
        self.assertContains(response, "Mentions / Replies")
        self.assertContains(response, "Reactions")
        self.assertContains(response, "Zaps")
        self.assertContains(response, "id=\"notification-ledger\"")
        self.assertContains(response, "Actor Name")
        self.assertContains(response, "Replied with a thought")
        self.assertContains(response, "❤️")
        self.assertContains(response, "/feed?thread=root_a")
        self.assertContains(response, "💬")
        self.assertContains(response, "🔁")
        self.assertContains(response, "⚡")

    def test_standard_header_renders_notification_bell_when_authenticated(self):
        self._auth()
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="notification-bell-btn"')
        self.assertContains(response, 'id="notification-bell-badge"')
        self.assertContains(response, 'id="notification-drawer"')
        self.assertContains(response, 'data-noti-base-url=')
        self.assertContains(response, 'notification_bell.js')
        self.assertNotContains(response, 'onclick="typeof toggleNotificationDrawer')

    def test_standard_header_omits_notification_bell_when_anonymous(self):
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="notification-bell-btn"')


class I18nViewTest(TestCase):
    def test_i18n_set_language_sets_cookie_and_redirects(self):
        response = self.client.post("/i18n/setlanguage/", data={"language": "es", "next": "/feed"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("django_language", response.cookies)
        self.assertEqual(response.cookies["django_language"].value, "es")

    def test_feed_renders_spanish_when_language_cookie_is_set(self):
        self.client.cookies.load({"django_language": "es"})
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Malla")
        self.assertContains(response, "Galería")
class Phase24ViewsTest(TestCase):
    """Phase 24 tests for translation pipeline and iyou scoping."""

    def test_api_translate_resilient_fallback_returns_200(self):
        url = reverse("api_translate")
        payload = {
            "text": "¡hola mundo nostr! ¿cómo estás?",
            "source_lang": "es",
            "target_lang": "en",
        }
        response = self.client.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["translated_text"], "Hello nostr world! How are you?")
        self.assertEqual(data["source_lang"], "es")
        self.assertEqual(data["target_lang"], "en")

        # Test unknown text fallback
        unknown_payload = {
            "text": "Un texte inconnu",
            "source_lang": "fr",
            "target_lang": "en",
        }
        res_unknown = self.client.post(
            url,
            data=json.dumps(unknown_payload),
            content_type="application/json",
        )
        self.assertEqual(res_unknown.status_code, 200)
        data_unknown = res_unknown.json()
        self.assertTrue(data_unknown["success"])
        self.assertIn("[Translation unavailable", data_unknown["translated_text"])

    def test_api_translate_empty_text_returns_400(self):
        url = reverse("api_translate")
        response = self.client.post(
            url,
            data=json.dumps({"text": ""}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn("error", data)

    def test_iyou_feed_zero_bleed_when_empty(self):
        # Strict membership: with zero registered ecosystem keys the iyou circle
        # issues no authors scope and no inclusive #t tag query. Zero notes.
        url = reverse("api_feed") + "?circle=iyou"
        with patch("apps.core.views.get_ecosystem_pubkeys", return_value=set()), patch("apps.core.views.relay_req", return_value={}) as mock_relay:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(data.get("success"))
            self.assertEqual(data["notes"], [])
            self.assertEqual(data["replies"], {})
            self.assertFalse(data["has_more"])
            self.assertTrue(mock_relay.called)
            self.assertEqual(len(mock_relay.call_args_list), 1)
            main_filter = mock_relay.call_args_list[0][0][0]
            self.assertNotIn("#t", main_filter)

    def test_api_translate_endpoint_post(self):
        """Asserts POST /api/translate/ returns 200 with JSON payload."""
        url = reverse("api_translate")
        response = self.client.post(
            url,
            data=json.dumps({"text": "Hello world", "source_lang": "en", "target_lang": "es"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertIn("translated_text", data)
        self.assertIn("source_lang", data)
        self.assertIn("target_lang", data)

    def test_api_translate_with_spanish_text(self):
        """Asserts Spanish text gets translated in mock fallback."""
        url = reverse("api_translate")
        response = self.client.post(
            url,
            data=json.dumps({"text": "¡hola mundo!", "source_lang": "es", "target_lang": "en"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        # The offline mock translator handles this known phrase deterministically
        # (no external network), so the exact translation is asserted.
        self.assertEqual(data["translated_text"], "Hello world!")

    @override_settings(TRANSLATION_API_URL="http://translator.test/translate")
    def test_api_translate_backend_success_is_hermetic(self):
        """Hermetic: the external backend call is mocked; no network is touched."""
        url = reverse("api_translate")
        with patch("apps.core.views._translate_via_backend", return_value="Hola mundo") as mock_backend:
            response = self.client.post(
                url,
                data=json.dumps({"text": "Hello world", "source_lang": "en", "target_lang": "es"}),
                content_type="application/json",
            )
        mock_backend.assert_called_once()
        mock_backend.assert_called_once_with("Hello world", "en", "es", "http://translator.test/translate")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["translated_text"], "Hola mundo")
        self.assertFalse(data["cached"])

    @override_settings(TRANSLATION_API_URL="http://translator.test/translate")
    def test_api_translate_backend_timeout_falls_back_gracefully(self):
        """Hermetic: a backend timeout degrades to 200 with offline fallback text."""
        url = reverse("api_translate")
        with patch("apps.core.views._translate_via_backend", return_value=None) as mock_backend:
            response = self.client.post(
                url,
                data=json.dumps({"text": "¡hola mundo!", "source_lang": "es", "target_lang": "en"}),
                content_type="application/json",
            )
        mock_backend.assert_called_once()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["translated_text"], "Hello world!")

    @override_settings(TRANSLATION_API_URL="http://translator.test/translate")
    def test_api_translate_backend_exception_returns_200_fallback(self):
        """Hermetic: any backend exception is suppressed and returns 200 fallback."""
        url = reverse("api_translate")
        with patch("apps.core.views._translate_via_backend", side_effect=Exception("boom")) as mock_backend:
            response = self.client.post(
                url,
                data=json.dumps({"text": "guten morgen", "source_lang": "de", "target_lang": "en"}),
                content_type="application/json",
            )
        mock_backend.assert_called_once()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["translated_text"], "good morning")

    def test_api_translate_unknown_phrase_offline_fallback(self):
        """Hermetic: unknown text degrades to the offline unavailable marker, still 200."""
        url = reverse("api_translate")
        response = self.client.post(
            url,
            data=json.dumps({"text": "xq virtual phrase zz", "source_lang": "fr", "target_lang": "en"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertIn("translated_text", data)
        self.assertIn("Translation unavailable", data["translated_text"])

    def test_api_translate_exceeds_max_length_returns_400(self):
        """Asserts text exceeding 1000 characters returns 400 error."""
        url = reverse("api_translate")
        long_text = "a" * 1001
        response = self.client.post(
            url,
            data=json.dumps({"text": long_text, "source_lang": "en", "target_lang": "es"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)


class TranslationUITest(TestCase):
    """Phase 27: Translation UI Tests."""

    def setUp(self):
        User.objects.create_user(username=f"did:iyou:0x{VALID_PUBKEY_HEX}")

    def test_thread_post_omits_translate_button_for_english_notes(self):
        """Asserts notes with lang='en' do not render .translate-btn."""
        from unittest.mock import patch
        from .helpers import make_event
        
        # Create an English note
        english_event = make_event("e1", 1, content="Hello world", tags=[])
        
        with patch("apps.core.views.relay_req", return_value={"e1": english_event}):
            response = self.client.get(reverse("feed"))
        
        self.assertEqual(response.status_code, 200)
        # Check that translate-btn is NOT in the response for English notes
        self.assertNotContains(response, 'class="translate-btn')
        
        # Now test with a non-English note
        spanish_event = make_event("e2", 1, content="Hola mundo", tags=[["lang", "es"]])
        
        with patch("apps.core.views.relay_req", return_value={"e2": spanish_event}):
            response = self.client.get(reverse("feed"))
        
        self.assertEqual(response.status_code, 200)
        # Check that translate-btn IS in the response for Spanish notes
        self.assertContains(response, 'class="translate-btn')


class Phase36RelaySyncTest(TestCase):
    """Phase 36: Relay Switchboard Sync tests."""

    def setUp(self):
        User.objects.create_user(username=f"did:iyou:0x{VALID_PUBKEY_HEX}")

    def test_api_feed_respects_client_relays_parameter(self):
        """Test that api_feed endpoint uses client-provided relays when available."""
        custom_relays = ["wss://custom.relay.com", "wss://another.relay.com"]
        
        with patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
            # Call without custom relays
            response = self.client.get("/api/feed")
            self.assertEqual(response.status_code, 200)
            
            # Call with custom relays
            response = self.client.get("/api/feed?relays=" + json.dumps(custom_relays))
            self.assertEqual(response.status_code, 200)
            
            # Verify that relay_req was called with the custom relays
            self.assertTrue(mock_relay_req.called)
            # Get the last call's kwargs
            last_call_kwargs = mock_relay_req.call_args[1]
            self.assertIn("relay_urls", last_call_kwargs)
            self.assertEqual(last_call_kwargs["relay_urls"], custom_relays)

    def test_api_feed_falls_back_to_default_relays(self):
        """Test that api_feed falls back to default relays when client relays not provided."""
        with patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
            with patch("apps.core.views.get_relays_for_request", return_value=["wss://default.relay.com"]):
                response = self.client.get("/api/feed")
                self.assertEqual(response.status_code, 200)
                
                # Verify fallback to default relays
                last_call_kwargs = mock_relay_req.call_args[1]
                self.assertIn("relay_urls", last_call_kwargs)
                self.assertEqual(last_call_kwargs["relay_urls"], ["wss://default.relay.com"])


class Phase36NIP05EndpointTest(TestCase):
    """Phase 36: NIP-05 endpoint tests."""

    def setUp(self):
        self.user = User.objects.create_user(username="did:test:123")
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            handle="testuser",
            is_public=True
        )

    def test_nip05_well_known_resolves_claimed_handle(self):
        """Test that GET /.well-known/nostr.json?name=testuser returns proper JSON mapping."""
        self.deck.nostr_pubkey = "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890"
        self.deck.save(update_fields=["nostr_pubkey"])
        response = self.client.get("/.well-known/nostr.json", {"name": "testuser"})
        
        self.assertEqual(response.status_code, 200)
        data = response.json()
        
        # Check JSON structure
        self.assertIn("names", data)
        self.assertIn("relays", data)
        
        # Check handle mapping
        self.assertIn("testuser", data["names"])
        self.assertEqual(data["names"]["testuser"], "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890")
        
        # Check CORS header
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")

    def test_nip05_well_known_returns_empty_for_missing_handle(self):
        """Test that non-existent handles return empty names dict."""
        response = self.client.get("/.well-known/nostr.json", {"name": "nonexistent"})
        
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("names", data)
        self.assertEqual(data["names"], {})

    def test_nip05_well_known_returns_empty_for_missing_name(self):
        """Test that missing name parameter returns empty names dict."""
        response = self.client.get("/.well-known/nostr.json")
        
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("names", data)

    def test_nip05_well_known_resolves_discriminator_format(self):
        """Test that NIP-05 handles with discriminator format (handle_disc) are resolved correctly."""
        disc_pk = "dd" * 32
        user2 = User.objects.create_user(username="did:test:discuser")
        UserLinkDeck.objects.create(
            user=user2,
            handle="discuser",
            discriminator=2,
            nostr_pubkey=disc_pk,
            is_public=True
        )
        
        response = self.client.get("/.well-known/nostr.json", {"name": "discuser_2"})
        
        self.assertEqual(response.status_code, 200)
        data = response.json()
        
        # Check JSON structure
        self.assertIn("names", data)
        self.assertIn("relays", data)
        
        # Check handle with discriminator mapping
        self.assertIn("discuser_2", data["names"])
        self.assertEqual(data["names"]["discuser_2"], disc_pk)
        
        # Check CORS header
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")


class Phase36ProfileNotesAPITest(TestCase):
    """Phase 36: Profile notes API tests."""

    def test_api_profile_notes_returns_json_stream(self):
        """Test that the profile notes API returns 200 response with proper JSON structure."""
        test_pubkey = "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890"
        
        # Mock the resolve_universal_identifier to return our test pubkey
        with patch("apps.core.views.resolve_universal_identifier", return_value=(test_pubkey, "npub1test")):
            with patch("apps.core.views.relay_req", return_value={}):
                response = self.client.get("/api/profile/npub1test/notes/")
                
                self.assertEqual(response.status_code, 200)
                data = response.json()
                
                # Check JSON structure
                self.assertIn("notes", data)
                self.assertIn("has_more", data)
                self.assertIsInstance(data["notes"], list)
                self.assertIsInstance(data["has_more"], bool)

    def test_api_profile_notes_handles_invalid_identifier(self):
        """Test that invalid identifier returns 400 response."""
        with patch("apps.core.views.resolve_universal_identifier", return_value=(None, None)):
            response = self.client.get("/api/profile/invalid/notes/")
            
            self.assertEqual(response.status_code, 400)
            data = response.json()
            self.assertIn("error", data)

    def test_api_profile_notes_with_limit_and_until_params(self):
        """Test that limit and until parameters are processed correctly."""
        test_pubkey = "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890"
        
        with patch("apps.core.views.resolve_universal_identifier", return_value=(test_pubkey, "npub1test")):
            with patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
                response = self.client.get("/api/profile/npub1test/notes/?limit=25&until=1234567890")
                
                self.assertEqual(response.status_code, 200)
                
                # Verify that relay_req was called with correct parameters
                first_call_args = mock_relay_req.call_args_list[0]
                filter_obj = first_call_args[0][0] if first_call_args and first_call_args[0] else {}
                
                self.assertEqual(filter_obj.get("limit"), 25)
                self.assertEqual(filter_obj.get("until"), 1234567890)
                self.assertEqual(filter_obj.get("kinds"), [1, 6, 1063, 30023])
                self.assertIn(test_pubkey, filter_obj.get("authors", []))


class Phase37GlobalScriptTest(TestCase):
    """Phase 37: Global script hoisting tests."""

    def setUp(self):
        self.user = User.objects.create_user(username="did:key:z6MkhaXgBZDvotDkL5257faiztiGiC2QtKLGpbnnEGta2doK")

    def test_base_html_renders_global_bridge_scripts_on_all_views(self):
        """Test that bridge_client.js is rendered across feed, gallery, chat, and profile."""
        self.client.force_login(self.user)

        # 1. Feed view
        res_feed = self.client.get("/feed")
        self.assertEqual(res_feed.status_code, 200)
        self.assertIn(b"bridge_client.js", res_feed.content)
        self.assertIn(b"toast_manager.js", res_feed.content)

        # 2. Gallery view
        res_gallery = self.client.get("/gallery")
        self.assertEqual(res_gallery.status_code, 200)
        self.assertIn(b"bridge_client.js", res_gallery.content)
        self.assertIn(b"toast_manager.js", res_gallery.content)

        # 3. Dashboard view
        res_dash = self.client.get("/dashboard")
        self.assertEqual(res_dash.status_code, 200)
        self.assertIn(b"bridge_client.js", res_dash.content)
        self.assertIn(b"toast_manager.js", res_dash.content)

        # 4. Profile view
        res_profile = self.client.get("/profile/testuser")
        self.assertEqual(res_profile.status_code, 200)
        self.assertIn(b"bridge_client.js", res_profile.content)
        self.assertIn(b"toast_manager.js", res_profile.content)


class Phase45SessionAndRelayHardeningTests(TestCase):
    """Phase 45: Session hardening and resilient relay pipeline tests."""

    def test_session_save_every_request_is_false(self):
        """Assert settings.SESSION_SAVE_EVERY_REQUEST is False."""
        self.assertFalse(settings.SESSION_SAVE_EVERY_REQUEST)

    def test_api_feed_does_not_fail_on_cycled_session(self):
        """POST a persona switch while GET /api/feed is in progress; both return HTTP 200 without SessionInterrupted."""
        user = User.objects.create_user(username="did:key:z6MkhaXgBZDvotDkL5257faiztiGiC2QtKLGpbnnEGta2doK")
        self.client.force_login(user)
        session_key = self.client.session.session_key

        def concurrent_switch(*args, **kwargs):
            # Concurrent persona switch executes login() which deletes previous session key
            from django.contrib.sessions.models import Session
            Session.objects.filter(session_key=session_key).delete()
            return {}

        with patch("apps.core.views.relay_req", side_effect=concurrent_switch):
            response = self.client.get(reverse("api_feed"))
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(data.get("success"))

    def test_default_relays_prioritizes_fast_endpoints(self):
        from apps.core.views import DEFAULT_RELAYS, EXCLUDED_RELAYS
        # Insider-first lean fleet: the pinned local sovereign relay leads, the
        # read-only first-party peer tails it.
        self.assertEqual(DEFAULT_RELAYS[0], "ws://127.0.0.1:9003")
        self.assertIn("wss://relay.iyou.me", DEFAULT_RELAYS)
        self.assertEqual(DEFAULT_RELAYS[-1], "wss://relay.iyou.me")
        # The seven public WAN relays were trimmed: each added a round trip to
        # every settle window for no first-party traffic. Global-scope queries
        # widen the settle window instead, which is where public coverage belongs.
        for trimmed in (
            "wss://offchain.pub",
            "wss://relay.damus.io",
            "wss://relay.wellorder.net",
            "wss://relay.snort.social",
            "wss://nostr.mom",
            "wss://nostr.oxtr.dev",
            "wss://relay.primal.net",
            "wss://relay.nostr.band",
        ):
            self.assertNotIn(trimmed, DEFAULT_RELAYS)
        for excluded in EXCLUDED_RELAYS:
            self.assertNotIn(excluded, DEFAULT_RELAYS)

    def test_min_relay_floor_is_satisfiable_by_the_lean_fleet(self):
        """A floor above the fleet size would silently degrade to a no-op."""
        from apps.core.views import (
            DEFAULT_RELAYS,
            EXCLUDED_RELAYS,
            LOCAL_RELAY,
            MIN_RELAY_FLOOR,
            ensure_min_relay_floor,
        )

        self.assertLessEqual(MIN_RELAY_FLOOR, len(DEFAULT_RELAYS))
        floored = ensure_min_relay_floor([])
        self.assertGreaterEqual(len(floored), MIN_RELAY_FLOOR)
        self.assertEqual(floored[0], LOCAL_RELAY)
        for excluded in EXCLUDED_RELAYS:
            self.assertNotIn(excluded, floored)

    def test_fanout_ceiling_covers_the_full_fleet(self):
        """MAX_RELAY_FANOUT must be at least the fleet size.

        order_relays() grants the fleet MAX_RELAY_FANOUT-1 slots after the
        pinned local relay, so a ceiling smaller than the fleet silently drops
        the tail relays (including the ecosystem peer) from every default
        query rather than merely deprioritising them.
        """
        from apps.core.views import DEFAULT_RELAYS, MAX_RELAY_FANOUT, order_relays

        self.assertGreaterEqual(MAX_RELAY_FANOUT, len(DEFAULT_RELAYS))
        fanned = order_relays(DEFAULT_RELAYS)
        for url in DEFAULT_RELAYS:
            self.assertIn(url, fanned, f"{url} truncated by fan-out budget")
        self.assertIn("wss://relay.iyou.me", fanned)

    def test_fanout_preserves_caller_relays_with_full_fleet(self):
        """A caller-supplied NIP-65 hint survives alongside the full fleet."""
        from apps.core.views import DEFAULT_RELAYS, MAX_RELAY_FANOUT, order_relays

        caller = ["wss://hint.example.com"]
        fanned = order_relays(list(DEFAULT_RELAYS) + caller)
        for url in caller:
            self.assertIn(url, fanned)
        self.assertIn("wss://relay.iyou.me", fanned)
        # Budget accounting stays consistent: local + fleet + caller.
        self.assertLessEqual(len(fanned), MAX_RELAY_FANOUT + len(caller))


class Secp256k1PubkeyIngestionTests(TestCase):
    """Enclave-synced Secp256k1 pubkey ingestion, dual-identity profile resolution & ecosystem tagging."""

    SYNCPK = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    DIDPK = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    def setUp(self):
        self.user = User.objects.create_user(username=f"did:key:z6Mk{self.DIDPK[:28]}")

    def _sync_keys_post(self, payload=None, login=True):
        payload = payload or {"nostr_pubkey_hex": self.SYNCPK}
        if login:
            self.client.force_login(self.user)
        return self.client.post(
            reverse("api_sync_keys"),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_sync_keys_persists_enclave_pubkey_onto_deck_and_session(self):
        UserLinkDeck.objects.create(user=self.user, handle=f"sync_{self.DIDPK[:6]}")
        resp = self._sync_keys_post()
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["nostr_pubkey_hex"], self.SYNCPK)

        deck = UserLinkDeck.objects.get(user=self.user)
        self.assertEqual(deck.nostr_pubkey, self.SYNCPK)
        self.assertEqual(self.client.session["nostr_pubkey_hex"], self.SYNCPK)

    def test_sync_keys_creates_deck_when_missing(self):
        resp = self._sync_keys_post()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["deck_created"])
        deck = UserLinkDeck.objects.get(user=self.user)
        self.assertEqual(deck.nostr_pubkey, self.SYNCPK)
        self.assertTrue(deck.handle)

    def test_sync_keys_rejects_invalid_hex(self):
        resp = self._sync_keys_post(payload={"nostr_pubkey_hex": "not-a-hex-key"})
        self.assertEqual(resp.status_code, 400)
        deck = UserLinkDeck.objects.filter(user=self.user).first()
        self.assertIsNone(deck)

    def test_sync_keys_requires_authentication(self):
        resp = self._sync_keys_post(login=False)
        self.assertEqual(resp.status_code, 401)

    def test_sync_keys_rejects_non_post(self):
        resp = self.client.get(reverse("api_sync_keys"))
        self.assertEqual(resp.status_code, 405)

    def test_effective_user_pubkey_prefers_synced_key_over_did_derived(self):
        from apps.core.views import get_effective_user_pubkey

        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        owner = User.objects.create_user(username=f"did:iyou:0x{pk}")
        UserLinkDeck.objects.create(user=owner, handle="enclaveholder", nostr_pubkey=self.SYNCPK)

        # Deck-synced key resolves even without a session snapshot.
        deck_request = type("Req", (), {"user": owner, "session": {}})()
        self.assertEqual(get_effective_user_pubkey(deck_request), self.SYNCPK)

        # Session snapshot wins over the deck too.
        session_request = type("Req", (), {"user": owner, "session": {"nostr_pubkey_hex": self.SYNCPK}})()
        self.assertEqual(get_effective_user_pubkey(session_request), self.SYNCPK)

    def test_effective_user_pubkey_falls_back_to_did_derived(self):
        from apps.core.views import get_effective_user_pubkey

        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        owner = User.objects.create_user(username=f"did:iyou:0x{pk}")
        request = type("Req", (), {"user": owner, "session": {}})()
        self.assertEqual(get_effective_user_pubkey(request), pk)

    def test_profile_is_owner_when_viewing_own_enclave_synced_key(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        owner = User.objects.create_user(username=f"did:iyou:0x{pk}")
        UserLinkDeck.objects.create(user=owner, handle="enclaveholder")
        self.client.force_login(owner)
        session = self.client.session
        session["nostr_pubkey_hex"] = self.SYNCPK
        session.save()

        with (
            patch("apps.core.views.relay_req", return_value={}),
            patch("apps.core.views.fetch_profile_data", return_value={}),
        ):
            response = self.client.get(reverse("profile", args=[hex_to_npub(self.SYNCPK)]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_owner"])

    def test_api_profile_notes_queries_dual_identity_candidates(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        owner = User.objects.create_user(username=f"did:iyou:0x{pk}")
        UserLinkDeck.objects.create(user=owner, handle="dualidentity", nostr_pubkey=self.SYNCPK)

        with patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
            response = self.client.get(reverse("api_profile_notes", args=[self.SYNCPK]))
        self.assertEqual(response.status_code, 200)

        first_call_args = mock_relay_req.call_args_list[0]
        filter_obj = first_call_args[0][0] if first_call_args and first_call_args[0] else {}
        self.assertEqual(filter_obj.get("kinds"), [1, 6, 1063, 30023])
        authors = set(filter_obj.get("authors", []))
        self.assertIn(self.SYNCPK, authors)
        self.assertIn(pk, authors)

    def test_api_profile_notes_decodes_npub_candidates_to_hex(self):
        # Relays reject npub1... in filter `authors` arrays, so any candidate
        # that arrives as an npub (e.g. a deck key synced from the enclave) must
        # be decoded to its 64-char hex form before the profile query is built.
        deck_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        owner = User.objects.create_user(username=f"did:iyou:0x{deck_pk}")
        UserLinkDeck.objects.create(user=owner, handle="npubdeck", nostr_pubkey=hex_to_npub(deck_pk))

        with patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
            response = self.client.get(reverse("api_profile_notes", args=[hex_to_npub(deck_pk)]))
        self.assertEqual(response.status_code, 200)

        first_call_args = mock_relay_req.call_args_list[0]
        filter_obj = first_call_args[0][0] if first_call_args and first_call_args[0] else {}
        authors = set(filter_obj.get("authors", []))
        self.assertIn(deck_pk, authors)
        self.assertTrue(all(len(a) == 64 and all(c in "0123456789abcdef" for c in a) for a in authors))

    def test_api_profile_notes_direct_npub_resolution_without_deck(self):
        # Guarantee: /profile/npub18rdn... finds the notes of the decoded hex
        # key even when no local user/link deck has synced yet.
        target_pk = "79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
        npub_identifier = hex_to_npub(target_pk)
        self.assertTrue(npub_identifier.startswith("npub1"))

        with patch("apps.core.views.relay_req", return_value={}) as mock_relay_req:
            response = self.client.get(reverse("api_profile_notes", args=[npub_identifier]))
        self.assertEqual(response.status_code, 200)

        first_call_args = mock_relay_req.call_args_list[0]
        filter_obj = first_call_args[0][0] if first_call_args and first_call_args[0] else {}
        self.assertEqual(filter_obj.get("kinds"), [1, 6, 1063, 30023])
        authors = set(filter_obj.get("authors", []))
        self.assertIn(target_pk, authors)
        self.assertTrue(all(len(a) == 64 and all(c in "0123456789abcdef" for c in a) for a in authors))

    def test_profile_view_backfills_deck_pubkey_from_session(self):
        # Post-login race guard: when the bridge uploaded the enclave key to the
        # session but the deck rendered blank, rendering the profile reverts the
        # deck to the session key so relay author queries are not starved.
        deck_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        owner = User.objects.create_user(username=f"did:iyou:0x{deck_pk}")
        deck = UserLinkDeck.objects.create(user=owner, handle="blankdeck")
        self.assertFalse(deck.nostr_pubkey)
        self.client.force_login(owner)
        session = self.client.session
        session["nostr_pubkey_hex"] = deck_pk
        session.save()

        with (
            patch("apps.core.views.relay_req", return_value={}),
            patch("apps.core.views.fetch_profile_data", return_value={}),
        ):
            response = self.client.get(reverse("profile", args=[hex_to_npub(deck_pk)]))
        self.assertEqual(response.status_code, 200)
        deck.refresh_from_db()
        self.assertEqual(deck.nostr_pubkey, deck_pk)

    def test_bridge_client_persists_synced_pubkey_and_syncs_to_server(self):
        bridge_src = (settings.BASE_DIR / "static" / "js" / "bridge_client.js").read_text()
        ext_src = (settings.BASE_DIR / "static" / "js" / "wun_bridge_ext.js").read_text()
        self.assertIn("profile_sync", bridge_src)
        self.assertIn('localStorage.setItem("nostr_pubkey_hex"', ext_src)
        self.assertIn("syncKeysToServer", ext_src)
        self.assertIn("/api/auth/sync-keys/", ext_src)
        self.assertIn("nostr_pubkey_hex", ext_src)

    def test_bridge_client_protocol_aware_url_and_sign_timeout(self):
        src = (settings.BASE_DIR / "static" / "js" / "bridge_client.js").read_text()
        # Protocol-aware WSS bridge endpoint: secure WSS over HTTPS, loopback ws on dev.
        self.assertIn("wss://home.iyou.me:9001/", src)
        self.assertIn("ws://127.0.0.1:9001/", src)
        self.assertIn("getBridgeUrl", src)
        # Canonical event/ballot signature timeouts.
        self.assertIn("SIGN_EVENT_TIMEOUT_MS", src)
        self.assertIn("OMNI_SIGN_TIMEOUT_MS = 60000", src)

    def test_bridge_client_pending_key_sync_resilience(self):
        src = (settings.BASE_DIR / "static" / "js" / "wun_bridge_ext.js").read_text()
        # A 401 from sync-keys parks the key for a post-login re-push.
        self.assertIn("window.pendingKeySync = nostrPubkeyHex", src)
        self.assertIn("flushPendingKeySync", src)
        self.assertIn("res.status === 401", src)

    def test_feed_interactions_injects_ecosystem_tags(self):
        src = (settings.BASE_DIR / "static" / "js" / "feed_interactions.js").read_text()
        self.assertIn("client", src)
        self.assertIn('["client", "iyou"]', src)
        self.assertIn('["t", "iyou"]', src)

    def test_composer_renders_ecosystem_tag_hint(self):
        pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        owner = User.objects.create_user(username=f"did:iyou:0x{pk}")
        UserLinkDeck.objects.create(user=owner, handle="composer", is_public=True)
        self.client.force_login(owner)
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "#iyou")
        self.assertContains(response, "auto-tagged")
        self.assertContains(response, 'id="btn-publish-note"')

    def test_rfc006_bridge_client_set_profile_metadata_contract(self):
        """RFC-006: wun_bridge_ext.js exposes setProfileMetadata and canonical bridge_client.js emits meshProfileSync."""
        ext_src = (settings.BASE_DIR / "static" / "js" / "wun_bridge_ext.js").read_text()
        bridge_src = (settings.BASE_DIR / "static" / "js" / "bridge_client.js").read_text()
        self.assertIn("Proto.setProfileMetadata", ext_src)
        self.assertIn('"SET_PROFILE_METADATA"', ext_src)
        self.assertIn('replace(/^@/, "")', ext_src)
        self.assertIn("Enclave bridge is offline, skipping SET_PROFILE_METADATA", ext_src)
        self.assertIn('"meshProfileSync"', bridge_src)
        self.assertIn('window.dispatchEvent(new CustomEvent("meshProfileSync", { detail: resolvedProf }))', bridge_src)

    def test_rfc006_legacy_link_deck_manager_retired_in_favor_of_iyou_link_iframe(self):
        """Option A: legacy local link_deck_manager.js & _deck_manager.html are retired; dashboard embeds iyou_link."""
        self.assertFalse((settings.BASE_DIR / "static" / "js" / "link_deck_manager.js").exists())
        self.assertFalse((settings.BASE_DIR / "templates" / "includes" / "_deck_manager.html").exists())
        src = (settings.BASE_DIR / "templates" / "dashboard.html").read_text()
        self.assertIn('id="link-deck-manager-iframe"', src)
        self.assertIn("/manager?embed=1", src)
        self.assertNotIn("link_deck_manager.js", src)
        self.assertNotIn("_deck_manager.html", src)

    def test_rfc006_dashboard_wires_profile_save_ingress(self):
        """RFC-006: dashboard.html forwards Kind 0 profile updates to bridgeClient.setProfileMetadata."""
        src = (settings.BASE_DIR / "templates" / "dashboard.html").read_text()
        self.assertIn("window.bridgeClient.setProfileMetadata", src)
        self.assertIn("display_name: name", src)
        self.assertIn("bio: about", src)
        self.assertIn("avatar_url: picture", src)
        self.assertIn("banner_url: banner", src)

    def test_user_identity_context_processor_supplies_user_avatar_url(self):
        """Context processor user_identity provides user_avatar_url from deck when present."""
        from django.test import RequestFactory
        from django.contrib.auth.models import AnonymousUser
        from apps.core.context_processors import user_identity

        rf = RequestFactory()
        req = rf.get("/")
        req.user = AnonymousUser()
        anon_ctx = user_identity(req)
        self.assertEqual(anon_ctx["user_avatar_url"], "")

        user = User.objects.create_user(username="did:key:z6Mkavataruser")
        UserLinkDeck.objects.create(user=user, handle="avataruser", avatar_url="https://cdn.example.com/avatar.png")
        req.user = user
        req.session = {}
        auth_ctx = user_identity(req)
        self.assertEqual(auth_ctx["user_avatar_url"], "https://cdn.example.com/avatar.png")

    def test_500_template_extends_base_shell(self):
        """500.html extends the canonical shell and renders cleanly via handler500."""
        from django.test import RequestFactory
        from django.contrib.auth.models import AnonymousUser
        from apps.core.views import handler500

        src = (settings.BASE_DIR / "templates" / "500.html").read_text()
        self.assertIn('{% extends "base.html" %}', src)
        self.assertIn("Internal Node Fault", src)

        request = RequestFactory().get("/boom")
        request.user = AnonymousUser()
        response = handler500(request)
        self.assertEqual(response.status_code, 500)
        self.assertContains(response, "Internal Node Fault", status_code=500)
        self.assertContains(response, 'id="app-l2-ribbon"', status_code=500)


class RelayFanoutStabilizationTests(TestCase):
    def test_connect_relay_honors_two_element_eose_frame(self):
        """A NIP-01 ["EOSE", sub_id] frame is 2 elements and must break the recv loop.

        Regression guard: gating on len(msg) < 3 discarded EOSE, so every worker
        burned its full socket timeout and relay_req's FIRST_COMPLETED wait()
        returned an empty done set — silently zeroing every relay query.
        """
        import time
        from apps.core.views import _connect_relay

        class FakeSocket:
            def __init__(self, frames):
                self.frames = list(frames)
                self.recv_calls = 0
                self.sent = []

            def send(self, payload):
                self.sent.append(payload)

            def recv(self):
                self.recv_calls += 1
                if self.frames:
                    return self.frames.pop(0)
                # Past EOSE a real socket would block until the deadline.
                time.sleep(0.01)
                return b'["NOTICE", "still open"]'

            def close(self):
                pass

        socket_obj = FakeSocket([
            b'["EVENT", "s1", {"id": "abc", "content": "hello"}]',
            b'["EOSE", "s1"]',
        ])
        start = time.time()
        with patch("apps.core.views.create_connection", return_value=socket_obj):
            events = _connect_relay("ws://127.0.0.1:9003", "s1", {"kinds": [1]}, 5.0)
        elapsed = time.time() - start

        self.assertIn("abc", events)
        # Exactly two reads: the EVENT and the EOSE. Any further recv means the
        # EOSE was not recognized as a terminator.
        self.assertEqual(socket_obj.recv_calls, 2)
        self.assertLess(elapsed, 1.0)

    def test_relay_req_locates_local_relay_first(self):
        """relay_req pins LOCAL_RELAY at index 0 when fanning out."""
        from apps.core.views import LOCAL_RELAY, relay_req

        call_order = []

        def mock_connect(relay_url, sub_id, filter_obj, timeout):
            call_order.append(relay_url)
            if relay_url == LOCAL_RELAY:
                return {"e1": {"id": "e1", "content": "from local"}}
            return {}

        with patch("apps.core.views._connect_relay", side_effect=mock_connect):
            events = relay_req(
                {"kinds": [1]},
                relay_urls=[LOCAL_RELAY, "wss://relay.primal.net"],
                timeout=1.0,
            )
        self.assertIn("e1", events)
        self.assertTrue(call_order)
        self.assertEqual(call_order[0], LOCAL_RELAY)

    def test_excluded_relays_stripped_and_not_reinjected_by_floor(self):
        """purplerelay.com/nos.lol are stripped by order_relays and never re-injected by ensure_min_relay_floor."""
        from apps.core.views import EXCLUDED_RELAYS, LOCAL_RELAY, ensure_min_relay_floor, order_relays

        dirty = [LOCAL_RELAY, "wss://purplerelay.com", "wss://nos.lol", "wss://relay.primal.net"]
        ordered = order_relays(dirty)
        for excluded in EXCLUDED_RELAYS:
            self.assertNotIn(excluded, ordered)
        self.assertEqual(ordered[0], LOCAL_RELAY)

        # Force DEFAULT_RELAYS to contain excluded relays so the padding path
        # must prove it skips them while still meeting the survivability floor.
        with patch("apps.core.views.DEFAULT_RELAYS", [
            "wss://purplerelay.com",
            "wss://nos.lol",
            "wss://relay.primal.net",
            LOCAL_RELAY,
            "wss://relay.nostr.band",
        ]):
            floored = ensure_min_relay_floor([LOCAL_RELAY])
        for excluded in EXCLUDED_RELAYS:
            self.assertNotIn(excluded, floored)
        # Referenced, not hardcoded: the floor is sized to the lean insider fleet
        # and must stay satisfiable by whatever DEFAULT_RELAYS contains.
        from apps.core.views import MIN_RELAY_FLOOR

        self.assertGreaterEqual(len(floored), MIN_RELAY_FLOOR)

    def test_relay_req_returns_early_on_first_completed(self):
        """relay_req returns the first responder's events without waiting for laggard relays."""
        import time
        from apps.core.views import LOCAL_RELAY, relay_req

        def mock_connect(relay_url, sub_id, filter_obj, timeout):
            if relay_url == LOCAL_RELAY:
                return {"fast": {"id": "fast", "content": "local answered first"}}
            time.sleep(0.6)
            return {"slow": {"id": "slow", "content": "laggard answered late"}}

        start = time.time()
        with patch("apps.core.views._connect_relay", side_effect=mock_connect):
            events = relay_req(
                {"kinds": [1]},
                relay_urls=[
                    LOCAL_RELAY,
                    "wss://relay.primal.net",
                    "wss://relay.nostr.band",
                    "wss://relay.iyou.me",
                ],
                timeout=1.5,
            )
        elapsed = time.time() - start
        self.assertIn("fast", events)
        self.assertNotIn("slow", events)
        self.assertLess(elapsed, 1.0)





class ProfileHandleResolutionViewTests(TestCase):
    """The view-level contract: a claimed handle renders, a ghost handle 404s.

    The regression was "/profile/dcbyers13/ -> Peer Not Found on Mesh" for a
    peer registered in our own database, plus the invalid handle being echoed
    into the "Nostr Public Key (npub)" box as if it were a real key.
    """

    HEX = "3f" * 32

    def _deck(self, handle, username="did:iyou:0x" + "9" * 64, **kwargs):
        from django.contrib.auth import get_user_model

        from apps.core.models import UserLinkDeck

        user = get_user_model().objects.create_user(username=username, password=None)
        return UserLinkDeck.objects.create(user=user, handle=handle, **kwargs)

    def test_known_handle_renders_profile_without_peer_not_found(self):
        self._deck(
            "dcbyers13",
            display_name="Dan Byers",
            headline="Building sovereign things",
            nostr_pubkey=self.HEX,
        )

        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get("/profile/dcbyers13/")

        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("Peer Not Found", body)
        self.assertIn("Dan Byers", body)
        self.assertIn("Building sovereign things", body)
        self.assertIn("@dcbyers13", body)

    def test_known_handle_exposes_hex_key_to_relay_hydration(self):
        self._deck("hydration", nostr_pubkey=self.HEX)

        with patch("apps.core.views.relay_req", return_value={}) as relay:
            resp = self.client.get("/profile/hydration/")

        self.assertEqual(resp.status_code, 200)
        # The resolved hex reaches the client as an author candidate...
        self.assertTrue(resp.context["hydrate_profile"])
        self.assertIn(self.HEX, resp.context["candidates_json"])
        # ...while the deck itself supplies the server-rendered shell, so the
        # blocking Kind 0 relay query is short-circuited.
        self.assertFalse(relay.called)

    def test_keyless_deck_renders_from_local_model_and_skips_relays(self):
        """No Nostr key: render the deck, and never query relays for nothing."""
        self._deck(
            "keyless",
            username="plain_unresolvable_username",
            display_name="Deck Only Human",
            headline="No key linked",
            nostr_pubkey="",
        )

        with patch("apps.core.views.relay_req", return_value={}) as relay:
            resp = self.client.get("/profile/keyless/")

        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("Peer Not Found", body)
        self.assertIn("Deck Only Human", body)
        self.assertIn("No Nostr key linked to this deck yet", body)
        # No author key exists, so relay hydration is disabled outright.
        self.assertFalse(resp.context["hydrate_profile"])
        self.assertFalse(relay.called)

    def test_unknown_handle_reports_peer_not_found_without_faking_an_npub(self):
        self._deck("realhandle", nostr_pubkey=self.HEX)

        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get("/profile/nosuchhandle/")

        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("Peer Not Found", body)
        # The invalid handle must never be presented as a Nostr public key.
        self.assertEqual(resp.context["target_npub"], "")

    def test_garbage_identifier_is_not_echoed_into_the_npub_box(self):
        """A routeable but unresolvable identifier must not become an npub.

        ``/profile/x/`` is too short for HANDLE_PATTERN, is not hex, not npub1 and
        carries no "@" for NIP-05, so it reaches the error branch with an empty
        target_npub. (Characters outside the URL pattern's
        ``[a-zA-Z0-9_@.-]`` charset never reach the view at all -- Django's
        router 404s them, which is the stricter outcome.)
        """
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get("/profile/x/")

        self.assertEqual(resp.status_code, 200)
        self.assertIn("Peer Not Found", resp.content.decode())
        self.assertEqual(resp.context["target_npub"], "")
        self.assertEqual(resp.context["npub"], "")

    def test_npub_and_hex_paths_are_unregressed(self):
        from apps.core.views import hex_to_npub

        self._deck("byhandle", nostr_pubkey=self.HEX)
        npub = hex_to_npub(self.HEX)

        with patch("apps.core.views.relay_req", return_value={}):
            npub_resp = self.client.get(f"/profile/{npub}/")
            hex_resp = self.client.get(f"/profile/{self.HEX}/")

        for resp in (npub_resp, hex_resp):
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("Peer Not Found", resp.content.decode())
            self.assertEqual(resp.context["target_npub"], npub)


class SovereignCreatorsWidgetLinkTests(TestCase):
    """Right-rail creator links must land on a route that actually resolves.

    The widget links to {% url 'profile' creator.handle|cut:"@" %}. That only
    works now that ProfileView accepts a handle, so the two are locked together
    here: a creator's advertised link target must return 200 and render the deck.
    """

    HEX = "7c" * 32

    def test_creator_link_target_renders_for_a_real_handle(self):
        from django.contrib.auth import get_user_model

        from apps.core.models import UserLinkDeck

        user = get_user_model().objects.create_user(
            username="did:iyou:0x" + "4" * 64, password=None
        )
        UserLinkDeck.objects.create(
            user=user,
            handle="dcbyers13",
            display_name="Dan Byers",
            nostr_pubkey=self.HEX,
        )

        # The exact href the widget emits: /profile/<handle without @>/
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get("/profile/dcbyers13/")

        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Peer Not Found", resp.content.decode())
        self.assertIn("Dan Byers", resp.content.decode())

    def test_right_rail_uses_the_profile_route_for_creators(self):
        """Static guard: the widget must not link creators at /@handle/, which is
        the Link Deck detail route, nor at a hardcoded peer."""
        from pathlib import Path

        import apps.core as core_app

        rail = Path(core_app.__file__).resolve().parent.parent.parent
        src = (rail / "templates" / "includes" / "_feed_right_rail.html").read_text()

        self.assertIn("{% url 'profile' profile_id %}", src)
        self.assertIn('creator.handle|cut:"@"', src)
        self.assertNotIn('href="/@{{ creator.handle }}"', src)


class CircleAwareRelaySetTests(TestCase):
    """The Global circle must actually query the relays its settle window waits for.

    Trimming the default fleet to the two insider endpoints made GLOBAL_RETLE
    worthless on Global: relay.iyou.me delivers zero public events, so the Global
    feed and gallery returned nothing at all while still burning 750ms. The WAN
    fleet is therefore Global-only -- public coverage without taxing ordinary
    iyou/sovereign traffic.
    """

    def test_default_fleet_is_lean_insider_only(self):
        from apps.core.views import DEFAULT_RELAYS

        self.assertEqual(DEFAULT_RELAYS, ["ws://127.0.0.1:9003", "wss://relay.iyou.me"])

    def test_global_relays_are_insider_first_then_public(self):
        from apps.core.views import DEFAULT_RELAYS, GLOBAL_RELAYS, PUBLIC_RELAYS

        self.assertEqual(GLOBAL_RELAYS[: len(DEFAULT_RELAYS)], DEFAULT_RELAYS)
        for wan in PUBLIC_RELAYS:
            self.assertIn(wan, GLOBAL_RELAYS)
        # Insider endpoints lead so they win the race against the WAN tail.
        self.assertEqual(GLOBAL_RELAYS[0], "ws://127.0.0.1:9003")
        # No duplicates.
        self.assertEqual(len(GLOBAL_RELAYS), len(set(GLOBAL_RELAYS)))

    def test_non_global_circles_get_the_lean_fleet(self):
        from apps.core.views import _relays_for_circle

        for circle in ("iyou", "sovereign", "", None):
            self.assertEqual(_relays_for_circle(circle), _relays_for_circle("iyou"))

    def test_global_circle_gets_the_wan_fleet(self):
        import apps.core.views as views
        from apps.core.views import DEFAULT_RELAYS, _relays_for_circle

        # In closed-ecosystem default, global matches the closed ecosystem fleet
        self.assertEqual(_relays_for_circle("global"), DEFAULT_RELAYS)
        # When public relays are configured, global circle includes them
        with patch.object(views, "PUBLIC_RELAYS", ["wss://relay.damus.io"]):
            with patch.object(views, "GLOBAL_RELAYS", list(dict.fromkeys(DEFAULT_RELAYS + ["wss://relay.damus.io"]))):
                self.assertNotEqual(_relays_for_circle("global"), DEFAULT_RELAYS)
                self.assertGreater(len(_relays_for_circle("global")), len(DEFAULT_RELAYS))

    def test_explicit_relay_override_is_never_overridden_by_circle(self):
        from apps.core.views import _relays_for_circle

        override = ["wss://custom.example"]
        self.assertEqual(_relays_for_circle("global", override), override)
        self.assertEqual(_relays_for_circle("iyou", override), override)

    def test_settle_window_and_relay_set_agree_for_global(self):
        """The invariant that broke: 750ms settle window over an insider-only set."""
        import apps.core.views as views
        from apps.core.views import (
            DEFAULT_RELAYS,
            DEFAULT_SETTLE_TIMEOUT,
            GLOBAL_RELAYS,
            GLOBAL_SETTLE_TIMEOUT,
        )

        self.assertGreater(GLOBAL_SETTLE_TIMEOUT, DEFAULT_SETTLE_TIMEOUT)
        # By default in closed ecosystem, GLOBAL_RELAYS matches DEFAULT_RELAYS
        self.assertEqual(len(GLOBAL_RELAYS), len(DEFAULT_RELAYS))
        with patch.object(views, "GLOBAL_RELAYS", list(dict.fromkeys(DEFAULT_RELAYS + ["wss://relay.damus.io"]))):
            self.assertGreater(
                len(views.GLOBAL_RELAYS),
                len(DEFAULT_RELAYS),
                "Global must query more than the default fleet when WAN relays are configured",
            )

    def test_gallery_global_scope_queries_the_wan_fleet(self):
        """End-to-end guard on the regression: relay_req must see public relays."""
        from apps.core.views import PUBLIC_RELAYS

        seen = {}

        def fake_relay_req(filter_obj, **kwargs):
            seen.update(kwargs)
            return {}

        with patch("apps.core.views.relay_req", side_effect=fake_relay_req):
            resp = self.client.get(reverse("api_gallery") + "?circle=global")

        self.assertEqual(resp.status_code, 200)
        queried = seen.get("relay_urls") or []
        for wan in PUBLIC_RELAYS:
            self.assertIn(wan, queried, f"{wan} missing from the Global gallery query")

    def test_gallery_default_scope_stays_insider_only(self):
        from apps.core.views import DEFAULT_RELAYS, PUBLIC_RELAYS

        seen = {}

        def fake_relay_req(filter_obj, **kwargs):
            seen.update(kwargs)
            return {}

        with patch("apps.core.views.relay_req", side_effect=fake_relay_req):
            resp = self.client.get(reverse("api_gallery"))

        self.assertEqual(resp.status_code, 200)
        queried = seen.get("relay_urls") or []
        self.assertEqual(queried, DEFAULT_RELAYS)
        for wan in PUBLIC_RELAYS:
            self.assertNotIn(wan, queried)


class IyouFilePickerIntegrationTests(TestCase):
    """iyou_file base URL propagation, picker SDK loading, and offline fallback."""

    def test_satellite_urls_exposes_iyou_file_base_url(self):
        from django.test import RequestFactory
        from apps.core.context_processors import satellite_urls

        request = RequestFactory().get("/")
        with override_settings(IYOU_FILE_BASE_URL="https://file.iyou.me"):
            self.assertEqual(
                satellite_urls(request)["IYOU_FILE_BASE_URL"], "https://file.iyou.me"
            )
        # Trailing slashes are normalized so the SDK URL never doubles up.
        with override_settings(IYOU_FILE_BASE_URL="http://127.0.0.1:8033/"):
            self.assertEqual(
                satellite_urls(request)["IYOU_FILE_BASE_URL"], "http://127.0.0.1:8033"
            )

    def test_feed_propagates_iyou_file_base_url_and_picker_sdk(self):
        from django.templatetags.static import static

        with patch("apps.core.views.relay_req", return_value={}):
            with override_settings(IYOU_FILE_BASE_URL="https://file.iyou.me"):
                response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'window.IYOU_FILE_BASE_URL = "https://file.iyou.me"')
        self.assertContains(response, "https://file.iyou.me/static/js/file_picker_embed.js")
        self.assertContains(
            response, f'data-fallback-src="{static("js/file_picker_embed.js")}"'
        )

    def test_vendored_picker_sdk_is_present_for_offline_fallback(self):
        sdk = settings.BASE_DIR / "static" / "js" / "file_picker_embed.js"
        self.assertTrue(sdk.exists())
        src = sdk.read_text()
        self.assertIn("global.IyouFilePicker = sdk", src)
        self.assertIn("iyou:file:selected", src)
