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

"""Canonical Identity Translation Service for the iyou node (RFC-007).

Maps verified 64-char Secp256k1 Nostr pubkey hexes onto the node's registered
UserLinkDeck identities and defines the strict cryptographic membership set for
the [ ⚡ iyou ] circle. Per RFC-007 §2.2, Ed25519 ``did:key:z6Mk...`` bytes are
NEVER derived into Nostr pubkeys.
"""

import logging
import os
import re
import time
from urllib.parse import quote

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, connections

from .models import UserLinkDeck

logger = logging.getLogger(__name__)

CACHE_KEY_ECOSYSTEM_PUBKEYS = "wun_ecosystem_pubkeys_set"
CACHE_KEY_IDENTITY_PREFIX = "wun_id_resolve_"
CACHE_TTL = 300

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_VALID_HANDLE_RE = re.compile(r"^[a-z0-9_-]{3,32}$")
_LINK_BY_DID_TIMEOUT = 1.5
_LINK_BY_DID_CACHE_TTL = 120
_LINK_BY_DID_MISS_TTL = 60


def has_custom_link_handle(deck) -> bool:
    """Return True when ``deck`` has a claimed custom handle (not blank or a DID placeholder)."""
    if deck is None:
        return False
    handle = (getattr(deck, "handle", "") or "").strip().lstrip("@").lower()
    if not handle:
        return False
    if handle.startswith(("did:", "didweb", "didkey", "didiyou")):
        return False
    username = ""
    if getattr(deck, "user_id", None) is not None:
        username = (getattr(getattr(deck, "user", None), "username", "") or "").strip().lower()
    did_suffix = username.split(":")[-1] if ":" in username else username
    if handle.startswith("z6mk") and (
        not did_suffix or did_suffix.startswith(handle) or handle.startswith(did_suffix[:16])
    ):
        return False
    return True


