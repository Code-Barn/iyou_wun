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

import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.core.context import store_dependent_context
from apps.core.models import UserLinkDeck

User = get_user_model()

TEST_PUBKEY = "a" * 64
TEST_DID = "did:key:z6Mksnapintegrationtest00000000000000000000"


class SnapIntegrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username=TEST_DID)
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            did=TEST_DID,
            handle="snaptester",
            display_name="Snap Tester",
            nostr_pubkey=TEST_PUBKEY,
            is_public=True,
        )

    @override_settings(IYOU_SNAP_BASE_URL="https://snap.iyou.me")
    def test_base_mounts_story_viewer_context_and_reply_bridge(self):
        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["IYOU_SNAP_BASE_URL"], "https://snap.iyou.me")
        self.assertContains(response, 'window.IYOU_SNAP_BASE_URL = "https://snap.iyou.me";')
        self.assertContains(response, "https://snap.iyou.me/static/js/iyou-story-viewer.js")
        self.assertContains(response, 'data-fallback-src="/static/js/iyou-story-viewer.js"')
        self.assertContains(response, 'src="/static/js/story_rings.js"')
        self.assertContains(response, '<iyou-story-viewer')
        self.assertContains(response, 'id="wun-story-viewer"')
        self.assertContains(response, 'api-base="https://snap.iyou.me"')
        self.assertContains(response, 'data-api-base="https://snap.iyou.me"')
        self.assertContains(response, "window.addEventListener('iyou:story:reply'")
        self.assertContains(response, "window.openDockedChat(")

    def test_story_ring_tray_renders_on_feed_and_omitted_in_thread_or_explore(self):
        self.client.force_login(self.user)
        with patch("apps.core.views.relay_req", return_value={}):
            feed_resp = self.client.get(reverse("feed"))
            thread_resp = self.client.get(f"{reverse('feed')}?thread={'b' * 64}")
            explore_resp = self.client.get(f"{reverse('feed')}?explore=1")

        self.assertEqual(feed_resp.status_code, 200)
        self.assertContains(feed_resp, 'id="story-ring-tray"')
        self.assertContains(feed_resp, 'id="story-ring-list"')
        self.assertContains(feed_resp, "+ New Snap")

        self.assertEqual(thread_resp.status_code, 200)
        self.assertNotContains(thread_resp, 'id="story-ring-tray"')

        self.assertEqual(explore_resp.status_code, 200)
        self.assertNotContains(explore_resp, 'id="story-ring-tray"')

    def test_approved_contacts_serialized_in_dependent_context(self):
        self.client.force_login(self.user)
        session = self.client.session
        store_dependent_context(
            session,
            {
                "bracket": "U14",
                "parent_did": "did:key:z6Mkparentanchor000000000000000000000000",
                "approved_contacts": [
                    "did:key:z6Mkapprovedpeer000000000000000000000000",
                    TEST_PUBKEY,
                ],
            },
        )
        session.save()

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn('bracket: "U14"', content)
        self.assertIn("approved_contacts:", content)
        self.assertIn("did:key:z6mkapprovedpeer000000000000000000000000", content)
        self.assertIn(TEST_PUBKEY, content)

    def test_thread_post_and_profile_stamp_story_avatar_attributes(self):
        tpl = Template('{% include "includes/_thread_post.html" with note=note %}')
        rendered = tpl.render(
            Context(
                {
                    "note": {
                        "id": "c" * 64,
                        "pubkey": TEST_PUBKEY,
                        "npub": "npub1" + "a" * 58,
                        "author_did": TEST_DID,
                        "author_name": "Snap Tester",
                        "content": "hello mesh",
                        "created_at": "1700000000",
                    },
                    "user": self.user,
                    "user_bookmark_ids": set(),
                    "POLY_BASE_DOMAIN": "poly.iyou.me",
                }
            )
        )
        self.assertIn(f'data-story-author-did="{TEST_DID}"', rendered)
        self.assertIn(f'data-story-author-pubkey="{TEST_PUBKEY}"', rendered)

        with patch("apps.core.views.relay_req", return_value={}):
            profile_resp = self.client.get(f"/@{self.deck.handle}")
        self.assertEqual(profile_resp.status_code, 200)
        self.assertContains(profile_resp, f'data-story-author-did="{TEST_DID}"')
        self.assertContains(profile_resp, f'data-story-author-pubkey="{TEST_PUBKEY}"')
        self.assertContains(profile_resp, 'data-story-avatar-surface="profile"')

        feed_js = (Path(settings.BASE_DIR) / "static" / "js" / "feed_interactions.js").read_text()
        self.assertIn("data-story-author-did=", feed_js)
        self.assertIn("data-story-author-pubkey=", feed_js)
        self.assertIn("wun:feedRendered", feed_js)

    def test_gallery_shorts_tab_and_redirect_route(self):
        with patch("apps.core.views.fetch_media_assets") as mock_fetch:
            response = self.client.get(f"{reverse('gallery')}?type=shorts")

        self.assertEqual(response.status_code, 200)
        mock_fetch.assert_not_called()
        self.assertContains(response, 'id="gallery-shorts-deck"')
        self.assertContains(response, 'id="gallery-shorts-grid"')
        self.assertContains(response, "+ Create Short")
        self.assertContains(response, "🎞 Shorts")

        redirect_resp = self.client.get(reverse("shorts"))
        self.assertEqual(redirect_resp.status_code, 302)
        self.assertEqual(redirect_resp["Location"], "/gallery?type=shorts")

    def test_story_rings_js_syntax_valid(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary unavailable in environment")
        for script_name in ("story_rings.js", "iyou-story-viewer.js"):
            script_path = Path(settings.BASE_DIR) / "static" / "js" / script_name
            self.assertTrue(script_path.exists(), f"{script_path} missing")
            res = subprocess.run(
                [node_bin, "--check", str(script_path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"Syntax error in {script_name}: {res.stderr}")
