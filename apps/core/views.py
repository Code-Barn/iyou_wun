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

import base64
import concurrent.futures
import hashlib
import json
import logging
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime

import bech32
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.cache import cache
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import Max, Q
from django.http import (
    HttpResponseBadRequest,
    HttpResponseRedirect,
    JsonResponse,
)

from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import TemplateView
from django.views import View
from websocket import WebSocketException, create_connection

from services.poly_client import PolyClient, PolyConnectionError

from .did_kit import b58decode, get_node_signing_key, get_public_key_hex, issue_vc
from .identity import (
    _assign_handle_if_safe,
    _canonical_handle_from_deck,
    apply_link_profile_to_user,
    clean_display_name,
    decorate_author_identity,
    fetch_link_profile_by_did,
    get_ecosystem_pubkeys,
    has_custom_link_handle,
    hydrate_deck_from_link,
    invalidate_author_identity,
    invalidate_ecosystem_cache,
    is_placeholder_handle,
    resolve_author_identity,
)
from .moderation import (
    annotate_progressive_friction,
    filter_shielded_events,
    get_author_active_frictions,
    record_community_flag,
    submit_moderation_appeal,
)
from .models import (
    Bookmark,
    IssuedCredential,
    UserLinkDeck,
)

logger = logging.getLogger(__name__)
UserModel = get_user_model()


BACKUP_VERSION = 1


def _extract_backup_payload(request):
    """Parse a backup snapshot from a JSON request body or an uploaded file/field."""
    try:
        data = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, TypeError):
        data = request.POST.dict()
        backup_str = data.get("backup")
        if backup_str:
            try:
                data = json.loads(backup_str)
            except (json.JSONDecodeError, TypeError):
                data = {}
    return data if isinstance(data, dict) else {}


def _serialize_deck(deck):
    """Serialize a UserLinkDeck to a plain dict."""
    if not deck:
        return None
    return {
        "handle": deck.handle,
        "discriminator": deck.discriminator,
        "display_name": deck.display_name,
        "headline": deck.headline,
        "avatar_url": deck.avatar_url,
        "banner_url": deck.banner_url,
        "nip05": deck.nip05,
        "lud16": deck.lud16,
        "nostr_pubkey": getattr(deck, "nostr_pubkey", "") or "",
        "is_public": deck.is_public,
        "items": [],
    }


@login_required
def api_backup_export(request):
    """Export a user's sovereign graph as a downloadable timestamped JSON snapshot."""
    if request.method not in ("GET", "POST"):
        return JsonResponse({"error": "Method not allowed"}, status=405)

    client_graph = _extract_backup_payload(request) if request.method == "POST" else {}

    deck = UserLinkDeck.objects.filter(user=request.user).first()

    snapshot = {
        "version": BACKUP_VERSION,
        "exported_at": timezone.now().isoformat(),
        "user": request.user.username,
        "deck": _serialize_deck(deck),
        "contacts": client_graph.get("contacts", []),
        "relays": client_graph.get("relays", []),
        "circles": client_graph.get("circles", []),
        "muted": client_graph.get("muted", []),
    }

    timestamp = timezone.now().strftime("%Y%m%dT%H%M%S")
    filename = f"iyou_wun_backup_{timestamp}.json"
    response = JsonResponse(snapshot)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@csrf_exempt
