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

"""Satellite wrapper around ``docs/ecosystem_shared/iyou_notify.py``.

Loads the canonical zero-dependency ``iyou_notify`` module from
``docs/ecosystem_shared/iyou_notify.py`` when present on disk and provides a
self-contained stdlib fallback so stripped Docker images (where ``docs/`` may
be excluded by ``.dockerignore``) keep working cleanly.

Enforces:
- Level 0 fail-closed (``derivation_level <= 0`` or ``is_root_anchor=True``)
- RFC-007 key discipline: only explicit 64-char hex Secp256k1 Nostr pubkeys are
  synced to ``iyou_noti``; Ed25519 ``did:key`` bytes are NEVER derived.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)

DEFAULT_NOTI_BASE_URL = "https://noti.iyou.me"
DEFAULT_BELL_TOKEN_TTL_SECONDS = 900

_ALLOWED_DID_PREFIXES = ("did:key:", "did:web:")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_WHITESPACE_RE = re.compile(r"\s")
_SOURCE_APP_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_VALID_PRIORITIES = frozenset({"urgent", "standard", "quiet"})


def _load_shared_module():
    """Load ``docs/ecosystem_shared/iyou_notify.py`` when present on disk."""
    candidates = [
        Path(getattr(settings, "BASE_DIR", Path(__file__).resolve().parents[2]))
        / "docs"
        / "ecosystem_shared"
        / "iyou_notify.py",
        Path(__file__).resolve().parents[2]
        / "docs"
        / "ecosystem_shared"
        / "iyou_notify.py",
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("_iyou_notify_shared", path)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
    return None


_shared = _load_shared_module()


def _get_setting(name: str, default: str = "") -> str:
    try:
        if getattr(settings, "configured", True):
            val = getattr(settings, name, None)
            if val is not None and str(val).strip() != "":
                return str(val).strip()
    except Exception:
        pass
    env_val = os.environ.get(name, "")
    if env_val and env_val.strip():
        return env_val.strip()
    return default


def _normalize_valid_did(did: Any) -> str | None:
    if not isinstance(did, str):
        return None
    cleaned = did.strip()
    if not cleaned or len(cleaned) > 128 or _WHITESPACE_RE.search(cleaned):
        return None
    for prefix in _ALLOWED_DID_PREFIXES:
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            return cleaned
    return None


def _normalize_hex64(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not _HEX64_RE.fullmatch(cleaned):
        return None
    return cleaned.lower()


def _normalize_allowed_level(
    derivation_level: Any,
    *,
    is_root_anchor: bool = False,
) -> int | None:
    """Return validated persona derivation level >= 1, or None (fail-closed)."""
    if is_root_anchor or isinstance(derivation_level, bool):
        return None
    try:
        level_int = int(derivation_level)
    except (TypeError, ValueError):
        return None
    if level_int <= 0:
        return None
    return level_int


def resolve_session_derivation_level(session: Any) -> int:
    """Resolve derivation_level from session without ever coercing ``0`` to ``1``.

    If either ``derivation_level`` or ``active_persona_level`` is ``<= 0``,
    returns ``0`` (fail-closed on Level 0). Defaults to ``1`` only when neither
    key is set.
    """
    if not session or not hasattr(session, "get"):
        return 1
    found: list[int] = []
    for key in ("derivation_level", "active_persona_level"):
        val = session.get(key)
        if val is not None:
            if isinstance(val, bool):
                return 0
            try:
                parsed = int(val)
            except (TypeError, ValueError):
                return 0
            if parsed <= 0:
                return 0
            found.append(parsed)
    return found[0] if found else 1


def is_session_root_anchor(session: Any) -> bool:
    """Return True if the session marks the active identity as the L0 Root Anchor."""
    if not session or not hasattr(session, "get"):
        return False
    return bool(session.get("is_root_anchor", False))


def _resolve_noti_base_url() -> str:
    url = (
        _get_setting("NOTI_BASE_URL", "")
        or _get_setting("NOTI_PUBLIC_URL", "")
        or DEFAULT_NOTI_BASE_URL
    )
    return url.rstrip("/")


def _resolve_noti_internal_url() -> str:
    url = (
        _get_setting("NOTI_INTERNAL_URL", "")
        or _get_setting("NOTI_BASE_URL", "")
        or _get_setting("NOTI_PUBLIC_URL", "")
        or DEFAULT_NOTI_BASE_URL
    )
    return url.rstrip("/")


# ---------------------------------------------------------------------------
# Fallback stdlib primitives (used only when docs/ecosystem_shared/iyou_notify.py
# is absent in a stripped container image)
# ---------------------------------------------------------------------------


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _fallback_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    service_token: str,
    timeout: float = 2.0,
) -> bool:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Iyou-Service-Token": service_token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except urllib.error.HTTPError as exc:
        logger.warning("iyou_noti POST %s failed with HTTP %s: %s", url, exc.code, exc.reason)
        return False
    except Exception:
        logger.exception("iyou_noti POST %s failed unexpectedly", url)
        return False


def _fallback_mint_bell_token(
    did: str,
    derivation_level: int = 1,
    secret: str | None = None,
    ttl_seconds: int = DEFAULT_BELL_TOKEN_TTL_SECONDS,
    *,
    is_root_anchor: bool = False,
    exp: int | None = None,
) -> str | None:
    normalized_did = _normalize_valid_did(did)
    if normalized_did is None:
        return None
    level_int = _normalize_allowed_level(derivation_level, is_root_anchor=is_root_anchor)
    if level_int is None:
        return None
    signing_secret = (
        str(secret).strip()
        if secret is not None
        else (_get_setting("NOTI_BELL_TOKEN_SECRET", "") or _get_setting("NOTI_SERVICE_TOKEN", ""))
    )
    if not signing_secret:
        return None
    if exp is None:
        if isinstance(ttl_seconds, bool) or int(ttl_seconds) <= 0:
            return None
        exp_ts = int(time.time()) + int(ttl_seconds)
    else:
        exp_ts = int(exp)
    payload_bytes = json.dumps(
        {"did": normalized_did, "level": level_int, "exp": exp_ts},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(
        signing_secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def mint_noti_bell_token(
    did: str,
    derivation_level: int = 1,
    secret: str | None = None,
    ttl_seconds: int = DEFAULT_BELL_TOKEN_TTL_SECONDS,
    *,
    is_root_anchor: bool = False,
    exp: int | None = None,
) -> str | None:
    """Mint an HMAC-SHA256 Bell Bearer token (fail-closed on Level 0)."""
    if _shared is not None:
        return _shared.mint_noti_bell_token(
            did,
            derivation_level=derivation_level,
            secret=secret,
            ttl_seconds=ttl_seconds,
            is_root_anchor=is_root_anchor,
            exp=exp,
        )
    return _fallback_mint_bell_token(
        did,
        derivation_level=derivation_level,
        secret=secret,
        ttl_seconds=ttl_seconds,
        is_root_anchor=is_root_anchor,
        exp=exp,
    )


def noti_header_context(request: Any) -> dict[str, Any]:
    """Django template context processor for Layer 1 ``#notification-bell-btn``.

    Populates ``noti_base_url``, ``noti_bell_token``, ``noti_active_did``, and
    ``noti_enabled``. Always fails closed for anonymous, invalid-DID, or Level 0
    sessions.
    """
    base_url = _resolve_noti_base_url()
    empty: dict[str, Any] = {
        "noti_base_url": base_url,
        "noti_bell_token": "",
        "noti_active_did": "",
        "noti_enabled": False,
    }

    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return empty

    session = getattr(request, "session", {}) or {}
    if is_session_root_anchor(session) or resolve_session_derivation_level(session) <= 0:
        return empty

    if _shared is not None:
        ctx = dict(_shared.noti_header_context(request))
        ctx["noti_base_url"] = base_url
        return ctx

    username = str(getattr(user, "username", "") or "").strip()
    raw_did = session.get("user_did") or session.get("custodial_did") or username
    normalized_did = _normalize_valid_did(raw_did)
    if normalized_did is None:
        return empty

    level = resolve_session_derivation_level(session)
    root_anchor = is_session_root_anchor(session)
    try:
        ttl = int(_get_setting("NOTI_BELL_TOKEN_TTL_SECONDS", str(DEFAULT_BELL_TOKEN_TTL_SECONDS)))
    except ValueError:
        ttl = DEFAULT_BELL_TOKEN_TTL_SECONDS

    token = mint_noti_bell_token(
        normalized_did,
        derivation_level=level,
        ttl_seconds=ttl,
        is_root_anchor=root_anchor,
    )
    if not token:
        return empty
    return {
        "noti_base_url": base_url,
        "noti_bell_token": token,
        "noti_active_did": normalized_did,
        "noti_enabled": True,
    }


def iyou_notify(
    *,
    event_id: str,
    source_app: str,
    recipient_did: str,
    category: str,
    title: str,
    body: str = "",
    priority: str = "standard",
    action_url: str = "",
    actor_did: str = "",
    actor_label: str = "",
    group_key: str = "",
    recipient_pubkey_hex: str = "",
    metadata: dict[str, Any] | None = None,
    derivation_level: int = 1,
    is_root_anchor: bool = False,
    async_send: bool = True,
    timeout: float = 2.0,
) -> bool:
    """Emit a canonical Path B notification to ``iyou_noti``."""
    if _shared is not None:
        return bool(
            _shared.iyou_notify(
                event_id=event_id,
                source_app=source_app,
                recipient_did=recipient_did,
                category=category,
                title=title,
                body=body,
                priority=priority,
                action_url=action_url,
                actor_did=actor_did,
                actor_label=actor_label,
                group_key=group_key,
                recipient_pubkey_hex=recipient_pubkey_hex,
                metadata=metadata,
                derivation_level=derivation_level,
                is_root_anchor=is_root_anchor,
                async_send=async_send,
                timeout=timeout,
            )
        )

    level_int = _normalize_allowed_level(derivation_level, is_root_anchor=is_root_anchor)
    if level_int is None:
        return False
    normalized_did = _normalize_valid_did(recipient_did)
    if normalized_did is None:
        return False
    service_token = _get_setting("NOTI_SERVICE_TOKEN", "")
    if not service_token:
        return False
    clean_event_id = str(event_id or "").strip()[:128]
    clean_source_app = str(source_app or "").strip().lower()
    clean_title = str(title or "").strip()[:200]
    clean_category = str(category or "system").strip().lower()
    clean_priority = str(priority or "standard").strip().lower()
    if not clean_event_id or not clean_title or not _SOURCE_APP_RE.match(clean_source_app):
        return False
    if clean_priority not in _VALID_PRIORITIES:
        clean_priority = "standard"
    normalized_pubkey = ""
    if recipient_pubkey_hex and str(recipient_pubkey_hex).strip():
        normalized_pubkey = _normalize_hex64(recipient_pubkey_hex) or ""
        if not normalized_pubkey:
            return False
    payload: dict[str, Any] = {
        "event_id": clean_event_id,
        "source_app": clean_source_app,
        "recipient_did": normalized_did,
        "recipient_pubkey_hex": normalized_pubkey,
        "category": clean_category,
        "raw_priority": clean_priority,
        "title": clean_title,
        "body": str(body or ""),
        "action_url": str(action_url or "").strip()[:500],
        "actor_did": str(actor_did or "").strip()[:128],
        "actor_label": str(actor_label or "").strip()[:120],
        "group_key": str(group_key or "").strip()[:160],
        "metadata": dict(metadata) if isinstance(metadata, dict) else {},
        "derivation_level": level_int,
    }
    url = f"{_resolve_noti_internal_url()}/api/v1/ingest/"
    if async_send:
        thread = threading.Thread(
            target=_fallback_post_json,
            args=(url, payload),
            kwargs={"service_token": service_token, "timeout": timeout},
            name="iyou-noti-emit",
            daemon=True,
        )
        thread.start()
        return True
    return _fallback_post_json(url, payload, service_token=service_token, timeout=timeout)


def sync_noti_identity(
    did: str,
    nostr_pubkey_hex: str,
    derivation_level: int = 1,
    *,
    is_root_anchor: bool = False,
    async_send: bool = True,
    timeout: float = 2.0,
) -> bool:
    """Sync explicit persona DID <-> 64-hex Nostr pubkey mapping to ``iyou_noti``."""
    if _shared is not None:
        return bool(
            _shared.sync_noti_identity(
                did,
                nostr_pubkey_hex,
                derivation_level=derivation_level,
                is_root_anchor=is_root_anchor,
                async_send=async_send,
                timeout=timeout,
            )
        )

    level_int = _normalize_allowed_level(derivation_level, is_root_anchor=is_root_anchor)
    if level_int is None:
        return False
    normalized_did = _normalize_valid_did(did)
    if normalized_did is None:
        return False
    normalized_pubkey = _normalize_hex64(nostr_pubkey_hex)
    if normalized_pubkey is None:
        return False
    service_token = _get_setting("NOTI_SERVICE_TOKEN", "")
    if not service_token:
        return False
    payload: dict[str, Any] = {
        "did": normalized_did,
        "nostr_pubkey_hex": normalized_pubkey,
        "derivation_level": level_int,
    }
    url = f"{_resolve_noti_internal_url()}/api/v1/identity/sync/"
    if async_send:
        thread = threading.Thread(
            target=_fallback_post_json,
            args=(url, payload),
            kwargs={"service_token": service_token, "timeout": timeout},
            name="iyou-noti-id-sync",
            daemon=True,
        )
        thread.start()
        return True
    return _fallback_post_json(url, payload, service_token=service_token, timeout=timeout)


def sync_user_noti_identity(
    did: str,
    nostr_pubkey_hex: str,
    *,
    request: Any = None,
    derivation_level: int | None = None,
    is_root_anchor: bool | None = None,
    async_send: bool = True,
) -> bool:
    """Validate RFC-007 Secp256k1 pubkey & L1+ guard before invoking ``sync_noti_identity``.

    Only invokes ``sync_noti_identity`` when:
    - ``did`` is a valid ``did:key:`` or ``did:web:`` identifier
    - ``nostr_pubkey_hex`` passes strict 64-char hex validation (never Ed25519 DID bytes)
    - ``derivation_level >= 1`` and ``is_root_anchor`` is False (fail-closed on Level 0)
    """
    normalized_did = _normalize_valid_did(did)
    if normalized_did is None:
        return False

    normalized_pubkey = _normalize_hex64(nostr_pubkey_hex)
    if normalized_pubkey is None:
        return False

    session = getattr(request, "session", None) if request is not None else None
    root_anchor = (
        bool(is_root_anchor)
        if is_root_anchor is not None
        else is_session_root_anchor(session)
    )
    if root_anchor:
        return False

    raw_level = (
        derivation_level
        if derivation_level is not None
        else resolve_session_derivation_level(session)
    )
    level_int = _normalize_allowed_level(raw_level, is_root_anchor=False)
    if level_int is None:
        return False

    if request is not None:
        synced_keys = getattr(request, "_noti_identity_synced_keys", None)
        dedup_key = (normalized_did, normalized_pubkey, level_int)
        if isinstance(synced_keys, set) and dedup_key in synced_keys:
            return True
        if synced_keys is None:
            synced_keys = set()
            try:
                request._noti_identity_synced_keys = synced_keys
            except Exception:
                synced_keys = None
        if isinstance(synced_keys, set):
            synced_keys.add(dedup_key)

    return sync_noti_identity(
        did=normalized_did,
        nostr_pubkey_hex=normalized_pubkey,
        derivation_level=level_int,
        async_send=async_send,
    )