def _parse_persona_level(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _normalize_link_by_did_payload(data: dict) -> dict:
    raw_handle = data.get("handle")
    handle = raw_handle.strip().lstrip("@").lower() if isinstance(raw_handle, str) and raw_handle.strip() else ""
    raw_nip05 = data.get("nip05")
    nip05 = raw_nip05.strip() if isinstance(raw_nip05, str) and raw_nip05.strip() else ""
    raw_display = data.get("display_name")
    display_name = raw_display.strip() if isinstance(raw_display, str) and raw_display.strip() else ""
    raw_bio = data.get("bio") if isinstance(data.get("bio"), str) and data.get("bio").strip() else data.get("headline")
    bio = raw_bio.strip() if isinstance(raw_bio, str) and raw_bio.strip() else ""
    raw_avatar = data.get("avatar_url")
    avatar_url = raw_avatar.strip() if isinstance(raw_avatar, str) and raw_avatar.strip() else ""
    raw_banner = data.get("banner_url")
    banner_url = raw_banner.strip() if isinstance(raw_banner, str) and raw_banner.strip() else ""
    raw_pk = str(data.get("nostr_pubkey_hex") or data.get("nostr_pubkey") or "").strip().lower()
    nostr_pubkey_hex = raw_pk if _HEX64_RE.fullmatch(raw_pk) else ""
    return {
        "handle": handle,
        "nip05": nip05,
        "display_name": display_name,
        "bio": bio,
        "avatar_url": avatar_url,
        "banner_url": banner_url,
        "nostr_pubkey_hex": nostr_pubkey_hex,
    }


def _request_link_by_did_raw(clean_did: str) -> dict | None:
    base_url = getattr(
        settings,
        "IYOU_LINK_BASE_URL",
        os.getenv("IYOU_LINK_BASE_URL", "https://link.iyou.me"),
    )
    if not base_url:
        return None

    url = f"{str(base_url).rstrip('/')}/api/deck/by-did/{quote(clean_did, safe=':')}/"
    try:
        response = requests.get(
            url,
            headers={"Accept": "application/json"},
            timeout=_LINK_BY_DID_TIMEOUT,
        )
        if getattr(response, "status_code", None) != 200:
            return None
        data = response.json()
        if not isinstance(data, dict):
            return None
        return data
    except Exception as exc:
        logger.debug("iyou_link by-did lookup skipped for %s: %s", clean_did, exc)
        return None


def fetch_link_profile_by_did(user_did: str, *, force_refresh: bool = False) -> dict | None:
    """Cached, fail-open GET ``{IYOU_LINK_BASE_URL}/api/deck/by-did/<did>/`` (1.5s timeout).

    Returns normalized ``{"handle", "nip05", "display_name", "bio", "avatar_url",
    "banner_url", "nostr_pubkey_hex"}`` on 200, or ``None`` when disabled, missing,
    or unreachable. Valid payloads are cached for 120s; misses/errors cache a
    sentinel for 60s.
    """
    if not user_did or not isinstance(user_did, str):
        return None
    clean_did = user_did.strip()
    if not clean_did:
        return None
    if getattr(settings, "IYOU_LINK_BY_DID_ENABLED", True) is False:
        return None

    cache_key = f"iyou_link:by_did:{clean_did}"
    if not force_refresh:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            if cached.get("_miss"):
                return None
            return dict(cached)

    raw = _request_link_by_did_raw(clean_did)
    if raw is None:
        cache.set(cache_key, {"_miss": True}, timeout=_LINK_BY_DID_MISS_TTL)
        return None

    payload = _normalize_link_by_did_payload(raw)
    cache.set(cache_key, payload, timeout=_LINK_BY_DID_CACHE_TTL)
    return dict(payload)


def fetch_deck_by_did(did: str) -> dict:
    """Fail-open GET ``{IYOU_LINK_BASE_URL}/api/deck/by-did/<did>/`` (1.5s timeout).

    Returns a normalized dict with ``handle``, ``nip05``, ``display_name``,
    ``bio``, ``avatar_url``, ``banner_url``, ``nostr_pubkey_hex`` (validated
    64-hex or ""), and ``persona_level`` (int >= 1 or None), or ``{}`` on
    disabled/404/timeout/error.
    """
    if not did or not isinstance(did, str):
        return {}
    clean_did = did.strip()
    if not clean_did:
        return {}
    if getattr(settings, "IYOU_LINK_BY_DID_ENABLED", True) is False:
        return {}

    raw = _request_link_by_did_raw(clean_did)
    if raw is None:
        return {}

    payload = _normalize_link_by_did_payload(raw)
    cache.set(f"iyou_link:by_did:{clean_did}", payload, timeout=_LINK_BY_DID_CACHE_TTL)
    payload["persona_level"] = _parse_persona_level(raw.get("persona_level") or raw.get("derivation_level"))
    return payload


def _assign_handle_if_safe(deck, raw_handle: str, *, force_update: bool = False) -> bool:
    """Update ``deck.handle`` to ``raw_handle`` when valid and collision-free."""
    clean = (raw_handle or "").strip().lstrip("@").lower()
    if not clean or not _VALID_HANDLE_RE.fullmatch(clean):
        return False
    if not force_update and has_custom_link_handle(deck):
        return False
    if (deck.handle or "").strip().lower() == clean:
        return False
    collision = (
        UserLinkDeck.objects.filter(handle=clean, discriminator=deck.discriminator)
        .exclude(pk=deck.pk)
        .exists()
    )
    if collision:
        return False
    deck.handle = clean[:32]
    return True


def apply_link_profile_to_user(user, info: dict | None, *, request=None, overwrite_look: bool = False):
    """Apply a normalized ``iyou_link`` payload onto ``user``'s deck and session.

    Fail-open: never raises on DB collisions or missing fields.
    """
    if request is not None and hasattr(request, "session") and info:
        session = request.session
        if info.get("handle"):
            session["user_handle"] = info["handle"]
        if info.get("nip05"):
            session["user_nip05"] = info["nip05"]
        if info.get("display_name"):
            session["user_display_name"] = info["display_name"]
        if info.get("avatar_url"):
            session["user_avatar_url"] = info["avatar_url"]
        if info.get("persona_level") is not None and not session.get("active_persona_level"):
            session["active_persona_level"] = info["persona_level"]
        if info.get("nostr_pubkey_hex") and not _HEX64_RE.fullmatch(
            str(session.get("nostr_pubkey_hex") or "").strip().lower()
        ):
            session["nostr_pubkey_hex"] = info["nostr_pubkey_hex"]
        if hasattr(session, "modified"):
            session.modified = True

    if not info or user is None or getattr(user, "is_anonymous", False):
        return None

    deck = UserLinkDeck.objects.filter(user=user).first()
    if deck is None:
        raw_handle = (info.get("handle") or "").strip().lstrip("@").lower()
        if not raw_handle or not _VALID_HANDLE_RE.fullmatch(raw_handle):
            fallback = re.sub(r"[^a-z0-9_-]", "", (getattr(user, "username", "") or "user").split(":")[-1].lower())
            raw_handle = (fallback or "user")[:32]
        if UserLinkDeck.objects.filter(handle=raw_handle, discriminator=0).exists():
            fallback = re.sub(r"[^a-z0-9_-]", "", (getattr(user, "username", "") or "user").lower())[:32] or "user"
            raw_handle = fallback
        try:
            deck = UserLinkDeck.objects.create(
                user=user,
                handle=raw_handle[:32],
                display_name=(info.get("display_name") or "")[:100],
                headline=(info.get("bio") or "")[:160],
                avatar_url=(info.get("avatar_url") or "")[:2048],
                banner_url=(info.get("banner_url") or "")[:2048],
                nip05=(info.get("nip05") or "")[:300],
                nostr_pubkey=info.get("nostr_pubkey_hex") or "",
            )
            if deck.nostr_pubkey:
                invalidate_ecosystem_cache()
                invalidate_author_identity(deck.nostr_pubkey)
            return deck
        except Exception as exc:
            logger.debug("apply_link_profile_to_user create skipped: %s", exc)
            return None

    update_fields = []
    if info.get("handle") and _assign_handle_if_safe(deck, info["handle"], force_update=overwrite_look):
        update_fields.append("handle")
    if info.get("nostr_pubkey_hex") and not _HEX64_RE.fullmatch((deck.nostr_pubkey or "").strip().lower()):
        deck.nostr_pubkey = info["nostr_pubkey_hex"]
        update_fields.append("nostr_pubkey")
    if info.get("nip05") and (overwrite_look or not deck.nip05):
        deck.nip05 = info["nip05"][:300]
        update_fields.append("nip05")
    if info.get("display_name") and (overwrite_look or not deck.display_name):
        deck.display_name = info["display_name"][:100]
        update_fields.append("display_name")
    if info.get("bio") and (overwrite_look or not deck.headline):
        deck.headline = info["bio"][:160]
        update_fields.append("headline")
    if info.get("avatar_url") and (overwrite_look or not deck.avatar_url):
        deck.avatar_url = info["avatar_url"][:2048]
        update_fields.append("avatar_url")
    if info.get("banner_url") and (overwrite_look or not deck.banner_url):
        deck.banner_url = info["banner_url"][:2048]
        update_fields.append("banner_url")

    if update_fields:
        update_fields.append("updated_at")
        try:
            deck.save(update_fields=update_fields)
            if "nostr_pubkey" in update_fields or "handle" in update_fields:
                invalidate_ecosystem_cache()
            if deck.nostr_pubkey:
                invalidate_author_identity(deck.nostr_pubkey)
            if "nostr_pubkey" in update_fields:
                try:
                    from .views import _reset_find_user_by_pubkey_cache

                    _reset_find_user_by_pubkey_cache()
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("apply_link_profile_to_user save skipped: %s", exc)
    return deck


def hydrate_deck_from_link(did: str, deck=None, request=None) -> dict:
    """Hydrate a local ``UserLinkDeck`` and/or Django session from ``iyou_link``.

    Fail-open: network timeouts, non-200 responses, and DB handle collisions
    never block login or page rendering. Populates blank look fields
    (``display_name``, ``headline``/``bio``, ``avatar_url``, ``banner_url``)
    and replaces DID placeholder handles without overwriting non-empty local WUN overrides.
    """
    info = fetch_deck_by_did(did)
    now_ts = int(time.time())

    if request is not None and hasattr(request, "session"):
        session = request.session
        if info:
            if info["handle"]:
                session["user_handle"] = info["handle"]
            if info["nip05"]:
                session["user_nip05"] = info["nip05"]
            if info["display_name"]:
                session["user_display_name"] = info["display_name"]
            if info["avatar_url"]:
                session["user_avatar_url"] = info["avatar_url"]
            if info["persona_level"] is not None and not session.get("active_persona_level"):
                session["active_persona_level"] = info["persona_level"]
            if info["nostr_pubkey_hex"] and not _HEX64_RE.fullmatch(
                str(session.get("nostr_pubkey_hex") or "").strip().lower()
            ):
                session["nostr_pubkey_hex"] = info["nostr_pubkey_hex"]
        session["identity_hydrated_at"] = now_ts
        if hasattr(session, "modified"):
            session.modified = True

    if not info or deck is None:
        return info

    update_fields = []
    if info["handle"] and _assign_handle_if_safe(deck, info["handle"], force_update=False):
        update_fields.append("handle")
    if info["nostr_pubkey_hex"] and not _HEX64_RE.fullmatch((deck.nostr_pubkey or "").strip().lower()):
        deck.nostr_pubkey = info["nostr_pubkey_hex"]
        update_fields.append("nostr_pubkey")
    if info["nip05"] and not deck.nip05:
        deck.nip05 = info["nip05"][:300]
        update_fields.append("nip05")
    if info["display_name"] and not deck.display_name:
        deck.display_name = info["display_name"][:100]
        update_fields.append("display_name")
    if info["bio"] and not deck.headline:
        deck.headline = info["bio"][:160]
        update_fields.append("headline")
    if info["avatar_url"] and not deck.avatar_url:
        deck.avatar_url = info["avatar_url"][:2048]
        update_fields.append("avatar_url")
    if info["banner_url"] and not deck.banner_url:
        deck.banner_url = info["banner_url"][:2048]
        update_fields.append("banner_url")

    if update_fields:
        update_fields.append("updated_at")
        try:
            deck.save(update_fields=update_fields)
            if "nostr_pubkey" in update_fields or "handle" in update_fields:
                invalidate_ecosystem_cache()
            if deck.nostr_pubkey:
                invalidate_author_identity(deck.nostr_pubkey)
            if "nostr_pubkey" in update_fields:
                try:
                    from .views import _reset_find_user_by_pubkey_cache

                    _reset_find_user_by_pubkey_cache()
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("hydrate_deck_from_link save skipped: %s", exc)

    if info["handle"]:
        current_handle = (deck.handle or "").strip().lower()
        username_prefix = (getattr(getattr(deck, "user", None), "username", "") or "")[:32].lower()
        is_placeholder_handle = (
            not current_handle
            or current_handle.startswith(("did:", "web_"))
            or current_handle == username_prefix
        )
        if is_placeholder_handle and current_handle != info["handle"][:32]:
            try:
                deck.handle = info["handle"][:32]
                deck.save(update_fields=["handle", "updated_at"])
            except IntegrityError:
                deck.handle = current_handle
            except Exception as exc:
                deck.handle = current_handle
                logger.debug("hydrate_deck_from_link handle update skipped: %s", exc)

    return info


def _cache_active() -> bool:
    """Whether process-level identity caching is safe.

    Django's test runner reuses one locmem cache across test transactions, so
    caching DB-derived membership/identity here would leak stale state between
    tests. The runner renames the *connection* database (``test_*``, or an
    in-memory ``file:memorydb_*`` for SQLite) — detect that to bypass the cache
    in test suites.
    """
    db_name = (connections["default"].settings_dict or {}).get("NAME") or ""
    return not (
        str(db_name).startswith("test_")
        or str(db_name).startswith("file:memorydb")
        or str(db_name) == ":memory:"
    )


def _cache_get(key):
    if not _cache_active():
        return None
    return cache.get(key)


def _cache_set(key, value):
    if _cache_active():
        cache.set(key, value, CACHE_TTL)


def _cache_delete(key):
    if _cache_active():
        cache.delete(key)


def get_ecosystem_pubkeys(force_refresh=False) -> set:
    """Return the cached set of ecosystem Secp256k1 pubkey hexes for this node.

    Per RFC-007 §2.2, membership is built strictly from validated 64-char
    lowercase Secp256k1 ``UserLinkDeck.nostr_pubkey`` records. Ed25519
    ``did:key:z6Mk...`` bytes are never unioned into the Nostr pubkey set.
    """
    if not force_refresh:
        cached = _cache_get(CACHE_KEY_ECOSYSTEM_PUBKEYS)
        if cached is not None:
            return set(cached)
    keys = set()
    try:
        from .models import UserLinkDeck

        for raw_pk in (
            UserLinkDeck.objects.exclude(nostr_pubkey="")
            .exclude(nostr_pubkey__isnull=True)
            .values_list("nostr_pubkey", flat=True)
        ):
            clean = (raw_pk or "").strip().lower()
            if _HEX64_RE.fullmatch(clean):
                keys.add(clean)
    except Exception:
        keys = set()
    _cache_set(CACHE_KEY_ECOSYSTEM_PUBKEYS, keys)
    return keys


def invalidate_ecosystem_cache() -> None:
    """Drop the cached ecosystem membership set (call after account changes)."""
    _cache_delete(CACHE_KEY_ECOSYSTEM_PUBKEYS)


def invalidate_author_identity(pubkey_hex) -> None:
    """Drop the cached Identity Translation Service entry for one pubkey."""
    pk = (pubkey_hex or "").strip().lower()
    if pk:
        _cache_delete(f"{CACHE_KEY_IDENTITY_PREFIX}{pk}")


def _deck_for_pubkey(pk):
    """Resolve the UserLinkDeck backing a verified 64-hex Secp256k1 pubkey.

    Per RFC-007 §2.2, never matches Ed25519 ``did:key:z6Mk...`` usernames via
    ``did_to_pubkey``.
    """
    pk = (pk or "").strip().lower()
    if not pk:
        return None
    deck = UserLinkDeck.objects.filter(nostr_pubkey__iexact=pk).select_related("user").first()
    if deck is not None:
        return deck
    candidates = [pk, f"did:iyou:0x{pk}"]
    return UserLinkDeck.objects.filter(user__username__in=candidates).select_related("user").first()


def resolve_author_identity(pubkey_hex) -> dict:
    """Resolve the canonical deck-backed identity for a Nostr pubkey hex.

    Returns ``{"display_name", "handle", "avatar_url", "is_member", "did"}``.
    ``is_member`` reflects strict ecosystem membership, so it is consistent
    with the [ ⚡ iyou ] circle filter. Results are cached per pubkey.
    """
    pk = (pubkey_hex or "").strip().lower()
    if not _HEX64_RE.fullmatch(pk):
        return {"display_name": "", "handle": "", "avatar_url": "", "is_member": False, "did": ""}

    cache_key = f"{CACHE_KEY_IDENTITY_PREFIX}{pk}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    identity = {
        "display_name": "",
        "handle": "",
        "avatar_url": "",
        "is_member": pk in get_ecosystem_pubkeys(),
        "did": "",
    }
    deck = _deck_for_pubkey(pk)
    if deck is not None:
        handle = (deck.handle or "").lstrip("@")
        identity.update({
            "display_name": deck.display_name or handle or "",
            "handle": handle,
            "avatar_url": deck.avatar_url or "",
            "did": deck.user.username or "",
        })
    _cache_set(cache_key, identity)
    return identity