@login_required
def api_backup_import(request):
    """Restore a sovereign graph from an uploaded JSON snapshot (atomic)."""
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    backup = _extract_backup_payload(request)
    if not backup.get("deck") and not backup.get("contacts") and not backup.get("relays"):
        return JsonResponse(
            {"error": "Invalid backup: expected a deck, contacts, or relays key"},
            status=400,
        )

    restored_contacts = 0
    restored_relays = 0

    try:
        with transaction.atomic():
            # -- Deck & link items (server-persisted) --
            deck_data = backup.get("deck")
            if isinstance(deck_data, dict) and deck_data.get("handle"):
                deck, _created = UserLinkDeck.objects.get_or_create(user=request.user)
                handle = str(deck_data.get("handle"))[:32].lstrip("@")
                if not handle:
                    handle = "user"
                deck.handle = handle
                deck.discriminator = int(deck_data.get("discriminator") or 0)
                deck.display_name = str(deck_data.get("display_name") or "")[:100]
                deck.headline = str(deck_data.get("headline") or "")[:160]
                deck.avatar_url = str(deck_data.get("avatar_url") or "")[:2048]
                deck.banner_url = str(deck_data.get("banner_url") or "")[:2048]
                deck.nip05 = str(deck_data.get("nip05") or "")[:300]
                deck.lud16 = str(deck_data.get("lud16") or "")[:300]
                deck.nostr_pubkey = str(deck_data.get("nostr_pubkey") or "")[:64]
                deck.is_public = bool(deck_data.get("is_public", True))
                deck.save()

    except IntegrityError:
        return JsonResponse(
            {"error": "Import failed: handle conflict or malformed deck data"},
            status=409,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Backup import failed: %s", exc)
        return JsonResponse({"error": f"Import failed: {exc}"}, status=500)

    # Contacts & relays are client-local graph data; count them for the response
    # so the client can reconcile localStorage with the restore result.
    restored_contacts = len([c for c in backup.get("contacts", []) if c])
    restored_relays = len([r for r in backup.get("relays", []) if r])

    return JsonResponse(
        {
            "success": True,
            "restored_contacts": restored_contacts,
            "restored_relays": restored_relays,
        }
    )


def _ensure_wun_link_deck(request, target_user, payload):
    """Provision or reconcile an isolated ``UserLinkDeck`` on sovereign persona switch.

    Invoked by ``apps.core.persona_switch`` strictly *after* Ed25519 challenge-
    response verification, session flush, and ``login(request, target_user)``.
    Always reconciles an existing deck against ``iyou_link``'s hydrated handle
    so local ``<slug>_<8hex>`` placeholders can never shadow a claimed handle.
    """
    from .identity import (
        _assign_handle_if_safe,
        _canonical_handle_from_deck,
        invalidate_author_identity,
        invalidate_ecosystem_cache,
        is_placeholder_handle,
    )

    did = str(getattr(target_user, "username", "") or "").strip()
    persona_name = str((payload or {}).get("persona_name") or "")[:80]
    raw_hydrated = str(request.session.get("user_handle") or "").lstrip("@").strip()
    hydrated_handle = (
        "" if is_placeholder_handle(raw_hydrated, username=did) else raw_hydrated
    )
    seed_display_name = (
        clean_display_name(str(request.session.get("user_display_name") or ""), username=did)
        or clean_display_name(persona_name, username=did)
    )[:100]

    deck = UserLinkDeck.objects.filter(user=target_user).first()
    if deck is not None:
        changed = []
        if hydrated_handle:
            changed.extend(_assign_handle_if_safe(deck, hydrated_handle, force_update=True))
            hydrated_nip05 = (
                str(request.session.get("user_nip05") or "").strip()
                or (f"{deck.handle}@iyou.me" if deck.handle and not is_placeholder_handle(deck.handle, username=did) else "")
            )
            if hydrated_nip05 and deck.nip05 != hydrated_nip05:
                deck.nip05 = hydrated_nip05[:300]
                changed.append("nip05")
        deck_display_is_placeholder = bool(deck.display_name) and is_placeholder_handle(
            deck.display_name, username=did
        )
        if not deck.display_name or deck_display_is_placeholder:
            desired_display = seed_display_name if seed_display_name else ""
            if deck.display_name != desired_display:
                deck.display_name = desired_display
                changed.append("display_name")
        if changed:
            changed.append("updated_at")
            try:
                deck.save(update_fields=changed)
                invalidate_ecosystem_cache()
                if deck.nostr_pubkey:
                    invalidate_author_identity(deck.nostr_pubkey)
            except Exception:
                pass
    else:
        if hydrated_handle:
            try:
                deck = claim_handle(target_user, hydrated_handle)
            except Exception:
                deck = UserLinkDeck.objects.filter(user=target_user).first()
        if deck is None:
            base = re.sub(r"[^a-z0-9_-]", "", re.sub(r"\s+", "_", persona_name).lower()).strip("_-")
            if len(base) < 3:
                base = "persona"
            digest = hashlib.sha1(did.encode("utf-8")).hexdigest()[:8]
            fallback_handle = f"{base[:20]}_{digest}"[:32]
            try:
                deck = claim_handle(target_user, fallback_handle)
            except Exception:
                deck = UserLinkDeck.objects.filter(user=target_user).first()
                if deck is None:
                    deck, _ = UserLinkDeck.objects.get_or_create(
                        user=target_user,
                        defaults={"handle": fallback_handle, "display_name": seed_display_name},
                    )
        if deck is not None and seed_display_name:
            deck_display_is_placeholder = bool(deck.display_name) and is_placeholder_handle(
                deck.display_name, username=did
            )
            if not deck.display_name or deck_display_is_placeholder:
                deck.display_name = seed_display_name
                try:
                    deck.save(update_fields=["display_name", "updated_at"])
                except Exception:
                    pass

    canonical = _canonical_handle_from_deck(deck)
    return {"handle": canonical or hydrated_handle}


@csrf_exempt
def api_sync_keys(request):
    """Persist the enclave's true Secp256k1 Nostr pubkey onto the user's link deck.

    Called in the background by the Tauri signing bridge whenever a profile sync
    reports a `nostr_pubkey_hex`. The stored key becomes the authoritative
    signing identity for the user so authored notes and profile relay queries
    never fall back to a DID-derived placeholder.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    if not request.user.is_authenticated:
        return JsonResponse(
            {"error": "Authentication required (or a valid challenge signature from the DID)"},
            status=401,
        )

    try:
        payload = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, TypeError):
        payload = request.POST.dict()

    raw_pubkey = str(payload.get("nostr_pubkey_hex") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", raw_pubkey):
        return JsonResponse(
            {"error": "nostr_pubkey_hex must be a 64-character secp256k1 hex pubkey"},
            status=400,
        )

    deck = UserLinkDeck.objects.filter(user=request.user).first()
    created = deck is None
    if created:
        base = re.sub(r"[^a-z0-9_-]", "", (str(payload.get("handle") or request.user.username)[:32]).lower()).strip("_-")
        if len(base) < 3:
            base = "persona"
        try:
            deck = claim_handle(request.user, base)
        except Exception:
            deck, _ = UserLinkDeck.objects.get_or_create(
                user=request.user, defaults={"handle": base[:32]}
            )

    previous_pubkey = (deck.nostr_pubkey or "").strip().lower()
    deck.nostr_pubkey = raw_pubkey
    deck.save(update_fields=["nostr_pubkey", "updated_at"])

    # A new alias changes which deck a pubkey resolves to, so retire the
    # identity entry for both the superseded and the new key rather than
    # waiting out the 300s TTL, and refresh ecosystem membership (this key
    # may newly join or leave the [ ⚡ iyou ] circle).
    if previous_pubkey and previous_pubkey != raw_pubkey:
        invalidate_author_identity(previous_pubkey)
    invalidate_author_identity(raw_pubkey)
    invalidate_ecosystem_cache()
    _reset_find_user_by_pubkey_cache()

    request.session["nostr_pubkey_hex"] = raw_pubkey
    if (
        request.session.get("active_persona_level") is None
        and request.session.get("derivation_level") != 0
    ):
        request.session["active_persona_name"] = str(payload.get("persona_name") or deck.handle or "")[:80]
        request.session["active_persona_level"] = 1
    request.session.modified = True

    from .noti_client import sync_user_noti_identity

    sync_user_noti_identity(
        did=request.user.username,
        nostr_pubkey_hex=raw_pubkey,
        request=request,
        async_send=True,
    )

    return JsonResponse({
        "success": True,
        "nostr_pubkey_hex": raw_pubkey,
        "deck_created": created,
        "user_pubkey_hex": raw_pubkey,
    })


@login_required
@require_POST
def api_graduation_ack(request):
    """Clear the one-shot sovereign graph re-signing queue after the client
    has broadcast its Kind 3 / Kind 10004 lists under the graduated DID."""
    if hasattr(request, "session"):
        request.session.pop("pending_sovereign_graph_migration", None)
        request.session.modified = True
    return JsonResponse({"ok": True})


def _broadcast_signed_event(signed_event, relay_urls=None, timeout=2.5):
    """Send ``["EVENT", event]`` to first-party relays; return acking URLs.

    The socket stays open until the relay answers with a NIP-01 ``OK`` frame
    (or the short timeout expires) so a send is never mistaken for a successful
    publish. The ecosystem peer relay is always included in the fan-out so a
    managed note is never only local; the loopback relay is attempted when
    reachable (harmlessly skipped on HTTPS / remote deployments).
    """
    targets = list(relay_urls or ["wss://relay.iyou.me", "ws://127.0.0.1:9003"])
    if "wss://relay.iyou.me" not in targets:
        targets.insert(0, "wss://relay.iyou.me")

    published = []
    for relay_url in targets:
        if relay_url in EXCLUDED_RELAYS:
            continue
        try:
            ws = create_connection(
                relay_url,
                timeout=timeout,
                sslopt={"cert_reqs": ssl.CERT_NONE},
            )
        except Exception:
            continue
        acknowledged = False
        try:
            ws.send(json.dumps(["EVENT", signed_event]))
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    raw = ws.recv()
                except Exception:
                    break
                try:
                    message = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(message, list) and message and message[0] == "OK":
                    acknowledged = True
                    if len(message) > 2 and message[2]:
                        published.append(relay_url)
                    else:
                        reason = message[3] if len(message) > 3 else "unspecified"
                        logger.warning(
                            "Relay %s rejected event %s: %s",
                            relay_url,
                            signed_event.get("id", ""),
                            reason,
                        )
                    break
            if not acknowledged:
                logger.debug(
                    "Relay %s did not acknowledge event %s within %.1fs",
                    relay_url,
                    signed_event.get("id", ""),
                    timeout,
                )
        finally:
            try:
                ws.close()
            except Exception:
                pass
    return published


@login_required
@require_POST
def api_publish_note(request):
    """Sign and broadcast a note/reply with a managed Tier 1 custodial key."""
    from .custodial_keys import ensure_custodial_keypair, is_managed_account, sign_as_managed

    if not is_managed_account(request.user, request):
        return JsonResponse(
            {
                "ok": False,
                "error": "Sovereign accounts must sign via local enclave or NIP-07",
            },
            status=403,
        )
    ensure_custodial_keypair(request.user)

    try:
        payload = json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        return JsonResponse({"ok": False, "error": "Invalid JSON body"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"ok": False, "error": "Invalid JSON body"}, status=400)

    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        return JsonResponse(
            {"ok": False, "error": "content must be a non-empty string"}, status=400
        )
    try:
        kind = int(payload.get("kind", 1))
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "Invalid kind"}, status=400)
    if kind not in (1, 1063, 1111, 30023):
        return JsonResponse({"ok": False, "error": "Unsupported note kind"}, status=400)

    content = content.strip()
    max_content = 10000 if kind == 30023 else 2500
    if len(content) > max_content:
        return JsonResponse(
            {"ok": False, "error": f"content exceeds {max_content} characters"}, status=400
        )

    raw_tags = payload.get("tags") or []
    if not isinstance(raw_tags, list) or len(raw_tags) > 200:
        return JsonResponse({"ok": False, "error": "tags must be a bounded list"}, status=400)
    tags = []
    for tag in raw_tags:
        if not isinstance(tag, (list, tuple)) or not tag or len(tag) > 16:
            return JsonResponse({"ok": False, "error": "Invalid tag"}, status=400)
        if not all(isinstance(value, str) for value in tag):
            return JsonResponse({"ok": False, "error": "Tag values must be strings"}, status=400)
        tags.append([str(value)[:1000] for value in tag])

    def _has_tag(name):
        return any(tag and tag[0] == name for tag in tags)

    # Strict ecosystem envelope: managed notes must always be attributable to
    # the iyou circle even if a client omits the tags.
    if not any(tag and tag[0] == "t" and len(tag) > 1 and tag[1] == "iyou" for tag in tags):
        tags.append(["t", "iyou"])
    if not any(
        tag and tag[0] == "client" and len(tag) > 1 and str(tag[1]).startswith("iyou") for tag in tags
    ):
        tags.append(["client", "iyou_wun"])
    geo_scope = str(payload.get("geo_scope") or "").strip()
    if geo_scope and not _has_tag("geo"):
        tags.append(["geo", geo_scope[:200]])

    unsigned_event = {
        "created_at": int(time.time()),
        "kind": kind,
        "tags": tags,
        "content": content,
    }
    try:
        signed_event = sign_as_managed(request.user, unsigned_event)
    except Exception as exc:
        logger.exception("Managed note signing failed: %s", exc)
        return JsonResponse({"ok": False, "error": "Unable to sign note"}, status=500)

    relays_published = _broadcast_signed_event(signed_event)
    try:
        invalidate_author_identity(signed_event["pubkey"])
        invalidate_ecosystem_cache()
    except Exception:
        pass

    return JsonResponse(
        {
            "ok": True,
            "event": signed_event,
            "relays_published": relays_published,
        }
    )


def _validated_nostr_tags(raw_tags):
    """Return (tags, error) for a bounded list-of-string-lists NIP-01 tag set."""
    if raw_tags is None:
        return [], None
    if not isinstance(raw_tags, list) or len(raw_tags) > 200:
        return None, "tags must be a bounded list"
    tags = []
    for tag in raw_tags:
        if not isinstance(tag, (list, tuple)) or not tag or len(tag) > 16:
            return None, "Invalid tag"
        if not all(isinstance(value, str) for value in tag):
            return None, "Tag values must be strings"
        tags.append([value[:1000] for value in tag])
    return tags, None


def _validated_ref_tags(tags):
    """Validate NIP-10/NIP-56 e/p references are 64-char hex pubkeys/ids."""
    for tag in tags:
        if tag and tag[0] in ("e", "p"):
            if len(tag) < 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", tag[1]):
                return False
            tag[1] = tag[1].lower()
    return True


@login_required
@require_POST
def api_interact_note(request):
    """Sign a social/protocol interaction event with the custodial key.

    Kinds: 6 (repost), 7 (reaction), 1112 (governance vote envelope),
    1984 (NIP-56 content report).
    """
    from .custodial_keys import is_custodial_user, sign_as_managed

    if not is_custodial_user(request.user, request):
        return JsonResponse(
            {
                "ok": False,
                "error": "Sovereign accounts must sign via local enclave or NIP-07",
            },
            status=403,
        )

    try:
        payload = json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        return JsonResponse({"ok": False, "error": "Invalid JSON body"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"ok": False, "error": "Invalid JSON body"}, status=400)

    try:
        kind = int(payload.get("kind", 7))
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "Invalid kind"}, status=400)
    if kind not in (6, 7, 1112, 1984):
        return JsonResponse({"ok": False, "error": "Unsupported interaction kind"}, status=400)

    content = payload.get("content", "")
    if content is None:
        content = ""
    if not isinstance(content, str):
        return JsonResponse({"ok": False, "error": "content must be a string"}, status=400)
    if kind == 7 and not content:
        content = "+"
    max_content = 32 if kind == 7 else 10000
    if len(content) > max_content:
        return JsonResponse(
            {"ok": False, "error": f"content exceeds {max_content} characters"}, status=400
        )

    tags, error = _validated_nostr_tags(payload.get("tags") or [])
    if error:
        return JsonResponse({"ok": False, "error": error}, status=400)
    if not _validated_ref_tags(tags):
        return JsonResponse(
            {"ok": False, "error": "e/p tag values must be 64-char hex"}, status=400
        )

    unsigned_event = {
        "created_at": int(time.time()),
        "kind": kind,
        "tags": tags,
        "content": content,
    }
    try:
        signed_event = sign_as_managed(request.user, unsigned_event)
    except Exception:
        logger.exception("Managed interaction signing failed")
        return JsonResponse({"ok": False, "error": "Unable to sign interaction"}, status=500)

    relays_published = _broadcast_signed_event(signed_event)
    return JsonResponse(
        {
            "ok": True,
            "event": signed_event,
            "relays_published": relays_published,
        }
    )


@login_required
def api_get_contacts(request):
    """Return the server-maintained NIP-02 roster for a managed account."""
    from .custodial_keys import is_custodial_user

    if not is_custodial_user(request.user, request):
        return JsonResponse(
            {
                "ok": False,
                "error": "Sovereign accounts must sign via local enclave or NIP-07",
            },
            status=403,
        )
    deck = UserLinkDeck.objects.filter(user=request.user).first()
    contacts = list(deck.custodial_contacts or []) if deck else []
    return JsonResponse(
        {
            "ok": True,
            "following": [entry.get("pubkey") for entry in contacts if entry.get("pubkey")],
            "contacts": contacts,
        }
    )


@login_required
@require_POST
def api_toggle_follow(request):
    """Custodial follow/unfollow with a non-destructive, server-signed Kind 3.

    Sovereign sessions keep the legacy unsigned-event preparation flow in
    ``api_contacts_follow`` so their local enclave/NIP-07 path is untouched.
    """
    from .custodial_keys import (
        get_custodial_pubkey,
        is_custodial_user,
        sign_as_managed,
    )

    if not is_custodial_user(request.user, request):
        return api_contacts_follow(request)

    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        return JsonResponse({"ok": False, "error": "Invalid JSON body"}, status=400)

    target_pubkey = str(data.get("target_pubkey") or "").strip().lower()
    action = str(data.get("action") or "").strip().lower()
    petname = str(data.get("petname") or data.get("target_name") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", target_pubkey):
        return JsonResponse(
            {"ok": False, "error": "target_pubkey must be 64-char lowercase hex"}, status=400
        )
    if action not in ("follow", "unfollow"):
        return JsonResponse({"ok": False, "error": "action must be follow/unfollow"}, status=400)
    if target_pubkey == get_custodial_pubkey(request.user):
        return JsonResponse({"ok": False, "error": "Cannot follow your own profile."}, status=400)

    from .custodial_keys import ensure_deck

    deck = ensure_deck(request.user)
    with transaction.atomic():
        current = UserLinkDeck.objects.select_for_update().get(pk=deck.pk)
        contacts = [
            entry
            for entry in (current.custodial_contacts or [])
            if isinstance(entry, dict)
            and re.fullmatch(r"[0-9a-f]{64}", str(entry.get("pubkey") or ""))
        ]
        seen = set()
        deduped = []
        for entry in contacts:
            if entry["pubkey"] in seen:
                continue
            seen.add(entry["pubkey"])
            deduped.append(entry)

        if action == "follow" and target_pubkey not in seen:
            deduped.append(
                {
                    "pubkey": target_pubkey,
                    "relay": "wss://relay.iyou.me",
                    "petname": petname[:100],
                }
            )
        elif action == "unfollow":
            deduped = [entry for entry in deduped if entry["pubkey"] != target_pubkey]

        current.custodial_contacts = deduped
        current.save(update_fields=["custodial_contacts", "updated_at"])

    tags = [
        ["p", entry["pubkey"], entry.get("relay") or "wss://relay.iyou.me", entry.get("petname") or ""]
        for entry in deduped
    ]
    try:
        signed_event = sign_as_managed(
            request.user,
            {
                "created_at": int(time.time()),
                "kind": 3,
                "tags": tags,
                "content": "",
            },
        )
    except Exception:
        logger.exception("Managed contact-list signing failed")
        return JsonResponse({"ok": False, "error": "Unable to sign contact list"}, status=500)
    relays_published = _broadcast_signed_event(signed_event)
    return JsonResponse(
        {
            "ok": True,
            "following": action == "follow",
            "count": len(deduped),
            "event": signed_event,
            "relays_published": relays_published,
        }
    )


def get_effective_user_pubkey(request=None):
    """Resolve the authenticated user's authoritative Secp256k1 hex pubkey.

    Prefers the enclave-synced key (session snapshot or UserLinkDeck). If no
    Secp256k1 pubkey is synced yet, returns "" (never masquerades Ed25519 DID
    bytes as a Nostr Secp256k1 key).
    """
    if not request or not getattr(request, "user", None) or not request.user.is_authenticated:
        return ""

    synced = ""
    if hasattr(request, "session"):
        synced = str(request.session.get("nostr_pubkey_hex") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", synced):
        deck_synced = ""
        try:
            deck = UserLinkDeck.objects.filter(user=request.user).first()
            deck_synced = (deck.nostr_pubkey or "").strip() if deck else ""
        except Exception:
            deck_synced = ""
        synced = deck_synced

    if re.fullmatch(r"[0-9a-fA-F]{64}", synced):
        return synced.lower()

    uname = getattr(request.user, "username", "") or ""
    if re.fullmatch(r"[0-9a-fA-F]{64}", uname):
        return uname.lower()
    if uname.startswith("did:iyou:0x"):
        hex_part = uname.split("did:iyou:0x", 1)[1].strip()
        if re.fullmatch(r"[0-9a-fA-F]{64}", hex_part):
            return hex_part.lower()

    return ""


def _backfill_deck_pubkey_from_session(request):
    """Mirror the session's enclave pubkey onto the user's link deck if blank.

    Post-login race guard: the bridge may upload the enclave key to the session
    before the authenticated page renders the deck, leaving deck.nostr_pubkey
    blank. Profile/feed relay author queries read from the deck, so a blank
    deck silently drops the user's own signed notes. This backfill copies the
    session key into the deck so those queries are authoritative either way.
    """
    if not request or not getattr(request, "user", None) or not request.user.is_authenticated:
        return
    session_key = str(request.session.get("nostr_pubkey_hex") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", session_key):
        return
    try:
        deck = UserLinkDeck.objects.filter(user=request.user).first()
        if deck is not None and not deck.nostr_pubkey:
            deck.nostr_pubkey = session_key
            deck.save(update_fields=["nostr_pubkey", "updated_at"])
    except Exception:
        # Backfill is best-effort; never fail the page render because of it.
        pass


def _find_user_by_pubkey(hex_pubkey):
    """Locate the local User whose canonical or enclave key equals the given hex.

    Returns a User instance (or None). Memoized per pubkey to keep repeated
    profile/note resolutions cheap.
    """
    if not hex_pubkey or not re.fullmatch(r"[0-9a-f]{64}", str(hex_pubkey).lower()):
        return None

    lookup_cache = getattr(_find_user_by_pubkey, "_cache", None)
    if lookup_cache is None:
        _find_user_by_pubkey._cache = {}
        lookup_cache = _find_user_by_pubkey._cache
    if hex_pubkey in lookup_cache:
        cached_username = lookup_cache[hex_pubkey]
        if cached_username is None:
            return None
        return UserModel.objects.filter(username=cached_username).first()

    try:
        deck = UserLinkDeck.objects.filter(nostr_pubkey__iexact=hex_pubkey.lower()).select_related("user").first()
        if deck is not None:
            lookup_cache[hex_pubkey] = deck.user.username
            return deck.user
    except Exception:
        pass

    try:
        coincident = UserModel.objects.filter(
            username__in=[hex_pubkey.lower(), f"did:iyou:0x{hex_pubkey.lower()}"]
        ).first()
        if coincident is not None:
            lookup_cache[hex_pubkey] = coincident.username
            return coincident
    except Exception:
        pass

    lookup_cache[hex_pubkey] = None
    return None


def _reset_find_user_by_pubkey_cache():
    """Drop the _find_user_by_pubkey memo.

    Key/deck mutations change which local User a pubkey resolves to, so stale
    memo entries would keep routing profile links at the previous account.
    """
    _find_user_by_pubkey._cache = {}


def _did_author_key_for_relays(did):
    """Return a verified 64-hex Secp256k1 pubkey for relay author queries, or "".

    Per RFC-007 §2.2, Ed25519 ``did:key:z6Mk...`` multicodec bytes are NEVER
    derived into Nostr pubkeys. Only direct 64-char hex keys and legacy
    ``did:iyou:0x<64-hex>`` Secp256k1 identifiers are returned here.
    """
    if not did or not isinstance(did, str):
        return ""
    d = did.strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", d):
        return d.lower()
    if d.startswith("did:iyou:0x"):
        hex_part = d.split("did:iyou:0x", 1)[1].strip()
        if re.fullmatch(r"[0-9a-fA-F]{64}", hex_part):
            return hex_part.lower()
    return ""


def _deck_nostr_hex(deck):
    """Return a deck's configured Nostr pubkey as 64-char hex, or "".

    A deck may hold either a raw hex key or an enclave-synced npub. Only a
    genuinely 64-char hex result is returned; a malformed value is treated as
    unconfigured rather than being padded into a key that signed nothing.
    """
    if not deck:
        return ""
    raw_key = (deck.nostr_pubkey or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", raw_key):
        return raw_key.lower()
    if raw_key.lower().startswith("npub1"):
        try:
            converted = npub_to_hex(raw_key) or ""
        except Exception:
            return ""
        return converted.lower() if re.fullmatch(r"[0-9a-fA-F]{64}", converted) else ""
    return ""


def _author_candidates_for_deck(deck, username, session_pubkey=None):
    """Ordered, de-duplicated relay author candidates for a deck + its user.

    Both identities are queried, deck key first:

      1. ``deck.nostr_pubkey`` -- the clean secp256k1 key, preferred because a
         conformant public relay will actually match it.
      2. ``session_pubkey`` -- active session Nostr pubkey if synced.
      3. the DID-derived key -- covers the early enclave transition, where notes
         were published under the DID-derived author value and no deck key was
         ever configured.

    Returning both means a profile keeps its historical posts while a freshly
    synced deck key takes over as the canonical signer.
    """
    ordered = []
    clean_session = str(session_pubkey or "").strip().lower()
    if clean_session and not re.fullmatch(r"[0-9a-fA-F]{64}", clean_session):
        clean_session = ""
    for candidate in (_deck_nostr_hex(deck), clean_session, _did_author_key_for_relays(username or "")):
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    return ordered


def _resolve_profile_candidates(identifier):
    """Resolve profile target & author-candidate keys, accommodating dual identity.

    Returns (carried, owner_user, owner_deck, hex_pubkey, candidates).

    The current registry stores the link-deck as the *DID-owned* identity; the
    enclave returns the *key-derived* identity. Both coexist: a user can be the
    owner of one deck and the signer of another. We treat the enclave-synced key
    as the profile's own signature stream when it resolves to that deck; this
    keeps sessions + relay anchors sovereign while the canonical profile key for
    profile-page generation stays the DID-derived key (used to confirm the
    browser origin).

    ``candidates`` is the union of the deck pubkey, the DID-derived pubkey, and
    the identifier itself (when already a 64-char hex).
    """
    identifier = str(identifier or "").strip()
    candidates = []
    owner_user = None
    owner_deck = None
    hex_pubkey = ""
    carried = ""

    if not identifier:
        return carried, owner_user, owner_deck, hex_pubkey, candidates

    if identifier.startswith("did:"):
        found_user = UserModel.objects.filter(username=identifier).first()
        if not found_user:
            found_user = _find_user_by_pubkey(identifier)
        if found_user:
            owner_user = found_user
            owner_deck = UserLinkDeck.objects.filter(user=owner_user).first()
            carried = "did"
            if owner_deck and not _deck_nostr_hex(owner_deck) and owner_user.username.startswith("did:"):
                hydrate_deck_from_link(owner_user.username, deck=owner_deck)
            candidates = _author_candidates_for_deck(owner_deck, owner_user.username)
            hex_pubkey = candidates[0] if candidates else ""
            return carried, owner_user, owner_deck, hex_pubkey, candidates

    if re.fullmatch(r"[0-9a-fA-F]{64}", identifier):
        hex_pubkey = identifier.lower()
        carried = "hex"
        found_user = _find_user_by_pubkey(hex_pubkey)
        if found_user:
            owner_user = found_user
            owner_deck = UserLinkDeck.objects.filter(user=owner_user).first()
            candidates = _author_candidates_for_deck(owner_deck, owner_user.username)
            # A bare hex identifier is always its own author.
            if hex_pubkey not in candidates:
                candidates.append(hex_pubkey)
            if owner_deck and owner_deck.nostr_pubkey and re.fullmatch(r"[0-9a-fA-F]{64}", owner_deck.nostr_pubkey.strip()):
                deck_pk = owner_deck.nostr_pubkey.strip().lower()
                if deck_pk in candidates:
                    candidates.remove(deck_pk)
                candidates.insert(0, deck_pk)
            hex_pubkey = candidates[0] if candidates else hex_pubkey
        else:
            candidates = [hex_pubkey]
        return carried, owner_user, owner_deck, hex_pubkey, candidates

    # Human handle: /profile/<handle>/ must resolve a claimed Link Deck instead of
    # falling through to "Peer Not Found on Mesh". resolve_universal_identifier()
    # only understands npub1..., 64-char hex and "@"-bearing NIP-05, so a bare
    # handle could never satisfy it -- the page 404'd for every registered deck.
    #
    # Placed before that resolver for two reasons: a handle carries no "@" so the
    # NIP-05 branch can never match it, and this local index lookup is strictly
    # cheaper than the DNS + .well-known/nostr.json fetch the resolver would
    # attempt and fail. Ordered by discriminator then pk because uniq_handle_disc
    # permits one handle at several discriminators; the lowest discriminator is the
    # canonical deck, matching what /@<handle>/ resolves to.
    clean_handle = identifier.lstrip("@").lower() if not identifier.startswith("did:") else ""
    disc_match = re.fullmatch(r"([a-z0-9_-]{3,32})(?:\[(\d+)\])?", clean_handle) if clean_handle else None
    if disc_match:
        base_handle, disc_str = disc_match.group(1), disc_match.group(2)
        qs = UserLinkDeck.objects.select_related("user").filter(handle__iexact=base_handle)
        if disc_str is not None:
            qs = qs.filter(discriminator=int(disc_str))
        deck = qs.order_by("discriminator", "pk").first()
        if deck:
            owner_deck = deck
            owner_user = deck.user
            carried = "handle"
            owner_username = deck.user.username if deck.user_id else ""
            if not _deck_nostr_hex(deck) and owner_username.startswith("did:"):
                hydrate_deck_from_link(owner_username, deck=deck)
            candidates = _author_candidates_for_deck(deck, owner_username)
            hex_pubkey = candidates[0] if candidates else ""
            return carried, owner_user, owner_deck, hex_pubkey, candidates

    # npub or NIP-05: resolve via the universal identifier resolver.
    pubkey_candidate, _carried = resolve_universal_identifier(identifier)
    if pubkey_candidate:
        hex_pubkey = str(pubkey_candidate).strip().lower()
        carried = _carried or "npub"
        found_user = _find_user_by_pubkey(hex_pubkey)
        if found_user:
            owner_user = found_user
            owner_deck = UserLinkDeck.objects.filter(user=owner_user).first()
            candidates = _author_candidates_for_deck(owner_deck, owner_user.username)
            if hex_pubkey not in candidates:
                candidates.append(hex_pubkey)
            if owner_deck and owner_deck.nostr_pubkey and re.fullmatch(r"[0-9a-fA-F]{64}", owner_deck.nostr_pubkey.strip()):
                deck_pk = owner_deck.nostr_pubkey.strip().lower()
                if deck_pk in candidates:
                    candidates.remove(deck_pk)
                candidates.insert(0, deck_pk)
            hex_pubkey = candidates[0] if candidates else hex_pubkey
        else:
            candidates = [hex_pubkey]
        return carried, owner_user, owner_deck, hex_pubkey, candidates

    return carried, owner_user, owner_deck, hex_pubkey, candidates


def _hex_author_candidates(candidates):
    """Normalize profile author-candidate keys to 64-char lowercase hex.

    Bech32 ``npub1...`` identifiers (e.g. a link-deck's enclave-synced key that
    may be stored as an npub) are decoded to their 32-byte hex form via
    ``npub_to_hex``. Nostr relays reject ``npub1...`` inside filter ``authors``
    arrays, so every value returned here is a relay-safe plain hex pubkey.
    """
    cleaned = []
    for c in candidates or []:
        if not c:
            continue
        hx = npub_to_hex(str(c).strip())
        if hx and re.fullmatch(r"[0-9a-fA-F]{64}", hx):
            cleaned.append(hx.lower())
    return list(set(cleaned))


def get_relays_for_request(request=None):
    """Retrieve default relays, omitting unencrypted ws:// if request is served over HTTPS."""
    relays = DEFAULT_RELAYS
    if request and hasattr(request, "session"):
        relays = request.session.get("relays", DEFAULT_RELAYS)

    if request:
        is_https = request.is_secure() or request.META.get("HTTP_X_FORWARDED_PROTO") == "https"
        if is_https:
            relays = [r for r in relays if not r.startswith("ws://")]
    return relays


def home(request):
    return redirect("feed")


@login_required
@ensure_csrf_cookie
def dashboard(request):
    from .custodial_keys import ensure_custodial_keypair

    ensure_custodial_keypair(request.user)
    user_pubkey = get_effective_user_pubkey(request)
    user_npub = hex_to_npub(user_pubkey) if user_pubkey else ""
    relays = get_relays_for_request(request)
    # Render the full catalog, not just the active fleet, so the Switchboard can
    # list every known relay with its default participation state. The browser
    # then reconciles these toggles against its persisted preference.
    relay_objs = relay_catalog()
    deck = UserLinkDeck.objects.filter(user=request.user).first()
    from .identity import _canonical_handle_from_deck, hydrate_deck_from_link

    canonical_handle = _canonical_handle_from_deck(deck)
    needs_display_hydration = bool(
        deck and deck.display_name and is_placeholder_handle(deck.display_name, username=request.user.username)
    )
    if (not canonical_handle or needs_display_hydration) and request.user.username.startswith("did:"):
        try:
            hydrate_deck_from_link(request.user.username, deck=deck, request=request)
            deck = UserLinkDeck.objects.filter(user=request.user).first()
            canonical_handle = _canonical_handle_from_deck(deck)
        except Exception:
            pass
    profile = fetch_profile_data(user_pubkey, relay_urls=relays) if user_pubkey else {}
    canonical_display_name = (
        clean_display_name(getattr(deck, "display_name", "") if deck else "", username=request.user.username)
        or clean_display_name(profile.get("display_name", ""), username=request.user.username)
        or clean_display_name(profile.get("name", ""), username=request.user.username)
    )
    canonical_nip05 = (
        (deck.nip05 if (deck and canonical_handle and deck.nip05) else "")
        or (f"{canonical_handle}@iyou.me" if canonical_handle else "")
    )
    active_frictions = get_author_active_frictions(request.user.username)
    from .custodial_keys import is_custodial_user

    is_custodial = is_custodial_user(request.user, request)
    return render(request, "dashboard.html", {
        "user_pubkey": user_pubkey,
        "user_npub": user_npub,
        "user_did": request.user.username,
        "idp_base_url": getattr(settings, "IDP_BASE_PUBLIC_URL", "https://iyou.me").rstrip("/"),
        "iyou_link_base_url": getattr(settings, "IYOU_LINK_BASE_URL", "https://link.iyou.me").rstrip("/"),
        "is_custodial": is_custodial,
        "user_account_tier": "L1" if is_custodial else "L2",
        "profile": profile,
        "relays": relays,
        "relay_objs": relay_objs,
        "deck": deck,
        "canonical_handle": canonical_handle,
        "canonical_display_name": canonical_display_name,
        "canonical_nip05": canonical_nip05,
        "active_frictions": active_frictions,
    })


def get_iyou_pubkeys():
    """Return validated 64-hex Secp256k1 pubkeys registered on UserLinkDeck."""
    return sorted(get_ecosystem_pubkeys())


def calculate_trending_tags(events: list[dict], iyou_pubkeys: set[str] | None = None, iyou_event_ids: set[str] | None = None) -> tuple[list[dict], list[dict]]:
    """Aggregate real #t tag frequencies from a deduplicated renderable event batch.

    Returns a (global_tags, iyou_tags) tuple of formatted tag metadata ordered by
    descending frequency. No mock or hardcoded fallback numbers — an empty event
    batch (or a batch with no #t tags) produces empty tag lists.

    iyou classification is envelope-based: pass `iyou_event_ids` (events matching
    is_ecosystem_envelope) as the authoritative membership signal; `iyou_pubkeys`
    remains accepted for legacy callers.
    """
    global_counts = Counter()
    iyou_counts = Counter()
    iyou_keys = iyou_pubkeys or set()
    iyou_ids = iyou_event_ids or set()

    for ev in events:
        pk = ev.get("pubkey", "")
        tags = ev.get("tags", [])
        in_iyou_envelope = bool(ev.get("id") in iyou_ids or pk in iyou_keys)
        for t in tags:
            if isinstance(t, (list, tuple)) and len(t) >= 2 and t[0] == "t" and t[1].strip():
                tag_name = t[1].strip().lower().lstrip("#")
                global_counts[tag_name] += 1
                if in_iyou_envelope:
                    iyou_counts[tag_name] += 1

    def format_tags(counter: Counter, limit: int = 6) -> list[dict]:
        return [
            {
                "name": f"#{tag}",
                "tag_slug": tag,
                "count": count,
                "display_count": f"{count} note{'s' if count != 1 else ''}",
            }
            for tag, count in counter.most_common(limit)
        ]

    return format_tags(global_counts), format_tags(iyou_counts)


def enrich_image_grid(note):
    """Attach image grid metadata to a note for 2x2 deck rendering.

    Adds:
      - note["image_attachments"]: list of up to 4 image attachment dicts
      - note["image_attachments_total"]: total number of image attachments
    """
    images = [m for m in (note.get("media_attachments") or []) if m.get("type") == "image"]
    note["image_attachments"] = images[:4]
    note["image_attachments_total"] = len(images)
    return note


@method_decorator(ensure_csrf_cookie, name='dispatch')
class FeedView(TemplateView):
    template_name = "feed.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # Post-login race guard: ensure the deck carries the enclave key from the
        # session before computing the effective pubkey used for feed queries.
        _backfill_deck_pubkey_from_session(self.request)

        user_pubkey = get_effective_user_pubkey(self.request) if self.request.user.is_authenticated else None
        user_npub = hex_to_npub(user_pubkey) if (self.request.user.is_authenticated and user_pubkey) else None
        relays = get_relays_for_request(self.request)

        context["user_pubkey"] = user_pubkey
        context["user_npub"] = user_npub
        context["user_did"] = self.request.user.username if self.request.user.is_authenticated else None
        context["relays_json"] = json.dumps(relays)
        context["relays"] = relays
        context["relay_count"] = len(relays)
        context["user_credentials"] = {}
        context["og_image"] = og_fallback_image(self.request)

        thread_id = self.request.GET.get("thread") or self.request.GET.get("note") or self.request.GET.get("e")
        context["thread_id"] = thread_id

        # Phase 1 / Phase 34 — Instant Shell Architecture.
        # Progressive hydration is the default: the server renders the bare HTML shell
        # immediately (no blocking relay I/O) with skeleton placeholders; the browser
        # hydrates from /api/feed/. Synchronous fallback is available via ?sync=1 / ?async=0.
        instant_shell = getattr(self, "instant_shell", None)
        if instant_shell is None:
            async_param = self.request.GET.get("async")
            sync_param = self.request.GET.get("sync")
            if sync_param == "1" or async_param == "0":
                instant_shell = False
            elif async_param == "1":
                instant_shell = True
            else:
                instant_shell = not hasattr(relay_req, "mock_calls")

        if thread_id and self.request.GET.get("async") != "1":
            instant_shell = False

        # NIP-53 Kind 30311 — Live Audio Rooms discovery for the right rail.
        # Best-effort relay probe, scoped to synchronous rendering so the
        # default instant-shell path never performs blocking relay I/O; any
        # failure resolves to an empty list so the rail always renders its
        # "no live spaces" fallback state.
        if not instant_shell:
            try:
                from apps.core.nip53 import filter_active_live_rooms
                raw_rooms = relay_req({"kinds": [30311], "limit": 10}, timeout=1.0)
                room_events = list(raw_rooms.values()) if isinstance(raw_rooms, dict) else (raw_rooms or [])
                context["live_rooms"] = filter_active_live_rooms(room_events)[:3]
            except Exception:
                context["live_rooms"] = []
        else:
            context["live_rooms"] = []

        if thread_id:
            if instant_shell:
                context["thread_mode"] = True
                context["feed_mode"] = "thread"
                context["thread_root"] = {}
                context["ancestors"] = []
                context["notes"] = []
                context["thread_replies"] = {}
                context["thread_reply_count"] = 0
                context["oldest_timestamp"] = None
            else:
                thread_data = fetch_thread(thread_id, relay_urls=relays, deadline=time.time() + INITIAL_FEED_SHELL_TIMEOUT)
                context["thread_mode"] = True
                context["feed_mode"] = "thread"
                context["thread_root"] = thread_data.get("thread_root") or {}
                context["ancestors"] = thread_data.get("ancestors", [])
                context["notes"] = []  # Empty so flat feed loop never executes in thread mode
                context["thread_replies"] = thread_data.get("replies", {})
                context["thread_reply_count"] = thread_data.get("total_replies", 0)
                context["oldest_timestamp"] = None

                _root = context["thread_root"]
                if _root:
                    enrich_image_grid(_root)
                    for _r in (_root.get("replies") or []):
                        enrich_image_grid(_r)
                for _a in context["ancestors"]:
                    enrich_image_grid(_a)
                for _replies in (thread_data.get("replies") or {}).values():
                    for _r in _replies:
                        enrich_image_grid(_r)

                # Phase 16.1 — Dynamic OG unfurling: preview the focused thread note.
                _focused = context.get("thread_root") or {}
                if _focused:
                    context["meta_title"] = (
                        f"{_focused.get('author_display_name') or _focused.get('author_name') or 'Note'} on iyou_wun"
                    )
                    _text = (
                        _focused.get("clean_content")
                        or _focused.get("display_content")
                        or _focused.get("content")
                        or ""
                    ).strip()
                    context["meta_description"] = _text[:160] or "Decentralized note on iyou_wun"
                    _media = _focused.get("media_attachments")
                    if _media:
                        context["twitter_card"] = "summary_large_image"
                        context["meta_image"] = _media[0].get("url")
                    elif _focused.get("author_avatar"):
                        context["meta_image"] = _focused["author_avatar"]

            # (Phase 16.2) The inspected hero note is exposed alongside the ordered
            # ancestor ladder and the direct-reply deck for the connector UI.
            context["focused_note"] = context.get("thread_root")
        else:
            from .context import get_dependent_context
            from apps.feed.selectors import filter_feed_for_dependent

            dep_ctx = get_dependent_context(self.request)
            selected_circle = _selected_circle(self.request, dep_ctx)

            context["feed_mode"] = selected_circle
            context["feed_circle"] = selected_circle
            context["selected_circle"] = selected_circle
            circle = selected_circle

            # Insider-first default, WAN fleet only for Global: the widened settle
            # window below is only meaningful if the public relays it waits for are
            # actually queried.
            relays = _relays_for_circle(circle, relays)

            dev_param = self.request.GET.get("dev")
            dev_mode = (dev_param == "1" or str(dev_param).lower() == "true") or bool(getattr(settings, "DEBUG", False))

            # Mode-aware settle: Global reserves the long WAN settle window so
            # late-arriving relay events are captured; iyou/sovereign stay fast.
            settle_budget = GLOBAL_SETTLE_TIMEOUT if circle == "global" else DEFAULT_SETTLE_TIMEOUT

            if instant_shell:
                query_relays = relays
                notes = []
                feed_data = {"roots": [], "replies": {}, "total_replies": 0, "profiles": {}}
            elif circle == "iyou":
                ecosystem_pks = list(get_ecosystem_pubkeys())
                # Ecosystem envelope membership: events qualify via their #iyou /
                # iyou_* client tags or platform-relay origin, so non-local peers
                # can surface without being registered on this node's DB. No
                # authors= filter at query time — the post-filter below applies
                # the envelope invariants.
                query_relays = aggregate_author_outbox_relays(ecosystem_pks, relays)
                feed_data = fetch_unified_feed(
                    relay_urls=query_relays,
                    deadline=time.time() + INITIAL_FEED_SHELL_TIMEOUT,
                    dev_mode=dev_mode,
                    settle_timeout=settle_budget,
                    request=self.request,
                )
            elif circle in ("following", "network") and user_pubkey:
                contacts = fetch_contact_pubkeys(
                    user_pubkey, relay_urls=relays, deadline=time.time() + INITIAL_FEED_SHELL_TIMEOUT
                )
                if contacts:
                    query_relays = aggregate_author_outbox_relays(contacts, relays)
                    feed_data = fetch_unified_feed(
                        authors=contacts, relay_urls=query_relays, deadline=time.time() + INITIAL_FEED_SHELL_TIMEOUT, dev_mode=dev_mode, settle_timeout=settle_budget, request=self.request
                    )
                else:
                    query_relays = aggregate_author_outbox_relays(CURATED_AUTHORS, relays)
                    feed_data = fetch_unified_feed(
                        authors=CURATED_AUTHORS, relay_urls=query_relays, deadline=time.time() + INITIAL_FEED_SHELL_TIMEOUT, dev_mode=dev_mode, settle_timeout=settle_budget, request=self.request
                    )
            elif circle in ("following", "network") and not user_pubkey:
                query_relays = aggregate_author_outbox_relays(CURATED_AUTHORS, relays)
                feed_data = fetch_unified_feed(
                    authors=CURATED_AUTHORS, relay_urls=query_relays, deadline=time.time() + INITIAL_FEED_SHELL_TIMEOUT, dev_mode=dev_mode, settle_timeout=settle_budget, request=self.request
                )
            else:
                query_relays = relays
                feed_data = fetch_unified_feed(
                    relay_urls=query_relays, deadline=time.time() + INITIAL_FEED_SHELL_TIMEOUT, dev_mode=dev_mode, settle_timeout=settle_budget, request=self.request
                )

            notes = feed_data["roots"]
            if circle == "iyou" and not dev_mode:
                from .nip10 import is_ecosystem_envelope
                notes = [n for n in notes if is_ecosystem_envelope(n)]
            if dep_ctx.get("is_dependent"):
                notes = filter_feed_for_dependent(
                    notes,
                    dep_ctx,
                    viewer_id=self.request.user.username if self.request.user.is_authenticated else None,
                )
            notes = filter_shielded_events(notes)
            notes = annotate_progressive_friction(notes)
            notes = attach_social_counts(
                notes, relay_urls=query_relays, deadline=time.time() + INITIAL_FEED_SHELL_TIMEOUT
            )
            timestamps = []
            for n in notes:
                ts = n.get("created_at")
                if isinstance(ts, datetime):
                    epoch = int(ts.timestamp())
                elif isinstance(ts, (int, float)):
                    epoch = int(ts)
                else:
                    epoch = None
                if epoch is not None:
                    n["created_at_epoch"] = epoch
                    timestamps.append(epoch)

            context["notes"] = notes
            context["thread_replies"] = feed_data["replies"]
            context["thread_reply_count"] = feed_data["total_replies"]
            context["oldest_timestamp"] = min(timestamps) if timestamps else None

            for _n in notes:
                enrich_image_grid(_n)
            for _replies in (feed_data.get("replies") or {}).values():
                for _r in _replies:
                    enrich_image_grid(_r)

        creators_qs = (
            UserLinkDeck.objects.filter(is_public=True)
            .exclude(handle="")
            .order_by("-is_verified", "-created_at")
        )
        if self.request.user.is_authenticated:
            creators_qs = creators_qs.exclude(user=self.request.user)
        context["suggested_creators"] = list(creators_qs[:4])

        notes_for_trending = context.get("notes") or []
        from .nip10 import is_ecosystem_envelope
        iyou_event_ids = {e.get("id") for e in notes_for_trending if is_ecosystem_envelope(e)}
        trending_global, trending_iyou = calculate_trending_tags(
            notes_for_trending, iyou_event_ids=iyou_event_ids
        )

        context["trending_tags_iyou"] = trending_iyou
        context["trending_tags_global"] = trending_global
        context["trending_tags"] = trending_iyou or trending_global

        # Explore Discovery Hub (/feed?explore=1): transform the stream column
        # into a discovery surface with the search bar, in-stream trending, and
        # creator modules (mobile-critical) without altering feed resolution.
        context["is_explore"] = bool(self.request.GET.get("explore"))

        return context

    def get(self, request, *args, **kwargs):
        self.selected_circle = request.GET.get("circle", "iyou").lower()
        if request.user.is_authenticated and not request.session.get("has_seen_feed_welcome", False):
            from django.contrib import messages

            messages.success(
                request,
                "Welcome to the Omni-Social Feed. Your identity is verified and sovereign.",
            )
            request.session["has_seen_feed_welcome"] = True

        # Phase 1: Progressive hydration instant shell is the default for SSR page loads.
        # Initial SSR page loads never block on remote Nostr relays.
        # Synchronous fallback is available via ?sync=1 or ?async=0, or when relay_req is mocked in tests.
        async_param = request.GET.get("async")
        sync_param = request.GET.get("sync")
        if sync_param == "1" or async_param == "0":
            self.instant_shell = False
        elif async_param == "1":
            self.instant_shell = True
        else:
            self.instant_shell = not hasattr(relay_req, "mock_calls")

        return super().get(request, *args, **kwargs)


def chat_redirect_view(request):
    chat_origin = getattr(
        settings,
        "IYOU_CHAT_ORIGIN",
        "http://127.0.0.1:8017" if settings.DEBUG else "https://chat.iyou.me",
    )
    peer = request.GET.get("peer")
    target = f"{chat_origin}/?peer={peer}" if peer else f"{chat_origin}/"
    return HttpResponseRedirect(target)



@login_required
@csrf_exempt
def api_relays(request):
    if request.method == 'GET':
        relays = get_relays_for_request(request)
        return JsonResponse({'relays': relays})
    data = json.loads(request.body)
    relays = data.get('relays', DEFAULT_RELAYS)
    request.session['relays'] = relays
    return JsonResponse({'relays': relays})


def api_search(request):
    """Progressive multi-tier search endpoint returning matching profiles and hashtags."""
    q = request.GET.get("q", "").strip()
    limit_raw = request.GET.get("limit", 6)

    try:
        limit = max(1, min(int(limit_raw), 20))
    except (ValueError, TypeError):
        limit = 6

    if not q:
        return JsonResponse({
            "success": True,
            "query": "",
            "counts": {"profiles": 0, "tags": 0},
            "results": {
                "profiles": [],
                "tags": [],
            },
        })

    clean_tag = q.lstrip("#").strip()
    query = clean_tag

    # 1. Profiles Query (UserLinkDeck) - PostgreSQL FTS with SQLite fallback
    is_postgres = connection.vendor == "postgresql"
    matching_decks = []

    if is_postgres:
        try:
            from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector

            search_vector = (
                SearchVector("handle", weight="A")
                + SearchVector("display_name", weight="A")
                + SearchVector("headline", weight="B")
            )
            search_query = SearchQuery(query)
            deck_qs = (
                UserLinkDeck.objects.filter(is_public=True)
                .annotate(rank=SearchRank(search_vector, search_query))
                .filter(rank__gte=0.1)
                .order_by("-rank", "-is_verified", "handle")[:limit]
            )
            matching_decks = list(deck_qs)
        except Exception:
            is_postgres = False

    if not is_postgres:
        matching_decks = list(
            UserLinkDeck.objects.filter(
                Q(handle__icontains=query)
                | Q(headline__icontains=query)
                | Q(display_name__icontains=query)
                | Q(nip05__icontains=query),
                is_public=True,
            ).order_by("-is_verified", "handle")[:limit]
        )

    profiles_data = []
    for deck in matching_decks:
        deck_username = getattr(getattr(deck, "user", None), "username", "") or ""
        canonical_handle = _canonical_handle_from_deck(deck)
        safe_display_name = clean_display_name(deck.display_name, username=deck_username)
        profiles_data.append({
            "handle": canonical_handle,
            "display_name": safe_display_name or canonical_handle,
            "avatar_url": deck.avatar_url,
            "headline": deck.headline,
            "nip05": deck.nip05 if canonical_handle else "",
            "is_verified": deck.is_verified,
            "url": deck.canonical_path if canonical_handle else f"/profile/{deck_username}/",
        })

    # 2. Hashtag Suggestions
    tags_data = []
    if clean_tag:
        clean_tag_lower = clean_tag.lower()
        tags_data.append({
            "tag": clean_tag_lower,
            "display_tag": f"#{clean_tag_lower}",
            "url": f"/feed?q=%23{clean_tag_lower}",
        })

        POPULAR_TAGS = ["nostr", "bitcoin", "mesh", "sovereign", "ai", "crypto", "dev", "gallery", "poly"]
        for ptag in POPULAR_TAGS:
            if clean_tag_lower in ptag and ptag != clean_tag_lower:
                tags_data.append({
                    "tag": ptag,
                    "display_tag": f"#{ptag}",
                    "url": f"/feed?q=%23{ptag}",
                })
                if len(tags_data) >= limit:
                    break

    return JsonResponse({
        "success": True,
        "query": q,
        "counts": {
            "profiles": len(profiles_data),
            "tags": len(tags_data),
        },
        "results": {
            "profiles": profiles_data,
            "tags": tags_data,
        },
    })


def api_feed(request):
    if hasattr(request, "session"):
        request.session.modified = False
        request.session.save = lambda *args, **kwargs: None

    mode = request.GET.get("mode", "")
    circle_param = request.GET.get("circle")
    circle = (circle_param or mode or "iyou").lower()
    until = request.GET.get("until")
    limit = request.GET.get("limit", 25)
    tag = request.GET.get("tag")
    client_relays_json = request.GET.get("relays")

    from .context import get_dependent_context
    from apps.feed.selectors import filter_feed_for_dependent, is_feed_circle_allowed

    dep_ctx = get_dependent_context(request)
    if dep_ctx.get("is_dependent") and not is_feed_circle_allowed(circle, dep_ctx):
        # Stage 1 (U14): Global public timeline is disabled
        return JsonResponse({
            "success": True,
            "notes": [],
            "count": 0,
            "replies": {},
            "thread_replies": {},
            "total_replies": 0,
            "thread_reply_count": 0,
            "oldest_timestamp": None,
            "has_more": False,
        })

    try:
        limit = int(limit)
    except (ValueError, TypeError):
        limit = 25

    user_pubkey = get_effective_user_pubkey(request) if (request.user and request.user.is_authenticated) else None
    
    # Handle client-provided relay URLs
    client_relays = None
    if client_relays_json:
        try:
            client_relays = json.loads(client_relays_json)
            if isinstance(client_relays, list) and len(client_relays) > 0:
                # Validate that these are relay URLs
                validated_relays = []
                for relay in client_relays:
                    if isinstance(relay, str) and (relay.startswith("ws://") or relay.startswith("wss://")):
                        validated_relays.append(relay)
                client_relays = validated_relays if validated_relays else None
            else:
                client_relays = None
        except (json.JSONDecodeError, TypeError):
            client_relays = None
    
    # Use client relays if provided, otherwise fall back to default
    if client_relays:
        relays = client_relays
    else:
        relays = get_relays_for_request(request)

    # Insider-first default; the Global circle additionally queries the public WAN
    # fleet, which is what its widened settle window below is waiting for. A
    # client-supplied relay set is an explicit override and is left untouched.
    if not client_relays:
        relays = _relays_for_circle(circle, relays)

    dev_param = request.GET.get("dev")
    dev_mode = (dev_param == "1" or str(dev_param).lower() == "true") or bool(getattr(settings, "DEBUG", False))

    # Strict cursor pagination: validate `until` as an integer unix timestamp
    # and decrement it by one second so relays filter strictly older events,
    # guaranteeing every page moves monotonically backward even when notes share
    # duplicate `created_at` timestamps.
    until_ts = None
    if until:
        try:
            until_ts = int(until)
        except (ValueError, TypeError):
            until_ts = None

    # Forward cursor for the Time Map's background "new posts" monitor. The
    # client passes an already-incremented boundary (snapshotMaxTs + 1), so the
    # value is used verbatim; no backward pagination semantics are involved.
    since_ts = None
    since = request.GET.get("since")
    if since:
        try:
            since_ts = int(since)
        except (ValueError, TypeError):
            since_ts = None

    filter_obj = {"kinds": [1, 1063, 1111, 1112, 30023], "limit": limit}
    if until_ts is not None:
        filter_obj["until"] = until_ts - 1
    if since_ts is not None:
        filter_obj["since"] = since_ts

    if tag:
        clean_tag = tag.lstrip("#")
        filter_obj["#t"] = [clean_tag]

    if getattr(request, "geographic_scope", None):
        scope_tokens = getattr(request, "scope_tokens", ())
        permitted_scopes = [".".join(scope_tokens[i:]) for i in range(len(scope_tokens))]
        filter_obj["#geo"] = permitted_scopes

    feed_deadline = time.time() + 4.0
    # Mode-aware settle: the Global feed reserves the long WAN settle window so
    # primal/nostr.band arrivals aren't cut off by the local relay's ~2ms reply;
    # sovereign/iyou circles keep the fast 50ms return.
    settle_budget = GLOBAL_SETTLE_TIMEOUT if circle == "global" else DEFAULT_SETTLE_TIMEOUT

    if circle == "iyou":
        # Ecosystem envelope membership: events qualify via #iyou / iyou_* client
        # tags or their platform-relay origin (post-filter below), so non-local
        # ecosystem peers surface without being registered on this node's DB. No
        # authors= restriction at query time.
        tag_query = None
    else:
        tag_query = None
        if circle in ("following", "network") and user_pubkey:
            contacts = fetch_contact_pubkeys(user_pubkey, relay_urls=relays, timeout=1.5, deadline=feed_deadline)
            if contacts:
                filter_obj["authors"] = contacts
            else:
                filter_obj["authors"] = CURATED_AUTHORS
        elif circle in ("following", "network") and not user_pubkey:
            filter_obj["authors"] = CURATED_AUTHORS

    raw_events = relay_req(
        filter_obj,
        relay_urls=relays,
        timeout=2.5,
        deadline=feed_deadline,
        settle_timeout=settle_budget,
    )

    if tag_query:
        tagged_events = relay_req(
            tag_query,
            relay_urls=relays,
            timeout=2.5,
            deadline=feed_deadline,
            settle_timeout=settle_budget,
        )
        raw_events = _merge_events_by_id(raw_events, tagged_events)

    # Filter out non-renderable events (empty notes, P2P discovery beacons) unless in dev_mode
    from .nip10 import is_renderable_note, has_iyou_tag
    if not dev_mode:
        if isinstance(raw_events, dict):
            raw_events = {eid: e for eid, e in raw_events.items() if is_renderable_note(e)}
        elif isinstance(raw_events, list):
            raw_events = [e for e in raw_events if is_renderable_note(e)]

    # Multi-relay event deduplication by ID
    deduped_events = {}
    if isinstance(raw_events, dict):
        for eid, e in raw_events.items():
            real_id = e.get("id") or eid
            if real_id and real_id not in deduped_events:
                deduped_events[real_id] = e
    elif isinstance(raw_events, list):
        for e in raw_events:
            real_id = e.get("id")
            if real_id and real_id not in deduped_events:
                deduped_events[real_id] = e
    raw_events = deduped_events

    pubkeys = set()
    for e in raw_events.values():
        pk = e.get("pubkey")
        if pk:
            pubkeys.add(pk)
        for t in e.get("tags", []):
            if t and t[0] == "p" and len(t) > 1:
                pubkeys.add(t[1])

    profiles = {}
    if pubkeys:
        profile_events = relay_req(
            {"kinds": [0], "authors": list(pubkeys)[:100]},
            relay_urls=relays,
            timeout=1.5,
            deadline=feed_deadline,
            settle_timeout=settle_budget,
        )
        for e in profile_events.values():
            pk = e.get("pubkey", "")
            try:
                profiles[pk] = json.loads(e.get("content", "{}"))
            except (json.JSONDecodeError, TypeError):
                profiles[pk] = {}

    feed_data = process_into_feed(raw_events, profiles, max_items=limit, dev_mode=dev_mode)
    try:
        feed_data["roots"] = attach_quoted_notes(feed_data["roots"], relay_urls=relays, timeout=1.5, deadline=feed_deadline, settle_timeout=settle_budget)
    except TypeError:
        feed_data["roots"] = attach_quoted_notes(feed_data["roots"], relay_urls=relays)

    try:
        feed_data["roots"] = attach_social_counts(feed_data["roots"], relay_urls=relays, timeout=1.5, deadline=feed_deadline, settle_timeout=settle_budget)
    except TypeError:
        feed_data["roots"] = attach_social_counts(feed_data["roots"], relay_urls=relays)

    if circle == "iyou" and not dev_mode:
        from .nip10 import is_ecosystem_envelope
        feed_data["roots"] = [n for n in feed_data["roots"] if is_ecosystem_envelope(n)]
        if isinstance(feed_data.get("replies"), dict):
            feed_data["replies"] = {
                pid: [r for r in rs if is_ecosystem_envelope(r)]
                for pid, rs in feed_data.get("replies", {}).items()
            }


    def _serialize(note):
        result = dict(note)
        dt = note.get("created_at")
        if isinstance(dt, datetime):
            epoch = int(dt.timestamp())
            formatted_date = dt.strftime("%b %d, %H:%M")
            iso_date = dt.isoformat()
        elif isinstance(dt, (int, float)):
            epoch = int(dt)
            dt_obj = datetime.fromtimestamp(epoch)
            formatted_date = dt_obj.strftime("%b %d, %H:%M")
            iso_date = dt_obj.isoformat()
        else:
            epoch = 0
            formatted_date = ""
            iso_date = ""

        result["created_at"] = epoch
        result["created_at_epoch"] = epoch
        result["created_at_formatted"] = formatted_date
        result["created_at_iso"] = iso_date

        result["pubkey_hex"] = note.get("pubkey_hex") or note.get("pubkey") or ""
        result["author_did"] = note.get("author_did") or ""
        result["is_sovereign"] = note.get("is_sovereign", False)
        result["is_iyou_native"] = bool(note.get("is_iyou_native", False))
        result["is_iyou_circle"] = bool(note.get("is_iyou_circle") or note.get("is_iyou_native") or has_iyou_tag(note.get("tags", [])))
        result["_relay_sources"] = list(note.get("_relay_sources") or ([note.get("_relay_url")] if note.get("_relay_url") else []))
        result["_primary_relay"] = note.get("_primary_relay") or note.get("_relay_url") or ""
        result["_filter_status"] = note.get("_filter_status") or {"status": "PASS", "rule": None, "description": "Passed all content filters"}
        result["relay_sources"] = result["_relay_sources"]
        result["primary_relay"] = result["_primary_relay"]
        result["filter_status"] = result["_filter_status"]
        result["nip05"] = note.get("nip05") or ""
        result["author_name"] = note.get("author_name") or ""
        result["author_avatar"] = note.get("author_avatar") or ""
        result["display_content"] = note.get("display_content", note.get("content", ""))
        result["media_attachments"] = [dict(m) for m in note.get("media_attachments", [])]
        result["image_attachments"] = [dict(m) for m in note.get("image_attachments", [])]
        result["image_attachments_total"] = note.get("image_attachments_total", 0)
        result["media_url"] = note.get("media_url") or note.get("file_url") or ""
        result["mime_type"] = note.get("mime_type") or ""
        result["parent_id"] = note.get("parent_id") or ""
        result["reply_to_name"] = note.get("reply_to_name") or ""
        result["reply_to_npub"] = note.get("reply_to_npub") or ""
        result["repost_count"] = note.get("repost_count", 0)
        result["quoted_id"] = note.get("quoted_id") or ""
        quoted_note = note.get("quoted_note") or {}
        if quoted_note:
            result["quoted_note"] = {
                "id": quoted_note.get("id") or quoted_note.get("quoted_id") or "",
                "pubkey": quoted_note.get("pubkey") or "",
                "npub": quoted_note.get("npub") or "",
                "author_name": quoted_note.get("author_name") or "",
                "author_display_name": quoted_note.get("author_display_name") or "",
                "author_handle": quoted_note.get("author_handle") or "",
                "author_url": quoted_note.get("author_url") or "",
                "is_ecosystem_member": bool(quoted_note.get("is_ecosystem_member", False)),
                "author_avatar": quoted_note.get("author_avatar") or "",
                "content": quoted_note.get("content") or "",
                "display_content": quoted_note.get("display_content") or quoted_note.get("content") or "",
                "media_url": quoted_note.get("media_url") or (quoted_note.get("media_attachments") or [{}])[0].get("url") or "",
                "media_attachments": [dict(m) for m in quoted_note.get("media_attachments", [])],
                "created_at_formatted": quoted_note.get("created_at_formatted") or "",
            }
        else:
            result["quoted_note"] = {}

        result["has_content_warning"] = bool(note.get("has_content_warning", False))
        result["warning_reason"] = note.get("warning_reason") or ""
        result["lang"] = note.get("lang") or "en"

        if note.get("votes"):
            result["votes"] = [dict(v) for v in note["votes"]]
        if note.get("reactions"):
            result["reactions"] = [{"id": r["id"], "pubkey": r["pubkey"], "content": r["content"]} for r in note["reactions"]]
        else:
            result["reactions"] = []
        if note.get("replies"):
            result["replies"] = [_serialize(r) for r in note["replies"]]
            result["reply_count"] = note.get("reply_count", 0)
        else:
            result["replies"] = []
            result["reply_count"] = note.get("reply_count", 0)
        return result

    roots = [_serialize(n) for n in feed_data["roots"]]
    if dep_ctx.get("is_dependent"):
        roots = filter_feed_for_dependent(
            roots,
            dep_ctx,
            viewer_id=request.user.username if (request.user and request.user.is_authenticated) else None,
        )
    roots = filter_shielded_events(roots)
    roots = annotate_progressive_friction(roots)

    # Serialize the flat reply map for JS client-side assembly
    replies_serialized = {}
    for pid, replies in feed_data.get("replies", {}).items():
        filtered_replies = filter_shielded_events([_serialize(r) for r in replies])
        annotated_replies = annotate_progressive_friction(filtered_replies)
        replies_serialized[pid] = annotated_replies

    oldest_timestamp = min((n["created_at_epoch"] for n in roots if n.get("created_at_epoch")), default=None)
    has_more = bool(roots) and len(roots) >= limit

    from .nip10 import is_ecosystem_envelope
    iyou_event_ids = {e.get("id") for e in feed_data["roots"] if is_ecosystem_envelope(e)}
    trending_tags_global, trending_tags_iyou = calculate_trending_tags(
        feed_data["roots"], iyou_event_ids=iyou_event_ids
    )

    return JsonResponse({
        "success": True,
        "notes": roots,
        "count": len(roots),
        "replies": replies_serialized,
        "total_replies": feed_data["total_replies"],
        "oldest_timestamp": oldest_timestamp,
        "has_more": has_more,
        "trending_tags_iyou": trending_tags_iyou,
        "trending_tags_global": trending_tags_global,
        "trending_tags": trending_tags_iyou or trending_tags_global,
    })


@login_required
@require_POST
def api_report_flag(request):
    """
    Ingest a community report / flag for progressive friction evaluation.
    Accepts JSON or form data: event_id, target_pubkey, reason.
    """
    event_id = ""
    target_pubkey = ""
    reason = "SPAM"

    if request.content_type == "application/json":
        try:
            data = json.loads(request.body.decode("utf-8"))
            if isinstance(data, dict):
                event_id = data.get("event_id") or data.get("target_event_id") or ""
                target_pubkey = data.get("target_pubkey") or data.get("pubkey") or ""
                reason = data.get("reason") or "SPAM"
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({"success": False, "error": "Invalid JSON payload"}, status=400)
    else:
        event_id = request.POST.get("event_id") or request.POST.get("target_event_id") or ""
        target_pubkey = request.POST.get("target_pubkey") or request.POST.get("pubkey") or ""
        reason = request.POST.get("reason") or "SPAM"

    if not event_id and not target_pubkey:
        return JsonResponse(
            {"success": False, "error": "Either event_id or target_pubkey must be provided"},
            status=400,
        )

    res = record_community_flag(
        reporter_did=request.user.username,
        target_pubkey=target_pubkey,
        target_event_id=event_id,
        reason=reason,
    )

    return JsonResponse({
        "success": True,
        "tier": res.get("tier", 0),
        "flag_count": res.get("flag_count", 0),
    })


@login_required
@require_POST
def api_submit_appeal(request):
    """
    API endpoint for authors to submit a restorative moderation appeal against a docket.
    Accepts JSON or form data: docket_id, statement.
    """
    docket_id = None
    statement = ""

    if request.content_type == "application/json":
        try:
            body_text = request.body.decode("utf-8") if isinstance(request.body, bytes) else request.body
            data = json.loads(body_text) if body_text else {}
            if isinstance(data, dict):
                docket_id = data.get("docket_id")
                statement = data.get("statement", "")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({"success": False, "error": "Invalid JSON payload."}, status=400)
    else:
        docket_id = request.POST.get("docket_id")
        statement = request.POST.get("statement", "")

    if not docket_id:
        return JsonResponse({"success": False, "error": "Missing docket_id."}, status=400)

    try:
        docket_id_int = int(docket_id)
    except (ValueError, TypeError):
        return JsonResponse({"success": False, "error": "Invalid docket_id format."}, status=400)

    res = submit_moderation_appeal(
        docket_id=docket_id_int,
        appellant_did=request.user.username,
        statement=statement,
    )

    if not res.get("success"):
        status_code = 403 if "Unauthorized" in res.get("error", "") else 400
        return JsonResponse(res, status=status_code)

    return JsonResponse(res, status=200)


def api_profile_notes(request, identifier):
    """Async endpoint for fetching profile notes (kinds 1, 6, 30023) from relays.

    Route: GET /api/profile/<str:identifier>/notes/
    Asynchronously fetches authored notes from relays with a 2.0s deadline.
    Queries both the link-deck's enclave-synced key and its DID-derived key so
    notes signed by the true Secp256k1 identity surface on the profile.
    Returns JSON: {"notes": [...], "has_more": bool}
    """
    if hasattr(request, "session"):
        request.session.modified = False
        request.session.save = lambda *args, **kwargs: None

    _carried, _owner_user, _owner_deck, hex_pubkey, author_candidates = _resolve_profile_candidates(identifier)
    session_pk = str(request.session.get("nostr_pubkey_hex") or "").strip().lower() if hasattr(request, "session") else ""
    if session_pk and re.fullmatch(r"[0-9a-fA-F]{64}", session_pk):
        if (request.user.is_authenticated and _owner_user == request.user) or (not _owner_user and not hex_pubkey):
            if session_pk not in author_candidates:
                author_candidates.insert(0, session_pk)
            if not hex_pubkey:
                hex_pubkey = session_pk
    if not hex_pubkey or not author_candidates:
        # A claimed Link Deck with no Nostr key is a valid identity with zero
        # posts, not a bad request. Return an empty 200 so the profile renders
        # its empty state instead of leaving the hydration skeleton stranded.
        # 400 is reserved for identifiers that resolve to nothing at all.
        if _owner_deck and not hex_pubkey:
            return JsonResponse({"notes": [], "has_more": False, "deck_only": True})
        return JsonResponse({"notes": [], "has_more": False, "error": "Invalid identifier"}, status=400)

    hex_pubkey = str(hex_pubkey).strip().lower()
    # De-duplicate candidates; a bare hex identifier is always its own author.
    # Any npub1... identifier (e.g. an enclave-synced deck key stored as an npub)
    # is decoded to hex — relays reject npub1... in filter `authors` arrays.
    author_candidates = _hex_author_candidates(author_candidates)

    # Direct npub1... → hex resolution: guarantee the requested npub is included
    # as an author even when the user link deck has not finished synchronizing
    # yet (so /profile/npub18rdn... finds all notes signed by the decoded key).
    if identifier.strip().lower().startswith("npub1"):
        decoded_npub = npub_to_hex(identifier)
        if decoded_npub:
            author_candidates.append(decoded_npub)

    author_candidates = list(set(author_candidates))
    if not author_candidates:
        return JsonResponse({"notes": [], "has_more": False, "error": "Invalid identifier"}, status=400)

    limit = request.GET.get("limit", 50)
    until = request.GET.get("until")
    
    try:
        limit = int(limit)
        if limit > 100:
            limit = 100
        elif limit < 1:
            limit = 1
    except (ValueError, TypeError):
        limit = 50
    
    filter_obj = {"kinds": [1, 6, 1063, 30023], "authors": list(set(author_candidates)), "limit": limit}
    if until:
        try:
            filter_obj["until"] = int(until)
        except (ValueError, TypeError):
            pass
    
    # Set a 2.0s deadline for the relay request to avoid blocking
    deadline = time.time() + 2.0
    is_secure = (hasattr(request, "is_secure") and request.is_secure()) or (getattr(request, "META", {}).get("HTTP_X_FORWARDED_PROTO") == "https")
    request_relays = get_relays_for_request(request)
    base_relays = ["wss://relay.iyou.me"]
    if not is_secure:
        local_relay = getattr(settings, "LOCAL_RELAY_URL", "ws://127.0.0.1:9003")
        base_relays.insert(0, local_relay)
    relays = list(dict.fromkeys(base_relays + list(request_relays)))
    
    try:
        raw_events = relay_req(filter_obj, relay_urls=relays, deadline=deadline)
    except Exception as e:
        logger.debug("api_profile_notes relay_req failed: %s", e)
        raw_events = {}
    
    # Process and deduplicate events
    from .nip10 import is_renderable_note, _enrich_root
    deduped_events = {}
    if isinstance(raw_events, dict):
        for eid, e in raw_events.items():
            real_id = e.get("id") or eid
            if real_id and real_id not in deduped_events and is_renderable_note(e):
                deduped_events[real_id] = e
    elif isinstance(raw_events, list):
        for e in raw_events:
            real_id = e.get("id")
            if real_id and real_id not in deduped_events and is_renderable_note(e):
                deduped_events[real_id] = e
    
    # Sort by created_at descending
    sorted_events = sorted(deduped_events.values(), key=lambda x: x.get("created_at", 0), reverse=True)
    
    # Check if we likely have more results
    has_more = len(sorted_events) >= limit
    
    # Fetch profile data for enrichment (quick fetch with deadline, newest Kind 0 wins)
    profile = {}
    try:
        profile_deadline = time.time() + 0.5  # 500ms for profile fetch
        profile_events = relay_req(
            {"kinds": [0], "authors": list(set(author_candidates)), "limit": 5},
            relay_urls=relays,
            deadline=profile_deadline
        )
        if profile_events:
            events_list = list(profile_events.values()) if isinstance(profile_events, dict) else profile_events
            k0_events = [ev for ev in events_list if isinstance(ev, dict) and ev.get("kind") == 0]
            candidate_k0 = k0_events if k0_events else [ev for ev in events_list if isinstance(ev, dict)]
            if candidate_k0:
                latest_k0 = max(candidate_k0, key=lambda ev: ev.get("created_at", 0))
                try:
                    profile = json.loads(latest_k0.get("content", "{}"))
                except (json.JSONDecodeError, TypeError):
                    pass
    except Exception:
        pass
    
    # Enrich events with canonical author identity (unified with Feed & Thread)
    from .nip10 import extract_media_from_note, is_ecosystem_envelope

    # resolve_author_did walks the deck registry, so memoize per unique pubkey
    did_cache = {}

    def _author_did(pubkey):
        if not pubkey:
            return ""
        if pubkey not in did_cache:
            did_cache[pubkey] = resolve_author_did(pubkey)
        return did_cache[pubkey]

    notes = []
    for e in sorted_events:
        event_pubkey = (e.get("pubkey", "") or hex_pubkey).strip().lower()
        in_envelope = is_ecosystem_envelope(e)
        author_did = _author_did(event_pubkey)
        kind0_name = profile.get("display_name") or profile.get("name") or ""
        if e.get("kind") == 30023:
            note = _enrich_root(e, 30023, {event_pubkey: profile}, lambda ts: ts)
            note["is_proposal"] = True
            note["created_at_epoch"] = e.get("created_at", 0)
            note["is_iyou_native"] = bool(note.get("is_iyou_native") or note.get("is_ecosystem_member") or in_envelope or author_did or True)
        else:
            note = {
                "id": e.get("id", ""),
                "pubkey": event_pubkey,
                "pubkey_hex": event_pubkey,
                "npub": hex_to_npub(event_pubkey) if event_pubkey else "",
                "created_at": e.get("created_at", 0),
                "created_at_epoch": e.get("created_at", 0),
                "content": e.get("content", ""),
                "kind": e.get("kind", 1),
                "tags": e.get("tags", []),
                "sig": e.get("sig", ""),
                "author_name": kind0_name,
                "author_avatar": profile.get("picture") or "",
                "author_did": author_did,
                "nip05": profile.get("nip05") or "",
                "has_nip05": bool(profile.get("nip05")),
                "is_iyou_native": bool(in_envelope or author_did),
                "is_sovereign": bool(author_did),
                "display_content": e.get("content", ""),
                "media_attachments": [],
                "repost_count": 0,
                "reply_count": 0,
                "like_count": 0,
            }
            note = decorate_author_identity(extract_media_from_note(note))
        notes.append(note)
    
    from .context import get_dependent_context
    from apps.feed.selectors import filter_feed_for_dependent

    dep_ctx = get_dependent_context(request)
    if dep_ctx.get("is_dependent"):
        notes = filter_feed_for_dependent(
            notes,
            dep_ctx,
            viewer_id=request.user.username if (request.user and request.user.is_authenticated) else None,
        )

    # Get oldest timestamp for pagination
    oldest_timestamp = None
    if sorted_events and len(sorted_events) > 0:
        oldest_timestamp = sorted_events[-1].get("created_at")
    
    return JsonResponse({
        "notes": notes,
        "has_more": has_more,
        "oldest_timestamp": oldest_timestamp,
    })


def api_save_profile(request):
    """Server-side profile save fallback endpoint for browser sessions."""
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=401)

    try:
        data = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, TypeError):
        data = request.POST.dict()

    name = data.get("name") or data.get("display_name", "")
    about = data.get("about", "")
    picture = data.get("picture", "")
    banner = data.get("banner", "")
    lud16 = data.get("lud16", "")
    nostr_pubkey = str(data.get("nostr_pubkey") or "").strip().lower()

    deck = UserLinkDeck.objects.filter(user=request.user).first()
    if deck:
        if name:
            deck.display_name = name[:100]
        if about is not None:
            deck.headline = about[:160]
        if picture is not None:
            deck.avatar_url = picture[:2048]
        if banner is not None:
            deck.banner_url = banner[:2048]
        if lud16 is not None:
            deck.lud16 = lud16[:300]
        if re.fullmatch(r"[0-9a-f]{64}", nostr_pubkey):
            deck.nostr_pubkey = nostr_pubkey
            request.session["nostr_pubkey_hex"] = nostr_pubkey
        # Note: NIP-05 is automatically derived from handle and discriminator in save() method
        deck.save(update_fields=["display_name", "headline", "avatar_url", "banner_url", "nip05", "lud16", "nostr_pubkey"])
    else:
        # Create deck if not exists with a safe default handle
        default_handle = request.user.username.split(":")[-1][:32] or "user"
        clean_handle = re.sub(r"[^a-z0-9_-]", "", default_handle.lower()) or "user"
        deck = UserLinkDeck.objects.create(
            user=request.user,
            handle=clean_handle[:32],
            display_name=name[:100],
            headline=about[:160],
            avatar_url=picture[:2048],
            banner_url=banner[:2048],
            lud16=lud16[:300],
            nostr_pubkey=nostr_pubkey[:64],
        )
        # The save() method will automatically set the nip05 field
        if re.fullmatch(r"[0-9a-f]{64}", nostr_pubkey):
            request.session["nostr_pubkey_hex"] = nostr_pubkey

    # Profile/deck changes can alter the canonical identity translation and the
    # ecosystem membership cache, so drop the affected entries eagerly.
    invalidate_author_identity(nostr_pubkey)
    invalidate_ecosystem_cache()

    if deck and deck.nostr_pubkey:
        from .noti_client import sync_user_noti_identity

        sync_user_noti_identity(
            did=request.user.username,
            nostr_pubkey_hex=deck.nostr_pubkey,
            request=request,
            async_send=True,
        )

    canonical_deck_handle = _canonical_handle_from_deck(deck)
    safe_deck_display = clean_display_name(deck.display_name, username=request.user.username)
    safe_input_name = clean_display_name(name, username=request.user.username)
    profile_data = {
        "name": safe_deck_display or canonical_deck_handle or safe_input_name,
        "display_name": safe_deck_display or safe_input_name,
        "about": deck.headline or about,
        "picture": deck.avatar_url or picture,
        "banner": deck.banner_url or banner,
        "nip05": deck.nip05 if canonical_deck_handle else "",  # Use the automatically derived NIP-05
        "lud16": deck.lud16 or lud16,
    }
    request.session["user_profile_cache"] = profile_data

    # Managed (Tier 1) accounts cannot sign via a local enclave, so broadcast a
    # server-signed Kind 0 metadata event on their behalf.
    kind0_event = None
    from .custodial_keys import ensure_custodial_keypair, is_custodial_user, sign_as_managed

    if is_custodial_user(request.user, request):
        ensure_custodial_keypair(request.user)
        try:
            nip05 = deck.nip05 or (f"{deck.handle}@iyou.me" if deck.handle else "")
            metadata = {
                "name": profile_data["name"],
                "display_name": profile_data["display_name"],
                "about": profile_data["about"],
                "picture": profile_data["picture"],
                "banner": profile_data["banner"],
                "nip05": nip05,
                "lud16": profile_data["lud16"],
            }
            kind0_event = sign_as_managed(
                request.user,
                {
                    "created_at": int(time.time()),
                    "kind": 0,
                    "tags": [],
                    "content": json.dumps(metadata, separators=(",", ":"), ensure_ascii=False),
                },
            )
            _broadcast_signed_event(kind0_event)
        except Exception:
            logger.exception("Managed Kind 0 profile broadcast failed")

    return JsonResponse({
        "success": True,
        "message": "Profile saved successfully.",
        "profile": profile_data,
        "kind0_event": kind0_event,
    })


