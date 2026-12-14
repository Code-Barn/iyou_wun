"""
auth_pkce.py — PKCE (S256), Silent SSO, Federated Logout, and SEC-004 Offline
Enclave Fallback views & middleware for iyou_wun.

Synced from canonical ``docs/ecosystem_shared/auth_pkce.py`` while preserving
iyou_wun-specific OIDC hooks (``MyOIDCAuthenticationBackend``, dependent context
storage/cleanup, ``did:key:`` sovereign tier floor, ``/?map=open`` landing, and
fresh-signup ``iyou_link`` onboarding pit-stop).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import time
from base64 import urlsafe_b64encode
from typing import Any
from urllib.parse import quote, urlencode

import requests
from django.conf import settings
from django.contrib import auth
from django.contrib.auth import get_user_model, logout
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from mozilla_django_oidc.utils import absolutify, import_from_settings
from mozilla_django_oidc.views import (
    OIDCAuthenticationCallbackView,
    OIDCAuthenticationRequestView,
    OIDCLogoutView,
    add_state_and_verifier_and_nonce_to_session,
    generate_code_challenge,
)

from apps.core.auth import MyOIDCAuthenticationBackend

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except ImportError:  # pragma: no cover
    Ed25519PublicKey = None  # type: ignore[assignment,misc]
    InvalidSignature = Exception  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Session key constants
# ---------------------------------------------------------------------------

SESSION_KEY_CODE_VERIFIER = "pkce_code_verifier"
SESSION_KEY_REDIRECT_URI = "pkce_redirect_uri"
SESSION_KEY_OIDC_LOGIN_NEXT = "oidc_login_next"

PKCE_VERIFIER_SESSION_KEY = "_pkce_cv"
PKCE_TIMESTAMP_SESSION_KEY = "_pkce_cv_ts"
PKCE_DEFAULT_MAX_AGE_SECONDS = 300

# Loop-safe silent SSO state (canonical SSOT: docs/ecosystem_shared/auth_pkce.py).
SESSION_KEY_SSO_SILENT_ATTEMPTED = "sso_silent_attempted"
SESSION_KEY_SSO_SILENT_INFLIGHT = "sso_silent_inflight"
SSO_HINT_COOKIE = "iyou_sso_hint"
SILENT_SSO_ERRORS = {
    "login_required",
    "interaction_required",
    "consent_required",
    "account_selection_required",
}

# ---------------------------------------------------------------------------
# Deterministic Public-Key & DID / JID Normalization Helpers
# ---------------------------------------------------------------------------

_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_INDEX = {char: idx for idx, char in enumerate(_BASE58_ALPHABET)}

_BECH32_ALPHABET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_INDEX = {char: idx for idx, char in enumerate(_BECH32_ALPHABET)}
_BECH32_GENERATORS = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_DID_KEY_PREFIX = "did:key:"
_DID_WEB_PREFIX = "did:web:"
_BECH32_HRS = {"npub"}


class InvalidIdentifierError(ValueError):
    """Raised when an identifier cannot be canonicalized to a 64-hex key."""


def _decode_base58btc(value: str) -> bytes:
    if not value:
        raise InvalidIdentifierError("empty base58 payload")
    number = 0
    for char in value:
        if char not in _BASE58_INDEX:
            raise InvalidIdentifierError(f"invalid base58 character: {char!r}")
        number = number * 58 + _BASE58_INDEX[char]
    pad = len(value) - len(value.lstrip("1"))
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return b"\x00" * pad + body


def _decode_ed25519_signature(sig_str: str) -> bytes:
    """Decode a 64-byte Ed25519 signature from hex or base58 (with or without 'z')."""
    trimmed = str(sig_str).strip()
    if len(trimmed) == 128:
        try:
            raw = bytes.fromhex(trimmed)
            if len(raw) == 64:
                return raw
        except Exception:
            pass
    if trimmed.startswith("z"):
        try:
            raw = _decode_base58btc(trimmed[1:])
            if len(raw) == 64:
                return raw
        except Exception:
            pass
    try:
        raw = _decode_base58btc(trimmed)
        if len(raw) == 64:
            return raw
    except Exception:
        pass
    try:
        raw = bytes.fromhex(trimmed)
        if len(raw) == 64:
            return raw
    except Exception:
        pass
    raise ValueError("Signature must be a 64-byte hex or base58 string")


def _bech32_polymod(values: list[int]) -> int:
    chk = 1
    for value in values:
        top = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ value
        for i, gen in enumerate(_BECH32_GENERATORS):
            if (top >> i) & 1:
                chk ^= gen
    return chk


def _bech32_hrp_expand(hrp: str) -> list[int]:
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def _decode_bech32(address: str) -> bytes:
    sep = address.rfind("1")
    if sep < 1 or sep + 7 > len(address):
        raise InvalidIdentifierError("malformed bech32 address")
    hrp, data_part = address[:sep], address[sep + 1 :]
    if hrp not in _BECH32_HRS:
        raise InvalidIdentifierError(f"unsupported bech32 HRP: {hrp!r}")
    if any(c not in _BECH32_INDEX for c in data_part):
        raise InvalidIdentifierError(f"invalid bech32 character in {hrp}1...")
    values = [_BECH32_INDEX[c] for c in data_part]
    if _bech32_polymod(_bech32_hrp_expand(hrp) + values) != 1:
        raise InvalidIdentifierError(f"bech32 checksum mismatch for {hrp}1...")
    payload = values[:-6]
    acc, bits, out = 0, 0, bytearray()
    for word in payload:
        acc = (acc << 5) | word
        bits += 5
        if bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
    if bits >= 5 and (acc & ((1 << bits) - 1)):
        raise InvalidIdentifierError("non-zero bech32 padding bits")
    return bytes(out)


def _strip_multicodec_varint(payload: bytes) -> bytes:
    """Decode the leading multicodec varint and return the remaining key bytes."""
    if not payload:
        raise InvalidIdentifierError("empty multicodec payload")
    value, shift, consumed = 0, 0, 0
    for byte in payload:
        value |= (byte & 0x7F) << shift
        consumed += 1
        if not byte & 0x80:
            break
        shift += 7
        if shift > 35:
            raise InvalidIdentifierError("multicodec varint too long")
    return payload[consumed:]


def decode_public_key(identifier: str, *, require_64_hex: bool = True) -> str:
    """Decode any supported identifier into a lowercase 64-hex string."""
    if not isinstance(identifier, str) or not identifier.strip():
        raise InvalidIdentifierError("identifier must be a non-empty string")

    ident = identifier.strip()
    if _HEX64_RE.match(ident):
        return ident

    if ident.startswith(_DID_WEB_PREFIX):
        body = ident[len(_DID_WEB_PREFIX) :].strip()
        if not body:
            raise InvalidIdentifierError("did:web identifier is missing method-specific id")
        raw = hashlib.sha256(ident.encode("utf-8")).digest()
        return raw.hex().lower()

    if ident.startswith(_DID_KEY_PREFIX):
        body = ident[len(_DID_KEY_PREFIX) :]
        if not body.startswith("z"):
            raise InvalidIdentifierError("did:key must use multibase base58btc ('z')")
        raw = _strip_multicodec_varint(_decode_base58btc(body[1:]))
    elif ident.startswith("npub1"):
        raw = _decode_bech32(ident)
    else:
        raise InvalidIdentifierError(
            "identifier must be 64-hex, did:key:z..., did:web:..., or npub1... (got a malformed value)"
        )

    if len(raw) == 32:
        key_bytes = raw
    elif len(raw) == 33 and raw[0] in (2, 3):
        key_bytes = raw[1:]
    else:
        raise InvalidIdentifierError(
            f"decoded public key has {len(raw)} bytes; expected 32 (64-hex). "
            "Unsupported curve or malformed payload."
        )

    pubkey_hex = key_bytes.hex().lower()
    if require_64_hex and not _HEX64_RE.match(pubkey_hex):
        raise InvalidIdentifierError("decoded public key is not 64 lowercase hex chars")
    return pubkey_hex


def normalize_jid_localpart(identifier: str) -> str:
    """Return the nodeprep-safe 64-hex localpart for any supported identifier."""
    localpart = identifier.split("@", 1)[0].strip()
    if not localpart:
        raise InvalidIdentifierError("empty JID localpart")
    return decode_public_key(localpart)


def derive_canonical_jid(identifier: str, domain: str | None = None) -> str:
    """Return ``{pubkey_hex}@{domain}`` for any supported identifier."""
    if domain is None:
        domain = getattr(settings, "IYOU_JID_DOMAIN", "iyou.me")
    if not domain or "@" in domain:
        raise InvalidIdentifierError(f"invalid JID domain: {domain!r}")
    localpart = normalize_jid_localpart(identifier)
    return f"{localpart}@{domain}"


# ---------------------------------------------------------------------------
# Fail-Open iyou_link Session Profile Hydration (RFC-007 §4.1)
# ---------------------------------------------------------------------------

def _normalize_nostr_pubkey_hex(value: Any) -> str:
    """Return a validated 64-char lowercase Secp256k1 x-only hex string, or ''."""
    if not isinstance(value, str):
        return ""
    candidate = value.strip().lower()
    return candidate if _HEX64_RE.match(candidate) else ""


def _parse_derivation_level(value: Any, *, default: int | None = None) -> int | None:
    """Parse an integer derivation level, rejecting booleans and non-positive values."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        return default
    return parsed if parsed >= 1 else default


