"""Dashboard graduation trigger and @handle/NIP-05 anchor coverage."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.core.models import UserLinkDeck

User = get_user_model()
GRADUATION_URL = "https://iyou.me/auth/dashboard/#graduation"


class DashboardGraduationTests(TestCase):
    def setUp(self):
        self.managed = User.objects.create_user(username="did:web:iyou.me:user:dashboard")
        self.sovereign = User.objects.create_user(username="did:key:z6Mkdashboard")

    def _login(self, user, tier):
        self.client.force_login(user)
        session = self.client.session
        session["account_tier"] = tier
        session.save()

    @patch("apps.core.views.relay_req", return_value={})
    def test_didweb_user_sees_graduation_link(self, _relay):
        self._login(self.managed, "managed_free")
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Graduate to Sovereign Custody")
        self.assertContains(response, GRADUATION_URL)

    @patch("apps.core.views.relay_req", return_value={})
    def test_sovereign_user_does_not_see_graduation_link(self, _relay):
        self._login(self.sovereign, "sovereign")
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, GRADUATION_URL)

    @patch("apps.core.views.relay_req", return_value={})
    def test_handle_card_delegates_to_iyou_link_and_renders_synced_handle(self, _relay):
        self._login(self.managed, "managed_free")
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Network Handle")
        self.assertNotContains(response, 'id="profileHandleInput"')
        self.assertNotContains(response, "submitProfileHandle")
        self.assertNotContains(response, 'id="deckHandleInput"')
        self.assertContains(response, "https://link.iyou.me/manager")
        self.assertContains(response, 'id="link-deck-manager-iframe"')
        self.assertContains(response, "meshProfileSync")
        self.assertContains(response, "https://link.iyou.me/api/deck/by-did/")

        # Direct local handle minting is delegated to iyou_link (HTTP 410 Gone).
        delegated = self.client.post(
            reverse("api_deck_handle"),
            data=json.dumps({"handle": "@sovereign_alice"}),
            content_type="application/json",
        )
        self.assertEqual(delegated.status_code, 410)
        self.assertEqual(
            delegated.json(),
            {
                "error": "delegated_to_iyou_link",
                "registrar_url": "https://link.iyou.me/manager",
            },
        )
        self.assertFalse(
            UserLinkDeck.objects.filter(user=self.managed, handle="sovereign_alice").exists()
        )

        # Cached synced deck renders read-only handle, NIP-05, and iframe query param.
        deck, _ = UserLinkDeck.objects.get_or_create(user=self.managed)
        deck.handle = "sovereign_alice"
        deck.discriminator = 0
        deck.save()
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "@sovereign_alice")
        self.assertContains(response, "sovereign_alice@iyou.me")
        self.assertContains(response, "?handle=sovereign_alice")