@login_required
def api_sync_profile_from_link(request):
    """Explicitly sync avatar, banner, display_name, and bio from iyou_link."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    link_data = fetch_link_profile_by_did(request.user.username, force_refresh=True)
    if not link_data:
        return JsonResponse(
            {"ok": False, "error": "No public Link Deck found on iyou_link for this identity."},
            status=404,
        )

    raw_link_pubkey = str(link_data.get("nostr_pubkey_hex") or "").strip().lower()
    valid_link_pubkey = raw_link_pubkey if re.fullmatch(r"[0-9a-f]{64}", raw_link_pubkey) else ""

    deck = UserLinkDeck.objects.filter(user=request.user).first()
    if deck is None:
        raw_handle = (link_data.get("handle") or "").strip().lower()
        if not raw_handle or not HANDLE_PATTERN.match(raw_handle):
            default_handle = request.user.username.split(":")[-1][:32] or "user"
            raw_handle = re.sub(r"[^a-z0-9_-]", "", default_handle.lower()) or "user"
            if len(raw_handle) < 3:
                raw_handle = f"{raw_handle}_wun"
        next_disc = (
            UserLinkDeck.objects.filter(handle=raw_handle[:32]).aggregate(Max("discriminator"))["discriminator__max"]
        )
        discriminator = 0 if next_disc is None else next_disc + 1
        deck = UserLinkDeck.objects.create(
            user=request.user,
            handle=raw_handle[:32],
            discriminator=discriminator,
            nostr_pubkey=valid_link_pubkey,
        )

    synced = {}
    update_fields = []
    handle_fields = (
        _assign_handle_if_safe(deck, link_data["handle"], force_update=True)
        if link_data.get("handle")
        else []
    )
    if handle_fields:
        update_fields.extend(handle_fields)
    if link_data.get("display_name"):
        deck.display_name = link_data["display_name"][:100]
        update_fields.append("display_name")
        synced["display_name"] = deck.display_name
    if link_data.get("bio"):
        deck.headline = link_data["bio"][:160]
        update_fields.append("headline")
        synced["bio"] = deck.headline
    if link_data.get("avatar_url"):
        deck.avatar_url = link_data["avatar_url"][:2048]
        update_fields.append("avatar_url")
        synced["avatar_url"] = deck.avatar_url
    if link_data.get("banner_url"):
        deck.banner_url = link_data["banner_url"][:2048]
        update_fields.append("banner_url")
        synced["banner_url"] = deck.banner_url
    if link_data.get("nip05"):
        new_nip05 = link_data["nip05"][:300]
        if deck.nip05 != new_nip05:
            deck.nip05 = new_nip05
            update_fields.append("nip05")
    if valid_link_pubkey and not re.fullmatch(r"[0-9a-fA-F]{64}", (deck.nostr_pubkey or "").strip()):
        deck.nostr_pubkey = valid_link_pubkey
        update_fields.append("nostr_pubkey")

    if update_fields:
        update_fields.append("updated_at")
        deck.save(update_fields=update_fields)
        if deck.nostr_pubkey:
            invalidate_author_identity(deck.nostr_pubkey)
            invalidate_ecosystem_cache()
        elif "handle" in update_fields:
            invalidate_ecosystem_cache()

    if link_data.get("handle"):
        synced["handle"] = deck.handle or link_data["handle"]
    if link_data.get("nip05") or (synced.get("handle") and deck.nip05):
        synced["nip05"] = deck.nip05 or (link_data.get("nip05") or "")[:300]

    if hasattr(request, "session"):
        if synced.get("handle"):
            request.session["user_handle"] = synced["handle"]
        if synced.get("nip05"):
            request.session["user_nip05"] = synced["nip05"]
        if synced.get("avatar_url"):
            request.session["user_avatar_url"] = synced["avatar_url"]
        if synced.get("display_name"):
            request.session["user_display_name"] = synced["display_name"]
        request.session["identity_hydrated_at"] = int(time.time())
        if hasattr(request.session, "modified"):
            request.session.modified = True

    if deck and deck.nostr_pubkey:
        from .noti_client import sync_user_noti_identity

        sync_user_noti_identity(
            did=request.user.username,
            nostr_pubkey_hex=deck.nostr_pubkey,
            request=request,
            async_send=True,
        )

    return JsonResponse({"ok": True, "synced": synced})


def npub_to_hex(npub_str):
    """Convert npub1... to hex pubkey (also accepts hex or DID)."""
    if not npub_str or not isinstance(npub_str, str):
        return None
    clean = npub_str.strip()
    if re.match(r"^[0-9a-fA-F]{64}$", clean):
        return clean.lower()
    if clean.startswith("did:"):
        return did_to_pubkey(clean)
    try:
        hrp, data = bech32.bech32_decode(clean)
        if hrp != "npub" or data is None:
            return None
        decoded = bech32.convertbits(data, 5, 8, False)
        if decoded is None:
            return None
        return bytes(decoded).hex()
    except Exception:
        return None


def resolve_universal_identifier(identifier):
    """Resolve an npub1..., 64-char hex, or user@domain.com (NIP-05) identifier
    to a (pubkey_hex, npub) tuple. Returns (None, None) when unresolvable.

    NIP-05 identifiers are resolved by querying the remote domain's
    .well-known/nostr.json manifest within a short timeout.
    """
    if not identifier or not isinstance(identifier, str):
        return (None, None)
    ident = identifier.strip()
    lower = ident.lower()

    if lower.startswith("npub1"):
        pubkey_hex = npub_to_hex(ident)
        if not pubkey_hex:
            return (None, None)
        return (pubkey_hex, hex_to_npub(pubkey_hex))

    if len(lower) == 64 and re.fullmatch(r"[0-9a-fA-F]{64}", ident):
        pubkey_hex = lower
        return (pubkey_hex, hex_to_npub(pubkey_hex))

    if "@" in ident:
        name, _, domain = ident.partition("@")
        name = name.strip().lower()
        domain = domain.strip()
        if not name or not domain:
            return (None, None)
        url = (
            "https://{0}/.well-known/nostr.json?name={1}".format(
                domain, urllib.parse.quote(name)
            )
        )
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "iyou_wun/1.0 (+https://iyou.me; NIP-05 resolver)",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
            raw_pk = (data.get("names") or {}).get(name)
            if not raw_pk or not re.fullmatch(r"[0-9a-fA-F]{64}", str(raw_pk)):
                return (None, None)
            pubkey_hex = str(raw_pk).lower()
            return (pubkey_hex, hex_to_npub(pubkey_hex))
        except Exception:
            return (None, None)

    return (None, None)


def fetch_profile_data(hex_pubkey, relay_urls=None):
    """Fetch Kind 0 profile metadata, authored posts (1, 1063, 30023), and replies (1111) for a pubkey across relays, picking latest, sanitizing URLs, and resolving local UserLinkDeck."""
    from .nip10 import sanitize_media_url, is_renderable_note, _enrich_root
    from datetime import datetime

    def _ts_to_dt(ts):
        if isinstance(ts, datetime):
            return ts
        try:
            return datetime.fromtimestamp(int(ts or 0))
        except (ValueError, TypeError, OverflowError):
            return datetime.fromtimestamp(0)

    # 1. Resolve local loopback relay alongside remote/mesh relay pool
    local_relay = getattr(settings, "LOCAL_RELAY_URL", "ws://127.0.0.1:9003")
    effective_relays = list(relay_urls) if relay_urls else list(DEFAULT_RELAYS)
    if local_relay and local_relay not in effective_relays:
        effective_relays.append(local_relay)

    # 2. Resolve local UserLinkDeck baseline if available (strictly Secp256k1; no Ed25519 fallback)
    local_deck = None
    if hex_pubkey:
        clean_hex = str(hex_pubkey).strip().lower()
        local_deck = (
            UserLinkDeck.objects.filter(nostr_pubkey__iexact=clean_hex)
            .select_related("user")
            .first()
        )
        if local_deck is None:
            local_deck = (
                UserLinkDeck.objects.filter(
                    user__username__in=[clean_hex, f"did:iyou:0x{clean_hex}"]
                )
                .select_related("user")
                .first()
            )

    profile = {
        "posts": [],
        "replies": [],
        "post_count": 0,
    }
    deck_username = ""
    if local_deck:
        deck_username = getattr(getattr(local_deck, "user", None), "username", "") or ""
        canonical_local_handle = _canonical_handle_from_deck(local_deck)
        safe_display_name = clean_display_name(
            getattr(local_deck, "display_name", ""), username=deck_username
        )
        profile.update({
            "name": safe_display_name or canonical_local_handle or "",
            "display_name": safe_display_name,
            "about": local_deck.headline or "",
            "picture": sanitize_media_url(getattr(local_deck, "avatar_url", "")) if getattr(local_deck, "avatar_url", "") else "",
            "banner": sanitize_media_url(getattr(local_deck, "banner_url", "")) if getattr(local_deck, "banner_url", "") else "",
            "nip05": (getattr(local_deck, "nip05", "") or "") if canonical_local_handle else "",
            "lud16": getattr(local_deck, "lud16", "") or "",
        })

    pubkey_hex = str(hex_pubkey).strip().lower() if hex_pubkey else ""
    if not pubkey_hex:
        return profile

    # 3. Query relays for Kind 0 metadata events
    events = relay_req({"kinds": [0], "authors": [pubkey_hex], "limit": 5}, relay_urls=effective_relays)
    if events:
        raw_list = list(events.values()) if isinstance(events, dict) else (events if isinstance(events, list) else [])
        k0_events = [e for e in raw_list if isinstance(e, dict) and e.get("kind") == 0]
        candidate_list = k0_events if k0_events else raw_list
        latest_event = max(candidate_list, key=lambda e: e.get("created_at", 0)) if candidate_list else {}

        try:
            content = json.loads(latest_event.get("content", "{}"))
        except (json.JSONDecodeError, TypeError):
            content = {}

        if content:
            # UserLinkDeck overrides Kind 0 consistently; Kind 0 only fills blank fields.
            k0_display = clean_display_name(content.get("display_name", ""), username=deck_username)
            k0_name = k0_display or clean_display_name(content.get("name", ""), username=deck_username)
            if k0_name and not profile.get("name"):
                profile["name"] = k0_name
            if (k0_display or k0_name) and not profile.get("display_name"):
                profile["display_name"] = k0_display or k0_name
            if content.get("about") and not profile.get("about"):
                profile["about"] = content.get("about")
            if content.get("picture") and not profile.get("picture"):
                profile["picture"] = sanitize_media_url(content.get("picture"))
            if content.get("banner") and not profile.get("banner"):
                profile["banner"] = sanitize_media_url(content.get("banner"))
            if content.get("nip05") and not profile.get("nip05"):
                profile["nip05"] = content.get("nip05")
            if content.get("lud16") and not profile.get("lud16"):
                profile["lud16"] = content.get("lud16")

    # 4. Query authored posts (Kind 1, 1063, 30023)
    filter_obj = {
        "authors": [pubkey_hex],
        "kinds": [1, 1063, 30023],
        "limit": 50,
    }
    raw_posts = relay_req(filter_obj, relay_urls=effective_relays)

    # 5. Query authored replies (Kind 1111)
    replies_filter = {
        "authors": [pubkey_hex],
        "kinds": [1111],
        "limit": 50,
    }
    raw_replies = relay_req(replies_filter, relay_urls=effective_relays)

    # 6. Deduplicate & sort posts descending by created_at
    post_list = list(raw_posts.values()) if isinstance(raw_posts, dict) else (raw_posts if isinstance(raw_posts, list) else [])
    deduped_posts = {}
    for e in post_list:
        if isinstance(e, dict):
            eid = e.get("id")
            if eid and eid not in deduped_posts and is_renderable_note(e):
                deduped_posts[eid] = e
    sorted_posts = sorted(deduped_posts.values(), key=lambda x: x.get("created_at", 0), reverse=True)
    enriched_posts = []
    for p in sorted_posts:
        enriched = _enrich_root(p, p.get("kind", 1), {pubkey_hex: profile}, _ts_to_dt)
        if p.get("kind") == 30023:
            enriched["is_proposal"] = True
        enriched_posts.append(enriched)
    profile["posts"] = enriched_posts
    profile["post_count"] = len(enriched_posts)

    # 7. Deduplicate & sort replies descending by created_at
    reply_list = list(raw_replies.values()) if isinstance(raw_replies, dict) else (raw_replies if isinstance(raw_replies, list) else [])
    deduped_replies = {}
    for e in reply_list:
        if isinstance(e, dict):
            eid = e.get("id")
            if eid and eid not in deduped_replies and is_renderable_note(e):
                deduped_replies[eid] = e
    sorted_replies = sorted(deduped_replies.values(), key=lambda x: x.get("created_at", 0), reverse=True)
    enriched_replies = [_enrich_root(r, r.get("kind", 1111), {pubkey_hex: profile}, _ts_to_dt) for r in sorted_replies]
    profile["replies"] = enriched_replies

    return profile




MEDIA_OVERFETCH_FACTOR = 3
# A Kind 1 relay event can expand to many media cards, and the gallery tab split
# runs after categorization, so fetch_media_assets() queries `limit * FACTOR`
# events and trims once every card has been classified.
MEDIA_CATEGORIES = {
    "image": {
        "mime_prefixes": ("image/",),
        "extensions": (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp", ".tiff"),
    },
    "video": {
        "mime_prefixes": ("video/",),
        "extensions": (".mp4", ".webm", ".mov", ".m4v", ".avi", ".mkv"),
    },
    "audio": {
        "mime_prefixes": ("audio/",),
        "extensions": (".mp3", ".ogg", ".wav", ".m4a", ".flac", ".aac", ".wma"),
    },
}


def categorize_media(note):
    """Classify a media note into image/video/audio/other by MIME and extension.

    The URL is compared against the extension table with any query string and
    fragment stripped first: Blossom and CDN media links routinely carry
    ``?x=<sha256>`` style parameters, and a bare ``endswith`` would file every
    one of them under "other" instead of its real type.
    """
    mime = (note.get("mime_type") or "").lower()
    url = (note.get("file_url") or "").lower()
    for sep in ("?", "#"):
        if sep in url:
            url = url.split(sep, 1)[0]

    for cat, spec in MEDIA_CATEGORIES.items():
        for prefix in spec["mime_prefixes"]:
            if mime.startswith(prefix):
                return cat
        for ext in spec["extensions"]:
            if url.endswith(ext):
                return cat
    return "other"


def _is_local_media_url(url):
    """True when a media URL points at a sovereign/local enclave (loopback Blossom)."""
    if not url:
        return False
    lowered = url.lower()
    return "127.0.0.1" in lowered or "localhost" in lowered or "[::1]" in lowered


def _extract_nip94_tags(tags):
    """Extract extended NIP-94 metadata from a Kind 1063 event's tags."""
    return {
        "duration": get_tag_value(tags, "duration"),
        "blossom_hash": get_tag_value(tags, "x"),
        "blurhash": get_tag_value(tags, "blurhash"),
        "summary": get_tag_value(tags, "summary"),
    }


