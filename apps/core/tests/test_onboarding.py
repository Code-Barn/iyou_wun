"""Tests for ?onboarding_done=1 instant look hydration and fresh OIDC signup pit-stop."""

from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.core.auth_pkce import (
    PKCEAuthenticationBackend,
    PKCEOIDCAuthenticationCallbackView,
    SSO_HINT_COOKIE,
)
from apps.core.identity import has_custom_link_handle
from apps.core.models import UserLinkDeck

User = get_user_model()


class HasCustomLinkHandleTests(TestCase):
    def test_detects_missing_and_placeholder_handles(self):
        self.assertFalse(has_custom_link_handle(None))

        did_key_user = User.objects.create_user(username="did:key:z6MkhaXgBZDvB9gPLACEHOLDER1234")
        for placeholder in (
            "",
            "did:key:z6mkhaxgbzdvb9gplacehold",
            "z6mkhaxgbzdvb9gplaceholder1234",
            "didkeyz6mkhaxg",
            "didwebiyoumeuser123",
            "did:web:iyou.me:user:123",
            "peer-jpxreiah",
            "peer-1234abcd",
            "web_0123456789ab",
        ):
            deck = UserLinkDeck(user=did_key_user, handle=placeholder)
            with self.subTest(placeholder=placeholder):
                self.assertFalse(has_custom_link_handle(deck))

    def test_accepts_claimed_custom_handles(self):
        user = User.objects.create_user(username="did:key:z6MkhaXgBZDvB9gCUSTOM123456")
        for handle in ("alice", "dcbyers13", "my_handle-99"):
            deck = UserLinkDeck(user=user, handle=handle)
            with self.subTest(handle=handle):
                self.assertTrue(has_custom_link_handle(deck))


class OnboardingReturnMiddlewareTests(TestCase):
    def setUp(self):
        cache.clear()
        self.did = "did:key:z6Mkonboardreturn000000000000000000000000001"
        self.pk = "d4" * 32
        self.user = User.objects.create_user(username=self.did)
        self.deck = UserLinkDeck.objects.create(
            user=self.user,
            handle="did:key:z6mkonboardreturn0000000",
            nostr_pubkey="",
        )

    def tearDown(self):
        cache.clear()

    def test_unauthenticated_onboarding_done_sets_session_flag_before_silent_sso(self):
        self.client.cookies[SSO_HINT_COOKIE] = "1"
        with override_settings(SSO_SILENT_ENABLED=True):
            resp = self.client.get("/feed?onboarding_done=1")
        # SilentSSO ran after OnboardingReturnMiddleware, so the redirect happens
        # with iyou_onboarding_done=True already latched in the session.
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], reverse("oidc_authentication_init"))
        self.assertTrue(self.client.session.get("iyou_onboarding_done"))

    def test_unauthenticated_onboarding_done_without_sso_hint_latches_session(self):
        with patch("apps.core.views.relay_req", return_value={}):
            resp = self.client.get("/feed?onboarding_done=1")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.client.session.get("iyou_onboarding_done"))

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True, IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_authenticated_onboarding_done_busts_cache_miss_and_hydrates_deck_and_session(self):
        # Prime a stale 60s miss sentinel to verify force_refresh=True busts it.
        cache.set(f"iyou_link:by_did:{self.did}", {"_miss": True}, timeout=60)
        self.client.force_login(self.user)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "handle": "freshcreator",
            "nip05": "freshcreator@iyou.me",
            "display_name": "Fresh Creator",
            "bio": "Claimed on iyou_link",
            "avatar_url": "https://cdn.iyou.me/fresh_avatar.png",
            "banner_url": "https://cdn.iyou.me/fresh_banner.png",
            "nostr_pubkey_hex": self.pk,
        }

        with (
            patch("apps.core.identity.requests.get", return_value=mock_resp) as mock_get,
            patch("apps.core.views.relay_req", return_value={}),
        ):
            resp = self.client.get("/feed?onboarding_done=1")

        self.assertEqual(resp.status_code, 200)
        mock_get.assert_called_once()

        self.deck.refresh_from_db()
        self.assertEqual(self.deck.handle, "freshcreator")
        self.assertEqual(self.deck.nip05, "freshcreator@iyou.me")
        self.assertEqual(self.deck.display_name, "Fresh Creator")
        self.assertEqual(self.deck.headline, "Claimed on iyou_link")
        self.assertEqual(self.deck.avatar_url, "https://cdn.iyou.me/fresh_avatar.png")
        self.assertEqual(self.deck.banner_url, "https://cdn.iyou.me/fresh_banner.png")
        self.assertEqual(self.deck.nostr_pubkey, self.pk)

        session = self.client.session
        self.assertTrue(session.get("iyou_onboarding_done"))
        self.assertEqual(session.get("user_handle"), "freshcreator")
        self.assertEqual(session.get("user_nip05"), "freshcreator@iyou.me")
        self.assertEqual(session.get("user_display_name"), "Fresh Creator")
        self.assertEqual(session.get("user_avatar_url"), "https://cdn.iyou.me/fresh_avatar.png")

    @override_settings(IYOU_LINK_BY_DID_ENABLED=True, IYOU_LINK_BASE_URL="https://link.iyou.me")
    def test_authenticated_onboarding_done_fails_open_on_link_timeout(self):
        self.client.force_login(self.user)
        with (
            patch("apps.core.identity.requests.get", side_effect=TimeoutError("link down")),
            patch("apps.core.views.relay_req", return_value={}),
        ):
            resp = self.client.get("/feed?onboarding_done=1")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.client.session.get("iyou_onboarding_done"))


class FreshOIDCSignupOnboardingPitStopTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def tearDown(self):
        cache.clear()

    def _attach_session(self, request, initial=None):
        from django.contrib.sessions.backends.db import SessionStore

        session = SessionStore()
        if initial:
            for k, v in initial.items():
                session[k] = v
        session.save()
        request.session = session
        return request

    def _run_login_success(self, request, user):
        user.backend = "apps.core.auth_pkce.PKCEAuthenticationBackend"
        view = PKCEOIDCAuthenticationCallbackView()
        view.request = request
        view.user = user
        return view.login_success()

    @override_settings(
        ALLOWED_HOSTS=["wun.iyou.me", "testserver"],
        IYOU_LINK_BY_DID_ENABLED=True,
        IYOU_LINK_ONBOARDING_ENABLED=True,
        IYOU_LINK_BASE_URL="https://link.iyou.me",
    )
    def test_fresh_user_without_custom_handle_redirects_once_to_iyou_link_onboarding(self):
        did = "did:key:z6Mkfreshsignup00000000000000000000000000001"
        request = self._attach_session(
            self.factory.get("/oidc/callback/", HTTP_HOST="wun.iyou.me"),
            initial={"oidc_login_next": "/feed"},
        )

        not_found = MagicMock()
        not_found.status_code = 404

        backend = PKCEAuthenticationBackend()
        backend.request = request
        with patch("apps.core.identity.requests.get", return_value=not_found):
            user = backend.create_user({"sub": did, "derivation_level": 1})

        self.assertTrue(request.session.get("_wun_fresh_user_created"))

        response = self._run_login_success(request, user)

        self.assertEqual(response.status_code, 302)
        parsed = urlparse(response["Location"])
        self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", "https://link.iyou.me/manager")
        qs = parse_qs(parsed.query)
        self.assertEqual(qs.get("onboarding"), ["1"])
        self.assertEqual(qs.get("next"), ["http://wun.iyou.me/feed"])
        self.assertTrue(request.session.get("iyou_onboarding_done"))
        self.assertNotIn("_wun_fresh_user_created", request.session)

    @override_settings(
        ALLOWED_HOSTS=["wun.iyou.me", "testserver"],
        IYOU_LINK_BY_DID_ENABLED=True,
        IYOU_LINK_ONBOARDING_ENABLED=True,
        IYOU_LINK_BASE_URL="https://link.iyou.me",
    )
    def test_fresh_user_with_existing_iyou_link_handle_skips_pit_stop(self):
        did = "did:key:z6Mkexistinglink0000000000000000000000000002"
        request = self._attach_session(
            self.factory.get("/oidc/callback/", HTTP_HOST="wun.iyou.me"),
            initial={"oidc_login_next": "/feed"},
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "handle": "alreadyclaimed",
            "nip05": "alreadyclaimed@iyou.me",
            "display_name": "Already Claimed",
            "avatar_url": "https://cdn.iyou.me/claimed.png",
        }

        backend = PKCEAuthenticationBackend()
        backend.request = request
        with patch("apps.core.identity.requests.get", return_value=mock_resp):
            user = backend.create_user({"sub": did, "derivation_level": 1})

        response = self._run_login_success(request, user)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/feed")
        self.assertNotIn("_wun_fresh_user_created", request.session)

    @override_settings(
        IYOU_LINK_BY_DID_ENABLED=False,
        IYOU_LINK_ONBOARDING_ENABLED=True,
        IYOU_LINK_BASE_URL="https://link.iyou.me",
    )
    def test_returning_user_skips_onboarding_pit_stop(self):
        did = "did:key:z6Mkreturninguser000000000000000000000000003"
        user = User.objects.create_user(username=did)
        UserLinkDeck.objects.create(user=user, handle="did:key:z6mkreturninguser0000000")

        request = self._attach_session(
            self.factory.get("/oidc/callback/", HTTP_HOST="wun.iyou.me"),
            initial={"oidc_login_next": "/feed"},
        )

        backend = PKCEAuthenticationBackend()
        backend.request = request
        backend.update_user(user, {"sub": did})
        self.assertFalse(request.session.get("_wun_fresh_user_created", False))

        response = self._run_login_success(request, user)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/feed")

    @override_settings(
        IYOU_LINK_BY_DID_ENABLED=False,
        IYOU_LINK_ONBOARDING_ENABLED=True,
        IYOU_LINK_BASE_URL="https://link.iyou.me",
    )
    def test_fresh_user_with_onboarding_done_flag_skips_pit_stop(self):
        did = "did:key:z6Mkskippeduser00000000000000000000000000004"
        request = self._attach_session(
            self.factory.get("/oidc/callback/", HTTP_HOST="wun.iyou.me"),
            initial={"oidc_login_next": "/feed", "iyou_onboarding_done": True},
        )

        backend = PKCEAuthenticationBackend()
        backend.request = request
        user = backend.create_user({"sub": did, "derivation_level": 1})

        response = self._run_login_success(request, user)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/feed")
        self.assertNotIn("_wun_fresh_user_created", request.session)

    @override_settings(
        IYOU_LINK_BY_DID_ENABLED=False,
        IYOU_LINK_ONBOARDING_ENABLED=False,
        IYOU_LINK_BASE_URL="https://link.iyou.me",
    )
    def test_onboarding_disabled_setting_skips_pit_stop(self):
        did = "did:key:z6Mkdisabledonb00000000000000000000000000005"
        request = self._attach_session(
            self.factory.get("/oidc/callback/", HTTP_HOST="wun.iyou.me"),
            initial={"oidc_login_next": "/feed"},
        )

        backend = PKCEAuthenticationBackend()
        backend.request = request
        user = backend.create_user({"sub": did, "derivation_level": 1})

        response = self._run_login_success(request, user)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/feed")