def _hydrate_session_profile_from_link(request: Any, user_did: str) -> bool:
    """Fail-open HTTP hydration of profile metadata from iyou_link ``by-did``."""
    if not user_did or not isinstance(user_did, str):
        return False
    clean_did = user_did.strip()
    if not clean_did:
        return False
    if request is None or not hasattr(request, "session"):
        return False
    if not getattr(settings, "IYOU_LINK_BY_DID_ENABLED", True):
        return False

    base_url = getattr(
        settings,
        "IYOU_LINK_BASE_URL",
        os.getenv("IYOU_LINK_BASE_URL", "https://link.iyou.me"),
    )
    if not base_url:
        return False
    url = f"{str(base_url).rstrip('/')}/api/deck/by-did/{quote(clean_did, safe=':')}/"

    try:
        response = requests.get(
            url,
            headers={"Accept": "application/json"},
            timeout=1.5,
        )
        if getattr(response, "status_code", None) != 200:
            return False
        data = response.json()
        if not isinstance(data, dict):
            return False
    except Exception as exc:
        logger.debug("iyou_link by-did hydration skipped for %s: %s", clean_did, exc)
        return False

    session = request.session

    raw_handle = data.get("handle")
    if isinstance(raw_handle, str) and raw_handle.strip():
        session["user_handle"] = raw_handle.strip().lstrip("@").lower()

    raw_nip05 = data.get("nip05")
    if isinstance(raw_nip05, str) and raw_nip05.strip():
        session["user_nip05"] = raw_nip05.strip()

    raw_display_name = data.get("display_name")
    if isinstance(raw_display_name, str) and raw_display_name.strip():
        session["user_display_name"] = raw_display_name.strip()

    raw_avatar_url = data.get("avatar_url")
    if isinstance(raw_avatar_url, str) and raw_avatar_url.strip():
        session["user_avatar_url"] = raw_avatar_url.strip()

    if not session.get("active_persona_level"):
        persona_level = _parse_derivation_level(data.get("persona_level"))
        if persona_level is not None:
            session["active_persona_level"] = persona_level

    if not session.get("nostr_pubkey_hex"):
        pubkey_hex = _normalize_nostr_pubkey_hex(data.get("nostr_pubkey_hex"))
        if pubkey_hex:
            session["nostr_pubkey_hex"] = pubkey_hex

    session["identity_hydrated_at"] = int(time.time())
    session.modified = True
    return True