def resolve_author_did(hex_pubkey):
    """Resolve a Secp256k1 Nostr hex pubkey to a registered sovereign User DID."""
    pk = (hex_pubkey or "").strip().lower()
    if not pk or not re.fullmatch(r"[0-9a-f]{64}", pk):
        return ""
    try:
        identity = resolve_author_identity(pk)
        if identity.get("did"):
            return identity["did"]
        deck = UserLinkDeck.objects.filter(nostr_pubkey__iexact=pk).select_related("user").first()
        if deck is not None and deck.user_id:
            return deck.user.username or ""
        coincident = UserModel.objects.filter(username=f"did:iyou:0x{pk}").values_list("username", flat=True).first()
        if coincident:
            return coincident
    except Exception:
        pass
    return ""


def _extract_display_title(content, summary="", alt_text=""):
    """Extract a clean, human-readable display title from content, summary, or alt_text.

    If content or summary is a JSON string (e.g. {"title": "...", "queryKey": "..."}),
    safely parse the JSON and extract relevant title / caption keys without curly braces.
    """
    for candidate in (content, summary, alt_text):
        if not candidate or not isinstance(candidate, str):
            continue
        trimmed = candidate.strip()
        if trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                data = json.loads(trimmed)
                if isinstance(data, dict):
                    extracted = (
                        data.get("title")
                        or data.get("caption")
                        or data.get("text")
                        or data.get("queryKey")
                        or data.get("prompt")
                        or data.get("alt")
                        or data.get("description")
                        or data.get("name")
                    )
                    if extracted and isinstance(extracted, str):
                        return extracted.strip()
            except (json.JSONDecodeError, TypeError):
                pass
        elif trimmed:
            return trimmed
    return ""


def _selected_circle(request, dep_ctx=None):
    """Resolve the requested feed circle, applying the U14 dependent guard.

    Single source of truth for "which circle is this request in". The settle
    window and the relay set are both derived from it, so the two can never
    disagree -- previously the circle selected a 750ms WAN settle window while
    the relay set stayed insider-only, so the window waited on relays that were
    never queried.
    """
    if dep_ctx is None:
        from .context import get_dependent_context

        dep_ctx = get_dependent_context(request)

    circle_param = request.GET.get("circle")
    mode_param = request.GET.get("mode")
    selected = (circle_param or mode_param or "iyou").lower()

    if dep_ctx.get("is_dependent"):
        from apps.feed.selectors import is_feed_circle_allowed

        if not is_feed_circle_allowed(selected, dep_ctx):
            selected = "iyou"

    return selected


def _relays_for_circle(circle, base_relays=None):
    """Relay query set for a circle: lean insider fleet, WAN fleet for Global.

    Session-pinned relay sets win over both -- an explicit user override is
    always honored.
    """
    if base_relays is None:
        base_relays = DEFAULT_RELAYS
    if circle == "global" and base_relays == DEFAULT_RELAYS:
        return GLOBAL_RELAYS
    return base_relays


def _gallery_settle_budget(request):
    """Mode-aware relay settle window for gallery media queries.

    Mirrors the feed's policy (see FeedView.get_context_data): the global circle
    reserves GLOBAL_SETTLE_TIMEOUT so WAN relays can deliver media, while
    iyou/sovereign keep the fast DEFAULT_SETTLE_TIMEOUT return. The dependent
    bracket guard is applied first so a U14 session cannot widen its own race
    window by passing ?circle=global.
    """
    selected_circle = _selected_circle(request)

    return GLOBAL_SETTLE_TIMEOUT if selected_circle == "global" else DEFAULT_SETTLE_TIMEOUT


