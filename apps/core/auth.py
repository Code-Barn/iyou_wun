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

import logging
import re
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from mozilla_django_oidc.auth import OIDCAuthenticationBackend

logger = logging.getLogger(__name__)
UserModel = get_user_model()


class MyOIDCAuthenticationBackend(OIDCAuthenticationBackend):
    def get_token(self, payload):
        # Inject PKCE code_verifier into the back-channel token POST
        if hasattr(self, 'pkce_code_verifier') and self.pkce_code_verifier:
            payload['code_verifier'] = self.pkce_code_verifier
            logger.info("Injected PKCE code_verifier into token exchange payload.")
        elif 'pkce_code_verifier' in payload:
            logger.info("PKCE code_verifier already present in payload.")
        return super().get_token(payload)

    def authenticate(self, request, **kwargs):
        self.pkce_code_verifier = kwargs.get('pkce_code_verifier') or kwargs.get('code_verifier')
        if not self.pkce_code_verifier and request and hasattr(request, 'session'):
            self.pkce_code_verifier = request.session.pop('pkce_code_verifier', None)
        return super().authenticate(request, **kwargs)

    def verify_claims(self, claims):
        verified = "sub" in claims
        if not verified:
            logger.warning(f"OIDC claims missing 'sub': {claims}")
        return verified

    def filter_users_by_claims(self, claims):
        sub = claims.get("sub")
        if not sub:
            return UserModel.objects.none()
        return UserModel.objects.filter(username=sub)

    def get_userinfo(self, access_token, id_token, payload):
        user_info = super().get_userinfo(access_token, id_token, payload)
        if isinstance(user_info, dict) and hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            public_emails = user_info.get("public_emails", [])
            self.request.session["verified_public_emails"] = public_emails
            if "account_tier" in user_info:
                tier = user_info.get("account_tier")
                sub = str(user_info.get("sub") or "")
                if sub.startswith("did:key:") and (not tier or tier in {"managed_free", "none"}):
                    tier = "sovereign"
                self.request.session["account_tier"] = tier
        return user_info

    def get_or_create_user(self, access_token, id_token, payload):
        if hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            if payload and isinstance(payload, dict) and "public_emails" in payload:
                self.request.session["verified_public_emails"] = payload.get("public_emails", [])
        if payload and "dep" in payload:
            dep_claim = payload.get("dep")
            if isinstance(dep_claim, dict) and dep_claim.get("revoked") is True:
                logger.warning(f"Rejecting authentication for revoked dependent: {payload.get('sub')}")
                return None
            if hasattr(self, "request") and self.request and hasattr(self.request, "session"):
                from .context import store_dependent_context, DependentAttestationError
                try:
                    store_dependent_context(self.request.session, payload)
                except DependentAttestationError as exc:
                    logger.warning(f"Rejecting dependent login: {exc}")
                    return None
        elif id_token and hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            from .context import store_dependent_context, DependentAttestationError
            try:
                store_dependent_context(self.request.session, id_token)
            except DependentAttestationError as exc:
                logger.warning(f"Rejecting dependent login: {exc}")
                return None
            except Exception:
                pass
        user = super().get_or_create_user(access_token, id_token, payload)
        if user and not getattr(user, "is_anonymous", False):
            self._sync_account_tier(user, payload if isinstance(payload, dict) else {})
        return user

    def _sync_account_tier(self, user, claims=None):
        """Mirror canonical Tier 1 / sovereign claims into the Django session.

        ``did:web:`` subjects are managed (custodial) accounts without a local
        enclave; ``did:key:`` subjects are sovereign. Provisioning their Nostr
        keypair here means the feed can recognise their notes immediately.
        """
        if not user or getattr(user, "is_anonymous", False):
            return
        session = getattr(getattr(self, "request", None), "session", None)
        if session is None:
            return
        claims = claims if isinstance(claims, dict) else {}
        subject = str(claims.get("sub") or getattr(user, "username", "") or "")
        is_web = subject.startswith("did:web:")
        is_key = subject.startswith("did:key:")
        tier = claims.get("account_tier") or ("managed_free" if is_web else "sovereign")
        if is_key and (not tier or tier in {"managed_free", "none"}):
            tier = "sovereign"
        session["account_tier"] = tier
        session["did_method"] = claims.get("did_method") or ("web" if is_web else "key")
        if subject:
            session["user_did"] = subject
        custodial_did = claims.get("custodial_did") or (subject if is_web else "")
        if custodial_did:
            session["custodial_did"] = custodial_did

        raw_deriv = claims.get("derivation_level")
        deriv_level = None
        if raw_deriv is not None and not isinstance(raw_deriv, bool):
            try:
                parsed = int(raw_deriv)
                if parsed >= 0:
                    deriv_level = parsed
            except (TypeError, ValueError):
                deriv_level = None
        if deriv_level is None and is_key:
            deriv_level = 1
        session["derivation_level"] = deriv_level
        if deriv_level is not None and (deriv_level == 0 or not session.get("active_persona_level")):
            session["active_persona_level"] = deriv_level
        if "is_root_anchor" in claims:
            session["is_root_anchor"] = bool(claims.get("is_root_anchor"))

        claim_nostr_pk = str(
            claims.get("nostr_pubkey_hex") or claims.get("nostr_pubkey") or ""
        ).strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", claim_nostr_pk):
            session["nostr_pubkey_hex"] = claim_nostr_pk

        if hasattr(session, "modified"):
            session.modified = True

        custodial_pubkey = ""
        if is_web or str(tier).lower() in {"managed_free", "managed_premium", "l1", "custodial", "tier1"}:
            try:
                from .custodial_keys import get_or_create_custodial_keypair

                _secret, custodial_pubkey, _created = get_or_create_custodial_keypair(user)
            except Exception as e:
                logger.debug(f"Managed Nostr key provisioning failed: {e}")

        sync_pk = claim_nostr_pk if re.fullmatch(r"[0-9a-f]{64}", claim_nostr_pk) else custodial_pubkey
        if sync_pk:
            try:
                from .noti_client import sync_user_noti_identity

                sync_user_noti_identity(
                    did=subject or getattr(user, "username", ""),
                    nostr_pubkey_hex=sync_pk,
                    request=getattr(self, "request", None),
                    derivation_level=deriv_level,
                    is_root_anchor=bool(claims.get("is_root_anchor", False)) if "is_root_anchor" in claims else None,
                    async_send=True,
                )
            except Exception as exc:
                logger.debug("iyou_noti identity sync skipped in _sync_account_tier: %s", exc)

    def create_user(self, claims):
        sub = claims.get("sub")
        user = UserModel.objects.create_user(username=sub, email=None)
        user.set_unusable_password()
        user.save()
        logger.info(f"Created new sovereign user via OIDC: {sub}")
        if hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            self.request.session["_wun_fresh_user_created"] = True
            if hasattr(self.request.session, "modified"):
                self.request.session.modified = True
            if claims and isinstance(claims, dict) and "public_emails" in claims:
                self.request.session["verified_public_emails"] = claims.get("public_emails", [])
            if claims and "dep" in claims:
                from .context import store_dependent_context
                try:
                    store_dependent_context(self.request.session, claims)
                except Exception as e:
                    logger.debug(f"Failed to store dependent context in create_user: {e}")
        try:
            self._consolidate_graduated_account(user, claims)
        except Exception as e:
            logger.exception(f"Graduation consolidation failed in create_user: {e}")
        try:
            self._sync_user_deck(user, claims)
        except Exception as e:
            logger.debug(f"Failed to sync user deck in create_user: {e}")
        self._sync_account_tier(user, claims)
        return self._evaluate_admin_elevation(user, claims)

    def update_user(self, user, claims):
        if hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            if claims and isinstance(claims, dict) and "public_emails" in claims:
                self.request.session["verified_public_emails"] = claims.get("public_emails", [])
            if claims and "dep" in claims:
                from .context import store_dependent_context
                try:
                    store_dependent_context(self.request.session, claims)
                except Exception as e:
                    logger.debug(f"Failed to store dependent context in update_user: {e}")
        try:
            self._consolidate_graduated_account(user, claims)
        except Exception as e:
            logger.exception(f"Graduation consolidation failed in update_user: {e}")
        try:
            self._sync_user_deck(user, claims)
        except Exception as e:
            logger.debug(f"Failed to sync user deck in update_user: {e}")
        self._sync_account_tier(user, claims)
        return self._evaluate_admin_elevation(user, claims)

    @staticmethod
    def _graduation_nostr_pubkey(sub, claims):
        """Secp256k1 pubkey derivable from a graduation claim, else "".

        A ``did:key:z6Mk...`` encodes an Ed25519 key; it must NEVER be mistaken
        for a Nostr secp256k1 x-only pubkey. The enclave will populate the real
        key via ``profile_sync`` later.
        """
        candidate = str(
            (claims or {}).get("nostr_pubkey_hex") or (claims or {}).get("nostr_pubkey") or ""
        ).strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", candidate):
            return candidate
        subject = str(sub or "").strip()
        if re.fullmatch(r"[0-9a-fA-F]{64}", subject):
            return subject.lower()
        if subject.startswith("did:iyou:0x"):
            hex_part = subject.split("did:iyou:0x", 1)[1].strip()
            if re.fullmatch(r"[0-9a-fA-F]{64}", hex_part):
                return hex_part.lower()
        return ""

    @staticmethod
    def _is_placeholder_deck(deck):
        """True when a deck is just an auto-created empty shell for a new DID."""
        if deck is None:
            return False
        populated = any(
            (
                deck.display_name,
                deck.headline,
                deck.avatar_url,
                deck.banner_url,
                deck.nostr_pubkey,
                deck.custodial_private_key_enc,
                deck.custodial_pubkey_hex,
                deck.custodial_contacts,
                deck.lud16,
            )
        )
        if populated:
            return False
        from .models import UserLinkItem

        return not UserLinkItem.objects.filter(user=deck.user).exists()

    def _consolidate_graduated_account(self, user, claims=None):
        """Atomically move a Tier 1 did:web identity onto its sovereign did:key.

        WUN is a relying party: iyou_idp owns the graduation decision and emits
        ``graduated_from_did``. We only consolidate when that claim is present
        and internally consistent.
        """
        claims = claims if isinstance(claims, dict) else {}
        graduated_from = str(claims.get("graduated_from_did") or "").strip()
        sub = str(claims.get("sub") or getattr(user, "username", "") or "").strip()
        if not (
            graduated_from.startswith("did:web:")
            and sub.startswith("did:key:")
            and graduated_from != sub
        ):
            return

        from .models import Bookmark, UserLinkDeck, UserLinkItem

        legacy_user = UserModel.objects.filter(username=graduated_from).first()
        if legacy_user is not None and not legacy_user.is_active:
            # Already consolidated on an earlier login.
            return

        deck_query = Q(did=graduated_from)
        if legacy_user is not None:
            deck_query = deck_query | Q(user=legacy_user)
        legacy_deck = UserLinkDeck.objects.filter(deck_query).first()

        pending_contacts = []
        pending_bookmarks = []
        with transaction.atomic():
            if legacy_deck is not None:
                pending_contacts = list(legacy_deck.custodial_contacts or [])
                new_deck = UserLinkDeck.objects.filter(user=user).exclude(pk=legacy_deck.pk).first()
                if new_deck is not None:
                    if self._is_placeholder_deck(new_deck):
                        new_deck.delete()
                    else:
                        logger.warning(
                            "Graduation: new %s already owns a populated deck; "
                            "keeping it and skipping deck reassignment",
                            sub,
                        )
                        legacy_deck = None
                if legacy_deck is not None:
                    legacy_deck.user = user
                    legacy_deck.did = sub
                    legacy_deck.custodial_private_key_enc = None
                    legacy_deck.custodial_pubkey_hex = ""
                    legacy_deck.nostr_pubkey = self._graduation_nostr_pubkey(sub, claims)
                    legacy_deck.save()

            if legacy_user is not None and legacy_user.pk != user.pk:
                UserLinkItem.objects.filter(user=legacy_user).update(user=user)
                existing_ids = set(
                    Bookmark.objects.filter(user=user).values_list("event_id", flat=True)
                )
                for bookmark in Bookmark.objects.filter(user=legacy_user):
                    if bookmark.event_id in existing_ids:
                        bookmark.delete()
                    else:
                        bookmark.user = user
                        bookmark.save(update_fields=["user"])
                        existing_ids.add(bookmark.event_id)
                legacy_user.is_active = False
                legacy_user.set_unusable_password()
                legacy_user.save(update_fields=["is_active", "password"])

            pending_bookmarks = list(
                Bookmark.objects.filter(user=user).values_list("event_id", flat=True)
            )

        session = getattr(getattr(self, "request", None), "session", None)
        if session is not None and (pending_contacts or pending_bookmarks):
            session["pending_sovereign_graph_migration"] = {
                "contacts": pending_contacts,
                "bookmarks": pending_bookmarks,
            }
            if hasattr(session, "modified"):
                session.modified = True

    def _sync_user_deck(self, user, claims=None):
        if not user or user.is_anonymous:
            return
        from .models import UserLinkDeck
        deck = UserLinkDeck.objects.filter(user=user).first()
        if not deck:
            handle = ""
            if claims and isinstance(claims, dict):
                handle = claims.get("preferred_username") or claims.get("handle") or claims.get("name") or ""
            handle = str(handle or user.username or "user")[:32].lstrip("@").lower()
            try:
                from .views import claim_handle
                deck = claim_handle(user, handle)
            except Exception:
                deck, _ = UserLinkDeck.objects.get_or_create(user=user, defaults={"handle": handle[:32]})

        nostr_pk = ""
        if claims and isinstance(claims, dict):
            nostr_pk = claims.get("nostr_pubkey_hex") or claims.get("nostr_pubkey") or ""
        if not nostr_pk and hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            nostr_pk = self.request.session.get("nostr_pubkey_hex") or ""

        nostr_pk = str(nostr_pk or "").strip().lower()
        if deck and nostr_pk and re.fullmatch(r"[0-9a-f]{64}", nostr_pk):
            if deck.nostr_pubkey != nostr_pk:
                deck.nostr_pubkey = nostr_pk
                deck.save(update_fields=["nostr_pubkey", "updated_at"])

        if deck and claims and isinstance(claims, dict):
            update_fields = []
            display_name = claims.get("display_name") or claims.get("name")
            if display_name and not deck.display_name:
                deck.display_name = str(display_name)[:80]
                update_fields.append("display_name")
            avatar_url = claims.get("avatar_url") or claims.get("picture")
            if avatar_url and not deck.avatar_url:
                deck.avatar_url = str(avatar_url)
                update_fields.append("avatar_url")
            if update_fields:
                update_fields.append("updated_at")
                deck.save(update_fields=update_fields)

        claim_level = None
        claim_root_anchor = None
        if claims and isinstance(claims, dict):
            raw_claim_level = claims.get("derivation_level")
            if raw_claim_level is not None and not isinstance(raw_claim_level, bool):
                try:
                    claim_level = int(raw_claim_level)
                except (TypeError, ValueError):
                    claim_level = None
            if "is_root_anchor" in claims:
                claim_root_anchor = bool(claims.get("is_root_anchor"))
            req = getattr(self, "request", None)
            req_session = getattr(req, "session", None)
            if req_session is not None:
                if claim_level is not None:
                    req_session["derivation_level"] = claim_level
                    if claim_level == 0 or not req_session.get("active_persona_level"):
                        req_session["active_persona_level"] = claim_level
                if claim_root_anchor is not None:
                    req_session["is_root_anchor"] = claim_root_anchor

        # RFC-007 §4.1: Fail-open iyou_link directory hydration on login.
        try:
            from .identity import hydrate_deck_from_link

            sub = ""
            if claims and isinstance(claims, dict):
                sub = str(claims.get("sub") or "").strip()
            did = sub or str(getattr(user, "username", "") or "").strip()
            if did:
                hydrate_deck_from_link(
                    did,
                    deck=deck,
                    request=getattr(self, "request", None),
                )
        except Exception as exc:
            logger.debug("iyou_link login hydration skipped: %s", exc)

        # Phase 4B-2: Bootstrap Path A Nostr pubkey indexing in iyou_noti
        # strictly for explicit 64-hex Secp256k1 keys on L1+ personas.
        if deck and deck.nostr_pubkey:
            try:
                from .noti_client import sync_user_noti_identity

                sync_user_noti_identity(
                    did=str(getattr(user, "username", "") or "").strip(),
                    nostr_pubkey_hex=deck.nostr_pubkey,
                    request=getattr(self, "request", None),
                    derivation_level=claim_level,
                    is_root_anchor=claim_root_anchor,
                    async_send=True,
                )
            except Exception as exc:
                logger.debug("iyou_noti identity sync skipped in _sync_user_deck: %s", exc)

    def get_username(self, claims):
        return claims.get("sub")

    def _evaluate_admin_elevation(self, user, claims=None):
        if not user or user.is_anonymous:
            return user
        if user.username == getattr(settings, "ADMIN_DID", None):
            user.is_staff = True
            user.is_superuser = True
            user.save()
        return user