def _generate_code_verifier(length: int = 64) -> str:
    if not (43 <= length <= 128):
        raise ValueError(f"code_verifier length must be between 43 and 128, got {length}")
    return secrets.token_urlsafe(length)


def _compute_code_challenge(verifier: str) -> str:
    hash_bytes = hashlib.sha256(verifier.encode("utf-8")).digest()
    challenge = urlsafe_b64encode(hash_bytes).decode("utf-8")
    return challenge.rstrip("=")


generate_pkce_verifier = _generate_code_verifier
compute_s256_challenge = _compute_code_challenge


# ---------------------------------------------------------------------------
# Authorization Request — RP → iyou_idp
# ---------------------------------------------------------------------------

class PKCEOIDCAuthenticationRequestView(OIDCAuthenticationRequestView):
    def get_extra_params(self, request):
        """Attach ``prompt=none`` only to a one-shot silent SSO attempt.

        Interactive clicks on the Layer 1 ``Authenticate`` link never carry
        ``prompt=none`` because the inflight flag is only latched by
        ``SilentSSOMiddleware``.
        """
        params = dict(super().get_extra_params(request) or {})
        if request.session.pop(SESSION_KEY_SSO_SILENT_INFLIGHT, False):
            params["prompt"] = "none"
        return params

    def get(self, request):
        state = import_from_settings("OIDC_STATE_SIZE", 32)
        state = secrets.token_urlsafe(state) if isinstance(state, int) else state
        redirect_field_name = self.get_settings("OIDC_REDIRECT_FIELD_NAME", "next")
        reverse_url = self.get_settings(
            "OIDC_AUTHENTICATION_CALLBACK_URL", "oidc_authentication_callback"
        )

        params = {
            "response_type": "code",
            "scope": self.get_settings("OIDC_RP_SCOPES", "openid email"),
            "client_id": self.OIDC_RP_CLIENT_ID,
            "redirect_uri": absolutify(request, reverse(reverse_url)),
            "state": state,
        }

        params.update(self.get_extra_params(request))

        if self.get_settings("OIDC_USE_NONCE", True):
            nonce_size = self.get_settings("OIDC_NONCE_SIZE", 32)
            nonce = secrets.token_urlsafe(nonce_size) if isinstance(nonce_size, int) else nonce_size
            params.update({"nonce": nonce})

        code_verifier = secrets.token_urlsafe(64)
        code_challenge = generate_code_challenge(code_verifier, "S256")

        params.update({
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        })

        request.session[SESSION_KEY_CODE_VERIFIER] = code_verifier
        request.session[PKCE_VERIFIER_SESSION_KEY] = code_verifier
        request.session[PKCE_TIMESTAMP_SESSION_KEY] = time.time()
        request.session[SESSION_KEY_REDIRECT_URI] = params["redirect_uri"]

        add_state_and_verifier_and_nonce_to_session(request, state, params, code_verifier)

        request.session[SESSION_KEY_OIDC_LOGIN_NEXT] = self.get_next_url(request, redirect_field_name)
        request.session.save()

        redirect_url = "{url}?{query}".format(
            url=self.OIDC_OP_AUTH_ENDPOINT, query=urlencode(params)
        )
        return HttpResponseRedirect(redirect_url)

    def get_next_url(self, request, redirect_field_name):
        from mozilla_django_oidc.views import get_next_url
        return get_next_url(request, redirect_field_name)


# ---------------------------------------------------------------------------
# Authorization Callback — iyou_idp → RP
# ---------------------------------------------------------------------------