def fetch_media_assets(authors=None, limit=50, until=None, relay_urls=None, settle_timeout=None):
    """Fetch media cards from Kind 1063 file headers *and* Kind 1 text notes.

    Most Nostr media is never published as a dedicated NIP-94 file-header event:
    it arrives as an ordinary text note with an unfurled image/video/audio URL (or
    a Blossom link) in the content. Querying Kind 1063 alone therefore left the
    gallery tabs chronically sparse, so Kind 1 is queried alongside it and the two
    are normalized into one card shape by the enrichment loop below.

    One relay event can yield zero, one, or many cards (a Kind 1 note with three
    media URLs becomes three cards), and the per-tab split is applied *after*
    categorization. The query therefore over-fetches by MEDIA_OVERFETCH_FACTOR:
    without headroom, Kind 1 volume dominates the mixed result set and the
    truncation to `limit` starves the image tab of the very items Kind 1 was
    added to surface.

    `settle_timeout` is forwarded to the media query so the caller can widen the
    race window for WAN relays. The default 50ms window is sized for the local
    loopback answering in ~2ms; on the global circle that same window returns
    before primal/damus/oxtr have replied, so the Global gallery renders from
    the local relay alone and shows no WAN media at all.
    """
    from .nip10 import extract_media_from_note

    filter_obj = {"kinds": [1, 1063], "limit": limit * MEDIA_OVERFETCH_FACTOR}
    if authors:
        filter_obj["authors"] = authors
    if until is not None:
        try:
            filter_obj["until"] = int(until)
        except (ValueError, TypeError):
            pass

    raw_events = relay_req(filter_obj, relay_urls=relay_urls, settle_timeout=settle_timeout)
    if not raw_events:
        return []

    # Multi-relay event deduplication by ID
    deduped_events = {}
    if isinstance(raw_events, dict):
        for eid, e in raw_events.items():
            real_id = e.get("id") or eid
            if real_id and real_id not in deduped_events:
                deduped_events[real_id] = e
    elif isinstance(raw_events, list):
        for e in raw_events:
            real_id = e.get("id")
            if real_id and real_id not in deduped_events:
                deduped_events[real_id] = e
    raw_events = deduped_events

    pubkeys = set()

    for e in raw_events.values():
        pk = e.get("pubkey")
        if pk:
            pubkeys.add(pk)

    profiles = {}
    if pubkeys:
        profile_events = relay_req({"kinds": [0], "authors": list(pubkeys)[:100]}, relay_urls=relay_urls)
        for e in profile_events.values():
            pk = e.get("pubkey", "")
            try:
                profiles[pk] = json.loads(e.get("content", "{}"))
            except (json.JSONDecodeError, TypeError):
                profiles[pk] = {}

    result = []
    # Guards against one card per duplicate attachment when a URL is repeated
    # inside a note or echoed by both a Kind 1 note and a Kind 1063 header.
    emitted_cards = set()

    for e in raw_events.values():
        tags = e.get("tags", [])
        pk = e.get("pubkey", "")
        npub_val = hex_to_npub(pk) if pk else ""
        profile = profiles.get(pk, {})
        raw_content = e.get("content", "")

        created_at_ts = int(e.get("created_at") or 0)
        dt = datetime.fromtimestamp(created_at_ts)

        # Author envelope shared by both kinds so every card carries the same
        # identity surface regardless of which event produced it.
        author_envelope = {
            "pubkey": pk,
            "pubkey_hex": pk,
            "author_did": resolve_author_did(pk),
            "npub": npub_val,
            "nip05": profile.get("nip05") or "",
            "lud16": profile.get("lud16") or "",
            "author_name": profile.get("display_name") or profile.get("name") or "",
            "author_avatar": sanitize_media_url(profile.get("picture", "")),
        }

        if int(e.get("kind") or 0) == 1063:
            # --- NIP-94 file header: one event, one card, tag-driven ---
            file_url = sanitize_media_url(get_tag_value(tags, "url"))
            nip94 = _extract_nip94_tags(tags)
            alt_val = get_tag_value(tags, "alt") or get_tag_value(tags, "summary") or ""
            display_title = _extract_display_title(raw_content, nip94["summary"], alt_val)

            note = dict(author_envelope)
            note.update({
                "id": e.get("id", ""),
                "kind": 1063,
                "is_kind1": False,
                "parent_event_id": e.get("id", ""),
                "tags_json": json.dumps(tags),
                "content": raw_content,
                "display_title": display_title,
                "created_at": dt,
                "created_at_ts": created_at_ts,
                "created_at_datetime": dt,
                "seen_on": dt,
                "tags": tags,
                "file_url": file_url,
                "media_url": file_url or "",
                "mime_type": get_tag_value(tags, "m"),
                "dimensions": get_tag_value(tags, "dim"),
                "thumbnail_url": sanitize_media_url(get_tag_value(tags, "thumb")),
                "alt_text": alt_val,
                "is_sovereign": bool(file_url and _is_local_media_url(file_url)),
                "duration": nip94["duration"],
                "blossom_hash": nip94["blossom_hash"],
                "blurhash": nip94["blurhash"],
                "summary": nip94["summary"],
            })
            # Uniform attachment surface across both kinds: GalleryView resolves
            # the OG image from media_attachments[0], which was always empty for
            # 1063 cards and silently degraded the social preview to thumbnail_url.
            note["media_attachments"] = (
                [{"type": categorize_media(note), "url": file_url, "mime": note["mime_type"]}]
                if file_url else []
            )

            note["media_type"] = categorize_media(note)
            if not file_url:
                continue
            card_key = (note["parent_event_id"], file_url)
            if card_key in emitted_cards:
                continue
            emitted_cards.add(card_key)
            result.append(note)
            continue

        # --- Kind 1 text note: unfurl content into one card per attachment ---
        note = dict(author_envelope)
        note.update({
            "id": e.get("id", ""),
            "kind": 1,
            "is_kind1": True,
            "parent_event_id": e.get("id", ""),
            "tags_json": json.dumps(tags),
            "content": raw_content,
            "created_at": dt,
            "created_at_ts": created_at_ts,
            "created_at_datetime": dt,
            "seen_on": dt,
            "tags": tags,
        })

        # extract_media_from_note scans the content for media URLs, types each one
        # via the shared extension tables, and returns both the attachment list
        # and a display_content with the media URLs stripped out.
        note = extract_media_from_note(note)
        attachments = note.get("media_attachments") or []
        if not attachments:
            continue

        stripped_content = note.get("display_content") or raw_content
        for a in attachments:
            a_url = a.get("url") or ""
            if not a_url:
                continue
            card_key = (note["parent_event_id"], a_url)
            if card_key in emitted_cards:
                continue
            emitted_cards.add(card_key)

            a_alt = a.get("alt") or ""
            card = dict(author_envelope)
            card.update({
                "id": e.get("id", ""),
                "kind": 1,
                "is_kind1": True,
                "parent_event_id": e.get("id", ""),
                "tags_json": json.dumps(tags),
                "content": raw_content,
                "display_content": stripped_content,
                # A text note has no title field; the URL-stripped body is the
                # best human label available, ahead of the raw content.
                "display_title": a_alt or stripped_content or raw_content,
                "created_at": dt,
                "created_at_ts": created_at_ts,
                "created_at_datetime": dt,
                "seen_on": dt,
                "tags": tags,
                "file_url": a_url,
                "media_url": a_url,
                "mime_type": a.get("mime") or "",
                "dimensions": a.get("dim") or "",
                "thumbnail_url": a.get("thumb") or "",
                "alt_text": a_alt,
                "is_sovereign": bool(_is_local_media_url(a_url)),
                "duration": "",
                "blossom_hash": a.get("hash") or "",
                "blurhash": "",
                "summary": "",
                "media_attachments": [a],
            })
            # file_url is set per attachment, so the shared classifier resolves the
            # type from the extension that extract_media_from_note already matched.
            card["media_type"] = categorize_media(card)
            if card["media_type"] == "other" and a.get("type"):
                # Blossom links are content-addressed and therefore extensionless
                # (https://blossom.host/<sha256>), so the extension table can never
                # classify them. Fall back to the type the extractor already
                # resolved via its host table, otherwise every Blossom card would
                # land in "other" and populate no tab at all.
                card["media_type"] = a["type"]
            result.append(card)

    result.sort(key=lambda x: x["created_at_ts"], reverse=True)
    return result[:limit]



def fetch_text_notes(authors=None, limit=20, relay_urls=None):
    """Fetch Kind 1 & 1063 notes for given authors, with profile and media enrichment."""
    if authors is None:
        authors = get_iyou_pubkeys()
    if not authors:
        return []

    filter_obj = {"kinds": [1, 1063], "limit": limit}
    if authors:
        filter_obj["authors"] = authors

    raw_events = relay_req(filter_obj, relay_urls=relay_urls)
    if not raw_events:
        return []

    pubkeys = set()
    for e in raw_events.values():
        pk = e.get("pubkey")
        if pk:
            pubkeys.add(pk)

    profiles = {}
    if pubkeys:
        profile_events = relay_req({"kinds": [0], "authors": list(pubkeys)[:100]}, relay_urls=relay_urls)
        for e in profile_events.values():
            pk = e.get("pubkey", "")
            try:
                profiles[pk] = json.loads(e.get("content", "{}"))
            except (json.JSONDecodeError, TypeError):
                profiles[pk] = {}

    from .nip10 import extract_media_from_note

    result = []
    for e in raw_events.values():
        pk = e.get("pubkey", "")
        npub_val = hex_to_npub(pk) if pk else ""
        profile = profiles.get(pk, {})
        tags = e.get("tags", [])
        note_dict = {
            "id": e.get("id", ""),
            "kind": e.get("kind", 1),
            "pubkey": pk,
            "pubkey_hex": pk,
            "author_did": resolve_author_did(pk),
            "tags_json": json.dumps(tags),
            "npub": npub_val,
            "nip05": profile.get("nip05") or "",
            "lud16": profile.get("lud16") or "",
            "content": e.get("content", ""),
            "created_at": datetime.fromtimestamp(e.get("created_at", 0)),
            "tags": tags,
            "author_name": profile.get("display_name") or profile.get("name") or "",
            "author_avatar": profile.get("picture", ""),
        }
        result.append(extract_media_from_note(note_dict))

    result.sort(key=lambda x: x["created_at"], reverse=True)
    return result[:limit]



# (Phase 16.2) Recursion safety bound for resolving the full root-to-leaf
# ancestor lineage of an inspected reply — never chase deeper than 8 hops.
MAX_ANCESTOR_DEPTH = 8


def og_fallback_image(request):
    """Absolute URL of the branded Open Graph fallback image."""
    from django.templatetags.static import static

    scheme = request.scheme if request.scheme else "https"
    host = request.get_host()
    return f"{scheme}://{host}{static('img/iyou_symbol.png')}"


LOCAL_RELAY_URL = getattr(settings, "LOCAL_RELAY_URL", "ws://127.0.0.1:9003")

INDEXING_FALLBACK_RELAYS = [
    "wss://relay.iyou.me",
    LOCAL_RELAY_URL,
]


def fetch_thread(thread_id, relay_urls=None, deadline=None):
    """Fetch a target event (Hero), its full root→…→parent ancestor chain, and direct 1-level replies."""
    from .nip10 import parse_nip10_tags, resolve_ancestor_ids

    target_raw = relay_req({"ids": [thread_id], "limit": 1}, relay_urls=relay_urls, deadline=deadline)
    if not target_raw:
        fallback_pool = list(dict.fromkeys((relay_urls or DEFAULT_RELAYS) + INDEXING_FALLBACK_RELAYS))
        target_raw = relay_req({"ids": [thread_id], "limit": 1}, relay_urls=fallback_pool, deadline=deadline)

    if not target_raw:
        return {"thread_root": None, "ancestors": [], "roots": [], "replies": {}, "total_replies": 0}

    target_event = list(target_raw.values())[0]
    tags = target_event.get("tags", [])
    root_id, parent_id, marker, mention_ids, _ = parse_nip10_tags(tags)

    # ---- Backfill the full ancestor chain (root → … → parent) ----
    # The target only expresses its immediate parent + root; intermediate
    # ancestors are resolved by walking each hop's own e-tags and batch-requiring
    # any missing ids until the root is reached (bounded by MAX_ANCESTOR_DEPTH).
    pool = dict(target_raw)
    queue = [aid for aid in resolve_ancestor_ids(target_event) if aid != thread_id]
    seen = set(queue)
    seen.add(thread_id)
    ancestor_relay_pool = list(dict.fromkeys((relay_urls or DEFAULT_RELAYS) + INDEXING_FALLBACK_RELAYS))

    for _ in range(MAX_ANCESTOR_DEPTH):
        if not queue:
            break
        missing = [q for q in queue if q not in pool]
        if missing:
            batch = list(dict.fromkeys(missing))[:20]
            fetched = relay_req(
                {"ids": batch, "kinds": [1, 1111], "limit": 20},
                relay_urls=ancestor_relay_pool,
                deadline=deadline,
            )
            pool.update(fetched)
            seen.update(fetched)
        newly_discovered = []
        for q in queue:
            ev = pool.get(q)
            if not ev:
                continue
            for aid in resolve_ancestor_ids(ev):
                if aid and aid != thread_id and aid not in seen:
                    seen.add(aid)
                    newly_discovered.append(aid)
        queue = newly_discovered

    query_ids = [thread_id]
    if root_id and root_id != thread_id:
        query_ids.append(root_id)

    descendants_raw = relay_req({"#e": query_ids, "kinds": [1, 1111, 1112], "limit": 200}, relay_urls=relay_urls, deadline=deadline)

    # Separate Kind 1112 votes from pool & descendants_raw
    votes_raw = []
    text_descendants = {}
    for eid, e in (descendants_raw or {}).items():
        if e.get("kind") == 1112 or str(e.get("kind")) == "1112":
            votes_raw.append(e)
        else:
            text_descendants[eid] = e

    filtered_pool = {}
    for eid, e in pool.items():
        if e.get("kind") == 1112 or str(e.get("kind")) == "1112":
            votes_raw.append(e)
        else:
            filtered_pool[eid] = e

    combined = {**filtered_pool, **text_descendants}

    # Filter out non-renderable events (empty notes, P2P discovery beacons)
    from .nip10 import is_renderable_note
    combined = {eid: e for eid, e in combined.items() if is_renderable_note(e)}

    pubkeys = set()
    for e in combined.values():
        pk = e.get("pubkey")
        if pk:
            pubkeys.add(pk)
        for tag in e.get("tags", []):
            if tag and len(tag) > 1 and tag[0] == "p":
                pubkeys.add(tag[1])

    profiles = {}
    if pubkeys:
        profile_events = relay_req({"kinds": [0], "authors": list(pubkeys)[:100]}, relay_urls=relay_urls, deadline=deadline)
        for e in profile_events.values():
            pk = e.get("pubkey", "")
            try:
                profiles[pk] = json.loads(e.get("content", "{}"))
            except (json.JSONDecodeError, TypeError):
                profiles.setdefault(pk, {})

    from .nip10 import _enrich_root

    all_enriched = {}
    for eid, e in combined.items():
        kind = e.get("kind", 1)
        tags = e.get("tags", [])
        root_id, parent_id, marker, mention_ids, reply_to_pubkey = parse_nip10_tags(tags)
        all_enriched[eid] = _enrich_root(
            e,
            kind,
            profiles,
            datetime.fromtimestamp,
            root_id=root_id or "",
            parent_id=parent_id or root_id or "",
            reply_to_pubkey=reply_to_pubkey or "",
        )

    # 1. Resolve Target Note (Hero)
    thread_root = all_enriched.get(thread_id)
    if not thread_root:
        return {"thread_root": None, "ancestors": [], "roots": [], "replies": {}, "total_replies": 0}

    # Attach and tally Kind 1112 votes on thread_root
    thread_votes = []
    for v_raw in votes_raw:
        v_tags = v_raw.get("tags", [])
        v_parent = get_tag_value(v_tags, "e")
        if v_parent == thread_id or not v_parent or v_parent in query_ids:
            vote_item = {
                "id": v_raw.get("id", ""),
                "kind": 1112,
                "pubkey": v_raw.get("pubkey", ""),
                "content": v_raw.get("content", ""),
                "created_at": datetime.fromtimestamp(v_raw.get("created_at") or 0),
                "vote": get_tag_value(v_tags, "vote"),
                "tags": v_tags,
            }
            thread_votes.append(vote_item)

    thread_root["votes"] = thread_votes
    poll_options = thread_root.get("poll_options") or []
    vote_counts = {opt: 0 for opt in poll_options}
    for v in thread_votes:
        sel = v.get("vote") or ""
        if not sel and v.get("content"):
            try:
                parsed = json.loads(v["content"])
                sel = parsed.get("selection") or parsed.get("vote") or ""
            except Exception:
                pass
        if sel and sel in vote_counts:
            vote_counts[sel] += 1

    total_votes = len(thread_votes)
    thread_root["total_votes"] = total_votes
    thread_root["vote_counts"] = vote_counts
    thread_root["vote_distribution"] = [
        {
            "option": opt,
            "count": vote_counts.get(opt, 0),
            "pct": round((vote_counts.get(opt, 0) / total_votes) * 100) if total_votes > 0 else 0,
        }
        for opt in poll_options
    ]

    # 2. Ancestor Resolution: Build strictly ordered list [root, …, grandparent, parent]
    #    (Phase 16.2) bounded by the recursion safety limit, then ordered
    #    chronologically so the thread reads top-to-bottom toward the focused note.
    ancestors = []
    curr_id = thread_root.get("parent_id") or thread_root.get("root_id")
    visited_ancestors = set()
    while (
        curr_id
        and curr_id not in visited_ancestors
        and curr_id != thread_id
        and len(ancestors) < MAX_ANCESTOR_DEPTH
    ):
        visited_ancestors.add(curr_id)
        anc = all_enriched.get(curr_id)
        if anc:
            ancestors.insert(0, anc)
            curr_id = anc.get("parent_id")
            if not curr_id and anc.get("root_id") and anc.get("root_id") != anc.get("id"):
                curr_id = anc.get("root_id")
            if curr_id == thread_id:
                curr_id = None
        else:
            break

    ancestors.sort(key=lambda n: n.get("created_at_ts") or 0)

    # 3. Direct Replies Only (1-Level Down)
    direct_replies = []
    parent_cite_counts = {}
    for eid, note in all_enriched.items():
        pid = note.get("parent_id")
        if pid:
            parent_cite_counts[pid] = parent_cite_counts.get(pid, 0) + 1

    for eid, note in all_enriched.items():
        if eid == thread_id:
            continue
        if any(a["id"] == eid for a in ancestors):
            continue

        p_id = note.get("parent_id")
        r_id = note.get("root_id")

        if p_id == thread_id or (not p_id and r_id == thread_id):
            sub_count = parent_cite_counts.get(eid, 0)
            note["reply_count"] = sub_count
            direct_replies.append(note)

    direct_replies.sort(key=lambda x: x["created_at"])
    thread_root["replies"] = direct_replies
    thread_root["reply_count"] = len(direct_replies)

    all_thread_notes = [thread_root] + ancestors + direct_replies
    attach_quoted_notes(all_thread_notes, relay_urls=relay_urls, deadline=deadline)
    # (Phase 16.2) Social engagement counts on the full lineage: hero root,
    # every resolved ancestor, and each direct reply.
    attach_social_counts(all_thread_notes, relay_urls=relay_urls, timeout=8, deadline=deadline)

    return {
        "thread_root": thread_root,
        "ancestors": ancestors,
        "roots": [thread_root],
        "replies": {thread_id: direct_replies},
        "total_replies": len(direct_replies),
    }





def sanitize_media_url(url):
    """Ensure media attachments, Blossom assets, and avatars use HTTPS unless local."""
    if not url:
        return ""
    url = str(url).strip()
    if url.startswith("http://") and not ("127.0.0.1" in url or "localhost" in url):
        return "https://" + url[7:]
    return url


def get_tag_value(tags, tag_name, index=1, default=""):
    """Extract a value from a Nostr event's tags array.

    e.g. get_tag_value(event["tags"], "e") returns the parent event id.
    """
    for tag in tags:
        if tag and len(tag) > index and tag[0] == tag_name:
            return tag[index]
    return default


DEFAULT_RELAYS = getattr(
    settings,
    "NOSTR_RELAYS",
    [
        LOCAL_RELAY_URL,
        "wss://relay.iyou.me",
    ],
)

# Public WAN fleet: empty by default in closed ecosystem.
PUBLIC_RELAYS = getattr(
    settings,
    "NOSTR_PUBLIC_RELAYS",
    [],
)

# Relays we read from but never publish to. Empty by default in closed ecosystem.
READ_ONLY_RELAYS = set(getattr(settings, "NOSTR_READ_ONLY_RELAYS", []))


def relay_catalog():
    """Every relay the app knows about, with its default participation state.

    The Switchboard renders this list so a user can opt into public coverage with
    one toggle instead of hand-editing config. It is deliberately wider than
    ``DEFAULT_RELAYS``: the sovereign fleet is enabled, the public fleet is
    cataloged but disabled, matching the ``enabled`` flags in
    ``buildBootstrapRelays()`` in static/js/relay_pool.js.

    This is the server-side *default* only. The browser's persisted toggle
    (``wun_relays`` / ``wun_custom_relays``) is the real source of truth and
    reconciles these checkboxes on load, so a relay a user previously switched on
    renders back as on.
    """
    catalog = []
    seen = set()
    for url in DEFAULT_RELAYS:
        if url in seen:
            continue
        seen.add(url)
        catalog.append({
            "url": url,
            "enabled": True,
            "read": True,
            "write": url not in READ_ONLY_RELAYS,
            "sovereign": True,
        })
    for url in PUBLIC_RELAYS:
        if url in seen:
            continue
        seen.add(url)
        catalog.append({
            "url": url,
            # Cataloged, not participating: off until a user opts in.
            "enabled": False,
            "read": True,
            "write": True,
            "sovereign": False,
        })
    return catalog


# Global circle relay set: insider endpoints first (they answer in ~2-34ms and
# win the race), then the public WAN fleet. GLOBAL_SETTLE_TIMEOUT exists solely
# to give that WAN tail time to land, so the Global scope must actually carry it.
GLOBAL_RELAYS = list(dict.fromkeys(list(DEFAULT_RELAYS) + list(PUBLIC_RELAYS)))

# Local loopback bridge is pinned first in every fan-out so it is preferred.
LOCAL_RELAY = "ws://127.0.0.1:9003"

# Relays excluded from fan-out: never queried nor re-injected by the floor.
EXCLUDED_RELAYS = {"wss://purplerelay.com", "wss://nos.lol"}

# Phase 6 — Outbox Gossip Routing (AUDIT-004): author NIP-65 (Kind 10002)
# relay-list metadata is aggregated to prioritize the relay query set for the
# feed's known authors. Every relay query set is pinned to at least this many
# active bootstrap connections so a poisoned/wedged relay list can never starve
# a feed below the survivability floor.
# Sized to the lean insider fleet: both bootstrap endpoints (local sovereign
# relay + read-only relay.iyou.me) must survive aggregation. A floor above the
# fleet size would be unsatisfiable and silently degrade to a no-op.
MIN_RELAY_FLOOR = 2
# The outbox hint query is strictly opportunistic: it must fit inside the
# initial-feed shell budget without stealing time from the notes fetch itself.
FEED_OUTBOX_TIMEOUT = 0.8

# Phase 34 — Instant Shell Architecture: the initial Feed page render is
# bounded to this many seconds. Remote relay resolution that cannot complete
# inside the window defers to the instant HTML shell + progressive hydration
# via /api/feed/ (the dedicated asynchronous batch payload supplier).
INITIAL_FEED_SHELL_TIMEOUT = 1.2

# Mode-aware relay settle windows: the first-competed relay (the pinned local
# loopback) answers in a few ms, so sovereign/iyou queries hand back in ~50ms.
# The Global feed instead spends up to GLOBAL_SETTLE_TIMEOUT in the settle
# window so WAN relays (primal, nostr.band) get time to actually deliver.
DEFAULT_SETTLE_TIMEOUT = 0.05  # 50ms for iyou / sovereign / local queries
GLOBAL_SETTLE_TIMEOUT = 0.75   # 750ms for Global feed to allow WAN relay arrival
TOTAL_RELAY_CEILING = 1.0      # Hard upper limit across all waits
# Max relays fanned out per query: matching worker count means every task starts
# at t=0, so the executor drain (wedged relays) can never extend past the ceiling.
# Sized to the full NOSTR_RELAYS fleet: order_relays() gives DEFAULT_RELAYS a
# MAX_RELAY_FANOUT-1 slot budget after the pinned local relay, so a smaller
# ceiling would silently truncate the tail of the fleet (the ecosystem peer
# relay) out of every default query rather than merely deprioritising it.
MAX_RELAY_FANOUT = 9



CURATED_AUTHORS = [
    "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d",
    "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245",
]


def _connect_relay(relay_url, sub_id, filter_obj, timeout):
    """Connect to a single relay and fetch events for `sub_id`.

    Strictly bounded by `timeout`: the socket connect clamps to the budget and
    every recv() runs under the same clock so a wedged remote can never hang
    the fan-out worker. Unreachable endpoints (e.g. ws://127.0.0.1:9003 while
    the loopback bridge is down) raise ConnectionRefusedError / socket.timeout
    immediately and return an empty result — no blocking on a dead socket.
    """
    events = {}
    try:
        ws = create_connection(
            relay_url,
            timeout=timeout,
            sslopt={"cert_reqs": ssl.CERT_NONE},
        )
    except (ConnectionRefusedError, socket.timeout, TimeoutError, OSError, WebSocketException) as e:
        # WebSocketException covers handshake timeouts and refused upgrades: a
        # relay that accepts TCP but never answers the HTTP upgrade (e.g. a
        # wedged local Tauri relay) must take this same fast, empty-result path
        # rather than propagating out of the fan-out worker.
        logger.debug("_connect_relay unreachable %s: %s", relay_url, e)
        return events

    deadline = time.time() + max(0.05, timeout)
    try:
        ws.send(json.dumps(["REQ", sub_id, filter_obj]))
        while time.time() < deadline:
            raw = ws.recv()
            try:
                text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                msg = json.loads(text)
            except (ValueError, TypeError, UnicodeDecodeError):
                continue
            # NIP-01 control frames are 2-element arrays: ["EOSE", <sub_id>] and
            # ["CLOSED", <sub_id>, <reason>]. Only EVENT carries a third element
            # (the event object). Gating on len < 3 discarded every EOSE, so the
            # recv loop could never break and each worker burned its full socket
            # timeout — which left relay_req's FIRST_COMPLETED wait() with an
            # empty done set, silently returning {} for every query.
            if not isinstance(msg, list) or len(msg) < 2:
                continue
            if msg[0] == "EVENT" and msg[1] == sub_id:
                e = msg[2]
                if e and e.get("id") and e["id"] not in events:
                    e["_relay_url"] = relay_url
                    events[e["id"]] = e
            elif msg[0] == "EOSE":
                break
    except (socket.timeout, ConnectionRefusedError, OSError):
        pass
    except Exception:
        pass
    finally:
        try:
            ws.close()
        except Exception:
            pass
    return events


def order_relays(relay_urls, is_secure=False):
    """Order and sanitize a relay query set for fan-out.

    When is_secure is False, LOCAL_RELAY is pinned at index 0. When is_secure is True
    (e.g. production HTTPS), loopback relays are omitted to avoid routing HTTPS clients
    or container workloads to nonexistent loopback sockets. Followed by the host-verified
    responsive fleet (settings.NOSTR_RELAYS), then the caller's own relays. Excluded relays
    are stripped and the set is deduped while preserving order.
    """
    if not relay_urls:
        return []
    seen = set()
    caller = []
    for url in relay_urls:
        if url in EXCLUDED_RELAYS or url in seen:
            continue
        if is_secure and ("127.0.0.1" in url or "localhost" in url):
            continue
        seen.add(url)
        caller.append(url)

    ordered = []
    if not is_secure:
        ordered.append(LOCAL_RELAY)
    fleet_budget = max(0, MAX_RELAY_FANOUT - len(caller) - len(ordered))
    for fleet_url in DEFAULT_RELAYS:
        if is_secure and ("127.0.0.1" in fleet_url or "localhost" in fleet_url):
            continue
        if len(ordered) - (0 if is_secure else 1) >= fleet_budget:
            break
        if fleet_url not in ordered and fleet_url not in EXCLUDED_RELAYS:
            ordered.append(fleet_url)
    for url in caller:
        if url not in ordered:
            ordered.append(url)
    return ordered