def format_short_npub(npub: str = "", pubkey_hex: str = "") -> str:
    """Canonical truncated npub fallback (``npub1xxxx…yyyy``) for unnamed authors."""
    clean_npub = (npub or "").strip()
    if clean_npub.startswith("npub1") and len(clean_npub) > 16:
        return f"{clean_npub[:10]}…{clean_npub[-4:]}"
    if clean_npub:
        return clean_npub
    pk = (pubkey_hex or "").strip().lower()
    if _HEX64_RE.fullmatch(pk):
        try:
            from .views import hex_to_npub

            encoded = hex_to_npub(pk) or ""
            if encoded.startswith("npub1") and len(encoded) > 16:
                return f"{encoded[:10]}…{encoded[-4:]}"
        except Exception:
            pass
    if len(pk) > 12:
        return f"{pk[:8]}…{pk[-4:]}"
    return pk


def npub_short(pubkey_hex, length: int = 8) -> str:
    """Short display fallback for a pubkey hex (canonical truncated ``npub1…``)."""
    return format_short_npub(pubkey_hex=pubkey_hex)


def decorate_author_identity(note: dict) -> dict:
    """Attach canonical identity keys to a note dict (mutating, returns note).

    Sets ``author_display_name``, ``author_name``, ``author_handle``,
    ``author_did``, ``is_ecosystem_member``, ``is_iyou_native``,
    ``author_avatar`` and ``author_url`` so every card (Feed SSR, Feed async,
    Thread, Profile, quoted, hero, ancestor) renders one unified identity.
    """
    pk = (note.get("pubkey") or note.get("pubkey_hex") or "").strip().lower()
    identity = resolve_author_identity(pk)

    # Every author click opens the unified Profile + Wall at /profile/<npub>/.
    # The handle remains a secondary display sub-label, never a route.
    npub = note.get("npub") or note.get("author_npub") or ""
    if not npub and pk:
        try:
            from .views import hex_to_npub

            npub = hex_to_npub(pk) or ""
        except Exception:
            npub = ""
    if npub:
        note["npub"] = npub
        note["author_npub"] = npub
        note["author_url"] = f"/profile/{npub}/"
    else:
        note["author_url"] = ""

    existing_name = (note.get("author_name") or "").strip()
    if existing_name in ("Primary Identity", "Primary Identity (L1)") or existing_name.startswith("did:"):
        existing_name = ""
    display_name = (
        identity["display_name"]
        or (f"@{identity['handle']}" if identity["handle"] else "")
        or existing_name
        or format_short_npub(npub, pk)
    )
    note["author_display_name"] = display_name
    note["author_handle"] = identity["handle"] or ""
    note["author_did"] = identity["did"] or note.get("author_did") or ""
    note["is_ecosystem_member"] = bool(identity["is_member"])
    note["is_iyou_native"] = bool(note.get("is_iyou_native") or identity["is_member"])
    note["is_sovereign"] = bool(note.get("is_sovereign") or note["author_did"])
    note["author_avatar"] = identity["avatar_url"] or note.get("author_avatar") or ""
    return note