class PKCEOIDCAuthenticationCallbackView(OIDCAuthenticationCallbackView):
    def get_backend_kwargs(self, *args, **kwargs):
        base_kwargs = super().get_backend_kwargs(*args, **kwargs) if hasattr(super(), "get_backend_kwargs") else {}
        code_verifier = self.request.session.pop(
            SESSION_KEY_CODE_VERIFIER,
            self.request.session.pop(PKCE_VERIFIER_SESSION_KEY, None),
        )
        self.request.session.pop(PKCE_TIMESTAMP_SESSION_KEY, None)
        base_kwargs["pkce_code_verifier"] = code_verifier
        base_kwargs["code_verifier"] = code_verifier
        return base_kwargs

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        code_verifier = None
        if hasattr(request, "session"):
            code_verifier = (
                request.session.get(SESSION_KEY_CODE_VERIFIER)
                or request.session.get(PKCE_VERIFIER_SESSION_KEY)
            )
        state = request.GET.get("state")
        if (
            code_verifier
            and state
            and hasattr(request, "session")
            and "oidc_states" in request.session
            and isinstance(request.session["oidc_states"].get(state), dict)
        ):
            request.session["oidc_states"][state]["code_verifier"] = code_verifier
            request.session.modified = True

        try:
            return super().get(request, *args, **kwargs)
        finally:
            if hasattr(request, "session"):
                request.session.pop(SESSION_KEY_CODE_VERIFIER, None)
                request.session.pop(PKCE_VERIFIER_SESSION_KEY, None)
                request.session.pop(PKCE_TIMESTAMP_SESSION_KEY, None)

    @property
    def success_url(self):
        next_url = self.request.session.get("oidc_login_next")
        if next_url and next_url not in ("/", ""):
            return next_url
        return getattr(settings, "LOGIN_REDIRECT_URL", "/?map=open")

    def login_success(self):
        # Clear silent-SSO latches so a later logout/re-login starts clean.
        if hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            self.request.session.pop(SESSION_KEY_SSO_SILENT_ATTEMPTED, None)
            self.request.session.pop(SESSION_KEY_SSO_SILENT_INFLIGHT, None)
        if hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            raw_id_token = self.request.session.get("oidc_id_token")
            claims = {}
            if raw_id_token:
                from apps.core.context import decode_jwt_unverified
                try:
                    claims = decode_jwt_unverified(raw_id_token) if isinstance(raw_id_token, str) else raw_id_token
                except Exception as exc:
                    logger.debug(f"Could not parse claims from oidc_id_token: {exc}")
                if not isinstance(claims, dict):
                    claims = {}
                if "dependent_context" not in self.request.session and "dep" in claims:
                    from apps.core.context import store_dependent_context
                    try:
                        store_dependent_context(self.request.session, claims)
                    except Exception as exc:
                        logger.debug(f"Could not parse dependent context from oidc_id_token: {exc}")
                if "verified_public_emails" not in self.request.session and "public_emails" in claims:
                    self.request.session["verified_public_emails"] = claims.get("public_emails", [])

            tier = claims.get("account_tier") if isinstance(claims, dict) else None
            subject = str(
                (claims.get("sub") if isinstance(claims, dict) else None)
                or self.request.session.get("custodial_did")
                or getattr(getattr(self.request, "user", None), "username", "")
                or ""
            )
            if subject.startswith("did:key:") and (not tier or tier in {"managed_free", "none"}):
                tier = "sovereign"
            if tier:
                self.request.session["account_tier"] = tier
                if hasattr(self.request.session, "modified"):
                    self.request.session.modified = True

            if isinstance(claims, dict):
                raw_level = claims.get("derivation_level")
                if raw_level is not None and not isinstance(raw_level, bool):
                    try:
                        parsed_level = int(raw_level)
                        self.request.session["derivation_level"] = parsed_level
                        if parsed_level == 0 or not self.request.session.get("active_persona_level"):
                            self.request.session["active_persona_level"] = parsed_level
                        if hasattr(self.request.session, "modified"):
                            self.request.session.modified = True
                    except (TypeError, ValueError):
                        pass
                if "is_root_anchor" in claims:
                    self.request.session["is_root_anchor"] = bool(claims.get("is_root_anchor"))
                    if hasattr(self.request.session, "modified"):
                        self.request.session.modified = True

        response = super().login_success()

        request = getattr(self, "request", None)
        session = getattr(request, "session", None)
        user = getattr(self, "user", None) or getattr(request, "user", None)
        if user is not None and not getattr(user, "is_anonymous", False):
            try:
                from apps.core.models import UserLinkDeck
                from apps.core.noti_client import sync_user_noti_identity

                deck = UserLinkDeck.objects.filter(user=user).first()
                if deck and deck.nostr_pubkey:
                    sync_user_noti_identity(
                        did=user.username,
                        nostr_pubkey_hex=deck.nostr_pubkey,
                        request=request,
                        async_send=True,
                    )
            except Exception as exc:
                logger.debug("iyou_noti identity sync skipped in login_success: %s", exc)
        is_fresh_user = bool(session.pop("_wun_fresh_user_created", False)) if session is not None else False
        if (
            is_fresh_user
            and request is not None
            and session is not None
            and not session.get("iyou_onboarding_done")
            and getattr(settings, "IYOU_LINK_ONBOARDING_ENABLED", True)
        ):
            from apps.core.identity import has_custom_link_handle
            from apps.core.models import UserLinkDeck

            user = getattr(self, "user", None) or getattr(request, "user", None)
            deck = (
                UserLinkDeck.objects.filter(user=user).first()
                if user is not None and not getattr(user, "is_anonymous", False)
                else None
            )
            if not has_custom_link_handle(deck):
                session["iyou_onboarding_done"] = True
                if hasattr(session, "modified"):
                    session.modified = True
                next_url = self.success_url or "/"
                return_url = request.build_absolute_uri(next_url)
                iyou_link_base = getattr(settings, "IYOU_LINK_BASE_URL", "https://link.iyou.me").rstrip("/")
                return HttpResponseRedirect(
                    f"{iyou_link_base}/manager?{urlencode({'onboarding': '1', 'next': return_url})}"
                )

        return response

    def login_failure(self):
        """Recover cleanly from a silent ``prompt=none`` probe.

        iyou_idp answers ``login_required`` / ``interaction_required`` when no
        master session exists. For a silent attempt this is not an error: latch
        the session, return to the originally requested URL, and show no error
        banner. Interactive failures keep the library's normal behavior.
        """
        request = getattr(self, "request", None)
        if (
            request is not None
            and hasattr(request, "session")
            and request.GET.get("error") in SILENT_SSO_ERRORS
            and (
                request.session.pop(SESSION_KEY_SSO_SILENT_INFLIGHT, False)
                or request.COOKIES.get(SSO_HINT_COOKIE) == "1"
            )
        ):
            request.session[SESSION_KEY_SSO_SILENT_ATTEMPTED] = True
            next_url = request.session.pop(SESSION_KEY_OIDC_LOGIN_NEXT, None)
            return HttpResponseRedirect(
                next_url or getattr(settings, "LOGIN_REDIRECT_URL", "/")
            )
        return super().login_failure()