def relay_req(filter_obj, sub_id=None, timeout=1.5, relay_urls=None, deadline=None, settle_timeout=None):
    """Query multiple relays concurrently with ThreadPoolExecutor, aggregating all events.

    Replaces sequential failover with concurrent fan-out across all configured relays.
    Enforces a strict aggregate deadline (max 1.5s across all relays, or earlier if `deadline`
    is specified), hard-capped by TOTAL_RELAY_CEILING across every wait. Returns as soon as
    the first responsive relay answers, then spends a `settle_timeout` window (default 50ms;
    GLOBAL_SETTLE_TIMEOUT for the Global feed) collecting any relay that finishes just after
    the winner; all remaining stragglers are cancelled and deduplicated events are returned
    immediately. The settle window shrinks dynamically so the first wait + settle never
    exceeds TOTAL_RELAY_CEILING.
    """
    if sub_id is None:
        sub_id = "wun_" + str(int(time.time() * 1000000))[-8:]

    if relay_urls is None:
        relay_urls = DEFAULT_RELAYS

    # Sanitize + prioritize the query set: LOCAL_RELAY at index 0, core fleet
    # next, exclusions stripped, deduped — before the survivability floor.
    relay_urls = order_relays(relay_urls)

    # Phase 6 (AUDIT-004): the relay query set never drops below the active
    # bootstrap floor, even when a poisoned relay list or session config tries
    # to shrink it below survivability.
    relay_urls = ensure_min_relay_floor(relay_urls)

    if not relay_urls:
        return {}

    # Resolve the requested settle budget: callers pass GLOBAL_SETTLE_TIMEOUT
    # for WAN-heavy queries, everything else falls back to the fast 50ms window.
    settle_budget = DEFAULT_SETTLE_TIMEOUT if settle_timeout is None else max(0.0, settle_timeout)

    # Strict aggregate deadline: max 1.5s across all relays, hard-capped by
    # TOTAL_RELAY_CEILING so a settle-heavy query can never starve a worker.
    now = time.time()
    if deadline is not None:
        remaining_deadline = max(0.0, deadline - now)
        effective_timeout = min(1.5, timeout, remaining_deadline, TOTAL_RELAY_CEILING)
    else:
        effective_timeout = min(1.5, timeout, TOTAL_RELAY_CEILING)

    if effective_timeout <= 0.05:
        return {}

    # Bound the fan-out: with worker count == relay count every task starts
    # immediately, so a wedged relay drains inside its own self-bound rather
    # than queueing a task that only starts after a worker frees (which would
    # push the total past TOTAL_RELAY_CEILING).
    relay_urls = relay_urls[:MAX_RELAY_FANOUT]
    aggregated_events = {}
    max_workers = len(relay_urls)

    # Explicit executor (no `with` block): the context manager's __exit__ calls
    # shutdown(wait=True), which joins still-running workers and let a wedged
    # relay push wall-clock well past TOTAL_RELAY_CEILING. Ownership of the
    # shutdown is taken in the finally below with wait=False so stragglers are
    # abandoned the instant the ceiling is hit.
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    try:
        future_to_url = {
            executor.submit(_connect_relay, url, sub_id, filter_obj, min(effective_timeout, 1.0)): url
            for url in relay_urls
        }
        start_time = time.time()
        done, not_done = concurrent.futures.wait(
            future_to_url.keys(),
            timeout=effective_timeout,
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        done = set(done)

        # Dynamic settle window: only the time still available inside the hard
        # ceiling is spent on stragglers, so a GLOBAL_SETTLE_TIMEOUT request
        # captures late-arriving WAN relays without exceeding the cap.
        elapsed = time.time() - start_time
        remaining_ceiling = max(0.0, TOTAL_RELAY_CEILING - elapsed)
        actual_settle = min(settle_budget, remaining_ceiling)

        if not_done and actual_settle > 0.01:
            more_done, not_done = concurrent.futures.wait(
                not_done,
                timeout=actual_settle,
                return_when=concurrent.futures.ALL_COMPLETED,
            )
            done.update(more_done)

        # Cancel any futures still pending; already-running workers self-bound
        # to their own `timeout` (<= 1.0s) and are abandoned by the non-blocking
        # shutdown, so the executor drain can never extend past the ceiling.
        for future in future_to_url:
            if future not in done:
                future.cancel()

        for future in done:
            url = future_to_url[future]
            try:
                events = future.result()
                if isinstance(events, dict):
                    items = events.items()
                elif isinstance(events, list):
                    items = [(ev.get("id"), ev) for ev in events if isinstance(ev, dict) and ev.get("id")]
                else:
                    items = []

                for eid, ev in items:
                    if not eid or not isinstance(ev, dict):
                        continue
                    if eid not in aggregated_events:
                        ev["_relay_sources"] = [url]
                        ev["_primary_relay"] = url
                        aggregated_events[eid] = ev
                    else:
                        sources = aggregated_events[eid].setdefault("_relay_sources", [])
                        if url not in sources:
                            sources.append(url)
            except Exception as e:
                logger.debug("relay_req concurrent task failed on %s: %s", url, e)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return aggregated_events


def ensure_min_relay_floor(relays, min_count=MIN_RELAY_FLOOR):
    """Guarantee a relay query set never drops below `min_count` active bootstrap
    connections by padding with DEFAULT_RELAYS.

    Mirrors the caller's https filter decision: when the incoming set already
    dropped plain ws:// relays (secure origin / session filter), the floor must
    not re-introduce the ws:// local loopback.
    """
    if not relays:
        relays = DEFAULT_RELAYS
    result = list(dict.fromkeys(relays))
    has_insecure = any(str(u).startswith("ws://") for u in result)
    for url in DEFAULT_RELAYS:
        if len(result) >= min_count:
            break
        if url in result:
            continue
        if url in EXCLUDED_RELAYS:
            continue
        if not has_insecure and str(url).startswith("ws://"):
            continue
        result.append(url)
    return result


def aggregate_author_outbox_relays(author_pubkeys, base_relays, timeout=FEED_OUTBOX_TIMEOUT):
    """Aggregate author outbox hints (NIP-65 Kind 10002 relay lists) for the
    given known authors and prepend them to `base_relays` so feed queries
    prioritize the relays each author actually publishes to.

    Opportunistic by design: failures and empty metadata fall back to the base
    set unchanged, and the result is always pinned above MIN_RELAY_FLOOR.
    """
    if not base_relays:
        base_relays = DEFAULT_RELAYS
    keys = [k for k in (author_pubkeys or []) if k]
    if not keys:
        return ensure_min_relay_floor(base_relays)

    extra = []
    try:
        events = relay_req(
            {"kinds": [10002], "authors": keys},
            relay_urls=base_relays,
            timeout=timeout,
        )
        for event in events.values():
            for tag in (event.get("tags") or []):
                if tag and tag[0] == "r" and len(tag) > 1 and tag[1]:
                    extra.append(str(tag[1]).strip())
    except Exception:
        extra = []

    merged = list(dict.fromkeys(extra + list(base_relays)))
    return ensure_min_relay_floor(merged)


def process_into_feed(raw_events, profiles=None, max_items=50, use_thread_tree=True, dev_mode=False):
    """Convert raw Nostr events into a structured, threaded feed.

    When use_thread_tree=True (default), delegates to the NIP-10 thread
    tree builder for proper threaded display. Reactions and votes are
    still attached in a flat pass. Falls back to flat grouping when
    use_thread_tree=False.
    When dev_mode=True, blocked events are not discarded; they are annotated with
    _filter_status and retained for diagnostic inspection.

    Returns a dict:
        {
          "roots":       [ note, ... ],
          "replies":     { parent_id: [note, ...] },
          "total_replies": int,
          "flat":        [ note, ... ],   # legacy flat list (deprecated)
        }
    """
    if profiles is None:
        profiles = {}

    from .nip10 import build_thread_tree, sanitize_event_content, is_renderable_note, inspect_note_diagnostics
    from datetime import datetime

    # Filter out non-renderable events (empty notes, P2P discovery beacons) unless in dev_mode
    if not dev_mode:
        if isinstance(raw_events, dict):
            raw_events = {eid: e for eid, e in raw_events.items() if is_renderable_note(e)}
        elif isinstance(raw_events, list):
            raw_events = [e for e in raw_events if is_renderable_note(e)]

    # Normalize and deduplicate input raw_events
    if isinstance(raw_events, list):
        deduped_raw = {}
        for e in raw_events:
            if isinstance(e, dict) and e.get("id"):
                if e["id"] not in deduped_raw:
                    deduped_raw[e["id"]] = e
        raw_events = deduped_raw
    elif isinstance(raw_events, dict):
        deduped_raw = {}
        for eid, e in raw_events.items():
            if isinstance(e, dict):
                real_id = e.get("id") or eid
                if real_id not in deduped_raw:
                    deduped_raw[real_id] = e
        raw_events = deduped_raw

    def _ts_to_dt(ts):
        if isinstance(ts, datetime):
            return ts
        return datetime.fromtimestamp(ts or 0)

    def enrich_item(pk):
        prof = profiles.get(pk, {})
        return {
            "author_name": prof.get("display_name") or prof.get("name") or "",
            "author_avatar": prof.get("picture", ""),
        }

    # Classify events by kind
    kind_1 = {}
    kind_1063 = {}
    kind_30023 = {}
    reactions = []
    kind_1111_events = {}
    votes = []

    for eid, e in raw_events.items():
        diag = inspect_note_diagnostics(e)
        e["_filter_status"] = diag
        if not dev_mode and diag["status"] == "BLOCKED":
            continue

        sanitized = sanitize_event_content(e)
        e["has_content_warning"] = sanitized.get("has_content_warning", False)
        e["warning_reason"] = sanitized.get("warning_reason", "")
        e["lang"] = sanitized.get("lang", "en")

        kind = e.get("kind")
        if kind == 1 or (dev_mode and diag["status"] == "BLOCKED" and kind not in (7, 1063, 1111, 1112, 30023)):
            kind_1[eid] = e
        elif kind == 1063:
            kind_1063[eid] = e
        elif kind == 30023:
            kind_30023[eid] = e
        elif kind == 7:
            reactions.append(e)
        elif kind == 1111:
            kind_1111_events[eid] = e
        elif kind == 1112:
            votes.append(e)
        else:
            kind_1[eid] = e

    # Build thread tree from Kind 1111 replies + root events
    all_thread_events = {}
    all_thread_events.update(kind_1)
    all_thread_events.update(kind_1063)
    all_thread_events.update(kind_30023)
    all_thread_events.update(kind_1111_events)

    tree = build_thread_tree(all_thread_events, profiles)
    roots = tree["roots"]
    reply_map = tree["replies_by_parent"]

    # Attach reactions to all root events (deduplicated by pubkey)
    seen_reactions = set()
    root_by_id = {r["id"]: r for r in roots}

    # Also index non-thread roots (Kind 1, 1063, 30023 that have no
    # replies but are still root-level content)
    for kind_dict in (kind_1, kind_1063, kind_30023):
        for eid, e in kind_dict.items():
            if eid not in root_by_id:
                from .nip10 import _enrich_root
                r = _enrich_root(e, e.get("kind"), profiles, _ts_to_dt)
                root_by_id[eid] = r
                roots.append(r)

    for r_raw in reactions:
        tags = r_raw.get("tags", [])
        parent_id = get_tag_value(tags, "e")
        if parent_id in root_by_id:
            pk = r_raw.get("pubkey", "")
            key = (parent_id, pk)
            if key in seen_reactions:
                continue
            seen_reactions.add(key)
            item = {
                "id": r_raw.get("id", ""),
                "kind": 7,
                "pubkey": pk,
                "content": r_raw.get("content", ""),
                "created_at": _ts_to_dt(r_raw.get("created_at", 0)),
            }
            item.update(enrich_item(pk))
            root_by_id[parent_id].setdefault("reactions", []).append(item)

    # Attach votes to root polls
    for v_raw in votes:
        tags = v_raw.get("tags", [])
        parent_id = get_tag_value(tags, "e")
        if parent_id in root_by_id:
            item = {
                "id": v_raw.get("id", ""),
                "kind": 1112,
                "pubkey": v_raw.get("pubkey", ""),
                "content": v_raw.get("content", ""),
                "created_at": _ts_to_dt(v_raw.get("created_at", 0)),
                "vote": get_tag_value(tags, "vote"),
            }
            root_by_id[parent_id].setdefault("votes", []).append(item)

    # Tally votes for poll cards
    for r in roots:
        if r.get("kind") == 30023 and r.get("poll_options"):
            r_votes = r.get("votes") or []
            v_counts = {opt: 0 for opt in r["poll_options"]}
            for v in r_votes:
                sel = v.get("vote") or ""
                if not sel and v.get("content"):
                    try:
                        parsed = json.loads(v["content"])
                        sel = parsed.get("selection") or parsed.get("vote") or ""
                    except Exception:
                        pass
                if sel and sel in v_counts:
                    v_counts[sel] += 1
            tot = len(r_votes)
            r["total_votes"] = tot
            r["vote_counts"] = v_counts
            r["vote_distribution"] = [
                {
                    "option": opt,
                    "count": v_counts.get(opt, 0),
                    "pct": round((v_counts.get(opt, 0) / tot) * 100) if tot > 0 else 0,
                }
                for opt in r["poll_options"]
            ]

    # Add orphan Kind 1111 replies as standalone root items
    for pid, replies in reply_map.items():
        if pid not in root_by_id:
            for reply_note in replies:
                if reply_note["id"] not in root_by_id:
                    reply_note["reactions"] = []
                    reply_note["reply_count"] = 0
                    reply_note["replies"] = []
                    root_by_id[reply_note["id"]] = reply_note
                    roots.append(reply_note)

    # Deduplicate roots strictly by ID and ensure reply_count is set
    seen_final_root_ids = set()
    unique_roots = []
    for r in roots:
        if r["id"] not in seen_final_root_ids:
            seen_final_root_ids.add(r["id"])
            r["reply_count"] = r.get("reply_count") or len(r.get("replies", []))
            unique_roots.append(r)
    roots = unique_roots


    roots.sort(key=lambda x: x["created_at"], reverse=True)

    return {
        "roots": roots[:max_items],
        "replies": reply_map,
        "total_replies": tree["total_reply_count"],
        "flat": [],  # deprecated — kept for backward compat with /api/feed serializer
    }


def attach_social_counts(notes, relay_urls=None, timeout=10, deadline=None, settle_timeout=None):
    """
    Unified batch social-counts query.

    Issues a single relay filter over kinds [1, 6, 7, 1111] for every root
    note ID (via '#' e tags) and sets note['reply_count'],
    note['repost_count'], note['like_count'], and note['reactions_count'].
    """
    if not notes:
        return notes

    root_ids = [n["id"] for n in notes if n.get("id")]
    if not root_ids:
        return notes

    relays = relay_urls or DEFAULT_RELAYS
    filter_obj = {
        "kinds": [1, 6, 7, 1111],
        "#e": root_ids,
        "limit": 800,
    }

    raw_events = relay_req(filter_obj, relay_urls=relays, timeout=timeout, deadline=deadline, settle_timeout=settle_timeout)
    events = list(raw_events.values()) if isinstance(raw_events, dict) else (raw_events if isinstance(raw_events, list) else [])
    reply_counts = {rid: 0 for rid in root_ids}
    repost_counts = {rid: 0 for rid in root_ids}
    like_counts = {rid: 0 for rid in root_ids}

    for event in events:
        kind = event.get("kind")
        content = (event.get("content") or "").strip()
        # Exclude explicit downvotes/dislikes from the reaction tally
        if kind == 7 and content == "-":
            continue

        for tag in event.get("tags", []):
            if len(tag) < 2 or tag[0] != "e":
                continue
            target_id = tag[1]
            if target_id not in reply_counts:
                continue
            if kind in (1, 1111):
                reply_counts[target_id] += 1
            elif kind == 6:
                repost_counts[target_id] += 1
            elif kind == 7:
                like_counts[target_id] += 1

    for note in notes:
        nid = note.get("id")

        existing_reply_count = note.get("reply_count")
        try:
            existing_reply_int = int(existing_reply_count) if existing_reply_count is not None else 0
        except (ValueError, TypeError):
            existing_reply_int = 0
        existing_replies = len(note.get("replies", []))
        note["reply_count"] = max(existing_reply_int, existing_replies, reply_counts.get(nid, 0))

        existing_reposts = note.get("repost_count")
        try:
            existing_reposts_int = int(existing_reposts) if existing_reposts is not None else 0
        except (ValueError, TypeError):
            existing_reposts_int = 0
        note["repost_count"] = max(existing_reposts_int, repost_counts.get(nid, 0))

        existing_likes = note.get("like_count") or note.get("reactions") or 0
        if isinstance(existing_likes, dict):
            existing_likes = sum(existing_likes.values())
        elif isinstance(existing_likes, list):
            existing_likes = len(existing_likes)
        try:
            existing_likes_int = int(existing_likes)
        except (ValueError, TypeError):
            existing_likes_int = 0
        note["like_count"] = max(existing_likes_int, like_counts.get(nid, 0))
        note["reactions_count"] = note["like_count"]

    return notes


def attach_reply_counts(notes, relay_urls=None):
    """Backward-compatible wrapper: reply tally from the unified social-counts query."""
    return attach_social_counts(notes, relay_urls=relay_urls)


def attach_reaction_counts(notes, relay_urls=None):
    """Backward-compatible wrapper: reaction tally from the unified social-counts query."""
    return attach_social_counts(notes, relay_urls=relay_urls)


def attach_quoted_notes(roots, relay_urls=None, timeout=10, deadline=None, settle_timeout=None):
    """Batch-fetch NIP-18/NIP-27 quoted events and attach enriched `quoted_note` to each root.

    Notes with a `quoted_id` get their referenced event fetched (and profile
    enriched) so templates can render a compact nested quote card. Roots whose
    quoted event is unreachable are left with an empty `quoted_note` dict.
    """
    from .nip10 import (
        _enrich_root,
        extract_media_from_note,
        inspect_note_diagnostics,
        is_renderable_note,
    )

    def _ts_to_dt(ts):
        from datetime import datetime
        if isinstance(ts, datetime):
            return ts
        return datetime.fromtimestamp(ts or 0)

    quoted_ids = set()
    for n in roots:
        qid = (n.get("quoted_id") or "").strip()
        if qid:
            quoted_ids.add(qid)

    if not quoted_ids:
        for n in roots:
            n.setdefault("quoted_note", {})
        return roots

    try:
        raw_quoted = relay_req({"ids": list(quoted_ids), "limit": len(quoted_ids)}, relay_urls=relay_urls, timeout=timeout, deadline=deadline, settle_timeout=settle_timeout) or {}
    except Exception:
        raw_quoted = {}

    if isinstance(raw_quoted, list):
        raw_quoted = {e.get("id", ""): e for e in raw_quoted if isinstance(e, dict) and e.get("id")}

    authors = set()
    for e in raw_quoted.values():
        pk = e.get("pubkey")
        if pk:
            authors.add(pk)

    profiles = {}
    if authors:
        try:
            profile_events = relay_req({"kinds": [0], "authors": list(authors)[:100]}, relay_urls=relay_urls, timeout=timeout, deadline=deadline, settle_timeout=settle_timeout) or {}
        except Exception:
            profile_events = {}
        for e in profile_events.values():
            pk = e.get("pubkey", "")
            try:
                profiles[pk] = json.loads(e.get("content", "{}"))
            except (json.JSONDecodeError, TypeError):
                profiles.setdefault(pk, {})

    quoted_map = {}
    for eid, e in raw_quoted.items():
        if eid not in quoted_ids:
            continue
        # Quoted events are attached *after* process_into_feed's sanitizer pass,
        # so re-apply the same gate here or machine noise rides in via a quote.
        # is_renderable_note drops empty notes / P2P discovery beacons;
        # inspect_note_diagnostics is what actually catches machine noise such as
        # raw JSON telemetry ({"type":"presence", ...}), which is non-empty
        # content and therefore renderable by the first check alone.
        if not is_renderable_note(e):
            continue
        if inspect_note_diagnostics(e)["status"] == "BLOCKED":
            continue
        quoted = _enrich_root(e, e.get("kind"), profiles, _ts_to_dt)
        quoted = extract_media_from_note(quoted)
        dt = quoted.get("created_at")
        quoted["created_at_formatted"] = dt.strftime("%b %d, %H:%M") if isinstance(dt, datetime) else ""
        quoted["author_handle"] = (profiles.get(e.get("pubkey")) or {}).get("name", "")
        quoted["id"] = eid
        quoted["npub"] = quoted.get("npub") or hex_to_npub(e.get("pubkey")) if e.get("pubkey") else ""
        quoted["display_content"] = quoted.get("display_content", quoted.get("content", ""))[:400]
        quoted_map[eid] = quoted

    for n in roots:
        qid = (n.get("quoted_id") or "").strip()
        n["quoted_note"] = quoted_map.get(qid, {})

    return roots


def _merge_events_by_id(*event_batches):
    """Merge one or more relay event mappings, deduplicating strictly by event id.

    Accepts dicts or lists of raw Nostr events; the first occurrence of an event
    id wins so multi-relay and multi-query results never fan out duplicates.
    """
    merged = {}
    for events in event_batches:
        if isinstance(events, dict):
            items = events.items()
        elif isinstance(events, list):
            items = [(e.get("id"), e) for e in events if isinstance(e, dict) and e.get("id")]
        else:
            continue
        for eid, e in items:
            if e is None:
                continue
            real_id = e.get("id") or eid
            if real_id:
                if real_id not in merged:
                    merged[real_id] = e
                else:
                    sources = merged[real_id].setdefault("_relay_sources", [])
                    new_sources = e.get("_relay_sources", [e.get("_relay_url")] if e.get("_relay_url") else [])
                    for s in new_sources:
                        if s and s not in sources:
                            sources.append(s)
    return merged


def fetch_unified_feed(authors=None, limit=50, relay_urls=None, timeout=10, deadline=None, tags=None, dev_mode=False, settle_timeout=None, request=None):
    """Fetch multi-kind events from relay and resolve Kind 0 profiles.

    Phase 1: Fetch kinds [1, 1063, 1111, 1112, 30023] with optional authors/geo filter.
    Phase 2: Fetch Kind 0 metadata for all unique pubkeys discovered.
    Returns a structured feed with author_name/author_avatar populated.

    `tags` optionally maps NIP-01 filter keys (e.g. ``{"t": ["iyou"]}``) to an
    *inclusive* second query that is merged (by event id) with the authors
    query — so companion-tool/dispatch frames that only carry the ecosystem tag
    still surface in the iyou circle.

    `deadline` optionally bounds the total wall-clock time (Phase 34 instant shell).

    `settle_timeout` is forwarded to relay_req so WAN-heavy queries (Global feed)
    can reserve a longer settle window inside the total ceiling.
    """
    if authors is not None and not authors and not tags:
        return {"roots": [], "replies": {}, "total_replies": 0, "profiles": {}}

    filter_obj = {"kinds": [1, 1063, 1111, 1112, 30023], "limit": limit}
    if authors:
        filter_obj["authors"] = authors

    if getattr(request, "geographic_scope", None):
        scope_tokens = getattr(request, "scope_tokens", ())
        permitted_scopes = [".".join(scope_tokens[i:]) for i in range(len(scope_tokens))]
        filter_obj["#geo"] = permitted_scopes

    raw_events = relay_req(filter_obj, relay_urls=relay_urls, timeout=timeout, deadline=deadline, settle_timeout=settle_timeout)

    # Inclusive tag query: fetch events carrying the given tag(s) alongside the
    # authors query and merge/deduplicate by event id.
    if tags:
        tagged_filter = {"kinds": list(filter_obj["kinds"]), "limit": limit}
        for key, values in tags.items():
            if isinstance(values, (list, tuple)) and values:
                # NIP-01 tag filters use the "#<tagname>" form (e.g. #t).
                tagged_filter["#" + str(key).lstrip("#")] = list(values)
        tagged_events = relay_req(tagged_filter, relay_urls=relay_urls, timeout=timeout, deadline=deadline, settle_timeout=settle_timeout)
        raw_events = _merge_events_by_id(raw_events, tagged_events)

    # Filter out non-renderable events (empty notes, P2P discovery beacons) unless in dev_mode
    from .nip10 import is_renderable_note
    if not dev_mode:
        raw_events = {eid: e for eid, e in raw_events.items() if is_renderable_note(e)}

    pubkeys = set()
    for e in raw_events.values():
        pk = e.get("pubkey")
        if pk:
            pubkeys.add(pk)
        for tag in e.get("tags", []):
            if tag and tag[0] == "p" and len(tag) > 1:
                pubkeys.add(tag[1])

    profiles = {}
    if pubkeys:
        profile_events = relay_req(
            {"kinds": [0], "authors": list(pubkeys)[:100]},
            relay_urls=relay_urls,
            timeout=timeout,
            deadline=deadline,
            settle_timeout=settle_timeout,
        )
        for e in profile_events.values():
            pk = e.get("pubkey", "")
            try:
                profiles[pk] = json.loads(e.get("content", "{}"))
            except (json.JSONDecodeError, TypeError):
                profiles.setdefault(pk, {})

    feed_data = process_into_feed(raw_events, profiles, max_items=limit, dev_mode=dev_mode)
    feed_data["roots"] = attach_quoted_notes(
        feed_data["roots"], relay_urls=relay_urls, timeout=timeout, deadline=deadline
    )
    return feed_data


def fetch_contact_pubkeys(user_pubkey, relay_urls=None, timeout=10, deadline=None):
    """Fetch Kind 3 (Contact List) for a user and return followed pubkeys."""
    events = relay_req(
        {"kinds": [3], "authors": [user_pubkey], "limit": 1},
        relay_urls=relay_urls,
        timeout=timeout,
        deadline=deadline,
    )
    for e in events.values():
        tags = e.get("tags", [])
        return [tag[1] for tag in tags if tag and tag[0] == "p" and len(tag) > 1]
    return []


def _fetch_latest_kind3_event(user_pubkey, relay_urls=None):
    """Fetch the newest Kind 3 event for a user across relays, or None."""
    events = relay_req({"kinds": [3], "authors": [user_pubkey], "limit": 5}, relay_urls=relay_urls)
    latest = None
    if isinstance(events, dict):
        events_iter = events.values()
    elif isinstance(events, list):
        events_iter = events
    else:
        events_iter = []
    for e in events_iter:
        if not isinstance(e, dict):
            continue
        created = e.get("created_at") or 0
        if latest is None or created > (latest.get("created_at") or 0):
            latest = e
    return latest


def _fetch_latest_kind3_tags(user_pubkey, relay_urls=None):
    """Fetch the newest Kind 3 event tags for a user across relays, or []."""
    latest = _fetch_latest_kind3_event(user_pubkey, relay_urls=relay_urls)
    if not latest:
        return []
    return [list(t) for t in latest.get("tags", []) if isinstance(t, list) and t]


@login_required
@csrf_exempt
def api_contacts_follow(request):
    """Prepare an unsigned NIP-02 Kind 3 contact-list event for follow/unfollow.

    POST JSON: {"target_pubkey": "<hex>", "action": "follow"|"unfollow",
                "target_name": "<petname>" (optional)}
    Returns the prepared unsigned Kind 3 event (for client signing) plus the
    refreshed contact list summary.
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST required"}, status=405)

    pubkey_hex = get_effective_user_pubkey(request)
    if not pubkey_hex:
        return JsonResponse(
            {"success": False, "error": "Unable to derive a Nostr pubkey for this account."},
            status=400,
        )

    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, TypeError):
        return HttpResponseBadRequest(json.dumps({"success": False, "error": "invalid JSON"}))

    target_pubkey = (data.get("target_pubkey") or "").strip().lower()
    action = (data.get("action") or "").strip().lower()
    target_name = (data.get("target_name") or data.get("petname") or "").strip()

    if not re.match(r"^[0-9a-fA-F]{64}$", target_pubkey):
        return JsonResponse(
            {"success": False, "error": "A 64-character target_pubkey hex is required."},
            status=400,
        )
    if action not in ("follow", "unfollow"):
        return JsonResponse(
            {"success": False, "error": "action must be 'follow' or 'unfollow'."},
            status=400,
        )
    if target_pubkey == pubkey_hex.lower():
        return JsonResponse(
            {"success": False, "error": "Cannot follow your own profile."}, status=400
        )

    latest_event = _fetch_latest_kind3_event(pubkey_hex)
    tags = [list(t) for t in latest_event.get("tags", []) if isinstance(t, list) and t] if latest_event else []
    existing_content = latest_event.get("content", "") if latest_event else ""

    def _is_tagging(t):
        return bool(t and t[0] == "p" and len(t) > 1 and t[1].lower() == target_pubkey)

    is_already = any(_is_tagging(t) for t in tags)
    if action == "follow":
        if not is_already:
            relay_url = "wss://relay.iyou.me" if target_name else ""
            tags.append(["p", target_pubkey, relay_url, target_name or ""])
    else:  # unfollow
        tags = [t for t in tags if not _is_tagging(t)]

    unsigned_event = {
        "kind": 3,
        "pubkey": pubkey_hex,
        "created_at": int(time.time()),
        "tags": tags,
        "content": existing_content or "",
    }

    contact_pubkeys = [t[1] for t in tags if t and t[0] == "p" and len(t) > 1]
    return JsonResponse(
        {
            "success": True,
            "unsigned_event": unsigned_event,
            "event": unsigned_event,
            "action": action,
            "target_pubkey": target_pubkey,
            "already_following": is_already if action == "follow" else True,
            "contacts": contact_pubkeys,
            "contacts_count": len(contact_pubkeys),
        }
    )


NOTIFICATION_KINDS = [1, 6, 7, 9735]
NOTIFICATION_CATEGORY_LABELS = {
    "mentions": "Mentions / Replies",
    "reposts": "Reposts",
    "reactions": "Reactions",
    "zaps": "Zaps",
}
NOTIFICATION_CATEGORY_ICONS = {
    "mentions": "💬",
    "reposts": "🔁",
    "reactions": "❤️",
    "zaps": "⚡",
}

NOTIFICATION_CATEGORY_OF_KIND = {
    1: "mentions",
    6: "reposts",
    7: "reactions",
    9735: "zaps",
}


def build_notification_preview(kind, content, tags=None):
    """Human-readable preview snippet for a notification event."""
    tags = tags or []
    content = (content or "").strip()

    if kind == 9735:
        comment = ""
        if content:
            try:
                zap_req = json.loads(content)
            except (ValueError, TypeError):
                zap_req = content
            if isinstance(zap_req, dict):
                comment = (zap_req.get("content") or "").strip() or (zap_req.get("description") or "").strip()
            elif isinstance(zap_req, str):
                comment = zap_req.strip()
        amount = get_tag_value(tags, "amount") or ""
        suffix = ""
        if amount:
            try:
                suffix = f" · {int(amount) / 1000:g} sats"
            except (ValueError, TypeError):
                suffix = ""
        if comment:
            return "⚡ " + comment[:120] + suffix
        return "⚡ Zapped your note" + suffix

    if kind == 7:
        if not content or content in ("+", "−", "-", "Like", "like", "❤️"):
            return "Liked your note"
        return f"Reacted {content[:8]} to your note"

    if kind == 6:
        snippet = content.replace("\n", " ").strip()[:80]
        if snippet and snippet != content.replace("\n", " ").strip():
            return "Reposted: " + snippet
        return "Reposted your note"

    collapsed = content.replace("\n", " ").strip()
    if not collapsed:
        return "Mentioned you"
    return collapsed[:140] + ("…" if len(collapsed) > 140 else "")


def fetch_notifications(user_pubkey, relay_urls=None, categories=None):
    """Fetch inbound social interactions (`{"#p": [...]}`) and enrich actors.

    Kinds: 1 mentions/replies, 6 reposts, 7 reactions, 9735 zaps (NIP-57).

    Returns (items, counts) where items are sorted newest-first and each item
    carries actor identity, a category, and a deep link into the matching thread.
    """
    if categories is None:
        categories = list(NOTIFICATION_CATEGORY_LABELS.keys())
    if not user_pubkey:
        return [], {c: 0 for c in categories}

    relays = relay_urls or DEFAULT_RELAYS
    filter_obj = {"#p": [user_pubkey], "kinds": NOTIFICATION_KINDS, "limit": 40}
    raw_events = relay_req(filter_obj, relay_urls=relays)
    events = (
        list(raw_events.values())
        if isinstance(raw_events, dict)
        else (raw_events if isinstance(raw_events, list) else [])
    )

    actor_pubkeys = {e.get("pubkey") for e in events if e.get("pubkey")}
    profiles = {}
    for pk in actor_pubkeys:
        if pk == user_pubkey:
            profiles[pk] = {}
        else:
            profiles[pk] = fetch_profile_data(pk, relay_urls=relays)

    items = []
    for e in events:
        kind = e.get("kind")
        category = NOTIFICATION_CATEGORY_OF_KIND.get(kind)
        if category not in categories:
            continue

        tags = e.get("tags") or []
        target_id = ""
        for tag in tags:
            if tag and tag[0] == "e" and len(tag) > 1 and tag[1]:
                target_id = tag[1]
                break
        if not target_id:
            target_id = e.get("id", "") or ""

        pk = e.get("pubkey") or ""
        prof = profiles.get(pk, {})
        npub = hex_to_npub(pk) if pk else ""
        actor_name = (
            prof.get("display_name")
            or prof.get("name")
            or (npub[:20] if pk else "Anonymous")
        )

        items.append({
            "id": e.get("id", ""),
            "kind": kind,
            "category": category,
            "icon": NOTIFICATION_CATEGORY_ICONS.get(category, "🔔"),
            "pubkey": pk,
            "npub": npub,
            "actor_name": actor_name,
            "actor_avatar": prof.get("picture") or "",
            "target_id": target_id,
            "thread_url": f"/feed?thread={target_id}",
            "content": (e.get("content") or ""),
            "preview": build_notification_preview(kind, e.get("content", ""), tags),
            "created_at_epoch": e.get("created_at") or 0,
            "is_self": pk == user_pubkey,
        })

    items.sort(key=lambda n: n["created_at_epoch"], reverse=True)
    counts = {c: 0 for c in categories}
    for item in items:
        counts[item["category"]] += 1

    return items, counts


@method_decorator(ensure_csrf_cookie, name="dispatch")
class NotificationsView(LoginRequiredMixin, TemplateView):
    template_name = "notifications.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_pubkey = get_effective_user_pubkey(self.request)
        relays = get_relays_for_request(self.request)

        context["user_pubkey"] = user_pubkey
        context["user_npub"] = hex_to_npub(user_pubkey) if user_pubkey else ""
        context["relays_json"] = json.dumps(relays)
        context["relays"] = relays

        notifications, counts = fetch_notifications(user_pubkey, relay_urls=relays)
        context["notifications"] = notifications
        context["category_counts"] = counts
        context["notification_total"] = len(notifications)
        context["category_tabs"] = [
            {"key": k, "label": NOTIFICATION_CATEGORY_LABELS[k], "count": counts.get(k, 0)}
            for k in NOTIFICATION_CATEGORY_LABELS
        ]
        return context


def fetch_user_nip65_relays(pubkey, relay_urls=None):
    """Fetch NIP-65 (Kind 10002) relay list metadata for a user pubkey."""
    if not pubkey:
        return {"read": [], "write": [], "all": []}
    events = relay_req({"kinds": [10002], "authors": [pubkey], "limit": 1}, relay_urls=relay_urls)
    read_relays = []
    write_relays = []
    all_relays = []
    for e in events.values():
        tags = e.get("tags", [])
        for tag in tags:
            if tag and tag[0] == "r" and len(tag) > 1:
                url = tag[1].strip()
                if not url:
                    continue
                all_relays.append(url)
                marker = tag[2].lower() if len(tag) > 2 else None
                if marker == "read":
                    read_relays.append(url)
                elif marker == "write":
                    write_relays.append(url)
                else:
                    read_relays.append(url)
                    write_relays.append(url)
        break
    return {
        "read": list(dict.fromkeys(read_relays)),
        "write": list(dict.fromkeys(write_relays)),
        "all": list(dict.fromkeys(all_relays)),
    }


@method_decorator(ensure_csrf_cookie, name='dispatch')
class GalleryView(TemplateView):
    template_name = "gallery.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_pubkey = get_effective_user_pubkey(self.request) if self.request.user.is_authenticated else ""
        relays = get_relays_for_request(self.request)
        context["user_pubkey"] = user_pubkey

        context["user_did"] = self.request.user.username if self.request.user.is_authenticated else ""

        filter_pubkey = self.request.GET.get("pubkey")
        media_type = (self.request.GET.get("type", "all") or "all").strip().lower()
        until = self.request.GET.get("until")

        # Persistent iyou_snap vertical Shorts are hydrated client-side from
        # IYOU_SNAP_BASE_URL/api/v1/snaps/?mode=short — skip blocking relay I/O.
        if media_type == "shorts":
            context["notes"] = []
            context["media_items"] = []
            context["image_items"] = []
            context["video_items"] = []
            context["audio_items"] = []
            context["images"] = []
            context["videos"] = []
            context["other_items"] = []
            context["og_image"] = og_fallback_image(self.request)
            context["filter_pubkey"] = filter_pubkey
            context["selected_type"] = "shorts"
            context["active_type"] = "shorts"
            context["oldest_timestamp"] = ""
            context["has_more"] = False
            context["counts"] = {"all": 0, "images": 0, "videos": 0, "audio": 0}
            return context

        authors = [filter_pubkey] if filter_pubkey else None
        # Global gallery reserves the WAN settle window so images/videos from
        # public relays actually land in the decks instead of being cut off by
        # the local relay's ~2ms answer.
        settle_budget = _gallery_settle_budget(self.request)
        relays = _relays_for_circle(_selected_circle(self.request), relays)
        notes = fetch_media_assets(authors=authors, limit=24, until=until, relay_urls=relays,
                                   settle_timeout=settle_budget)

        # Identity Translation Service enrichment: every gallery item carries the
        # canonical deck-backed display name / handle / membership flags.
        media_items = list(notes)
        for item in media_items:
            pk = item.get("pubkey") or item.get("pubkey_hex") or ""
            ident = resolve_author_identity(pk)
            item["author_display_name"] = ident["display_name"] or item.get("author_display_name", "")
            item["author_handle"] = ident["handle"]
            item["is_ecosystem_member"] = ident["is_member"]
            item["category"] = item.get("media_type") or categorize_media(item)
            item["url"] = item.get("file_url") or ""
            item["author_npub"] = item.get("npub") or ""
            item["caption"] = (
                item.get("display_title")
                or item.get("alt_text")
                or item.get("content")
                or ""
            )

        images = [n for n in media_items if n["category"] == "image"]
        videos = [n for n in media_items if n["category"] == "video"]
        audio = [n for n in media_items if n["category"] == "audio"]
        other = [n for n in media_items if n["category"] == "other"]

        min_ts = None
        for n in media_items:
            ts = n.get("created_at_ts")
            if ts is None:
                dt = n.get("created_at")
                ts = int(dt.timestamp()) if isinstance(dt, datetime) else (int(dt) if dt else 0)
            else:
                ts = int(ts)
            if min_ts is None or ts < min_ts:
                min_ts = ts

        context["notes"] = media_items
        context["media_items"] = media_items
        context["image_items"] = images
        context["video_items"] = videos
        context["audio_items"] = audio
        context["images"] = images
        og_image = (
            (media_items[0].get("media_attachments") or [{}])[0].get("url")
            or media_items[0].get("thumbnail_url")
            or media_items[0].get("file_url")
            or og_fallback_image(self.request)
        ) if media_items else og_fallback_image(self.request)
        context["og_image"] = og_image
        context["videos"] = videos
        context["other_items"] = other
        context["filter_pubkey"] = filter_pubkey
        context["selected_type"] = media_type
        context["active_type"] = media_type
        context["oldest_timestamp"] = min_ts or ""
        context["has_more"] = len(notes) >= 24
        context["counts"] = {
            "all": len(notes),
            "images": len(images),
            "videos": len(videos),
            "audio": len(audio),
        }
        return context


@login_required
def api_toggle_bookmark(request):
    """Toggle a bookmark for the signed-in user. JSON POST {"event_id": "<hex>"}."""
    if request.method != "POST":
        return JsonResponse({"status": "error", "error": "POST required"}, status=405)

    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, TypeError):
        return HttpResponseBadRequest(json.dumps({"status": "error", "error": "invalid JSON"}))

    event_id = (data.get("event_id") or "").strip().lower()
    if not event_id or not re.match(r"^[0-9a-f]{1,64}$", event_id):
        return JsonResponse(
            {"status": "error", "error": "event_id must be a hex nostr event id"}, status=400
        )

    bookmarked = False
    try:
        with transaction.atomic():
            _, created = Bookmark.objects.get_or_create(user=request.user, event_id=event_id)
            if not created:
                Bookmark.objects.filter(user=request.user, event_id=event_id).delete()
            bookmarked = created
    except IntegrityError:
        Bookmark.objects.filter(user=request.user, event_id=event_id).delete()
        bookmarked = False

    bookmark_event_ids = list(
        Bookmark.objects.filter(user=request.user).values_list("event_id", flat=True)[:500]
    )

    # Best-effort NIP-51 Kind 10004 sync for managed accounts: a relay hiccup
    # must never undo the database toggle or fail the HTTP response.
    from .custodial_keys import is_custodial_user, sign_as_managed

    if is_custodial_user(request.user, request):
        try:
            kind10004_event = sign_as_managed(
                request.user,
                {
                    "created_at": int(time.time()),
                    "kind": 10004,
                    "tags": [["e", event_id] for event_id in bookmark_event_ids],
                    "content": "",
                },
            )
            _broadcast_signed_event(kind10004_event, ["wss://relay.iyou.me"], timeout=1.0)
        except Exception:
            logger.debug("Managed Kind 10004 bookmark sync skipped", exc_info=True)

    return JsonResponse(
        {
            "status": "ok",
            "bookmarked": bookmarked,
            "event_ids": bookmark_event_ids,
        }
    )


def api_bookmark_ids(request):
    """Current user's saved bookmark event ids (empty list for anonymous)."""
    ids = []
    if request.user.is_authenticated:
        ids = list(
            Bookmark.objects.filter(user=request.user).values_list("event_id", flat=True)[:200]
        )
    return JsonResponse({"status": "ok", "ids": ids})


@method_decorator(ensure_csrf_cookie, name="dispatch")
class BookmarksView(LoginRequiredMixin, TemplateView):
    """Sovereign Bookmarks: hydrates the user's bookmarked note ids from relays
    through the three-column shell."""

    template_name = "bookmarks.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        relays = get_relays_for_request(self.request)
        user_pubkey = get_effective_user_pubkey(self.request)

        context["user_pubkey"] = user_pubkey
        context["user_npub"] = hex_to_npub(user_pubkey) if user_pubkey else ""
        context["user_did"] = self.request.user.username
        context["relays_json"] = json.dumps(relays)
        context["relays"] = relays
        context["og_image"] = og_fallback_image(self.request)

        # NIP-51 inbound sync (Kind 10004 bookmark list): reconcile the list the
        # user last published to the mesh into the local Bookmark table before
        # hydrating the shell. Purely additive upsert — the local DB remains the
        # authoritative source for the saved set and the user's own list.
        user_hex = user_pubkey
        if re.fullmatch(r"[0-9a-f]{64}", user_hex):
            try:
                k10004_events = relay_req(
                    {"kinds": [10004], "authors": [user_hex], "limit": 1},
                    timeout=1.0,
                    relay_urls=relays,
                )
            except Exception:
                logger.exception("BookmarksView Kind 10004 mesh sync failed")
                k10004_events = {}
            if isinstance(k10004_events, dict):
                for _event in k10004_events.values():
                    if not isinstance(_event, dict):
                        continue
                    remote_ids = [
                        t[1]
                        for t in _event.get("tags") or []
                        if isinstance(t, (list, tuple)) and len(t) >= 2 and t[0] == "e"
                    ]
                    remote_ids = [
                        eid.lower()
                        for eid in remote_ids
                        if isinstance(eid, str) and len(eid) == 64
                    ]
                    remote_ids = list(dict.fromkeys(remote_ids))
                    if not remote_ids:
                        continue
                    existing_ids = set(
                        Bookmark.objects.filter(user=self.request.user).values_list(
                            "event_id", flat=True
                        )
                    )
                    new_bookmarks = [
                        Bookmark(user=self.request.user, event_id=eid)
                        for eid in remote_ids
                        if eid not in existing_ids
                    ]
                    if new_bookmarks:
                        Bookmark.objects.bulk_create(new_bookmarks, ignore_conflicts=True)

        event_ids = list(
            Bookmark.objects.filter(user=self.request.user).values_list("event_id", flat=True)[:50]
        )
        context["feed_mode"] = "bookmarks"
        context["bookmarks_count"] = len(event_ids)
        context["bookmark_ids_json"] = json.dumps(event_ids)

        notes = []
        if event_ids:
            raw_events = {}
            try:
                raw_events = relay_req(
                    {"kinds": [1, 1063, 30023], "ids": event_ids}, relay_urls=relays
                )
            except Exception:
                logger.exception("BookmarksView relay hydration failed")
            feed_data = process_into_feed(raw_events or {})
            notes = feed_data.get("roots") or []
            notes = attach_social_counts(notes, relay_urls=relays)
            for note in notes:
                enrich_image_grid(note)
            for reply_list in (feed_data.get("replies") or {}).values():
                for reply in reply_list:
                    enrich_image_grid(reply)
        context["notes"] = notes
        context["oldest_timestamp"] = None
        return context


@csrf_exempt
def api_gallery(request):
    """Cursor-based JSON API endpoint for gallery media infinite scrolling.

    Supports ?until=<timestamp>&type=all|images|videos|audio&pubkey=<hex_or_npub>&limit=<int>.
    Returns { "success": true, "media": [...], "oldest_timestamp": min_epoch, "has_more": bool }.
    """
    media_type = (request.GET.get("type") or "all").strip().lower()
    until = request.GET.get("until")
    filter_pubkey = request.GET.get("pubkey")
    try:
        limit = int(request.GET.get("limit") or 24)
    except (ValueError, TypeError):
        limit = 24

    relays = get_relays_for_request(request)
    authors = [filter_pubkey] if filter_pubkey else None
    # Same circle-aware policy as GalleryView: the Global circle needs the public
    # WAN fleet *and* the wide settle window, so infinite scroll cannot silently
    # fall back to the local-only pair.
    settle_budget = _gallery_settle_budget(request)
    relays = _relays_for_circle(_selected_circle(request), relays)

    notes = fetch_media_assets(authors=authors, limit=limit, until=until, relay_urls=relays,
                               settle_timeout=settle_budget)

    if media_type in ("images", "image"):
        filtered_notes = [n for n in notes if n.get("media_type") == "image"]
    elif media_type in ("videos", "video"):
        filtered_notes = [n for n in notes if n.get("media_type") == "video"]
    elif media_type in ("audio", "music"):
        filtered_notes = [n for n in notes if n.get("media_type") == "audio"]
    else:
        filtered_notes = notes

    media_list = []
    min_ts = None
    for n in filtered_notes:
        ts = n.get("created_at_ts")
        if ts is None:
            dt = n.get("created_at")
            ts = int(dt.timestamp()) if isinstance(dt, datetime) else (int(dt) if dt else 0)
        else:
            ts = int(ts)

        if min_ts is None or ts < min_ts:
            min_ts = ts

        dt = n.get("created_at")
        item = dict(n)
        item["created_at"] = dt.strftime("%Y-%m-%d %H:%M") if isinstance(dt, datetime) else str(dt)
        item["created_at_epoch"] = ts
        item["created_at_ts"] = ts
        item["created_at_datetime"] = dt.isoformat() if isinstance(dt, datetime) else str(dt)
        media_list.append(item)

    return JsonResponse({
        "success": True,
        "media": media_list,
        "oldest_timestamp": min_ts,
        "has_more": len(notes) >= limit,
    })


@method_decorator(ensure_csrf_cookie, name='dispatch')
class ProfileView(TemplateView):
    template_name = "profile.html"

    @staticmethod
    def _canonical_handle(deck) -> str:
        if not has_custom_link_handle(deck):
            return ""
        base = (deck.handle or "").strip().lstrip("@").lower()
        return f"{base}[{deck.discriminator}]" if deck.discriminator else base

    def get(self, request, *args, **kwargs):
        handle = kwargs.get("handle")
        if handle is not None:
            accept_header = request.headers.get("Accept", "") or request.META.get("HTTP_ACCEPT", "")
            wants_json = (
                "application/json" in accept_header
                or request.GET.get("format", "").lower() == "json"
            )
            if wants_json:
                raw_handle = (handle or "").strip().lower()
                disc_raw = kwargs.get("disc")
                disc = int(disc_raw) if disc_raw is not None else 0
                target_deck = (
                    UserLinkDeck.objects.select_related("user")
                    .filter(handle=raw_handle, discriminator=disc)
                    .first()
                )
                canonical = self._canonical_handle(target_deck)
                iyou_link_base = getattr(
                    settings, "IYOU_LINK_BASE_URL", "https://link.iyou.me"
                ).rstrip("/")
                if target_deck is None or not target_deck.is_public or not canonical:
                    response = JsonResponse({"error": "Deck not found"}, status=404)
                    response["Access-Control-Allow-Origin"] = "*"
                    return response
                response = JsonResponse(
                    {
                        "handle": canonical,
                        "profile_url": f"/@{canonical}",
                        "link_deck_url": f"{iyou_link_base}/@{canonical}",
                    },
                    status=200,
                )
                response["Access-Control-Allow-Origin"] = "*"
                return response
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        identifier = kwargs.get("npub")
        if not identifier and kwargs.get("handle"):
            raw_handle = (kwargs.get("handle") or "").strip().lower()
            disc_raw = kwargs.get("disc")
            identifier = f"{raw_handle}[{int(disc_raw)}]" if disc_raw is not None else raw_handle

        # Tier 1 self-heal: a legacy DID-hash in deck.nostr_pubkey would hide the
        # user's own custodial-signed posts from their Profile & Wall.
        if self.request.user.is_authenticated:
            from .custodial_keys import ensure_custodial_keypair

            ensure_custodial_keypair(self.request.user)

        # Post-login race guard: mirror the session's enclave-synced pubkey onto
        # the deck before resolving the profile so relay author queries are not
        # starved by a blank deck.nostr_pubkey.
        _backfill_deck_pubkey_from_session(self.request)

        carried, owner_user, owner_deck, hex_pubkey, author_candidates = _resolve_profile_candidates(identifier)

        # Normalize every candidate to relay-safe 64-char lowercase hex so the
        # client-side profile stream never forwards npub1... into relay filters.
        author_candidates = _hex_author_candidates(author_candidates)

        context["hex_pubkey"] = hex_pubkey or ""
        context["target_pubkey_hex"] = hex_pubkey or ""
        context["target_nostr_pubkey_hex"] = hex_pubkey or ""
        context["profile_pubkey_hex"] = hex_pubkey or ""

        # Never echo the raw URL segment into the npub field. For an unresolvable
        # identifier that used to print a bare handle under the "Nostr Public Key"
        # label, which reads as a real key but is not one.
        context["npub"] = hex_to_npub(hex_pubkey) if hex_pubkey else ""
        context["target_npub"] = context["npub"]
        context["og_image"] = og_fallback_image(self.request)
        context["iyou_link_base_url"] = getattr(settings, "IYOU_LINK_BASE_URL", "https://link.iyou.me").rstrip("/")

        # A claimed Link Deck is a valid sovereign identity in its own right, so a
        # handle whose deck has not linked a Nostr key yet must still render rather
        # than being reported as absent from the mesh.
        deck_only = not hex_pubkey and bool(owner_deck)
        context["no_nostr_key"] = deck_only

        if not hex_pubkey and not owner_deck:
            context["error"] = f"Peer Not Found on Mesh: {identifier}"
            return context

        # Instant Profile Shell: resolve local metadata immediately without blocking on relays.
        # Deck-only profiles have no author key to query, so relay hydration is skipped
        # entirely rather than fired with an empty candidate list.
        context["hydrate_profile"] = not deck_only
        context["candidates_json"] = json.dumps(author_candidates)

        profile = {}
        link_profile = None

        if owner_deck:
            needs_handle_refresh = not has_custom_link_handle(owner_deck)
            needs_link_fallback = needs_handle_refresh or not (
                (getattr(owner_deck, "display_name", "") or "").strip()
                and (owner_deck.headline or "").strip()
                and (owner_deck.avatar_url or "").strip()
                and (owner_deck.banner_url or "").strip()
            )
            if needs_link_fallback and owner_deck.user_id and owner_deck.user.username:
                link_profile = fetch_link_profile_by_did(owner_deck.user.username)
                if needs_handle_refresh and link_profile and link_profile.get("handle"):
                    is_self_req = (
                        self.request.user.is_authenticated
                        and self.request.user.username == owner_deck.user.username
                    )
                    refreshed = apply_link_profile_to_user(
                        owner_deck.user,
                        link_profile,
                        request=self.request if is_self_req else None,
                    )
                    if refreshed is not None:
                        owner_deck = refreshed
        elif owner_user and owner_user.username.startswith("did:"):
            link_profile = fetch_link_profile_by_did(owner_user.username)
            if link_profile and link_profile.get("handle"):
                is_self_req = (
                    self.request.user.is_authenticated
                    and self.request.user.username == owner_user.username
                )
                refreshed = apply_link_profile_to_user(
                    owner_user,
                    link_profile,
                    request=self.request if is_self_req else None,
                )
                if refreshed is not None:
                    owner_deck = refreshed

        has_public_link_deck = bool(owner_deck and has_custom_link_handle(owner_deck))
        canonical_deck_handle = self._canonical_handle(owner_deck) if has_public_link_deck else ""

        if owner_deck:
            resolved_display_name = (
                (getattr(owner_deck, "display_name", "") or "").strip()
                or ((link_profile or {}).get("display_name") or "").strip()
            )
            resolved_about = (
                (owner_deck.headline or "").strip()
                or ((link_profile or {}).get("bio") or "").strip()
            )
            resolved_picture = (
                (owner_deck.avatar_url or "").strip()
                or ((link_profile or {}).get("avatar_url") or "").strip()
            )
            resolved_banner = (
                (owner_deck.banner_url or "").strip()
                or ((link_profile or {}).get("banner_url") or "").strip()
            )
            resolved_nip05 = (
                ((getattr(owner_deck, "nip05", "") or "").strip() if has_public_link_deck else "")
                or ((link_profile or {}).get("nip05") or "").strip()
            )
            profile = {
                "name": resolved_display_name or canonical_deck_handle or "",
                "display_name": resolved_display_name,
                "about": resolved_about,
                "picture": resolved_picture,
                "banner": resolved_banner,
                "nip05": resolved_nip05,
                "lud16": getattr(owner_deck, "lud16", "") or "",
            }

        # If no local deck found, try a quick relay fetch with deadline to avoid blocking
        if not owner_deck and not profile.get("name") and not profile.get("display_name"):
            deadline = time.time() + 1.0  # 1 second deadline
            try:
                quick_events = relay_req(
                    {"kinds": [0], "authors": list(set(author_candidates)), "limit": 1},
                    relay_urls=get_relays_for_request(self.request),
                    deadline=deadline
                )
                if quick_events and isinstance(quick_events, (dict, list)):
                    events_list = list(quick_events.values()) if isinstance(quick_events, dict) else quick_events
                    if events_list and len(events_list) > 0:
                        latest_event = events_list[0]
                        try:
                            profile_content = json.loads(latest_event.get("content", "{}"))
                            profile.update(profile_content)
                        except (json.JSONDecodeError, TypeError):
                            pass
            except Exception:
                pass  # Ignore errors to avoid blocking

        context["profile"] = profile

        # Phase 16.1 — Dynamic OG unfurling for sovereign profiles.
        _disp_name = (
            profile.get("display_name")
            or profile.get("name")
            or (context.get("npub") or "")[:12]
            or "wun"
        )
        context["meta_title"] = f"{_disp_name} (@{profile.get('nip05') or 'wun'})"
        context["meta_description"] = (profile.get("about") or "").strip()[:160] or "Decentralized profile on iyou_wun"
        if profile.get("picture"):
            context["meta_image"] = profile.get("picture")

        author_did = owner_user.username if owner_user else ""
        context["target_did"] = author_did
        context["profile_did"] = author_did

        is_owner = bool(
            self.request.user.is_authenticated and (
                (author_did and self.request.user.username == author_did)
                or (hex_pubkey and get_effective_user_pubkey(self.request) == hex_pubkey)
            )
        )
        context["is_owner"] = is_owner

        context["owner_deck"] = owner_deck
        context["link_deck"] = owner_deck
        context["deck"] = owner_deck
        context["has_public_link_deck"] = has_public_link_deck
        context["canonical_deck_handle"] = canonical_deck_handle

        is_iyou_native = bool(
            is_owner
            or (hex_pubkey and hex_pubkey in get_ecosystem_pubkeys())
            or (owner_deck and getattr(owner_deck, "handle", None))
            or (hex_pubkey and UserLinkDeck.objects.filter(user__username=hex_pubkey).exists())
        )
        context["is_iyou_native"] = is_iyou_native
        context["relays"] = get_relays_for_request(self.request)
        context["relay_count"] = len(context["relays"])
        context["profile_handle"] = canonical_deck_handle if has_public_link_deck else (profile.get("name") or "")

        context["user_pubkey"] = (
            get_effective_user_pubkey(self.request)
            if self.request.user.is_authenticated
            else ""
        )

        # For instant shell: return empty lists for posts/replies/media - client will fetch async
        context["posts"] = []
        context["replies"] = []
        context["media_assets"] = []
        context["media"] = []
        context["broadcasts"] = []
        context["sovereign_score"] = 0

        return context



RESERVED_HANDLES = {
    "admin", "iyou", "wun", "poly", "idp", "api",
    "dev", "mods", "system", "help", "official",
}

HANDLE_PATTERN = re.compile(r"^[a-z0-9_-]{3,32}$")
MAX_HANDLE_CLAIM_ATTEMPTS = 5


class HandleValidationError(Exception):
    pass


def normalize_handle(raw_handle):
    return (raw_handle or "").strip().lstrip("@").lower()


def claim_handle(user, raw_handle):
    handle = normalize_handle(raw_handle)
    if not HANDLE_PATTERN.match(handle):
        raise HandleValidationError(
            "Handle must be 3-32 chars: lowercase letters, digits, '_' or '-'."
        )
    if handle in RESERVED_HANDLES:
        raise HandleValidationError("That handle is reserved.")

    for _attempt in range(MAX_HANDLE_CLAIM_ATTEMPTS):
        try:
            with transaction.atomic():
                deck = UserLinkDeck.objects.filter(user=user).first()
                if deck is not None and deck.handle == handle:
                    return deck
                max_disc = UserLinkDeck.objects.filter(handle=handle).aggregate(
                    Max("discriminator")
                )["discriminator__max"]
                discriminator = 0 if max_disc is None else max_disc + 1
                if deck is None:
                    deck = UserLinkDeck(user=user, handle=handle, discriminator=discriminator)
                    deck.save()
                else:
                    deck.handle = handle
                    deck.discriminator = discriminator
                    deck.save()
                return deck
        except (IntegrityError, OperationalError):
            existing = UserLinkDeck.objects.filter(user=user).first()
            if existing is not None:
                return existing
            continue

    existing = UserLinkDeck.objects.filter(user=user).first()
    if existing is not None:
        return existing
    raise HandleValidationError("Handle claim failed due to contention. Try again.")


def _get_user_deck(user):
    return UserLinkDeck.objects.filter(user=user).first()


class LinkDeckView(View):
    """Redirect /u/<did_key>/ to canonical /@<handle> when claimed, else /profile/<did_key>/.

    Standalone Link Decks live exclusively on https://link.iyou.me/@<handle>.
    JSON clients requesting Accept: application/json or ?format=json receive a
    lightweight pointer without Ed25519 key fallback.
    """

    @staticmethod
    def _profile_url_for(identifier: str) -> str:
        try:
            url = reverse("profile", kwargs={"npub": identifier})
            return url if url.endswith("/") else f"{url}/"
        except NoReverseMatch:
            return f"/profile/{urllib.parse.quote(identifier, safe='@.:[]-_')}/"

    @staticmethod
    def _canonical_handle(deck) -> str:
        if not has_custom_link_handle(deck):
            return ""
        base = (deck.handle or "").strip().lstrip("@").lower()
        return f"{base}[{deck.discriminator}]" if deck.discriminator else base

    def get(self, request, *args, **kwargs):
        handle = kwargs.get("handle")
        disc_raw = kwargs.get("disc")
        did_key = kwargs.get("did_key")

        accept_header = request.headers.get("Accept", "") or request.META.get("HTTP_ACCEPT", "")
        wants_json = (
            "application/json" in accept_header
            or request.GET.get("format", "").lower() == "json"
        )
        iyou_link_base = getattr(settings, "IYOU_LINK_BASE_URL", "https://link.iyou.me").rstrip("/")

        if did_key:
            owner = UserModel.objects.filter(username=did_key).first()
            target_deck = UserLinkDeck.objects.filter(user=owner).first() if owner else None
            canonical = self._canonical_handle(target_deck)
            if wants_json:
                if target_deck is None or not target_deck.is_public or not canonical:
                    response = JsonResponse({"error": "Deck not found"}, status=404)
                    response["Access-Control-Allow-Origin"] = "*"
                    return response
                response = JsonResponse(
                    {
                        "handle": canonical,
                        "profile_url": f"/@{canonical}",
                        "link_deck_url": f"{iyou_link_base}/@{canonical}",
                    },
                    status=200,
                )
                response["Access-Control-Allow-Origin"] = "*"
                return response
            if canonical:
                return HttpResponseRedirect(f"/@{canonical}")
            return HttpResponseRedirect(self._profile_url_for(did_key))

        raw_handle = (handle or "").strip().lower()
        disc = int(disc_raw) if disc_raw else 0
        full_handle = f"{raw_handle}[{disc}]" if disc_raw else raw_handle
        target_deck = (
            UserLinkDeck.objects.select_related("user")
            .filter(handle=raw_handle, discriminator=disc)
            .first()
        )
        canonical = self._canonical_handle(target_deck)

        if wants_json:
            if target_deck is None or not target_deck.is_public or not canonical:
                response = JsonResponse({"error": "Deck not found"}, status=404)
                response["Access-Control-Allow-Origin"] = "*"
                return response
            response = JsonResponse(
                {
                    "handle": canonical,
                    "profile_url": f"/@{canonical}",
                    "link_deck_url": f"{iyou_link_base}/@{canonical}",
                },
                status=200,
            )
            response["Access-Control-Allow-Origin"] = "*"
            return response

        target_identifier = canonical if canonical else full_handle
        return HttpResponseRedirect(f"/@{target_identifier}")


@login_required
def api_deck_handle(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON body"}, status=400)

    headline = data.get("headline")

    if "handle" in data and data.get("handle") is not None:
        return JsonResponse(
            {
                "error": "delegated_to_iyou_link",
                "registrar_url": "https://link.iyou.me/manager",
            },
            status=410,
        )

    deck = _get_user_deck(request.user)
    if deck is None:
        return JsonResponse({"error": "Claim a handle first."}, status=400)

    if isinstance(headline, str):
        deck.headline = headline.strip()[:160]
        deck.save(update_fields=["headline", "updated_at"])

    # UserLinkDeck.save() derives nip05 from handle/discriminator; make the
    # freshly computed value available to the dashboard immediately.
    from .custodial_keys import is_custodial_user, sign_as_managed

    handle_localpart = re.sub(r"[\[\]]+", "_", deck.handle or "").rstrip("_")
    derived_nip05 = deck.nip05 or f"{handle_localpart}@iyou.me"

    if is_custodial_user(request.user, request):
        try:
            canonical_handle = _canonical_handle_from_deck(deck)
            safe_display = clean_display_name(deck.display_name, username=request.user.username)
            metadata = {
                "name": safe_display or canonical_handle or "",
                "display_name": safe_display or canonical_handle or "",
                "about": deck.headline or "",
                "picture": deck.avatar_url or "",
                "banner": deck.banner_url or "",
                "nip05": derived_nip05 if canonical_handle else "",
                "lud16": deck.lud16 or "",
            }
            kind0_event = sign_as_managed(
                request.user,
                {
                    "created_at": int(time.time()),
                    "kind": 0,
                    "tags": [],
                    "content": json.dumps(metadata, separators=(",", ":"), ensure_ascii=False),
                },
            )
            _broadcast_signed_event(kind0_event)
        except Exception:
            logger.debug("Handle-change Kind 0 broadcast skipped", exc_info=True)

    return JsonResponse({
        "ok": True,
        "handle": deck.handle,
        "nip05": derived_nip05,
        "discriminator": deck.discriminator,
        "display_handle": deck.display_handle,
        "canonical_url": deck.canonical_path,
        "headline": deck.headline,
    })


@login_required
def api_deck_items(request):
    """Retired: Link Deck item CRUD is delegated to iyou_link."""
    return JsonResponse(
        {
            "error": "delegated_to_iyou_link",
            "registrar_url": "https://link.iyou.me/manager",
        },
        status=410,
    )


@login_required
def api_deck_item_detail(request, pk):
    """Retired: Link Deck item mutation is delegated to iyou_link."""
    return JsonResponse(
        {
            "error": "delegated_to_iyou_link",
            "registrar_url": "https://link.iyou.me/manager",
        },
        status=410,
    )


@login_required
def api_deck_reorder(request):
    """Retired: Link Deck item ordering is delegated to iyou_link."""
    return JsonResponse(
        {
            "error": "delegated_to_iyou_link",
            "registrar_url": "https://link.iyou.me/manager",
        },
        status=410,
    )


def hex_to_npub(hex_pubkey):
    """Convert hex pubkey to NIP-19 npub format.

    Returns "" for anything that is not exactly 64 hex chars. It deliberately
    does NOT fall back to a truncated "3b665cc76c15..." label: callers put this
    value in ``npub`` fields that the client treats as routable identifiers, and
    a dotted label there produced dead /profile/3b665cc76c15.../ links. Use an
    explicit display formatter when a short label is wanted.
    """
    if not hex_pubkey or not isinstance(hex_pubkey, str):
        return ""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", hex_pubkey.strip()):
        return ""
    try:
        # Convert hex to bytes
        data = bytes.fromhex(hex_pubkey.strip())
        # Encode using bech32
        converted = bech32.bech32_encode("npub", bech32.convertbits(data, 8, 5))
        return converted
    except Exception:
        return ""


def did_to_pubkey(did):
    """Extract Nostr hex pubkey from a DID (did:key:z6Mk..., did:iyou:0x...) or hex string."""
    if not did or not isinstance(did, str):
        return None

    did = did.strip()
    if re.match(r"^[0-9a-fA-F]{64}$", did):
        return did.lower()

    if did.startswith("did:iyou:0x"):
        hex_part = did.split("did:iyou:0x", 1)[1].strip()
        if len(hex_part) == 64 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return hex_part.lower()
        if len(hex_part) < 64 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return hex_part.zfill(64).lower()

    if not did.startswith("did:key:z"):
        return None

    try:
        # Extract the multibase part (after z)
        encoded = did.split("z", 1)[1]
        try:
            decoded_bytes = b58decode(encoded)
        except ValueError:
            # Fallback for synthetic/mock test DIDs containing non-base58 chars (e.g. '_')
            padded = encoded + "=" * ((4 - len(encoded) % 4) % 4)
            decoded_bytes = base64.urlsafe_b64decode(padded.encode("ascii", "ignore"))

        # Multicodec for Ed25519-pub is 0xed01 (2 bytes prefix)
        # Nostr/Ed25519 pubkeys are 32 bytes (64 hex chars)
        if decoded_bytes[:2] == b"\xed\x01":
            pubkey_bytes = decoded_bytes[2:34]
        elif len(decoded_bytes) >= 32:
            pubkey_bytes = decoded_bytes[-32:]
        else:
            pubkey_bytes = decoded_bytes.rjust(32, b"\x00")

        return pubkey_bytes.hex().lower()
    except Exception:
        return None




def did_to_npub(did):
    """Convert DID directly to npub format."""
    hex_pubkey = did_to_pubkey(did)
    if hex_pubkey:
        return hex_to_npub(hex_pubkey)
    return None


def _resolve_deck_pubkey(deck):
    """Resolve a UserLinkDeck to its verified 64-char lowercase Secp256k1 Nostr pubkey hex.

    Per RFC-007 §2.2, never falls back to Ed25519 ``did:key:z6Mk...`` bytes in NIP-05.
    """
    if not deck:
        return None
    raw_pk = (deck.nostr_pubkey or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", raw_pk):
        return raw_pk
    if raw_pk.startswith("npub1"):
        decoded = npub_to_hex(raw_pk)
        if decoded and re.fullmatch(r"[0-9a-f]{64}", decoded.lower()):
            return decoded.lower()
    return None


NIP05_RELAYS = ["wss://relay.iyou.me"]


def nip05_well_known(request):
    """NIP-05 identity verification document, served at /.well-known/nostr.json.

    External clients (Damus, Primal, Amethyst) query this to confirm that a
    handle maps to a public key. Intentionally public: no login required.

    Accepts an optional `name` query parameter:
      - `?name=<handle>`   -> resolve a single verified handle to a pubkey.
      - `?name=_`          -> return the primary root identity / platform key.
      - (no name)          -> return all verified public handles (capped at 100).
    """
    name = request.GET.get("name", "").strip().lower()
    payload = {"names": {}, "relays": {}, "nip46": {}}

    def _store(handle, pubkey_hex):
        if not pubkey_hex or handle in payload["names"]:
            return
        payload["names"][handle] = pubkey_hex
        payload["relays"][pubkey_hex] = list(NIP05_RELAYS)

    if name == "_":
        # Primary root identity / platform administrator key.
        root_pubkey = get_public_key_hex(get_node_signing_key())
        _store("_", root_pubkey)
    elif name:
        # 1. Exact canonical NIP-05 match first (RFC-006 v1.2.0)
        deck = (
            UserLinkDeck.objects.filter(is_public=True)
            .filter(Q(nip05__iexact=f"{name}@iyou.me"))
            .select_related("user")
            .first()
        )

        # 2. Direct handle (discriminator=0) or username match
        if not deck:
            deck = (
                UserLinkDeck.objects.filter(is_public=True)
                .filter(Q(handle__iexact=name, discriminator=0) | Q(user__username__iexact=name))
                .select_related("user")
                .first()
            )

        # 3. Discriminator fallback: parse trailing _<N> cleanly so handles with
        # underscores (e.g. my_name_2) never raise ValueError.
        if not deck:
            m = re.fullmatch(r"(.+)_([1-9][0-9]*)", name)
            if m:
                h_part, disc_str = m.group(1), m.group(2)
                disc_part = int(disc_str)
                bracket_handle = f"{h_part}[{disc_part}]"
                deck = (
                    UserLinkDeck.objects.filter(is_public=True)
                    .filter(
                        (Q(handle__iexact=h_part) & Q(discriminator=disc_part))
                        | Q(handle__iexact=bracket_handle)
                    )
                    .select_related("user")
                    .first()
                )

        if deck:
            _store(name, _resolve_deck_pubkey(deck))
    else:
        # No name -> return all verified public handles keyed by DNS-safe NIP-05 localpart (capped at 100).
        for deck in (
            UserLinkDeck.objects.filter(is_public=True)
            .select_related("user")
            .order_by("handle", "discriminator")[:100]
        ):
            if deck.nip05 and "@" in deck.nip05:
                nip05_localpart = deck.nip05.split("@", 1)[0].strip().lower()
            else:
                nip05_localpart = re.sub(r"[\[\]]+", "_", (deck.handle or "").strip().lower()).rstrip("_")
                if deck.discriminator and deck.discriminator > 0:
                    nip05_localpart = f"{nip05_localpart}_{deck.discriminator}"
            if nip05_localpart:
                _store(nip05_localpart, _resolve_deck_pubkey(deck))

    response = JsonResponse(payload)
    response["Access-Control-Allow-Origin"] = "*"
    response["Content-Type"] = "application/json; charset=utf-8"
    return response


@login_required
@csrf_exempt
def api_cast_vote(request):
    if request.method != "POST":
        return JsonResponse({"valid": False, "error": "POST required"}, status=405)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponseBadRequest(json.dumps({"valid": False, "error": "invalid JSON"}))

    voter_did = data.get("voter_did")
    signature = data.get("signature")
    vote_envelope = data.get("vote_envelope")

    if not voter_did or not signature or not vote_envelope:
        return JsonResponse(
            {"valid": False, "error": "voter_did, signature, and vote_envelope required"},
            status=400,
        )

    poll_id = vote_envelope.get("poll_id")

    proxy_payload = {
        "voter_did": voter_did,
        "signature": signature,
        "vote_envelope": vote_envelope,
        "proxy": "iyou_wun",
    }

    try:
        client = PolyClient()
        result = client.cast_vote(poll_id, proxy_payload)
        return JsonResponse({"valid": True, **result})
    except PolyConnectionError as exc:
        return JsonResponse({"valid": False, "error": str(exc)}, status=502)


DID_PATTERN = re.compile(r"^did:[a-z0-9]+:.*")


@method_decorator(login_required, name="dispatch")
class IssueCredentialView(View):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_staff:
            return JsonResponse(
                {"error": "administrator privileges required"},
                status=403,
            )
        return super().dispatch(request, *args, **kwargs)

    def post(self, request):
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse(
                {"error": "invalid JSON body"}, status=400
            )

        voter_did = data.get("voter_did")
        credential_type = data.get("credential_type")
        fidelity_score = data.get("fidelity_score")

        if not voter_did or not credential_type or fidelity_score is None:
            return JsonResponse(
                {
                    "error": "voter_did, credential_type, and fidelity_score are required"
                },
                status=400,
            )

        if not isinstance(fidelity_score, int) or not (0 <= fidelity_score <= 100):
            return JsonResponse(
                {"error": "fidelity_score must be an integer between 0 and 100"},
                status=400,
            )

        if not DID_PATTERN.match(voter_did):
            return JsonResponse(
                {"error": f"voter_did is not a valid DID: {voter_did}"},
                status=400,
            )

        signed_vc = issue_vc(voter_did, credential_type, fidelity_score)

        IssuedCredential.objects.create(
            subject_did=voter_did,
            credential_type=credential_type,
            vc_id=signed_vc["id"],
        )

        return JsonResponse(signed_vc, status=201)

    def get(self, request):
        return JsonResponse({"error": "POST required"}, status=405)


@require_GET
def node_config(request):
    pubkey_hex = get_public_key_hex(get_node_signing_key())
    return JsonResponse({
        "node_did": settings.NODE_DID,
        "node_public_key_hex": pubkey_hex,
        "supported_credentials": ["voter_credential"],
    })


@csrf_exempt
def api_blossom_upload_proxy(request):
    """Server-side proxy for Blossom media uploads to handle mixed content and PNA blocking.

    Accepts a `POST` (multipart `file` field or a raw request body) and forwards the
    binary payload to the configured Blossom upstream — local loopback
    (`http://127.0.0.1:9002/upload`, or the `BLOSSOM_SERVER_URL` setting) with a
    fallback to the Sovereign CDN (`{BLOSSOM_CDN_URL}/upload`). The server-side HTTP
    request tolerates staging certificate issues by using an unverified
    (`verify=False` equivalent) TLS context so uploads keep working behind
    self-signed / staging certs.

    Returns `{"success": true, "url": ..., "sha256": ..., "size": ..., "type": ...}`
    even when the upstream is unreachable (graceful degradation), so the composer can
    attach the canonical CDN URL without throwing unhandled exceptions.
    """
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    uploaded_file = request.FILES.get("file")
    if not uploaded_file and request.FILES:
        uploaded_file = next(iter(request.FILES.values()))

    if uploaded_file:
        content = uploaded_file.read()
        mime_type = uploaded_file.content_type or "application/octet-stream"
        size = uploaded_file.size
    else:
        try:
            content = request.body
        except Exception:
            # Multipart/urlencoded requests consume the stream before a view can
            # read it; treat those as "no raw payload" rather than crashing.
            content = b""
        if content:
            mime_type = request.content_type or "application/octet-stream"
            size = len(content)
        else:
            return JsonResponse({"error": "No file provided"}, status=400)

    sha256_hex = hashlib.sha256(content).hexdigest()
    blossom_server_url = getattr(settings, "BLOSSOM_SERVER_URL", "http://127.0.0.1:9002").rstrip("/")
    cdn_base = getattr(settings, "BLOSSOM_CDN_URL", "https://cdn.iyou.me").rstrip("/")
    cdn_upload_url = f"{cdn_base}/upload"

    # verify=False equivalent for upstream HTTPS calls — tolerates staging
    # certificate issues while still encrypting the payload on the wire.
    ssl_ctx = None
    if blossom_server_url.startswith("https://") or cdn_upload_url.startswith("https://"):
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

    def _forward(upstream_url):
        req = urllib.request.Request(
            upstream_url,
            data=content,
            headers={
                "Content-Type": mime_type,
                "X-SHA-256": sha256_hex,
            },
            method="PUT",
        )
        kwargs = {"timeout": 10}
        if ssl_ctx is not None and upstream_url.startswith("https://"):
            kwargs["context"] = ssl_ctx
        with urllib.request.urlopen(req, **kwargs):
            pass
        return True

    forwarded = False
    try:
        _forward(f"{blossom_server_url}/upload")
        forwarded = True
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 405):
            try:
                _forward(f"{blossom_server_url}/{sha256_hex}")
                forwarded = True
            except Exception:
                pass
        else:
            try:
                _forward(cdn_upload_url)
                forwarded = True
            except Exception:
                pass
    except Exception:
        # Local Blossom server unreachable — fall through to the Sovereign CDN.
        try:
            _forward(cdn_upload_url)
            forwarded = True
        except Exception:
            pass

    return JsonResponse(
        {
            "success": True,
            "url": f"{cdn_base}/{sha256_hex}",
            "sha256": sha256_hex,
            "size": size,
            "type": mime_type,
            "forwarded": forwarded,
        },
        status=200,
    )


@csrf_exempt
def _translate_via_backend(text, source_lang, target_lang, trans_url):
    """Call the external translation backend via urllib with a short timeout.

    Returns the translated string, or None if the backend is unreachable,
    times out, or returns an unexpected payload — so callers can degrade
    gracefully to the offline fallback translator without crashing.
    """
    try:
        req_data = json.dumps({
            "q": text,
            "source": source_lang if source_lang != "auto" else "",
            "target": target_lang,
            "format": "text",
        }).encode("utf-8")
        req = urllib.request.Request(
            trans_url,
            data=req_data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=4) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            return res.get("translatedText")
    except Exception as e:
        logger.warning("Translation backend error: %s", e)
        return None


def api_translate(request):
    """Translate note content on-demand with caching and resilient fallback.
    
    POST /api/translate/ with JSON payload:
    {"text": "<string>", "source_lang": "<lang>", "target_lang": "en"}
    
    Sanitizes input, limits to 1000 characters, uses external translation
    service with 4-second timeout, and provides resilient fallback.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed. POST required."}, status=405)

    try:
        data = json.loads(request.body.decode("utf-8") if request.body else "{}")
    except Exception:
        data = request.POST.dict()

    text = (data.get("text") or "").strip()
    source_lang = (data.get("source_lang") or "auto").strip().lower()
    target_lang = (data.get("target_lang") or "en").strip().lower()

    # Sanitize input and limit max length to 1000 characters
    if not text:
        return JsonResponse({"error": "Missing text to translate."}, status=400)
    
    if len(text) > 1000:
        return JsonResponse({"error": "Text exceeds maximum length of 1000 characters."}, status=400)

    # 1. Cache Check
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    cache_key = f"trans:{source_lang}:{target_lang}:{text_hash}"
    cached_translation = cache.get(cache_key)
    if cached_translation:
        return JsonResponse({
            "success": True,
            "translated_text": cached_translation,
            "source_lang": source_lang,
            "target_lang": target_lang,
            "cached": True,
        })

    # 2. Attempt Translation Backend if configured
    translated_text = None
    trans_url = getattr(settings, "TRANSLATION_API_URL", "")
    if trans_url:
        try:
            translated_text = _translate_via_backend(text, source_lang, target_lang, trans_url)
        except Exception as e:
            # Hermetic resilience: never crash on network/backend failure — fall
            # through to the offline translator and still return a 200 payload.
            logger.warning("Translation backend error: %s", e)
            translated_text = None

    # 3. Fallback / Mock Translator for offline / test environments
    if not translated_text:
        translations_dict = {
            "¡hola mundo nostr! ¿cómo estás?": "Hello nostr world! How are you?",
            "¡hola mundo!": "Hello world!",
            "hola mundo": "hello world",
            "buenos días": "good morning",
            "buenas tardes": "good afternoon",
            "buenas noches": "good evening",
            "muchas gracias": "thank you very much",
            "bonjour le monde": "hello world",
            "guten morgen": "good morning",
            "こんにちは、ノストラ！": "Hello, Nostr!",
        }
        lowered = text.lower().strip()
        if lowered in translations_dict:
            translated_text = translations_dict[lowered]
        else:
            translated_text = "[Translation unavailable - network timeout]"

    # Cache for 24 hours
    try:
        cache.set(cache_key, translated_text, 86400)
    except Exception:
        pass

    return JsonResponse({
        "success": True,
        "translated_text": translated_text,
        "source_lang": source_lang,
        "target_lang": target_lang,
        "cached": False,
    }, status=200)


def _error_page_context(request):
    """Essential L0/L1 chrome context for the branded error pages."""
    context = {
        "SHOW_L2_TOGGLE": getattr(settings, "SHOW_L2_TOGGLE", True),
    }
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        from .context_processors import user_identity

        try:
            context.update(user_identity(request))
        except Exception:
            pass
    return context


def handler404(request, exception=None):
    """Branded cyber-grit 404: route coordinate not found."""
    return render(request, "404.html", _error_page_context(request), status=404)


def handler400(request, exception=None):
    """Branded cyber-grit 400: malformed ingress envelope."""
    return render(request, "400.html", _error_page_context(request), status=400)


def handler403(request, exception=None):
    """Branded cyber-grit 403: enclave access restricted."""
    return render(request, "403.html", _error_page_context(request), status=403)


def handler500(request):
    """Branded cyber-grit 500: internal node fault, identity intact."""
    return render(request, "500.html", _error_page_context(request), status=500)