# ---------------------------------------------------------------------------
# Logout View — Dual GET & POST support to prevent HTTP 405
# ---------------------------------------------------------------------------

class PKCEOIDCLogoutView(OIDCLogoutView):
    """Seamless GET/POST logout with federated IdP session termination.

    Flushes WUN's local session + dependent context, then chains to the master
    IdP's ``/auth/logout/?next=...`` so a still-authenticated IdP cannot
    silently restore the user on another satellite. The silent-SSO hint cookie
    is removed in the same response.
    """
    def get(self, request, *args, **kwargs):
        return self.post(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        from apps.core.context import clear_dependent_context
        clear_dependent_context(request.session)
        logout(request)
        idp_base = getattr(settings, "IDP_BASE_PUBLIC_URL", "https://iyou.me").rstrip("/")
        next_url = getattr(settings, "IDP_LOGOUT_RETURN_URL", "/")
        response = redirect(f"{idp_base}/auth/logout/?{urlencode({'next': next_url})}")
        response.delete_cookie(
            SSO_HINT_COOKIE,
            domain=None if getattr(settings, "DEBUG", False) else ".iyou.me",
        )
        return response


# ---------------------------------------------------------------------------
# Offline Enclave Fallback View (SEC-004)
# ---------------------------------------------------------------------------

@method_decorator(csrf_exempt, name="dispatch")
class PKCEOIDCOfflineFallbackView(View):
    """Canonical zero-extra-dependency SEC-004 offline enclave fallback endpoint.

    Implements server-side verification for the ``OFFLINE_CHALLENGE_VERIFY`` /
    ``OFFLINE_CHALLENGE_RESPONSE`` contract (``AUTH_FLOW_SPECIFICATION.md`` §18).
    When iyou_idp (https://iyou.me) is unreachable, establishes an ephemeral
    Tier 2/3 sovereign session (<= 300s TTL) by directly verifying an Ed25519 W3C
    Verifiable Presentation (VP) assertion signed by the user's local iyou_home
    desktop enclave bridge (``wss://home.iyou.me:9001`` / ``127.0.0.1:9001``).

    Gated behind settings.OFFLINE_AUTH_FALLBACK_ENABLED (default True).
    Fails closed on:
    - Non-POST requests
    - did:web or non-z6Mk DID methods
    - Audience mismatch (against settings.OIDC_RP_CLIENT_ID)
    - Expired assertions or validity windows > 300s
    - Replayed nonce challenges (via cache.add atomicity)
    - Tampered canonical JSON payload or invalid Ed25519 signatures
    - Dependent claims (dep.* minor/guardian claims strictly prohibited offline)
    """

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not getattr(settings, "OFFLINE_AUTH_FALLBACK_ENABLED", True):
            return JsonResponse(
                {"error": "offline_fallback_disabled", "message": "Offline fallback authentication is disabled."},
                status=403,
            )

        try:
            raw_body = request.body.decode("utf-8") if isinstance(request.body, bytes) else (request.body or "")
            body = json.loads(raw_body)
        except Exception:
            return JsonResponse(
                {"error": "invalid_request", "message": "Request body must be valid JSON."},
                status=400,
            )

        if not isinstance(body, dict):
            return JsonResponse(
                {"error": "invalid_request", "message": "JSON body must be an object."},
                status=400,
            )

        vp = body.get("vp") or body.get("verifiablePresentation")
        challenge = body.get("challenge")

        if not vp or not isinstance(vp, dict) or not challenge or not isinstance(challenge, str):
            return JsonResponse(
                {
                    "error": "invalid_request",
                    "message": "Missing 'vp'/'verifiablePresentation' object or 'challenge' string.",
                },
                status=400,
            )

        # 1. Reject dependent claims immediately (fail-closed on minor/guardian claims)
        if self._has_dependent_claims(vp):
            return JsonResponse(
                {
                    "error": "dependent_claims_offline_prohibited",
                    "message": "Offline enclave assertions cannot carry or delegate dependent claims (dep.*).",
                },
                status=403,
            )

        # 2. Verify holder starts with 'did:key:z6Mk' (reject did:web: or other DID methods)
        holder = vp.get("holder")
        if not isinstance(holder, str) or not holder.startswith("did:key:z6Mk"):
            return JsonResponse(
                {
                    "error": "invalid_grant",
                    "message": "Holder must start with 'did:key:z6Mk' (Ed25519 did:key).",
                },
                status=400,
            )

        # 3. Verify audience matches settings.OIDC_RP_CLIENT_ID
        expected_client_id = getattr(settings, "OIDC_RP_CLIENT_ID", None)
        vp_audience = vp.get("audience")
        if not expected_client_id or vp_audience != expected_client_id:
            return JsonResponse(
                {
                    "error": "invalid_grant",
                    "message": f"Audience mismatch: expected {expected_client_id!r}, got {vp_audience!r}.",
                },
                status=400,
            )

        # 4. Verify challenge matches VP challenge
        if vp.get("challenge") != challenge:
            return JsonResponse(
                {
                    "error": "invalid_grant",
                    "message": "Challenge nonce does not match assertion challenge.",
                },
                status=400,
            )

        # 5. Verify issued_at and expires_at: valid integers, 0 < (expires_at - issued_at) <= 300, time.time() < expires_at
        issued_at = vp.get("issued_at")
        expires_at = vp.get("expires_at")
        if (
            not isinstance(issued_at, int)
            or isinstance(issued_at, bool)
            or not isinstance(expires_at, int)
            or isinstance(expires_at, bool)
        ):
            return JsonResponse(
                {
                    "error": "invalid_grant",
                    "message": "issued_at and expires_at must be valid integers.",
                },
                status=400,
            )

        ttl = expires_at - issued_at
        if not (0 < ttl <= 300):
            return JsonResponse(
                {
                    "error": "invalid_grant",
                    "message": f"Assertion TTL ({ttl}s) invalid: must be > 0 and <= 300s.",
                },
                status=400,
            )

        now = time.time()
        if now >= expires_at:
            return JsonResponse(
                {
                    "error": "invalid_grant",
                    "message": "Assertion has expired.",
                },
                status=400,
            )

        # 6. Single-use nonce check via cache.add (failing closed on replay)
        cache_key = f"offline_nonce:{challenge}"
        if not cache.add(cache_key, "1", timeout=300):
            return JsonResponse(
                {
                    "error": "invalid_grant",
                    "message": "Challenge nonce has already been consumed (replay detected).",
                },
                status=400,
            )

        # 7. Decode Ed25519 public key from 0xed01 multicodec did:key
        multibase = holder[len("did:key:") :]
        if not multibase.startswith("z"):
            return JsonResponse(
                {"error": "invalid_grant", "message": "did:key multibase must start with 'z'."},
                status=400,
            )
        try:
            raw_multicodec = _decode_base58btc(multibase[1:])
        except Exception as exc:
            return JsonResponse(
                {"error": "invalid_grant", "message": f"Malformed Base58 in did:key: {exc}"},
                status=400,
            )

        if len(raw_multicodec) != 34 or raw_multicodec[0] != 0xED or raw_multicodec[1] != 0x01:
            return JsonResponse(
                {"error": "invalid_grant", "message": "Holder multicodec prefix is not Ed25519 (0xed01)."},
                status=400,
            )

        raw_pubkey = raw_multicodec[2:]
        if Ed25519PublicKey is None:  # pragma: no cover
            return JsonResponse(
                {"error": "server_error", "message": "cryptography package required for offline verification."},
                status=500,
            )

        try:
            pubkey = Ed25519PublicKey.from_public_bytes(raw_pubkey)
        except Exception as exc:
            return JsonResponse(
                {"error": "invalid_grant", "message": f"Invalid Ed25519 public key bytes: {exc}"},
                status=400,
            )

        # 8. Extract signature and verify against canonical JSON
        proof = vp.get("proof")
        if not isinstance(proof, dict):
            return JsonResponse(
                {"error": "invalid_grant", "message": "Missing or invalid proof block."},
                status=400,
            )

        sig_val = proof.get("proofValue") or proof.get("signatureValue")
        if not sig_val or not isinstance(sig_val, str):
            return JsonResponse(
                {"error": "invalid_grant", "message": "Missing proofValue in proof block."},
                status=400,
            )

        try:
            sig_bytes = _decode_ed25519_signature(sig_val)
        except Exception as exc:
            return JsonResponse(
                {"error": "invalid_grant", "message": f"Invalid signature encoding: {exc}"},
                status=400,
            )

        canonical_fields = [
            "@context",
            "type",
            "holder",
            "challenge",
            "audience",
            "issued_at",
            "expires_at",
            "verifiableCredential",
            "issuer",
        ]

        payload_candidates: list[bytes] = []
        if all(k in vp for k in canonical_fields):
            canon_dict = {k: vp[k] for k in canonical_fields}
            payload_candidates.append(json.dumps(canon_dict, separators=(",", ":")).encode("utf-8"))

        non_proof = {k: v for k, v in vp.items() if k != "proof"}
        payload_candidates.append(json.dumps(non_proof, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        payload_candidates.append(json.dumps(non_proof, separators=(",", ":")).encode("utf-8"))

        verified = False
        for candidate in payload_candidates:
            try:
                pubkey.verify(sig_bytes, candidate)
                verified = True
                break
            except Exception:
                continue

        if not verified:
            return JsonResponse(
                {"error": "invalid_grant", "message": "Ed25519 signature verification failed."},
                status=400,
            )

        # 9. Resolve / provision User anchored to holder
        user = self._resolve_or_create_user(holder)

        # 10. Log in using a configured authentication backend so Django
        #     session rehydration succeeds across subsequent requests.
        if not hasattr(user, "backend"):
            configured_backends = getattr(settings, "AUTHENTICATION_BACKENDS", None) or []
            user.backend = (
                configured_backends[0]
                if configured_backends
                else "apps.core.auth.MyOIDCAuthenticationBackend"
            )
        auth.login(request, user)

        # 11. Establish session state & strip dep.* / dependent_context keys
        if hasattr(request, "session"):
            request.session["auth_method"] = "did:offline_enclave"
            request.session["account_tier"] = "sovereign"
            request.session["user_did"] = holder
            request.session["custodial_did"] = holder
            request.session["did_method"] = "key"
            request.session["derivation_level"] = _parse_derivation_level(
                vp.get("derivation_level"), default=1
            )
            nostr_pk = _normalize_nostr_pubkey_hex(vp.get("nostr_pubkey_hex"))
            if nostr_pk:
                request.session["nostr_pubkey_hex"] = nostr_pk
            request.session["offline_session_expires_at"] = expires_at
            request.session["expires_at"] = expires_at
            request.session["is_sovereign"] = True
            request.session["offline_enclave_active"] = True

            # Explicitly strip and block any dep.* dependent-session keys
            for skey in list(request.session.keys()):
                if (
                    skey.startswith("dep.")
                    or skey.startswith("dep_")
                    or skey in {"dependent_claims", "dependent_context"}
                ):
                    request.session.pop(skey, None)

            _hydrate_session_profile_from_link(request, holder)

            if hasattr(request.session, "save"):
                request.session.save()
            request.session.modified = True

        return JsonResponse(
            {
                "status": "ok",
                "authenticated": True,
                "user": getattr(user, "username", str(user)),
                "auth_method": "did:offline_enclave",
                "account_tier": "sovereign",
                "offline_session_expires_at": expires_at,
            }
        )

    @classmethod
    def _has_dependent_claims(cls, payload: Any) -> bool:
        """Recursively detect any dep.*/dep_/dependent_claims keys or DependentTokenSlot markers."""
        if isinstance(payload, dict):
            for k, v in payload.items():
                key_str = str(k)
                if (
                    key_str.startswith("dep.")
                    or key_str.startswith("dep_")
                    or key_str in {"dependent_claims", "dependent_context"}
                ):
                    return True
                if key_str == "type":
                    types = v if isinstance(v, list) else [v]
                    if any(
                        isinstance(t, str) and "dependent" in t.lower()
                        for t in types
                    ):
                        return True
                if cls._has_dependent_claims(v):
                    return True
        elif isinstance(payload, list):
            for item in payload:
                if cls._has_dependent_claims(item):
                    return True
        return False

    @staticmethod
    def _resolve_or_create_user(holder: str) -> Any:
        UserModel = get_user_model()
        username = PKCEAuthenticationBackend._normalize_sub_to_username(holder)
        user = None
        if hasattr(UserModel, "objects"):
            user = UserModel.objects.filter(username=username).first()
            if not user:
                try:
                    user = UserModel.objects.create_user(username=username)
                except Exception:
                    user = UserModel(username=username)
                    if hasattr(user, "save"):
                        user.save()
        if user is None:
            user = UserModel(username=username) if callable(UserModel) else UserModel
        if hasattr(user, "set_unusable_password"):
            user.set_unusable_password()
        if hasattr(user, "save"):
            user.save()
        return user


# ---------------------------------------------------------------------------
# Authentication Backend (iyou_wun subclass of MyOIDCAuthenticationBackend)
# ---------------------------------------------------------------------------

class PKCEAuthenticationBackend(MyOIDCAuthenticationBackend):
    @staticmethod
    def _normalize_sub_to_username(sub: str) -> str:
        """Deterministically map a W3C DID subject (did:key:... or did:web:...)
        into a valid Django username string without crashing on length limits.
        """
        clean_sub = str(sub or "").strip()
        if not clean_sub:
            return ""
        if len(clean_sub) <= 150:
            return clean_sub
        try:
            return decode_public_key(clean_sub)
        except InvalidIdentifierError:
            return hashlib.sha256(clean_sub.encode("utf-8")).hexdigest()

    def get_userinfo(self, access_token, id_token, payload):
        user_info = super().get_userinfo(access_token, id_token, payload)
        if isinstance(user_info, dict) and hasattr(self, "request") and self.request and hasattr(self.request, "session"):
            public_emails = user_info.get("public_emails", [])
            self.request.session["verified_public_emails"] = public_emails
        return user_info


# ---------------------------------------------------------------------------
# Ephemeral PKCE Verifier Cleanup Middleware
# ---------------------------------------------------------------------------

class PKCEVerifierCleanupMiddleware:
    """Evicts stale PKCE code_verifier keys older than 300s from the session."""

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        self.max_age_seconds = getattr(
            settings,
            "OIDC_PKCE_VERIFIER_MAX_AGE_SECONDS",
            PKCE_DEFAULT_MAX_AGE_SECONDS,
        )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.cleanup_stale_verifier(request)
        return self.get_response(request)

    def cleanup_stale_verifier(self, request: HttpRequest) -> bool:
        """Remove stale PKCE verifier keys from request.session."""
        if not hasattr(request, "session"):
            return False

        has_key = (
            PKCE_VERIFIER_SESSION_KEY in request.session
            or SESSION_KEY_CODE_VERIFIER in request.session
        )
        if not has_key:
            return False

        created_at = request.session.get(PKCE_TIMESTAMP_SESSION_KEY)
        now = time.time()
        is_stale = (
            created_at is None
            or not isinstance(created_at, (int, float))
            or (now - float(created_at)) > self.max_age_seconds
        )
        if is_stale:
            request.session.pop(PKCE_VERIFIER_SESSION_KEY, None)
            request.session.pop(SESSION_KEY_CODE_VERIFIER, None)
            request.session.pop(PKCE_TIMESTAMP_SESSION_KEY, None)
            request.session.modified = True
            return True
        return False


# ---------------------------------------------------------------------------
# Loop-Safe Silent SSO Middleware (prompt=none)
# ---------------------------------------------------------------------------

class SilentSSOMiddleware:
    """One-shot, loop-safe ``prompt=none`` probe for anonymous GET requests.

    Runs after ``SessionMiddleware`` and ``AuthenticationMiddleware``. A
    returning visitor with ``iyou_sso_hint=1`` gets exactly one silent chance
    to re-authenticate from the master IdP session; both the in-flight redirect
    and its outcome are latched so probes cannot recur in one session.
    """

    EXEMPT_PREFIXES = (
        "/oidc/authenticate/",
        "/oidc/callback/",
        "/oidc/logout/",
        "/oidc/offline-verify/",
        "/auth/logout/",
        "/admin/",
        "/static/",
        "/health",
    )

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        self.enabled = getattr(settings, "SSO_SILENT_ENABLED", True)

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if self.enabled and self._should_probe(request):
            session = request.session
            session[SESSION_KEY_SSO_SILENT_INFLIGHT] = True
            session[SESSION_KEY_OIDC_LOGIN_NEXT] = request.get_full_path()
            session.save()
            return HttpResponseRedirect(reverse("oidc_authentication_init"))
        return self.get_response(request)

    def _should_probe(self, request: HttpRequest) -> bool:
        if getattr(request, "method", None) != "GET":
            return False
        path = str(getattr(request, "path", "") or "")
        if any(path.startswith(prefix) for prefix in self.EXEMPT_PREFIXES):
            return False
        if "error" in getattr(request, "GET", {}):
            return False

        user = getattr(request, "user", None)
        if user is None or getattr(user, "is_authenticated", False):
            return False
        if getattr(request, "COOKIES", {}).get(SSO_HINT_COOKIE) != "1":
            return False

        session = getattr(request, "session", None)
        if session is None:
            return False
        if session.get(SESSION_KEY_SSO_SILENT_ATTEMPTED):
            return False
        if session.get(SESSION_KEY_SSO_SILENT_INFLIGHT):
            return False
        return True


# ---------------------------------------------------------------------------
# Offline Session Expiry Middleware (SEC-004)
# ---------------------------------------------------------------------------

class OfflineSessionExpiryMiddleware:
    """Terminates expired SEC-004 offline enclave sessions.

    When ``request.session.get("auth_method") == "did:offline_enclave"`` and
    ``time.time() >= request.session.get("offline_session_expires_at", 0)``:
    calls ``logout(request)`` so expired offline sessions cannot persist
    indefinitely. Also strips any unauthorized ``dep.*`` dependent-session keys.
    """

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.process_request(request)
        return self.get_response(request)

    def process_request(self, request: HttpRequest) -> None:
        session = getattr(request, "session", None)
        if session is None:
            return

        if session.get("auth_method") == "did:offline_enclave":
            # Strip any dep.* / dependent_context keys (fail-closed isolation)
            for key in list(session.keys()):
                if (
                    key.startswith("dep.")
                    or key.startswith("dep_")
                    or key in {"dependent_claims", "dependent_context"}
                ):
                    session.pop(key, None)
                    session.modified = True

            try:
                expires_at = float(session.get("offline_session_expires_at", 0))
            except (ValueError, TypeError):
                expires_at = 0.0

            if time.time() >= expires_at:
                logout(request)
