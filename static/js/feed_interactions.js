/**
 * feed_interactions.js — Feed & Threading Controller
 * Handles post creation, NIP-10 threading, replies, polls, votes, media upload,
 * and all feed DOM rendering logic.
 *
 * Depends on: bridge_client.js (window.bridgeClient, window.escapeHtml, etc.)
 */
(function () {
    "use strict";

    // ---------- State ----------
    var pendingReply = null;
    var pendingVote = null;
    var pendingPoll = false;
    var pendingReaction = null;
    var pendingRepost = null;
    var pendingNomination = null;
    var pendingReport = null;
    var quotedTarget = null;
    var attachedMedia = null;
    var stagedMedia = [];

    // iyou_file zero-knowledge attachment staged from the keyhole-floppy
    // picker. Its shareUrl carries the #<dek> decryption fragment and is only
    // ever appended to the note body, never to public Nostr tags.
    var stagedEncryptedFile = null;
    var iyouFilePickerFallbackPromise = null;

    // 15-second ceiling for the iyou_home signature-approval handshake. If the
    // bridge never returns a signed event inside this window (or its socket
    // drops while waiting), the composer is restored and the user is told to
    // unlock iyou_home.
    var SIGNATURE_WAIT_TIMEOUT_MS = 15000;
    var signatureWaitTimer = null;
    var signatureWaitSocket = null;
    var signatureWaitSocketHandler = null;

    window.pendingReply = null;

    // ---------- Time Map / Circle Isolation Helpers ----------
    // Browser-side mirror of IYOU_PLATFORM_RELAYS in apps/core/nip10.py. Only
    // these endpoints may contribute events to the iyou circle from the client.
    var SOVEREIGN_RELAYS = ["ws://127.0.0.1:9003", "wss://relay.iyou.me"];

    // One deterministic snapshot per load/circle-switch. New network events are
    // staged in `stagedMap` and never touch the DOM until the reader opts in.
    window.wunFeedTimeMap = {
        snapshotMaxTs: 0,
        renderedIds: new Set(),
        stagedMap: new Map(),
        circle: 'iyou'
    };

    function activeFeedCircle() {
        if (window.circleFeedFilter && typeof window.circleFeedFilter.getActiveCircle === 'function') {
            return window.circleFeedFilter.getActiveCircle();
        }
        return new URLSearchParams(window.location.search).get('circle') || 'iyou';
    }

    function getEventTs(event) {
        return parseInt(event && (event.created_at_epoch || event.created_at), 10) || 0;
    }

    // Mirrors is_ecosystem_envelope() in apps/core/nip10.py: #iyou / iyou_* /
    // omni_social* tags OR a first-party relay origin.
    function isEcosystemEnvelope(event) {
        if (!event) return false;
        var tags = Array.isArray(event.tags) ? event.tags : [];
        for (var i = 0; i < tags.length; i++) {
            var t = tags[i];
            if (!Array.isArray(t) || t.length < 2) continue;
            var key = String(t[0]).trim().toLowerCase();
            var val = String(t[1]).trim().toLowerCase();
            if (key === 't' && val === 'iyou') return true;
            if (key === 'client' && (val === 'iyou' || val.indexOf('iyou_') === 0 || val.indexOf('omni_social') === 0)) return true;
        }
        var sources = [];
        var primary = event._primary_relay || event.primary_relay || event._relay_url || event.relay_url || '';
        if (primary) sources.push(primary);
        if (Array.isArray(event._relay_sources)) sources = sources.concat(event._relay_sources);
        if (Array.isArray(event.relay_sources)) sources = sources.concat(event.relay_sources);
        for (var j = 0; j < sources.length; j++) {
            if (SOVEREIGN_RELAYS.indexOf(String(sources[j] || '').trim().toLowerCase()) !== -1) return true;
        }
        return false;
    }

    // Tier 1 (did:web / managed) accounts sign server-side with their custodial
    // secp256k1 key. Sovereign (did:key) accounts keep the local iyou_home /
    // NIP-07 bridge path untouched.
    // Minimal bech32 npub encoder so client-rendered cards can always route to
    // /profile/<npub>/ even when the server has not decorated the event.
    function hexToNpub(hexPubkey) {
        var hex = String(hexPubkey || "").trim().toLowerCase();
        if (!/^[0-9a-f]{64}$/.test(hex)) return "";
        var bytes = [];
        for (var i = 0; i < 64; i += 2) bytes.push(parseInt(hex.slice(i, i + 2), 16));
        var acc = 0, bits = 0, values = [];
        for (var j = 0; j < bytes.length; j++) {
            acc = (acc << 8) | bytes[j];
            bits += 8;
            while (bits >= 5) { bits -= 5; values.push((acc >> bits) & 31); }
        }
        if (bits > 0) values.push((acc << (5 - bits)) & 31);
        var hrp = "npub";
        var expanded = [].concat(
            hrp.split("").map(function (c) { return c.charCodeAt(0) >> 5; }),
            [0],
            hrp.split("").map(function (c) { return c.charCodeAt(0) & 31; })
        );
        var polymodValues = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3];
        var checksumInput = expanded.concat(values, [0, 0, 0, 0, 0, 0]);
        var chk = 1;
        checksumInput.forEach(function (value) {
            var top = chk >> 25;
            chk = ((chk & 0x1ffffff) << 5) ^ value;
            for (var k = 0; k < 5; k++) {
                if ((top >> k) & 1) chk ^= polymodValues[k];
            }
        });
        chk ^= 1;
        var checksum = [];
        for (var m = 0; m < 6; m++) checksum.push((chk >> (5 * (5 - m))) & 31);
        var charset = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
        return hrp + "1" + values.concat(checksum).map(function (v) { return charset[v]; }).join("");
    }
    window.hexToNpub = hexToNpub;

    function isManagedCustodialAccount() {
        var tier = String(window.USER_ACCOUNT_TIER || '').toLowerCase();
        var did = String(window.USER_DID || window.CURRENT_SESSION_DID || '');
        var localOverride = window.USE_LOCAL_ENCLAVE === true || window.FORCE_ENCLAVE_SIGNING === true;
        if (localOverride) return false;
        return tier === 'l1' || tier === 'custodial' ||
            tier === 'managed_free' || tier === 'managed_premium' ||
            did.indexOf('did:web:') === 0;
    }

    async function custodialInteract(kind, content, tags, onSuccess, onFinally) {
        try {
            var response = await fetch('/api/notes/interact/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCsrfToken()
                },
                body: JSON.stringify({ kind: kind, content: content, tags: tags })
            });
            var data = await response.json().catch(function () { return {}; });
            if (!response.ok || !data.ok) {
                throw new Error(data.error || 'Action could not be published');
            }
            if (typeof onSuccess === 'function') onSuccess(data.event);
        } catch (err) {
            window.showToast(err.message || 'Action could not be published', 'error');
        } finally {
            if (typeof onFinally === 'function') onFinally();
        }
    }

    var _publishIdleLabel = null;
    var _publishLoadingHtml = null;

    function setManagedPublishState(active) {
        var textSpan = document.getElementById('postButtonText');
        var loadingSpan = document.getElementById('postButtonLoading');
        if (textSpan) {
            if (active) {
                if (_publishIdleLabel === null) _publishIdleLabel = textSpan.textContent;
                textSpan.textContent = 'Publishing...';
            } else if (_publishIdleLabel !== null) {
                textSpan.textContent = _publishIdleLabel;
            }
        }
        if (loadingSpan) {
            if (active) {
                if (_publishLoadingHtml === null) _publishLoadingHtml = loadingSpan.innerHTML;
                // The default spinner caption says "Waiting for Signature...",
                // which is misleading for custodial accounts with no bridge.
                loadingSpan.innerHTML = _publishLoadingHtml.replace('Waiting for Signature...', 'Publishing...');
            } else if (_publishLoadingHtml !== null) {
                loadingSpan.innerHTML = _publishLoadingHtml;
            }
        }
    }

    async function publishManagedNote(payload, onSuccess, onFinally) {
        try {
            var response = await fetch('/api/notes/publish/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCsrfToken()
                },
                body: JSON.stringify(payload)
            });
            var data = await response.json().catch(function () { return {}; });
            if (!response.ok || !data.ok) {
                throw new Error(data.error || 'Could not publish note');
            }
            if (typeof onSuccess === 'function') onSuccess(data.event);
        } catch (err) {
            window.showToast(err.message || 'Could not publish note', 'error');
        } finally {
            setButtonLoading(false);
            setManagedPublishState(false);
            if (bridgeClient) {
                bridgeClient.isProcessing = false;
                bridgeClient.pendingEvent = null;
            }
            if (typeof onFinally === 'function') onFinally();
        }
    }

    function renderManagedOwnNote(event, useApiRenderer) {
        var container = document.getElementById('feed-container');
        if (!event || !event.id) return;
        event._relay_url = 'wss://relay.iyou.me';
        event.primary_relay = 'wss://relay.iyou.me';
        event.author_did = event.author_did || window.USER_DID || '';
        event.author_handle = event.author_handle || window.userHandle || '';
        event.author_name = event.author_name || window.userDisplayName || '';
        if (container) {
            if (useApiRenderer) {
                // API renderer preserves structured fields (poll options, replies)
                // that the optimistic relay renderer does not carry.
                appendNoteToFeed(event, container, null, 'top');
            } else if (addNoteToFeed(event)) {
                highlightFreshNoteCard(String(event.id));
            }
            var emptyState = document.getElementById('feed-empty-state');
            if (emptyState) { emptyState.classList.add('hidden'); emptyState.style.display = 'none'; }
            var circleEmpty = document.getElementById('circle-empty-state');
            if (circleEmpty) circleEmpty.remove();
            container.removeAttribute('data-hydrate');
        }
        var timeMap = window.wunFeedTimeMap;
        if (timeMap) {
            timeMap.renderedIds.add(event.id);
            timeMap.stagedMap.delete(event.id);
            var ts = Number(event.created_at) || 0;
            if (ts > timeMap.snapshotMaxTs) timeMap.snapshotMaxTs = ts;
            updateNewPostsPill();
        }
    }

    function resetManagedComposer() {
        var content = document.getElementById('postContent');
        if (content) content.value = '';
        if (typeof clearQuoteAttachment === 'function') clearQuoteAttachment();
        if (typeof clearMediaAttachment === 'function') clearMediaAttachment();
        if (typeof clearComposerStagedMedia === 'function') clearComposerStagedMedia();
        clearStagedEncryptedFile();
        attachedMedia = null;
        stagedMedia = [];
        quotedTarget = null;
    }

    function isKnownIyouAuthor(event) {
        if (!event) return false;
        var pk = String(event.pubkey_hex || event.pubkey || '').toLowerCase();
        var did = String(event.author_did || '').toLowerCase();
        var keys = (Array.isArray(window.IYOU_ECOSYSTEM_KEYS) ? window.IYOU_ECOSYSTEM_KEYS : [])
            .map(function (k) { return String(k).toLowerCase(); });
        if ((pk && keys.indexOf(pk) !== -1) || (did && keys.indexOf(did) !== -1)) return true;
        var active = window.activeProfile || {};
        var ap = String(active.nostr_pubkey_hex || active.pubkey_hex || active.pubkey || window.userPubkey || '').toLowerCase();
        if (pk && ap && pk === ap) return true;
        var ownDids = [window.userDid, window.CURRENT_SESSION_DID].filter(Boolean)
            .map(function (d) { return String(d).toLowerCase(); });
        return !!(did && ownDids.indexOf(did) !== -1);
    }

    function isRootFeedEvent(event) {
        if (!event) return false;
        if ([1, 1063, 30023].indexOf(Number(event.kind)) === -1) return false;
        if (event.parent_id || event.reply_to || event.parentId) return false;
        var tags = Array.isArray(event.tags) ? event.tags : [];
        for (var i = 0; i < tags.length; i++) {
            var t = tags[i];
            if (Array.isArray(t) && t[0] === 'e' && t[3] && (t[3] === 'reply' || t[3] === 'root')) return false;
        }
        return true;
    }

    // Explicit relay sets always pass through the pool's enabled/health filters.
    // The iyou circle is additionally pinned to the sovereign endpoints so a
    // NIP-65 hint can never widen an empty [ ⚡ iyou ] feed into the WAN mesh.
    function availableRelaysForCircle(circle) {
        if (!window.relayPool || typeof window.relayPool.getReadRelays !== 'function') return [];
        var isHttps = window.location.protocol === 'https:';
        return window.relayPool.getReadRelays().filter(function (url) {
            if (isHttps && String(url).indexOf('ws://') === 0) return false;
            return circle !== 'iyou' || SOVEREIGN_RELAYS.indexOf(url) !== -1;
        });
    }

    // ---------- Time Map State Controller ----------

    var _newPostMonitorTimer = null;
    var _newPostPollInFlight = false;

    function updateNewPostsPill() {
        var tm = window.wunFeedTimeMap;
        var pill = document.getElementById('new-posts-pill');
        var label = document.getElementById('new-posts-pill-label');
        if (!tm || !pill) return;
        var count = tm.stagedMap.size;
        if (label) {
            label.textContent = 'Show ' + count + ' new post' + (count === 1 ? '' : 's');
        }
        if (count > 0) pill.classList.remove('hidden');
        else pill.classList.add('hidden');
    }

    function resetTimeMapForCircle(circle) {
        var tm = window.wunFeedTimeMap;
        if (!tm) return;
        tm.circle = circle || activeFeedCircle();
        tm.snapshotMaxTs = 0;
        tm.renderedIds.clear();
        tm.stagedMap.clear();
        updateNewPostsPill();
    }

    function lockTimeMapSnapshot(container, circle) {
        if (!container) return;
        var tm = window.wunFeedTimeMap;
        if (!tm) return;
        tm.circle = circle || activeFeedCircle();
        tm.renderedIds.clear();
        tm.stagedMap.clear();
        var maxTs = 0;
        var cards = container.querySelectorAll('.feed-note-card');
        for (var i = 0; i < cards.length; i++) {
            var id = cards[i].getAttribute('data-note-card-id') || cards[i].getAttribute('data-note-id');
            if (id) tm.renderedIds.add(id);
            var ts = parseInt(cards[i].getAttribute('data-created-at'), 10) || 0;
            if (ts > maxTs) maxTs = ts;
        }
        // An empty feed locks to "now" so only genuinely newer posts get staged.
        tm.snapshotMaxTs = maxTs > 0 ? maxTs : Math.floor(Date.now() / 1000);
        updateNewPostsPill();
    }

    function stageNewPostCandidate(event, relayUrl, circle) {
        var tm = window.wunFeedTimeMap;
        if (!tm || !event || !event.id) return;
        if (tm.renderedIds.has(event.id) || tm.stagedMap.has(event.id)) return;
        if (!isRootFeedEvent(event)) return;
        if (relayUrl && !event._relay_url) event._relay_url = relayUrl;
        var ts = getEventTs(event);
        if (!ts || ts <= tm.snapshotMaxTs) return;
        var scope = circle || tm.circle || activeFeedCircle();
        if (scope === 'iyou' && !isEcosystemEnvelope(event) && !isKnownIyouAuthor(event)) return;
        tm.stagedMap.set(event.id, event);
        updateNewPostsPill();
    }

    function stageNewPostsOnce() {
        var tm = window.wunFeedTimeMap;
        var container = document.getElementById('feed-container');
        if (!tm || !tm.snapshotMaxTs || !container || _newPostPollInFlight) return;
        if (_isLoadingFeedNotes || _hydratingInitialFeed || _feedAbortController || _relayHydrating) return;
        _newPostPollInFlight = true;
        var circle = tm.circle || activeFeedCircle();
        var since = tm.snapshotMaxTs + 1;
        try {
            var relays = availableRelaysForCircle(circle);
            if (relays.length && window.relayPool && typeof window.relayPool.requestEvents === 'function') {
                window.relayPool.requestEvents(
                    { kinds: [1, 1063, 30023], since: since, limit: 25 },
                    function (event, relayUrl) { stageNewPostCandidate(event, relayUrl, circle); },
                    relays, 4000
                );
            }
            var urlParams = new URLSearchParams(window.location.search);
            var mode = urlParams.get('mode') || (circle === 'global' ? 'global' : 'network');
            var apiUrl = '/api/feed?circle=' + encodeURIComponent(circle) +
                '&mode=' + encodeURIComponent(mode) +
                '&since=' + encodeURIComponent(since) + '&limit=25';
            var activeRelays = getActiveRelays();
            if (activeRelays && activeRelays.length) {
                apiUrl += '&relays=' + encodeURIComponent(JSON.stringify(activeRelays));
            }
            fetch(apiUrl)
                .then(function (r) { return r.json(); })
                .then(function (data) {
                    var notes = data.notes || [];
                    notes.forEach(function (note) {
                        stageNewPostCandidate(note, note.primary_relay || note._primary_relay || '', circle);
                    });
                })
                .catch(function (err) { console.debug('New-post poll skipped:', err && err.message); })
                .finally(function () { _newPostPollInFlight = false; });
        } catch (err) {
            _newPostPollInFlight = false;
        }
    }

    function flushStagedPosts() {
        var tm = window.wunFeedTimeMap;
        var container = document.getElementById('feed-container');
        if (!tm || !container || tm.stagedMap.size === 0) return;
        var sorted = Array.from(tm.stagedMap.values()).sort(function (a, b) {
            return getEventTs(b) - getEventTs(a);
        });
        var firstCard = container.querySelector('.feed-note-card');
        // Reverse order keeps the newest card at the very top after each insert.
        sorted.slice().reverse().forEach(function (note) {
            appendNoteToFeed(note, container, null, 'top', firstCard);
            tm.renderedIds.add(note.id);
        });
        tm.snapshotMaxTs = sorted.reduce(function (max, note) {
            return Math.max(max, getEventTs(note));
        }, tm.snapshotMaxTs);
        tm.stagedMap.clear();
        updateNewPostsPill();

        var empty = document.getElementById('feed-empty-state');
        if (empty) { empty.classList.add('hidden'); empty.style.display = 'none'; }
        container.removeAttribute('data-hydrate');
        if (window.TrustLens && typeof window.TrustLens.scanDOM === 'function') window.TrustLens.scanDOM();
        else if (window.trustLens && typeof window.trustLens.scan === 'function') window.trustLens.scan(container);
        if (window.circleFeedFilter && typeof window.circleFeedFilter.applyFilters === 'function') {
            window.circleFeedFilter.applyFilters();
        }
        hydrateLocalTimestamps(document);
        checkAndApplyClamping(document);
        var feedTop = container.getBoundingClientRect().top + window.pageYOffset - 80;
        window.scrollTo({ top: Math.max(0, feedTop), behavior: 'smooth' });
    }

    function startNewPostMonitor() {
        var pill = document.getElementById('new-posts-pill');
        if (pill && !pill.dataset.wunMonitorBound) {
            pill.addEventListener('click', flushStagedPosts);
            pill.dataset.wunMonitorBound = '1';
        }
        if (_newPostMonitorTimer) return;
        window.addEventListener('relayPoolReconnected', function () {
            if (document.visibilityState === 'visible') stageNewPostsOnce();
        });
        document.addEventListener('visibilitychange', function () {
            if (document.visibilityState === 'visible') stageNewPostsOnce();
        });
        _newPostMonitorTimer = setInterval(function () {
            if (document.visibilityState === 'visible') stageNewPostsOnce();
        }, 25000);
    }

    // ---------- Renderability Check ----------

    function isRenderableNote(note) {
        if (!note) return false;
        var content = (note.content || "").trim();
        var tags = note.tags || [];

        // Suppress P2P mesh discovery tags and multiaddr beacons
        var p2pTags = ["miasma-peer", "p2p-beacon", "relay-ping", "node-discovery"];
        for (var i = 0; i < tags.length; i++) {
            var tag = tags[i];
            if (!Array.isArray(tag) || tag.length < 2) continue;
            if (tag[0] === "t" && p2pTags.indexOf(tag[1].toLowerCase()) !== -1) return false;
            if (["multiaddr", "peer_addr", "peer_id"].indexOf(tag[0]) !== -1) return false;
        }

        // If content is present, it is renderable
        if (content) return true;

        // If content is empty, check if media tags exist (NIP-94 / imeta / image URLs)
        for (var j = 0; j < tags.length; j++) {
            var t = tags[j];
            if (Array.isArray(t) && t.length >= 2 && ["imeta", "url", "image", "thumb"].indexOf(t[0]) !== -1) {
                return true;
            }
        }

        // Kind 30023 polls may carry empty content if question and options are in tags
        if (note.kind === 30023 || note.kind === "30023") {
            var hasTitle = !!(note.title || (Array.isArray(tags) && tags.some(function (t) { return t && t[0] === "title" && t[1]; })));
            var hasOptions = !!(note.poll_options || (Array.isArray(tags) && tags.some(function (t) { return t && t[0] === "option" && t[1]; })));
            if (hasTitle || hasOptions) return true;
        }

        return false;
    }

    // ---------- iyou_file Zero-Knowledge Attachments & Transfer Cards ----------

    var IYOU_FILE_PRODUCTION_URL = "https://file.iyou.me";
    var IYOU_FILE_LOCAL_PORT = "8033";
    // Matches canonical share links from the production vault and the local
    // dev server, with or without the trailing slash before the #<dek>.
    var IYOU_FILE_SHARE_RE = /https?:\/\/(?:file\.iyou\.me|127\.0\.0\.1:8033|localhost:8033)\/d\/([0-9a-fA-F]{64})\/?#([A-Za-z0-9._~+\/=:%-]+)/g;

    function isHttpLoopbackLocation() {
        if (!window.location || window.location.protocol !== "http:") return false;
        var hostname = String(window.location.hostname || "").toLowerCase();
        return hostname === "127.0.0.1" || hostname === "localhost" || hostname === "::1" || hostname === "[::1]";
    }

    function getConfiguredIyouFileBaseUrl() {
        var explicit = String((typeof window !== "undefined" && window.IYOU_FILE_BASE_URL) || "")
            .trim()
            .replace(/\/+$/, "");
        // On local HTTP loopback the production default is not a real
        // override: target the local iyou_file dev server instead.
        if (isHttpLoopbackLocation() && (!explicit || explicit === IYOU_FILE_PRODUCTION_URL)) {
            var host = String(window.location.hostname || "127.0.0.1");
            var localHost = host === "localhost" ? "localhost" : "127.0.0.1";
            return "http://" + localHost + ":" + IYOU_FILE_LOCAL_PORT;
        }
        return explicit || IYOU_FILE_PRODUCTION_URL;
    }

    function getAllowedIyouFileOrigins() {
        var origins = ["https://file.iyou.me", "http://127.0.0.1:8033", "http://localhost:8033"];
        try {
            var configured = new URL(getConfiguredIyouFileBaseUrl());
            if (configured.protocol === "https:" || configured.protocol === "http:") {
                origins.push(configured.origin);
            }
        } catch (e) { /* ignore malformed override */ }
        return origins;
    }

    function parseIyouFileShareUrl(rawUrl) {
        if (!rawUrl || typeof rawUrl !== "string") return null;
        var candidate = rawUrl.trim();
        if (!/^https?:\/\//i.test(candidate)) return null;
        var parsed;
        try {
            parsed = new URL(candidate);
        } catch (e) {
            return null;
        }
        if (getAllowedIyouFileOrigins().indexOf(parsed.origin) === -1) return null;
        var pathMatch = parsed.pathname.match(/^\/d\/([0-9a-fA-F]{64})\/?$/);
        if (!pathMatch) return null;
        var fragment = String(parsed.hash || "").replace(/^#/, "");
        if (!fragment || !/^[A-Za-z0-9._~+/=:%-]+$/.test(fragment)) return null;
        return {
            href: parsed.origin + "/d/" + pathMatch[1].toLowerCase() + "/#" + fragment,
            origin: parsed.origin,
            hostLabel: parsed.host,
            sha256: pathMatch[1].toLowerCase(),
            fragment: fragment,
        };
    }

    function keyholeFloppySvg(svgClass) {
        return '<svg class="' + svgClass + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
            '<path d="M5 3h11l5 5v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"/>' +
            '<path d="M7 3v5h8V3"/>' +
            '<circle cx="12" cy="14.5" r="4.25"/>' +
            '<circle cx="12" cy="13.7" r="1.1" fill="currentColor" stroke="none"/>' +
            '<path d="M11.3 14.5l-.4 2.1h2.2l-.4-2.1" fill="currentColor" stroke="none"/>' +
            '</svg>';
    }

    function renderIyouFileCard(parsed) {
        if (!parsed || !parsed.href || !parsed.sha256) return "";
        var safeHref = escapeAttr(parsed.href);
        var safeHost = escapeHtml(parsed.hostLabel || "file.iyou.me");
        var shortSha = parsed.sha256.slice(0, 12) + "\u2026" + parsed.sha256.slice(-6);
        return '<div class="my-2 rounded-xl border border-cyan-500/40 bg-slate-50 dark:bg-slate-900/95 text-slate-900 dark:text-slate-100 p-3 shadow-sm max-w-sm" data-role="iyou-file-card" data-sha256="' + escapeAttr(parsed.sha256) + '">' +
            '<div class="flex items-start gap-2.5">' +
            '<div class="w-9 h-9 rounded-lg bg-cyan-500/15 border border-cyan-500/30 text-cyan-600 dark:text-cyan-400 flex items-center justify-center shrink-0" aria-hidden="true">' + keyholeFloppySvg("w-5 h-5") + '</div>' +
            '<div class="min-w-0 flex-1">' +
            '<div class="flex flex-wrap items-center gap-1.5">' +
            '<span class="text-xs font-semibold text-slate-900 dark:text-slate-100">Encrypted File Transfer (<span class="font-mono">iyou_file</span>)</span>' +
            '<span class="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-mono font-semibold bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/30">Zero-Knowledge E2EE</span>' +
            '</div>' +
            '<div class="text-[11px] font-mono text-cyan-700 dark:text-cyan-400 truncate">' + safeHost + '</div>' +
            '<div class="text-[10px] font-mono text-slate-500 dark:text-slate-400 truncate mt-0.5">SHA-256 ' + escapeHtml(shortSha) + '</div>' +
            '</div></div>' +
            '<a href="' + safeHref + '" target="_blank" rel="noopener noreferrer" data-role="iyou-file-open-btn" class="mt-2.5 inline-flex items-center justify-center gap-1.5 w-full px-3 py-1.5 rounded-lg bg-cyan-600 hover:bg-cyan-500 text-white text-xs font-semibold transition shadow-sm no-underline">' +
            '<span aria-hidden="true">🔓</span><span>Open &amp; Decrypt</span>' +
            '</a></div>';
    }

    // Operates on already-escaped note HTML: swap iyou_file share URLs for rich
    // zero-knowledge transfer cards while keeping the #<dek> out of card text.
    function decorateIyouFileCards(escapedText) {
        var text = escapedText == null ? "" : String(escapedText);
        if (text.indexOf("/d/") === -1) return text;
        IYOU_FILE_SHARE_RE.lastIndex = 0;
        var out = "";
        var lastIndex = 0;
        var match;
        while ((match = IYOU_FILE_SHARE_RE.exec(text)) !== null) {
            var parsed = parseIyouFileShareUrl(match[0]);
            if (!parsed) continue;
            out += text.slice(lastIndex, match.index) + renderIyouFileCard(parsed);
            lastIndex = match.index + match[0].length;
        }
        if (!lastIndex) return text;
        return out + text.slice(lastIndex);
    }

    function formatEncryptedSize(bytes) {
        var n = Math.max(0, Number(bytes) || 0);
        if (n < 1024) return n + " B";
        var units = ["KB", "MB", "GB", "TB"];
        var i = -1;
        do {
            n /= 1024;
            i++;
        } while (n >= 1024 && i < units.length - 1);
        return (n >= 10 ? n.toFixed(0) : n.toFixed(1)) + " " + units[i];
    }

    function normalizeStagedEncryptedFile(item) {
        if (!item || typeof item !== "object") return null;
        var parsed = parseIyouFileShareUrl(item.shareUrl);
        if (!parsed) return null;
        var rawType = String(item.payloadType || "FILE").trim().toUpperCase();
        var payloadType = (rawType === "DIRECTORY" || rawType === "FOLDER" || rawType === "DIR") ? "DIRECTORY" : "FILE";
        var rawSha = String(item.sha256 || "").trim().toLowerCase();
        return {
            sha256: /^[0-9a-f]{64}$/.test(rawSha) ? rawSha : parsed.sha256,
            filename: String(item.filename || "").trim() || "encrypted-file",
            payloadType: payloadType,
            encryptedSizeBytes: Math.max(0, Number(item.encryptedSizeBytes) || 0),
            shareUrl: parsed.href,
            blossomUrl: String(item.blossomUrl || "").trim(),
        };
    }

    function renderStagedEncryptedFileChip() {
        var container = document.getElementById("staged-encrypted-file-chip");
        if (!container) return;
        container.innerHTML = "";
        if (!stagedEncryptedFile) {
            container.classList.add("hidden");
            container.classList.remove("flex");
            return;
        }
        container.classList.remove("hidden");
        container.classList.add("flex");

        var badge = document.createElement("span");
        badge.className = "shrink-0 px-1.5 py-0.5 rounded-md bg-cyan-600/20 text-cyan-700 dark:text-cyan-300 border border-cyan-500/30 font-mono text-[10px] font-semibold uppercase";
        badge.textContent = stagedEncryptedFile.payloadType;

        var nameEl = document.createElement("span");
        nameEl.className = "font-medium truncate max-w-[180px] sm:max-w-[260px]";
        nameEl.textContent = stagedEncryptedFile.filename;
        nameEl.title = stagedEncryptedFile.filename;

        var sizeEl = document.createElement("span");
        sizeEl.className = "shrink-0 text-[10px] font-mono text-slate-500 dark:text-slate-400";
        sizeEl.textContent = formatEncryptedSize(stagedEncryptedFile.encryptedSizeBytes);

        var removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.setAttribute("data-role", "remove-staged-encrypted-file");
        removeBtn.setAttribute("aria-label", "Remove " + stagedEncryptedFile.filename);
        removeBtn.title = "Remove attachment";
        removeBtn.className = "shrink-0 ml-0.5 w-5 h-5 inline-flex items-center justify-center rounded-md text-slate-500 dark:text-slate-400 hover:text-rose-600 dark:hover:text-rose-400 hover:bg-rose-500/10 transition font-bold leading-none";
        removeBtn.textContent = "\u00d7";
        removeBtn.addEventListener("click", function (e) {
            e.preventDefault();
            clearStagedEncryptedFile();
        });

        container.appendChild(badge);
        container.appendChild(nameEl);
        container.appendChild(sizeEl);
        container.appendChild(removeBtn);
    }

    function clearStagedEncryptedFile() {
        stagedEncryptedFile = null;
        renderStagedEncryptedFileChip();
    }

    function stageEncryptedFile(item) {
        var normalized = normalizeStagedEncryptedFile(item);
        if (!normalized) return null;
        stagedEncryptedFile = normalized;
        renderStagedEncryptedFileChip();
        var composer = document.getElementById("postContent");
        if (composer && typeof composer.focus === "function") composer.focus();
        return normalized;
    }

    function ensureIyouFilePickerLoaded() {
        if (window.IyouFilePicker && typeof window.IyouFilePicker.open === "function") {
            return Promise.resolve(window.IyouFilePicker);
        }
        if (iyouFilePickerFallbackPromise) return iyouFilePickerFallbackPromise;
        iyouFilePickerFallbackPromise = new Promise(function (resolve) {
            var script = document.createElement("script");
            script.src = "/static/js/file_picker_embed.js";
            script.async = true;
            script.onload = function () {
                iyouFilePickerFallbackPromise = null;
                resolve(window.IyouFilePicker && typeof window.IyouFilePicker.open === "function" ? window.IyouFilePicker : null);
            };
            script.onerror = function () {
                iyouFilePickerFallbackPromise = null;
                resolve(null);
            };
            document.head.appendChild(script);
        });
        return iyouFilePickerFallbackPromise;
    }

    function openEncryptedFilePicker() {
        ensureIyouFilePickerLoaded().then(function (sdk) {
            if (!sdk || typeof sdk.open !== "function") {
                showToast("Encrypted file picker unavailable. Check iyou_file connectivity.", true);
                return;
            }
            sdk.open({
                baseUrl: getConfiguredIyouFileBaseUrl(),
                theme: document.documentElement.classList.contains("dark") ? "dark" : "light",
                onSelect: function (item) {
                    var staged = stageEncryptedFile(item);
                    if (staged) {
                        showToast("Staged encrypted " + (staged.payloadType === "DIRECTORY" ? "folder" : "file") + ": " + staged.filename);
                    }
                },
            });
        });
    }

    function bindIyouFileComposerTrigger() {
        var btn = document.getElementById("btn-attach-encrypted-file");
        if (!btn || btn.dataset.iyouFileBound === "1") return;
        btn.dataset.iyouFileBound = "1";
        btn.addEventListener("click", function (e) {
            e.preventDefault();
            openEncryptedFilePicker();
        });
    }

    document.addEventListener("DOMContentLoaded", bindIyouFileComposerTrigger);
    if (document.readyState === "complete" || document.readyState === "interactive") {
        bindIyouFileComposerTrigger();
    }

    // ---------- Post (Kind 1) ----------

    async function postToNostr() {
        var content = document.getElementById("postContent");
        var text = content ? content.value.trim() : "";
        var originalText = text;
        if (!text && !attachedMedia && stagedMedia.length === 0 && !stagedEncryptedFile) {
            showToast("Please enter some content or attach media to post.", true);
            return;
        }
        var isManaged = isManagedCustodialAccount();
        var pk = isManaged ? String(window.userPubkey || '') : '';
        if (!isManaged) {
            try {
                pk = await bridgeClient.getEffectivePubkey();
            } catch (e) {
                setButtonLoading(false);
                if (bridgeClient) {
                    bridgeClient.isProcessing = false;
                    bridgeClient.pendingEvent = null;
                }
                showToast(e.message || "Failed to resolve public key", true);
                return;
            }
        }
        setButtonLoading(true);
        if (isManaged) setManagedPublishState(true);
        else bridgeClient.isProcessing = true;
        var tags = [];
        if (quotedTarget && quotedTarget.id) {
            tags.push(["q", quotedTarget.id, "wss://relay.iyou.me", quotedTarget.pubkey || ""]);
            if (quotedTarget.pubkey) tags.push(["p", quotedTarget.pubkey]);
        }
        if (stagedMedia.length > 0) {
            // Staged multi-attachment deck: stamp per-media content-addressed
            // tags and append the Blossom URLs to the note body (leading
            // newlines keep the URLs separable from authored text for the
            // server-side media card extractor).
            for (var si = 0; si < stagedMedia.length; si++) {
                var sm = stagedMedia[si];
                if (sm.url) tags.push(["url", sm.url]);
                if (sm.hash) tags.push(["x", sm.hash]);
                if (sm.mimeType) tags.push(["m", sm.mimeType]);
                if (sm.size) tags.push(["size", String(sm.size)]);
            }
            var mediaUrls = stagedMedia.map(function (m) { return m.url; }).filter(Boolean);
            if (mediaUrls.length > 0) {
                text = (text + "\n\n" + mediaUrls.join("\n")).trim();
            }
        } else if (attachedMedia && attachedMedia.url) {
            tags.push(["url", attachedMedia.url]);
            if (attachedMedia.hash) tags.push(["x", attachedMedia.hash]);
            if (attachedMedia.mimeType) tags.push(["m", attachedMedia.mimeType]);
            if (attachedMedia.size) tags.push(["size", String(attachedMedia.size)]);
        }
        if (stagedEncryptedFile && stagedEncryptedFile.shareUrl) {
            // Zero-knowledge share URL (with its #<dek> fragment) belongs in the
            // note body only: public Nostr tags must never carry the secret.
            text = (text ? text + "\n\n" : "") + stagedEncryptedFile.shareUrl;
            if (!tags.some(function (t) { return t[0] === "t" && t[1] === "iyou-file"; })) {
                tags.push(["t", "iyou-file"]);
            }
        }
        // Ecosystem tagging: every note authored in the composer is stamped with
        // the iyou client + network tag so circle feeds & indexes can attribute it.
        if (!tags.some(function (t) { return t[0] === "client" && t[1] === "iyou"; })) {
            tags.push(["client", "iyou"]);
        }
        if (!tags.some(function (t) { return t[0] === "t" && t[1] === "iyou"; })) {
            tags.push(["t", "iyou"]);
        }
        if (window.GEOGRAPHIC_SCOPE) {
            tags.push(["geo", window.GEOGRAPHIC_SCOPE]);
        }
        var kind = (attachedMedia && stagedMedia.length === 0 && !originalText) ? 1063 : 1;
        var event = {
            kind: kind,
            content: text,
            pubkey: pk,
            created_at: Math.floor(Date.now() / 1000),
            tags: tags,
        };
        if (isManaged) {
            // No Port 9001 handshake for custodial accounts: the server holds
            // the secp256k1 key and returns an already-signed NIP-01 event.
            await publishManagedNote({
                content: text,
                kind: kind,
                tags: tags,
                geo_scope: window.GEOGRAPHIC_SCOPE || ''
            }, function (signedEvent) {
                renderManagedOwnNote(signedEvent);
                resetManagedComposer();
                window.showToast('Note published to iyou network');
            });
            return;
        }
        try {
            bridgeClient.signEvent(event);
            armSignatureWait();
        } catch (err) {
            cancelSignatureWait();
            setButtonLoading(false);
            if (bridgeClient) {
                bridgeClient.isProcessing = false;
                bridgeClient.pendingEvent = null;
            }
            showToast(err.message || "Failed to request event signature", true);
        }
    }

    // ---------- Signature Wait Timeout ----------

    function cancelSignatureWait() {
        if (signatureWaitTimer) {
            clearTimeout(signatureWaitTimer);
            signatureWaitTimer = null;
        }
        if (signatureWaitSocket && signatureWaitSocketHandler) {
            try { signatureWaitSocket.removeEventListener("close", signatureWaitSocketHandler); } catch (e) { /* ignore */ }
            try { signatureWaitSocket.removeEventListener("error", signatureWaitSocketHandler); } catch (e) { /* ignore */ }
        }
        signatureWaitSocket = null;
        signatureWaitSocketHandler = null;
    }

    function restoreAfterSignatureTimeout() {
        cancelSignatureWait();
        // Restore the composer button back to its idle "Post Note" state so the
        // user is never stranded in the loading spinner after a silent fail.
        setButtonLoading(false);
        if (bridgeClient) {
            bridgeClient.isProcessing = false;
            bridgeClient.pendingEvent = null;
        }
        var toastFn = (typeof window.showToast === "function") ? window.showToast : null;
        if (toastFn) {
            toastFn("Signature request timed out. Please ensure iyou_home is unlocked.", "warning");
        }
    }

    function armSignatureWait() {
        cancelSignatureWait();
        signatureWaitTimer = setTimeout(restoreAfterSignatureTimeout, SIGNATURE_WAIT_TIMEOUT_MS);

        // Fail fast when the bridge socket drops while waiting for approval,
        // instead of holding the user for the full 15s.
        var sock = (bridgeClient && bridgeClient.socket) ? bridgeClient.socket : null;
        if (sock) {
            signatureWaitSocket = sock;
            signatureWaitSocketHandler = function () { restoreAfterSignatureTimeout(); };
            try { sock.addEventListener("close", signatureWaitSocketHandler); } catch (e) { /* ignore */ }
            try { sock.addEventListener("error", signatureWaitSocketHandler); } catch (e) { /* ignore */ }
        }
    }

    // ---------- Poly Ingestion Endpoint Helper ----------

    function getPolyIngestUrl() {
        var host = (typeof window !== "undefined" && window.location && window.location.hostname) ? window.location.hostname.toLowerCase() : "";
        var isDev = !host || host === "localhost" || host === "127.0.0.1" || host.endsWith(".localhost") || host.endsWith(".testserver");
        if (isDev) {
            return "http://127.0.0.1:8002/api/nostr/ingest/";
        }
        var polyDomain = (typeof window !== "undefined" && window.POLY_BASE_DOMAIN) ? window.POLY_BASE_DOMAIN : "poly.iyou.me";
        var scopePrefix = (typeof window !== "undefined" && window.GEOGRAPHIC_SCOPE) ? (window.GEOGRAPHIC_SCOPE + ".") : "";
        return "https://" + scopePrefix + polyDomain + "/api/nostr/ingest/";
    }

    // ---------- Broadcast Callback ----------

    function handleSignedEvent(pendingEvent, signedEvent) {
        // NIP-51 bookmark-list sync (Kind 10004) resolves its own broadcast
        // promise inside syncBookmarksToMesh — never route it through the
        // composer/optimistic-feed default flow below.
        var signedKind = (signedEvent && typeof signedEvent.kind === "number")
            ? signedEvent.kind
            : ((pendingEvent && typeof pendingEvent.kind === "number") ? pendingEvent.kind : null);
        if (signedKind === 10004) {
            if (bridgeClient) {
                bridgeClient.pendingEvent = null;
                bridgeClient.isProcessing = false;
            }
            cancelSignatureWait();
            return;
        }
        // A signed event arrived: the approval handshake succeeded, so any
        // pending 15-second wait timer is moot.
        cancelSignatureWait();
        if (pendingReply) {
            var replyRootId = pendingReply.rootId;
            var replyBtn = document.getElementById("reply-btn-" + replyRootId);
            broadcastReplyToRelays(signedEvent, replyRootId);
            pendingReply = null;
            window.pendingReply = null;
            bridgeClient.pendingEvent = null;
            bridgeClient.isProcessing = false;
            if (replyBtn) { replyBtn.disabled = false; replyBtn.textContent = "Reply"; }
        } else if (pendingVote) {
            var currentVote = pendingVote;
            fetch(getPolyIngestUrl(), {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(signedEvent)
            })
            .then(function (r) {
                var btn = currentVote.btn;
                if (r.ok) {
                    if (btn) {
                        btn.textContent = "Vote Cast";
                        btn.classList.remove("bg-amber-600", "hover:bg-amber-700");
                        btn.classList.add("bg-green-500", "cursor-default");
                    }
                    if (currentVote.form) {
                        currentVote.form.querySelectorAll("input").forEach(function (i) { i.disabled = true; });
                    }
                } else {
                    if (btn) {
                        btn.textContent = "Error \u2014 try again";
                        btn.disabled = false;
                    }
                }
            })
            .catch(function () {
                if (currentVote.btn) {
                    currentVote.btn.textContent = "Network Error";
                    currentVote.btn.disabled = false;
                }
            });
            bridgeClient.broadcastToRelays(signedEvent);
            pendingVote = null;
            bridgeClient.pendingEvent = null;
            bridgeClient.isProcessing = false;
        } else if (pendingPoll) {
            fetch(getPolyIngestUrl(), {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(signedEvent)
            })
            .then(function (r) {
                if (!r.ok) console.error("Direct poly ingestion failed, falling back to passive relay sync.");
            })
            .catch(function (err) { console.error("Network error during direct poly ingestion:", err); });
            bridgeClient.broadcastToRelays(pendingEvent);
            closePollModal();
            pendingPoll = false;
            bridgeClient.pendingEvent = null;
            bridgeClient.isProcessing = false;
        } else if (pendingReaction) {
            bridgeClient.broadcastToRelays(signedEvent, null, function (localOk, anyOk) {
                if (anyOk || localOk) {
                    showToast("Reaction published to mesh", "heart");
                } else {
                    showToast("Failed to broadcast reaction.", "error");
                }
            });
            pendingReaction = null;
            bridgeClient.pendingEvent = null;
            bridgeClient.isProcessing = false;
        } else if (pendingRepost) {
            bridgeClient.broadcastToRelays(signedEvent, null, function (localOk, anyOk) {
                if (anyOk || localOk) {
                    showToast("Note reposted to mesh relays", "repost");
                } else {
                    showToast("Failed to broadcast repost.", "error");
                }
            });
            pendingRepost = null;
            bridgeClient.pendingEvent = null;
            bridgeClient.isProcessing = false;
        } else if (pendingReport) {
            bridgeClient.broadcastToRelays(signedEvent, null, function (localOk, anyOk) {
                showToast("Report recorded locally and broadcast to mesh", "success");
            });
            pendingReport = null;
            bridgeClient.pendingEvent = null;
            bridgeClient.isProcessing = false;
        } else if (pendingNomination) {
            fetch(getPolyIngestUrl(), {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(signedEvent)
            }).catch(function () {});
            bridgeClient.broadcastToRelays(signedEvent, null, function () {
                showToast("🏆 Nominated for Post of the Day!");
            });
            pendingNomination = null;
            bridgeClient.pendingEvent = null;
            bridgeClient.isProcessing = false;
        } else {

            // Immediate optimistic ingestion: surface the locally-authored note
            // card the moment the signature returns — do NOT wait for external
            // relay gossip — with a brief green highlight fade, and hide any
            // empty/welcome banners so the fresh note visibly lands at the top.
            var optimisticEvent = signedEvent || pendingEvent;
            if (optimisticEvent && optimisticEvent.id) {
                var optimisticKind = Number(optimisticEvent.kind);
                if (optimisticKind === 1 || optimisticKind === 1063 || optimisticKind === 30023) {
                    if (addNoteToFeed(optimisticEvent)) {
                        highlightFreshNoteCard(String(optimisticEvent.id));
                    }
                    var optimisticEmptyState = document.getElementById("feed-empty-state");
                    if (optimisticEmptyState) {
                        optimisticEmptyState.classList.add("hidden");
                        optimisticEmptyState.style.display = "none";
                    }
                    var optimisticWelcome = document.getElementById("feed-welcome-banner");
                    if (optimisticWelcome) optimisticWelcome.style.display = "none";
                }
            }
            bridgeClient.broadcastToRelays(signedEvent, null, function (localOk, anyOk) {
                if (anyOk) {
                    showToast("Note published to mesh relays", "success");
                } else if (!localOk) {
                    showToast("Failed to broadcast to all relays. Event may not be visible.", true);
                }
                bridgeClient.resetPostState();
                var editor = document.getElementById("postContent");
                if (editor) editor.value = "";
                clearQuoteAttachment();
                clearMediaAttachment();
                clearComposerStagedMedia();
                clearStagedEncryptedFile();
            });
        }
    }

    window.handleSignedEvent = handleSignedEvent;

    // ---------- Relay Pool Sync Helpers ----------

    function getActiveRelays() {
        // Try to get custom relays from localStorage first
        var customRelays = [];
        try {
            var stored = localStorage.getItem("wun_custom_relays");
            if (stored) {
                customRelays = JSON.parse(stored);
            }
        } catch (e) {
            console.debug("Could not read wun_custom_relays from localStorage:", e);
        }
        
        // If no custom relays or error, try window.relayPool
        if (!customRelays || customRelays.length === 0) {
            if (window.relayPool && typeof window.relayPool.getRelays === "function") {
                try {
                    var poolRelays = window.relayPool.getRelays();
                    if (poolRelays && poolRelays.length > 0) {
                        customRelays = poolRelays;
                    }
                } catch (e) {
                    console.debug("Could not get relays from window.relayPool:", e);
                }
            }
        }
        
        // Filter to only enabled/active relay URLs
        var EXCLUDED_CLIENT_RELAYS = new Set(["wss://purplerelay.com", "wss://nos.lol"]);
        var enabledRelays = [];
        if (Array.isArray(customRelays)) {
            enabledRelays = customRelays.filter(function(relay) {
                // Handle objects with url/enabled properties or just strings
                if (typeof relay === "string") {
                    return relay.trim().length > 0 && (relay.startsWith("ws://") || relay.startsWith("wss://"));
                } else if (relay && typeof relay === "object") {
                    return relay.enabled !== false && relay.url && relay.url.trim().length > 0 && (relay.url.startsWith("ws://") || relay.url.startsWith("wss://"));
                }
                return false;
            }).map(function(relay) {
                return typeof relay === "string" ? relay.trim() : relay.url.trim();
            }).filter(function(relayUrl) {
                // Mirror the server-side EXCLUDED_RELAYS fleet: keep the payload
                // aligned with the relays the server will actually query.
                return !EXCLUDED_CLIENT_RELAYS.has(relayUrl);
            });
        }
        
        return enabledRelays.length > 0 ? enabledRelays : null;
    }

    // ---------- Button Loading State ----------

    function setButtonLoading(loading) {
        var button = document.getElementById("btn-publish-note") || document.getElementById("postButton");
        var textSpan = document.getElementById("postButtonText");
        var loadingSpan = document.getElementById("postButtonLoading");
        if (button) button.disabled = loading;
        if (textSpan) { loadingSpan && loading ? textSpan.classList.add("hidden") : textSpan.classList.remove("hidden"); }
        if (loadingSpan) { loading ? loadingSpan.classList.remove("hidden") : loadingSpan.classList.add("hidden"); }
    }

    // ---------- NIP-10 Threading: Reply Editor ----------

    function showReplyEditor(rootId) {
        var box = document.getElementById("reply-box-" + rootId) || document.getElementById("reply-editor-" + rootId);
        if (box) {
            box.classList.remove("hidden");
        }
        var textarea = document.getElementById("reply-input-" + rootId) || document.getElementById("reply-content-" + rootId);
        if (textarea) {
            textarea.focus();
        }
    }

    function cancelReply(rootId) {
        var box = document.getElementById("reply-box-" + rootId) || document.getElementById("reply-editor-" + rootId);
        if (box) {
            box.classList.add("hidden");
        }
        var textarea = document.getElementById("reply-input-" + rootId) || document.getElementById("reply-content-" + rootId);
        if (textarea) {
            textarea.value = "";
        }
        pendingReply = null;
        window.pendingReply = null;
    }

    async function submitReply(rootId, parentPubkey) {
        var textarea = document.getElementById("reply-input-" + rootId) || document.getElementById("reply-content-" + rootId);
        var btn = document.getElementById("reply-btn-" + rootId);
        if (!textarea || !textarea.value.trim()) return;

        var isManaged = isManagedCustodialAccount();
        var pk = isManaged ? String(window.userPubkey || '') : '';
        if (!isManaged) {
            try { pk = await bridgeClient.getEffectivePubkey(); }
            catch (e) { showToast(e.message, true); return; }
        }

        var timestamp = Math.floor(Date.now() / 1000);
        var tags = [
            ["e", rootId, "", "root"],
            ["e", rootId, "", "reply"],
            ["p", parentPubkey || "", ""],
            ["p", pk, ""],
        ];
        if (window.GEOGRAPHIC_SCOPE) {
            tags.push(["geo", window.GEOGRAPHIC_SCOPE]);
        }

        var event = {
            kind: 1111,
            content: textarea.value.trim(),
            pubkey: pk,
            created_at: timestamp,
            tags: tags,
        };

        if (isManaged) {
            if (btn) { btn.disabled = true; btn.textContent = "Publishing..."; }
            await publishManagedNote({
                content: event.content,
                kind: 1111,
                tags: tags,
                geo_scope: window.GEOGRAPHIC_SCOPE || ''
            }, function (signedEvent) {
                appendReplyToThread(signedEvent, rootId);
                var timeMap = window.wunFeedTimeMap;
                if (timeMap) {
                    timeMap.renderedIds.add(signedEvent.id);
                    timeMap.stagedMap.delete(signedEvent.id);
                }
                if (textarea) textarea.value = "";
                window.showToast('Reply published to iyou network');
            }, function () {
                if (btn) { btn.disabled = false; btn.textContent = "Reply"; }
            });
            return;
        }

        pendingReply = { rootId: rootId, parentPubkey: parentPubkey };
        window.pendingReply = pendingReply;
        if (btn) { btn.disabled = true; btn.textContent = "Signing..."; }
        bridgeClient.isProcessing = true;
        bridgeClient.signEvent(event);
    }


    function toggleReplies(rootId) {
        var repliesDiv = document.getElementById("replies-" + rootId);
        var btn = document.getElementById("toggle-replies-" + rootId);
        if (repliesDiv) {
            repliesDiv.classList.toggle("hidden");
            if (btn) {
                var isHidden = repliesDiv.classList.contains("hidden");
                btn.textContent = isHidden ? btn.textContent.replace("Hide", "Show") : btn.textContent.replace("Show", "Hide");
            }
        }
    }

    // ---------- Broadcast Reply ----------

    function broadcastReplyToRelays(signedEvent, rootId) {
        var remaining = getRelays().length;
        var localOk = false;
        var anyOk = false;

        function checkDone() {
            if (remaining > 0) return;
            if (anyOk || localOk) {
                showToast("Reply broadcasted to mesh", "success");
                appendReplyToThread(signedEvent, rootId);
            } else {
                showToast("Failed to broadcast reply.", "error");
            }
        }

        getRelays().forEach(function (relayUrl) {
            var isLocal = relayUrl.indexOf("127.0.0.1:9003") !== -1;
            var finished = false;
            var done = function () {
                if (finished) return;
                finished = true;
                remaining--;
                checkDone();
            };

            try {
                var ws = new WebSocket(relayUrl);
                ws.onopen = function () { ws.send(JSON.stringify(["EVENT", signedEvent])); };
                ws.onmessage = function (ev) {
                    try {
                        var msg = JSON.parse(ev.data);
                        if (msg[0] === "OK") {
                            if (isLocal) localOk = true;
                            else anyOk = true;
                        }
                    } catch (e) { /* ignore */ }
                    try { ws.close(); } catch (e) { /* ignore */ }
                    done();
                };
                ws.onerror = function () { done(); };
                ws.onclose = function () { done(); };
                setTimeout(function () { try { ws.close(); } catch (e) { /* ignore */ } done(); }, 3000);
            } catch (err) { done(); }
        });
    }

    // ---------- Append Reply to Thread DOM ----------

    function appendReplyToThread(event, rootId) {
        var repliesDiv = document.getElementById("replies-" + rootId);
        if (!repliesDiv) {
            repliesDiv = document.createElement("div");
            repliesDiv.className = "thread-replies ml-6 pl-4 border-l-2 border-indigo-200 space-y-4 mt-4";
            repliesDiv.id = "replies-" + rootId;
            repliesDiv.setAttribute("data-parent-id", rootId);
            var rootPost = document.querySelector('[data-note-id="' + rootId + '"]');
            if (rootPost && rootPost.nextElementSibling) {
                rootPost.parentNode.insertBefore(repliesDiv, rootPost.nextElementSibling);
            }
        }
        repliesDiv.classList.remove("hidden");

        var replyEl = document.createElement("div");
        replyEl.className = "thread-reply";
        replyEl.setAttribute("data-kind", "1111");
        replyEl.setAttribute("data-note-id", event.id);
        replyEl.setAttribute("data-pubkey", event.pubkey);
        replyEl.setAttribute("data-parent-id", rootId);

        var date = new Date(event.created_at * 1000);
        var formattedDate = date.toLocaleString();
        // Keep the routable identity and the display label distinct. `npub` must
        // stay a real npub1... (or empty) so buildCardHtml can route on it; the
        // truncated "3b665cc76c15..." form is a label only and must never be
        // parked in a field that anything treats as an identifier.
        var cleanNpub = window.userNpub || window.userPubkey || "";
        var npubLabel = window.userNpub || (window.userPubkey ? window.userPubkey.substring(0, 12) + "..." : "You");
        var replyObj = {
            id: event.id,
            kind: event.kind || 1111,
            pubkey: event.pubkey || window.userPubkey || "",
            npub: cleanNpub,
            author_name: npubLabel,
            content: event.content,
            created_at: event.created_at,
            parent_id: rootId,
            tags: event.tags || [],
            reply_count: 0
        };

        replyEl.innerHTML = buildCardHtml(replyObj);

        repliesDiv.appendChild(replyEl);
        var textarea = document.getElementById("reply-input-" + rootId) || document.getElementById("reply-content-" + rootId);
        if (textarea) textarea.value = "";
        cancelReply(rootId);
        if (window.trustLens && typeof window.trustLens.scan === "function") {
            window.trustLens.scan(repliesDiv);
        }
    }

    // ---------- Media Extraction & Unfurling ----------

    function extractMediaFromNote(note) {

        if (note.media_attachments && note.media_attachments.length) {
            return {
                attachments: note.media_attachments,
                displayContent: note.display_content !== undefined ? note.display_content : (note.content || "")
            };
        }

        var attachments = [];
        var content = note.content || "";
        var displayContent = content;

        // 1. Kind 1063 or explicit media tags
        if (note.kind === 1063 || note.media_url || note.file_url) {
            var url = note.media_url || note.file_url || "";
            if (!url && note.tags) {
                var urlTag = note.tags.find(function (t) { return t[0] === "url"; });
                if (urlTag && urlTag[1]) url = urlTag[1];
            }
            var mime = (note.mime_type || "").toLowerCase();
            if (!mime && note.tags) {
                var mTag = note.tags.find(function (t) { return t[0] === "m"; });
                if (mTag && mTag[1]) mime = mTag[1].toLowerCase();
            }
            var hashTag = "";
            if (note.tags) {
                var xTag = note.tags.find(function (t) { return t[0] === "x"; });
                if (xTag && xTag[1]) hashTag = String(xTag[1]).trim();
            }
            if (url) {
                var type = "file";
                if (mime.indexOf("image") !== -1 || /\.(png|jpg|jpeg|gif|webp|svg)(\?.*)?$/i.test(url)) {
                    type = "image";
                } else if (mime.indexOf("video") !== -1 || /\.(mp4|webm|mov|m4v)(\?.*)?$/i.test(url)) {
                    type = "video";
                } else if (mime.indexOf("audio") !== -1 || /\.(mp3|ogg|wav|m4a|flac)(\?.*)?$/i.test(url)) {
                    type = "audio";
                }
                var mediaEntry = { type: type, url: url };
                if (hashTag) mediaEntry.hash = hashTag;
                attachments.push(mediaEntry);
            }
        }

        // 2. Scan Kind 1 or general notes content for unfurled media URLs
        var urlRegex = /https?:\/\/[^\s<>\"]+/gi;
        var urlsFound = [];
        var match;
        while ((match = urlRegex.exec(content)) !== null) {
            var rawUrl = match[0].replace(/[.,;:!?)>\"']+$/, "");
            if (!rawUrl) continue;
            var uType = null;
            if (/\.(mp4|webm|mov|m4v)(\?.*)?$/i.test(rawUrl)) {
                uType = "video";
            } else if (/\.(mp3|ogg|wav|m4a|flac)(\?.*)?$/i.test(rawUrl)) {
                uType = "audio";
            } else if (/\.(png|jpg|jpeg|gif|webp|svg)(\?.*)?$/i.test(rawUrl) || /https?:\/\/(?:image\.nostr\.build|cdn\.iyou\.me|blossom\.[^\s<>\"]+)\/[^\s<>\"]+/i.test(rawUrl)) {
                uType = "image";
            }

            if (uType && !attachments.some(function (a) { return a.url === rawUrl; })) {
                attachments.push({ type: uType, url: rawUrl });
                urlsFound.push(match[0]);
            }
        }

        if (urlsFound.length > 0) {
            urlsFound.forEach(function (u) {
                displayContent = displayContent.replace(u, "").trim();
            });
        }

        return {
            attachments: attachments,
            displayContent: displayContent
        };
    }

    function formatLocalTimestamp(ts) {
        if (!ts) return '';
        var sec = Number(ts);
        var date;
        if (!isNaN(sec) && sec > 0) {
            if (sec > 1000000000000) {
                date = new Date(sec);
            } else {
                date = new Date(sec * 1000);
            }
        } else {
            date = new Date(ts);
        }
        if (isNaN(date.getTime())) return '';
        var now = new Date();
        var diffSec = Math.floor((now - date) / 1000);
        if (diffSec < 60 && diffSec >= 0) return 'just now';
        if (diffSec < 3600 && diffSec >= 60) return Math.floor(diffSec / 60) + 'm ago';
        if (diffSec < 86400 && diffSec >= 3600) return Math.floor(diffSec / 3600) + 'h ago';
        return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
    }

    function hydrateLocalTimestamps(root) {
        var context = root || document;
        var elements = context.querySelectorAll('.note-timestamp[data-timestamp]');
        elements.forEach(function (el) {
            var ts = el.getAttribute('data-timestamp') || (el.dataset && el.dataset.timestamp);
            if (ts) {
                var formatted = formatLocalTimestamp(ts);
                if (formatted) {
                    el.textContent = formatted;
                }
            }
        });
    }

    // ---------- Blossom Fallback Cascade ----------

    var MEDIA_FALLBACK_CASCADE = [
        function (sha) { return "http://127.0.0.1:9002/" + sha; },        // Local Loopback Daemon
        function (sha) { return "https://cdn.iyou.me/" + sha; },          // Sovereign CDN
        function (sha) { return "https://nostr.download/" + sha; }        // Public Fallback Blossom Node
    ];

    /**
     * `handleMediaError(imgEl, sha256)` — called via inline onerror on <img>
     * tags that carry a known SHA-256 content hash. Walks a fixed cascade of
     * mirror routes, swapping src up a tier each time the current mirror fails.
     * If every mirror fails, it renders a compact unavailable placeholder.
     *
     * Tier navigation is persisted on the element via `data-fallback-tier`.
     */
    window.handleMediaError = function (imgEl, sha256) {
        if (!imgEl || !sha256) return;
        var tier = parseInt(imgEl.getAttribute("data-fallback-tier") || "0", 10);
        if (isNaN(tier)) tier = 0;
        if (tier < MEDIA_FALLBACK_CASCADE.length) {
            var nextSrc = MEDIA_FALLBACK_CASCADE[tier](sha256);
            tier += 1;
            imgEl.setAttribute("data-fallback-tier", String(tier));
            if (imgEl.parentNode) {
                var wrap = document.createElement("div");
                wrap.className = "w-full h-full flex items-center justify-center bg-slate-100 dark:bg-slate-900 text-slate-500 dark:text-slate-400 font-mono text-xs";
                wrap.textContent = "⏳";
                imgEl.parentNode.replaceChild(wrap, imgEl);
                // Preserve the swap through the new placeholder container.
                var probe = new Image();
                probe.onload = function () {
                    try {
                        var host = imgEl.tagName.toLowerCase() === "image" ? imgEl : imgEl;
                        var img = document.createElement("img");
                        img.src = nextSrc;
                        img.alt = imgEl.getAttribute("alt") || "Attached visual";
                        img.loading = "lazy";
                        img.className = imgEl.className.includes("h-full w-full object-cover") ? "w-full h-full object-cover" : "w-full h-full object-contain max-h-[500px]";
                        img.onclick = imgEl.onclick;
                        img.onerror = function () { window.handleMediaError(img, sha256); };
                        wrap.replaceWith(img);
                    } catch (e) { /* ignore */ }
                };
                probe.onerror = function () {
                    try { wrap.textContent = ""; } catch (e) {}
                    // The probe failed, so we recorded the tier advance already;
                    // bail out entirely rather than churn.
                };
                probe.src = nextSrc;
            }
        } else {
            // All mirrors exhausted.
            var parent = imgEl.parentNode;
            if (parent) {
                var placeholder = document.createElement("div");
                placeholder.className = "w-full h-full flex items-center justify-center bg-slate-100 dark:bg-slate-900 text-slate-500 dark:text-slate-400 font-mono text-xs";
                placeholder.textContent = "[⚠️ Media Unavailable on Mesh]";
                parent.replaceChild(placeholder, imgEl);
            }
        }
    };

    // ---------- Template Builder for Cards ----------

    /**
     * Build an inline `onerror="handleMediaError(this, '<hash>')"` attribute
     * when a media attachment carries a NIP-94 `x` hash (or explicit sha256),
     * enabling the Blossom fallback cascade. Returns "" when no hash is known.
     */
    function mediaOnErrorAttr(media) {
        if (!media) return "";
        var sha = media.hash || media.sha256 || media.sha || "";
        sha = String(sha || "").trim();
        if (!sha) return "";
        // Only a 64-char hex digest can address mirrors reliably.
        if (!/^[a-fA-F0-9]{64}$/.test(sha)) return "";
        return ' onerror="window.handleMediaError(this, \'' + sha + '\')"';
    }

    /**
     * Phase 34 — Scoped Avatar Brand Protection.
     * External mesh peers with no verified avatar get the neutral slate globe
     * (mesh_avatar_default.svg); only iyou-native / sovereign peers fall back
     * to the protected iyou_symbol.png brand mark.
     */
    function resolveAvatarUrl(note) {
        if (note.author_avatar && note.author_avatar.trim()) return note.author_avatar;
        if (note.is_iyou_native || note.is_sovereign) return '/static/img/iyou_symbol.png';
        return '/static/img/mesh_avatar_default.svg';
    }

    /**
     * Resolve a routable author identifier, or "" when none is safe to route to.
     *
     * Only three shapes are accepted: a claimed handle, a real bech32 npub, or a
     * full 64-char hex pubkey. Anything else -- notably the truncated
     * "3b665cc76c15..." display label, which producers do put in `npub` fields --
     * is rejected. Trusting the field blindly reintroduces the dead-link bug for
     * every payload that carries a truncated label, not just the ones missing it.
     */
    function resolveAuthorRouteId(note, pubkey, authorHandle) {
        // Handles are display sub-labels only: every author click resolves to
        // /profile/<npub>/ via the canonical key.
        var npub = (note && note.author_npub) || (note && note.npub) || "";
        if (typeof npub === "string" && /^npub1[0-9a-z]+$/i.test(npub)) {
            return { id: npub, kind: "npub" };
        }
        var hex = typeof pubkey === "string" && /^[0-9a-fA-F]{64}$/.test(pubkey)
            ? pubkey.toLowerCase()
            : "";
        if (hex) {
            return { id: hexToNpub(hex) || hex, kind: "npub" };
        }
        return { id: "", kind: "none" };
    }

    function buildCardHtml(note) {
        if (!note) return "";
        var isDevMode = (typeof window !== "undefined" && (new URLSearchParams(window.location.search).get("dev") === "1" || window.DEV_DIAGNOSTIC_MODE));
        if (!isDevMode && !isRenderableNote(note)) {
            return '';
        }
        var noteId = note.id || "";
        var pubkey = note.pubkey || note.pubkey_hex || "";
        var authorDid = note.author_did || "";
        var authorHandle = note.author_handle || note.handle || "";

        // Routing identifier and display label are deliberately separate values.
        // A truncated label ("3b665cc76c15...") is fine as text but is not a route:
        // concatenating it into an href produced /profile/3b665cc76c15.../, which
        // no resolver can match, so clicking an author landed on "Peer Not Found
        // on Mesh". resolveAuthorRouteId only ever yields a handle, a real npub,
        // or a full 64-char hex.
        var route = resolveAuthorRouteId(note, pubkey, authorHandle);
        var routingId = route.id;
        var authorUrl = note.author_url || (routingId ? "/profile/" + encodeURIComponent(routingId) + "/" : "#");

        // Canonical truncated npub fallback (npub1xxxx…yyyy), matching Python identity.py.
        function formatShortNpub(rawNpub, rawPubkey) {
            var n = String(rawNpub || "").trim();
            if (n.indexOf("npub1") === 0 && n.length > 16) {
                return n.substring(0, 10) + "\u2026" + n.slice(-4);
            }
            if (n) return n;
            var pk = String(rawPubkey || "").trim().toLowerCase();
            if (pk.length > 12) {
                return pk.substring(0, 8) + "\u2026" + pk.slice(-4);
            }
            return pk || "npub1\u2026";
        }
        var displayNpub = formatShortNpub(note.npub, pubkey);
        var npub = note.npub || displayNpub;
        var authorName = note.author_display_name || note.display_name || note.author_name || note.profile_name || note.name || displayNpub;
        // Strict de-duplication, mirroring the guard in
        // templates/includes/_thread_post.html: the subline is dropped unless
        // the handle is non-empty and strictly distinct from BOTH raw name
        // fields as well as the resolved primary. Comparing only against the
        // resolved authorName lets an unknown author with an empty
        // display_name print the same string in the title and the subline.
        var authorSubLabel = (authorHandle &&
            authorHandle !== authorName &&
            authorHandle !== (note.author_display_name || "") &&
            authorHandle !== (note.display_name || "") &&
            authorHandle !== (note.author_name || "")) ? authorHandle : "";
        var authorAvatar = note.author_avatar || "";
        var authorDid = note.author_did || "";
        var nip05 = note.nip05 || "";
        var noteContent = note.content != null ? String(note.content) : "";
        var parentId = note.parent_id || "";
        var replyToName = note.reply_to_name || "";
        var replyToNpub = note.reply_to_npub || "";

        var tsSec = note.created_at_epoch || (typeof note.created_at === 'number' ? note.created_at : (note.created_at_ts || Math.floor(Date.now() / 1000)));
        var date = new Date(Number(tsSec) * 1000);
        var formattedDate = formatLocalTimestamp(tsSec) || date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
        var reactionLikeCount = (note.like_count && note.like_count > 0) ? String(note.like_count) : ((note.reactions && note.reactions.length) ? String(note.reactions.length) : "");
        var repliesCount = (note.reply_count && note.reply_count > 0) ? String(note.reply_count) : "Reply";
        var repostCount = note.repost_count ? String(note.repost_count) : "Repost";

        var mediaInfo = extractMediaFromNote(note);
        var mediaAttachments = mediaInfo.attachments || [];
        var displayContent = note.display_content !== undefined ? (note.display_content != null ? String(note.display_content) : "") : (mediaInfo.displayContent != null ? String(mediaInfo.displayContent) : "");

        var mediaHtml = "";
        if (mediaAttachments && mediaAttachments.length > 0) {
            var imageAttachments = mediaAttachments.filter(function (m) { return m && m.type === "image"; });
            if (imageAttachments.length > 4) {
                mediaHtml = '<div class="mt-3 grid grid-cols-2 gap-1.5 rounded-xl overflow-hidden border border-slate-200 dark:border-slate-800 bg-slate-950/10">';
                imageAttachments.slice(0, 4).forEach(function (media, idx) {
                    if (!media || !media.url) return;
                    var mUrl = escapeAttr(media.url);
                    var onErr = mediaOnErrorAttr(media);
                    mediaHtml += '<div class="relative aspect-square overflow-hidden cursor-pointer">' +
                        '<img src="' + mUrl + '" alt="Attached visual" loading="lazy" class="w-full h-full object-cover hover:scale-[1.02] transition-transform duration-200" onclick="openImageModal(\'' + mUrl + '\')"' + onErr + ' />';
                    if (idx === 3) {
                        mediaHtml += '<div class="absolute inset-0 bg-black/60 flex items-center justify-center"><span class="text-white font-mono font-bold text-2xl">+' + (imageAttachments.length - 4) + '</span></div>';
                    }
                    mediaHtml += '</div>';
                });
                mediaHtml += '</div>';
            } else {
                mediaHtml = '<div class="mt-3 space-y-2">';
                mediaAttachments.forEach(function (media) {
                    if (!media || !media.url) return;
                    var mUrl = escapeAttr(media.url);
                    if (media.type === "image") {
                        var onErr = mediaOnErrorAttr(media);
                        mediaHtml += '<div class="rounded-xl overflow-hidden border border-slate-200 dark:border-slate-800 bg-slate-950/20 max-h-[500px]">' +
                            '<img src="' + mUrl + '" alt="Attached visual" loading="lazy" class="w-full h-full object-contain max-h-[500px] hover:scale-[1.01] transition-transform duration-200 cursor-pointer" onclick="openImageModal(\'' + mUrl + '\')"' + onErr + ' />' +
                            '</div>';
                    } else if (media.type === "video") {
                        mediaHtml += '<div class="rounded-xl overflow-hidden border border-slate-200 dark:border-slate-800 bg-black max-h-[500px]">' +
                            '<video src="' + mUrl + '" controls playsinline preload="metadata" class="w-full max-h-[500px]"></video>' +
                            '</div>';
                    } else if (media.type === "audio") {
                        mediaHtml += '<div class="p-3 rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-950/60 flex items-center gap-3">' +
                            '<span class="text-xl">🎵</span>' +
                            '<audio src="' + mUrl + '" controls class="w-full"></audio>' +
                            '</div>';
                    } else if (media.url) {
                        mediaHtml += '<div class="p-3 rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-950/60">' +
                            '<a href="' + mUrl + '" target="_blank" rel="noopener noreferrer" class="text-indigo-600 dark:text-violet-400 hover:underline break-all text-xs font-mono">📎 ' + escapeHtml(media.url) + '</a>' +
                            '</div>';
                    }
                });
                mediaHtml += '</div>';
            }
        }

        var isNativePeer = !!(note.is_ecosystem_member || note.is_iyou_native);
        var avatarUrl = resolveAvatarUrl(note);
        var avatarClasses = isNativePeer
            ? "w-10 h-10 rounded-full object-cover border border-slate-200 dark:border-slate-700 bg-violet-950 p-1 hover:ring-2 hover:ring-violet-400 transition aspect-square"
            : "w-10 h-10 rounded-full object-cover border border-slate-200 dark:border-slate-700 bg-slate-800 p-1 hover:ring-2 hover:ring-violet-400 transition aspect-square";
        var avatarAlt = authorAvatar ? authorName : (isNativePeer ? "iyou Sovereign Peer" : "Mesh Peer");
        var avatarHtml = '<img src="' + escapeAttr(avatarUrl) + '" alt="' + escapeAttr(avatarAlt) + '" class="' + avatarClasses + '" onerror="this.onerror=null;this.src=\'/static/img/mesh_avatar_default.svg\';" />';

        var nip05Badge = isNativePeer
            ? '<span class="px-1.5 py-0.2 rounded bg-violet-100 dark:bg-violet-950/80 text-violet-700 dark:text-violet-300 border border-violet-300 dark:border-violet-700/60 text-[10px] font-mono font-semibold" title="Native Sovereign Peer">⚡ iyou</span>'
            : (nip05
                ? '<span class="inline-flex items-center gap-1 text-[11px] font-mono text-violet-600 dark:text-violet-400 bg-violet-50 dark:bg-violet-950/40 px-1.5 py-0.5 rounded border border-violet-200 dark:border-violet-800/60" title="' + escapeAttr(nip05) + '"><svg class="w-3 h-3 text-violet-500" fill="currentColor" viewBox="0 0 20 20"><path fill-rule="evenodd" d="M6.267 3.455a3.066 3.066 0 001.745-.723 3.066 3.066 0 013.976 0 3.066 3.066 0 001.745.723 3.066 3.066 0 012.812 2.812c.051.643.304 1.254.723 1.745a3.066 3.066 0 010 3.976 3.066 3.066 0 01-.723 1.745 3.066 3.066 0 01-2.812 2.812 3.066 3.066 0 00-1.745.723 3.066 3.066 0 01-3.976 0 3.066 3.066 0 00-1.745-.723 3.066 3.066 0 01-2.812-2.812 3.066 3.066 0 00-.723-1.745 3.066 3.066 0 010-3.976 3.066 3.066 0 00.723-1.745 3.066 3.066 0 012.812-2.812zm7.44 5.252a1 1 0 00-1.414-1.414L9 10.586 7.707 9.293a1 1 0 00-1.414 1.414l2 2a1 1 0 001.414 0l4-4z" clip-rule="evenodd"></path></svg>' + escapeHtml(nip05) + '</span>'
                : '');

        var sovereignBadge = (note.kind === 1063 && note.is_sovereign) ?
            '<span class="bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300 text-[10px] font-mono px-1.5 py-0.2 rounded border border-amber-300 dark:border-amber-700">Sovereign</span>' : "";

        var snippetEscaped = escapeAttr(noteContent.substring(0, 100));

        var replyingToHtml = "";
        if (parentId) {
            var replyTarget = replyToName || replyToNpub || parentId;
            var replyLink = replyToNpub ? ('/profile/' + encodeURIComponent(replyToNpub) + '/') : ('/feed?thread=' + encodeURIComponent(parentId));
            var displayTarget = replyTarget.length > 14 ? (replyTarget.substring(0, 14) + "...") : replyTarget;
            replyingToHtml = '<div class="text-xs font-mono text-slate-400 dark:text-slate-500 mb-1 flex items-center gap-1"><span>↳ Replying to</span> <a href="' + replyLink + '" class="text-violet-600 dark:text-violet-400 hover:underline">@' + escapeHtml(displayTarget) + '</a></div>';
        }

        var clampedContent = function (text) {
            return '<div class="note-content-wrapper relative" data-clamped="false">' +
                '<div class="note-body-content text-sm sm:text-[15px] text-slate-800 dark:text-slate-100 font-normal leading-relaxed break-words max-h-60 overflow-hidden transition-all duration-300">' + text + '</div>' +
                '<button type="button" class="expand-note-btn hidden mt-1 text-xs font-mono text-violet-600 dark:text-violet-400 hover:underline font-semibold" onclick="toggleNoteClamp(this)">Show more ▾</button>' +
                '</div>';
        };

        var contentAndMediaHtml = (displayContent ? clampedContent(decorateIyouFileCards(escapeHtml(displayContent))) : (noteContent && (!mediaAttachments || !mediaAttachments.length) ? clampedContent(decorateIyouFileCards(escapeHtml(noteContent))) : ''));
        contentAndMediaHtml += mediaHtml;

        var pollHtml = "";
        if ((note.kind === 30023 || note.kind === "30023") && note.poll_options && note.poll_options.length > 0) {
            var votes = Array.isArray(note.votes) ? note.votes : [];
            var totalVotes = votes.length;
            var voteCounts = {};
            note.poll_options.forEach(function (opt) { voteCounts[opt] = 0; });
            votes.forEach(function (v) {
                var sel = "";
                if (v && v.vote) {
                    sel = v.vote;
                } else if (v && v.content) {
                    try {
                        var parsed = JSON.parse(v.content);
                        if (parsed && parsed.selection) sel = parsed.selection;
                    } catch (e) {
                        sel = v.content;
                    }
                }
                if (sel && voteCounts.hasOwnProperty(sel)) {
                    voteCounts[sel]++;
                }
            });

            var pollFidelity = note.poll_fidelity_min || 1;
            var pollScope = note.poll_scope_geohash || note.poll_geo || "";
            pollHtml = '<div class="mt-3 p-3 rounded-xl border border-amber-200 dark:border-amber-900/60 bg-amber-50/20 dark:bg-amber-950/20">' +
                '<form class="poll-vote-form space-y-2.5" data-poll-id="' + escapeAttr(noteId) + '" data-poll-pubkey="' + escapeAttr(pubkey) + '" data-poll-dtag="' + escapeAttr(note.poll_d_tag || '') + '" data-poll-fidelity="' + escapeAttr(pollFidelity) + '" data-poll-scope="' + escapeAttr(pollScope) + '">' +
                '<div class="text-xs font-semibold text-amber-900 dark:text-amber-200 flex items-center justify-between">' +
                '<span>📊 Civic Governance Poll</span>' +
                '<span class="text-[10px] font-mono text-slate-500">' + totalVotes + ' ' + (totalVotes === 1 ? 'vote' : 'votes') + '</span>' +
                '</div>' +
                '<div class="space-y-2">';

            note.poll_options.forEach(function (opt) {
                var count = voteCounts[opt] || 0;
                var pct = totalVotes > 0 ? Math.round((count / totalVotes) * 100) : 0;
                pollHtml += '<label class="relative flex items-center justify-between p-2.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white/70 dark:bg-slate-900/70 hover:bg-amber-50/50 dark:hover:bg-amber-950/40 cursor-pointer overflow-hidden transition-colors text-xs">' +
                    '<div class="absolute inset-y-0 left-0 bg-amber-200/40 dark:bg-amber-900/30 transition-all pointer-events-none" style="width: ' + pct + '%;"></div>' +
                    '<div class="relative z-10 flex items-center gap-2.5 text-slate-800 dark:text-slate-200 font-medium">' +
                    '<input type="radio" name="selection" value="' + escapeAttr(opt) + '" class="accent-amber-600 focus:ring-amber-500" />' +
                    '<span>' + escapeHtml(opt) + '</span>' +
                    '</div>' +
                    '<div class="relative z-10 flex items-center gap-2 font-mono text-[11px] text-slate-500 dark:text-slate-400">' +
                    '<span>' + count + '</span>' +
                    '<span class="font-bold text-amber-700 dark:text-amber-400">' + pct + '%</span>' +
                    '</div>' +
                    '</label>';
            });

            var targetIdentifier = note.poll_docket_id || note.poll_d_tag || note.id;
            if (!note.poll_docket_id && note.tags && Array.isArray(note.tags)) {
                var docTag = note.tags.find(function (t) { return t && (t[0] === "docket" || t[0] === "poly_id"); });
                if (docTag && docTag[1]) targetIdentifier = docTag[1];
            }
            var polyDomain = (typeof window !== "undefined" && window.POLY_BASE_DOMAIN) ? window.POLY_BASE_DOMAIN : 'poly.iyou.me';
            var scopePrefix = (typeof window !== "undefined" && window.GEOGRAPHIC_SCOPE) ? (window.GEOGRAPHIC_SCOPE + '.') : '';
            var polyAuditUrl = 'https://' + scopePrefix + polyDomain + '/dockets/' + encodeURIComponent(targetIdentifier) + '/';

            pollHtml += '</div>' +
                '<div class="flex items-center justify-between pt-1">' +
                '<button type="submit" class="px-3.5 py-1.5 bg-amber-600 hover:bg-amber-700 text-white rounded-lg text-xs font-mono font-medium transition shadow-xs">Cast Vote</button>' +
                '</div>' +
                '</form>' +
                '<div class="mt-2.5 pt-2 border-t border-amber-200/50 dark:border-amber-900/40 flex items-center justify-between">' +
                '<a href="' + escapeAttr(polyAuditUrl) + '" target="_blank" rel="noopener noreferrer" class="inline-flex items-center gap-1 text-xs font-mono font-medium text-purple-600 dark:text-purple-400 hover:underline mt-2">' +
                '<span>Inspect Ballot & Merkle Audit in Poly</span> ' +
                '<span class="text-[10px]">↗</span>' +
                '</a>' +
                '</div>' +
                '</div>';
        }
        contentAndMediaHtml += pollHtml;

        var ICON_REPLY = '<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"></path></svg>';
        var ICON_REPOST = '<svg class="w-3.5 h-3.5 transition-transform duration-500 group-hover/repost:rotate-180" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="m17 2 4 4-4 4"></path><path d="M3 11v-1a4 4 0 0 1 4-4h14"></path><path d="m7 22-4-4 4-4"></path><path d="M21 13v1a4 4 0 0 1-4 4H3"></path></svg>';
        var ICON_HEART = '<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"></path></svg>';
        var ICON_VOTE = '<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="m18 9-1-1-1-1h-8l-1 1-1 1v5a2 2 0 0 0 2 2h8a2 2 0 0 0 2-2V9z"></path><path d="M6 5V3h12v2"></path></svg>';
        var ICON_ZAP = '<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"></path></svg>';
        var ICON_SHARE = '<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"></path><path d="m16 6-4-4-4 4"></path><path d="M12 2v13"></path></svg>';

        if (note.has_content_warning) {
            var nsfwPref = "blur";
            try { nsfwPref = localStorage.getItem("wun_nsfw_pref") || "blur"; } catch(e){}
            var isUnblurred = nsfwPref === "show";
            var cwReason = note.warning_reason || "Sensitive Content";
            contentAndMediaHtml = '<div class="content-warning-shield relative rounded-xl border border-amber-200 dark:border-amber-900/70 overflow-hidden mb-3">' +
                '<div class="blur-me ' + (isUnblurred ? '' : 'backdrop-blur-md blur-sm select-none pointer-events-none') + '">' + contentAndMediaHtml + '</div>' +
                '<button type="button" class="content-warning-reveal ' + (isUnblurred ? 'hidden' : '') + ' absolute inset-0 z-10 w-full h-full flex items-center justify-center" onclick="revealContentWarning(this)">' +
                '<span class="px-4 py-2 rounded-full bg-amber-100 dark:bg-amber-950/90 border border-amber-300 dark:border-amber-800/80 text-xs font-mono font-medium text-amber-800 dark:text-amber-300 shadow-lg">⚠️ ' + escapeHtml(cwReason) + ' — Click to View</span>' +
                '</button></div>';
        }

        var replyDrawerHtml = '<div id="reply-box-' + escapeAttr(noteId) + '" class="hidden mt-3 pt-3 border-t border-slate-100 dark:border-slate-800">' +
            '<div class="flex items-start gap-2.5">' +
            '<textarea id="reply-input-' + escapeAttr(noteId) + '" class="w-full bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-2.5 text-xs text-slate-800 dark:text-slate-100 placeholder-slate-400 focus:outline-none focus:border-violet-500 focus:ring-1 focus:ring-violet-500 transition resize-none overflow-x-hidden overflow-y-auto" rows="2" wrap="soft" placeholder="Write a sovereign reply..."></textarea>' +
            '<div class="flex flex-col gap-1.5 flex-shrink-0">' +
            '<button type="button" id="reply-btn-' + escapeAttr(noteId) + '" class="px-3 py-1.5 bg-violet-600 hover:bg-violet-500 text-white rounded text-xs font-mono font-medium transition" onclick="submitReply(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr(pubkey) + '\')">Reply</button>' +
            '<button type="button" class="px-3 py-1 text-slate-500 hover:text-slate-700 dark:hover:text-slate-300 text-xs font-mono transition" onclick="cancelReply(\'' + escapeAttr(noteId) + '\')">Cancel</button>' +
            '</div></div></div>';

        var translateBtnHtml = (note.lang && note.lang !== 'en') ?
            '<button type="button" class="translate-btn text-[11px] font-mono text-slate-400 hover:text-violet-500 transition inline-flex items-center gap-1 mr-2" data-note-id="' + escapeAttr(noteId) + '" data-source-lang="' + escapeAttr(note.lang) + '" onclick="translateNote(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr(note.lang) + '\', \'en\')"><span>🌐 Translate</span></button>' : '';

        var translatedBoxHtml = '<div id="translated-box-' + escapeAttr(noteId) + '" class="hidden mt-2 p-2.5 rounded-lg bg-violet-50/50 dark:bg-violet-950/30 border border-violet-200/60 dark:border-violet-800/40 text-sm sm:text-[15px] leading-relaxed">' +
            '<div class="text-[10px] font-mono text-violet-600 dark:text-violet-400 font-semibold mb-1 flex items-center justify-between">' +
            '<span id="trans-label-' + escapeAttr(noteId) + '">TRANSLATED</span>' +
            '<button type="button" class="hover:underline text-slate-500" onclick="toggleOriginalNote(\'' + escapeAttr(noteId) + '\')">View Original</button>' +
            '</div>' +
            '<div id="trans-text-' + escapeAttr(noteId) + '" class="text-slate-800 dark:text-slate-100"></div>' +
            '</div>';

        var diagnosticPillHtml = "";
        if (isDevMode || note._filter_status) {
            var isBlocked = note._filter_status && note._filter_status.status === 'BLOCKED';
            var primaryRelay = (note._primary_relay || (note._relay_sources && note._relay_sources[0]) || "local").replace(/^wss?:\/\//, "").slice(0, 15);
            var ruleText = isBlocked ? ('✗ ' + (note._filter_status.rule || 'BLOCKED')) : '✓ PASS';
            var langText = note.lang || 'en';
            var pillClasses = isBlocked
                ? 'bg-rose-50 dark:bg-rose-950/60 text-rose-700 dark:text-rose-300 border-rose-300 dark:border-rose-700/60'
                : 'bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-300 border-emerald-300 dark:border-emerald-700/60';

            diagnosticPillHtml = '<span class="dev-diagnostic-pill inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10px] font-mono border font-semibold ' + pillClasses + '">' +
                '<span class="opacity-75">📡 ' + escapeHtml(primaryRelay) + '</span>' +
                '<span class="opacity-40">|</span>' +
                '<span>' + escapeHtml(ruleText) + '</span>' +
                '<span class="opacity-40">|</span>' +
                '<span class="opacity-75">🌐 ' + escapeHtml(langText) + '</span>' +
                '</span>';
        }

        var blockedDrawerHtml = "";
        if (note._filter_status && note._filter_status.status === 'BLOCKED') {
            var rawJsonString = "";
            try {
                rawJsonString = JSON.stringify(note.raw_event || note.raw_json || note, null, 2);
            } catch (e) {
                rawJsonString = String(note.content || "{}");
            }
            blockedDrawerHtml = '<div class="mt-3 p-3 rounded-lg border border-rose-200 dark:border-rose-800/60 bg-rose-50/20 dark:bg-rose-950/20 text-xs font-mono">' +
                '<div class="flex items-center justify-between gap-2 text-rose-700 dark:text-rose-300">' +
                '<span class="font-bold flex items-center gap-1.5"><span>⚠️ BLOCKED NOTE [' + escapeHtml(note._filter_status.rule || 'BLOCKED') + ']</span></span>' +
                '<button type="button" class="hover:underline text-slate-500 dark:text-slate-400 text-[11px]" onclick="toggleBlockedJsonDrawer(\'' + escapeAttr(noteId) + '\')">' +
                '<span id="btn-toggle-raw-' + escapeAttr(noteId) + '">Inspect Raw Event Payload ▾</span>' +
                '</button>' +
                '</div>' +
                '<div id="blocked-raw-json-' + escapeAttr(noteId) + '" class="hidden mt-2 pt-2 border-t border-rose-200 dark:border-rose-800/40">' +
                '<pre class="overflow-x-auto p-2 rounded bg-slate-900 text-slate-100 text-[10px] leading-tight select-all"><code>' + escapeHtml(rawJsonString) + '</code></pre>' +
                '</div>' +
                '</div>';
        }

        var pollCardAttrs = (note.kind === 30023 || note.kind === "30023") ?
            (' data-poll-id="' + escapeAttr(noteId) + '" data-poll-pubkey="' + escapeAttr(pubkey) + '" data-poll-dtag="' + escapeAttr(note.poll_d_tag || '') + '"') : '';

        return '<div class="flex items-start gap-3.5 sm:gap-4 relative group" data-note-card-id="' + escapeAttr(noteId) + '"' + pollCardAttrs + ' data-lang="' + escapeAttr(note.lang || 'en') + '">' +
            '<div class="relative z-10 flex-shrink-0" data-story-author-did="' + escapeAttr(authorDid) + '" data-story-author-pubkey="' + escapeAttr(pubkey) + '"><a href="' + escapeAttr(authorUrl) + '">' + avatarHtml + '</a></div>' +
            '<div class="flex-1 min-w-0">' +
            '<div class="flex items-center justify-between gap-2 mb-1.5">' +
            '<div class="flex items-center gap-2 flex-wrap min-w-0">' +
            '<a href="' + escapeAttr(authorUrl) + '" class="font-semibold text-sm text-slate-900 dark:text-slate-100 hover:text-violet-600 dark:hover:text-violet-400 truncate">' + escapeHtml(authorName) + '</a>' +
            (authorSubLabel ? '<span class="text-xs text-slate-400 font-mono truncate hidden sm:inline">@' + escapeHtml(authorSubLabel.substring(0, 12)) + '</span>' : '') +
            nip05Badge +
            '<span class="author-badge-slot" data-author-slot="' + escapeAttr(pubkey) + '"></span>' +
            sovereignBadge +
            diagnosticPillHtml +
            '</div>' +
            '<div class="flex items-center gap-2">' +
            translateBtnHtml +
            '<a href="/feed?thread=' + encodeURIComponent(noteId) + '" class="text-xs text-slate-400 hover:text-violet-500 dark:hover:text-violet-400 font-mono whitespace-nowrap transition" title="View full conversation thread">' +
            '<time class="note-timestamp text-slate-400 dark:text-slate-500 hover:underline" data-timestamp="' + escapeAttr(String(tsSec)) + '" title="' + escapeAttr(date.toISOString()) + '">' +
            escapeHtml(formattedDate) +
            '</time>' +
            '</a>' +
            '<div class="relative kebab-menu-wrap">' +
            '<button type="button" class="kebab-toggle-btn text-slate-400 hover:text-slate-200 p-1 rounded hover:bg-slate-100 dark:hover:bg-slate-800 transition" aria-label="Post actions" onclick="toggleKebabMenu(event)">' +
            '<svg class="w-4 h-4" fill="currentColor" viewBox="0 0 20 20"><path d="M10 6a2 2 0 110-4 2 2 0 010 4zM10 12a2 2 0 110-4 2 2 0 010 4zM10 18a2 2 0 110-4 2 2 0 010 4z"></path></svg>' +
            '</button>' +
            '<div class="kebab-dropdown hidden absolute right-0 top-full mt-1 w-52 rounded-lg bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 shadow-2xl py-1 text-xs font-mono z-40">' +
            '<button type="button" class="w-full text-left px-3 py-2 text-slate-700 dark:text-slate-200 hover:bg-violet-50 dark:hover:bg-violet-950/50 hover:text-violet-600 dark:hover:text-violet-400 flex items-center gap-2" onclick="if (window.IyouChatDock) { window.IyouChatDock.openPeer(\'' + escapeAttr(pubkey || npub) + '\'); } else if (window.openDockedChat) { window.openDockedChat(\'' + escapeAttr(pubkey || npub) + '\'); }">💬 Message</button>' +

            '<button type="button" class="w-full text-left px-3 py-2 text-slate-700 dark:text-slate-200 hover:bg-violet-50 dark:hover:bg-violet-950/50 hover:text-violet-600 dark:hover:text-violet-400 flex items-center gap-2" onclick="suggestToDev(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr(pubkey) + '\', \'' + snippetEscaped + '\')">💡 Suggest to Dev</button>' +
            '<button type="button" class="w-full text-left px-3 py-2 text-slate-700 dark:text-slate-200 hover:bg-amber-50 dark:hover:bg-amber-950/50 hover:text-amber-600 dark:hover:text-amber-400 flex items-center gap-2" onclick="nominatePostOfTheDay(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr(pubkey) + '\')">🏆 Post of the Day</button>' +
            '<button type="button" class="w-full text-left px-3 py-2 text-slate-700 dark:text-slate-200 hover:bg-emerald-50 dark:hover:bg-emerald-950/50 hover:text-emerald-600 dark:hover:text-emerald-400 flex items-center gap-2" onclick="setEnclavePetname(\'' + escapeAttr(pubkey) + '\', \'' + escapeAttr(authorName) + '\')">🛡️ Set Enclave Petname</button>' +
            '<button type="button" class="bookmark-toggle-btn w-full flex items-center gap-2 px-3 py-2 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 transition text-left text-xs" data-bookmarked="' + (getBookmarkIdSet().has(noteId) ? "true" : "false") + '" onclick="toggleBookmark(\'' + escapeAttr(noteId) + '\', this, event)">' +
            '<svg class="w-3.5 h-3.5 shrink-0 stroke-current stroke-2 bookmark-icon ' + (getBookmarkIdSet().has(noteId) ? "fill-current" : "fill-none") + '" fill="none" viewBox="0 0 24 24" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.593 3.322c1.1.128 1.907 1.077 1.907 2.185V21L12 17.25 4.5 21V5.507c0-1.108.806-2.057 1.907-2.185a48.507 48.507 0 0111.186 0z" /></svg>' +
            '<span class="bookmark-label">' + (getBookmarkIdSet().has(noteId) ? "Remove Bookmark" : "Bookmark Note") + '</span></button>' +
            '<div class="border-t border-slate-100 dark:border-slate-800 my-1"></div>' +
            '<button type="button" class="w-full text-left px-3 py-1.5 text-slate-500 hover:text-slate-800 dark:hover:text-slate-300 flex items-center gap-2" onclick="viewRawEventJson(\'' + escapeAttr(noteId) + '\')">📄 View Raw JSON</button>' +
            '<button type="button" class="w-full text-left px-3 py-1.5 text-slate-500 hover:text-slate-800 dark:hover:text-slate-300 flex items-center gap-2" onclick="copyNotePermalink(\'' + escapeAttr(noteId) + '\')">🔗 Copy Event ID / Link</button>' +
            '<div class="border-t border-slate-100 dark:border-slate-800 my-1"></div>' +
            '<button type="button" class="w-full text-left px-3 py-1.5 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800 flex items-center gap-2" onclick="hideNote(\'' + escapeAttr(noteId) + '\')">🙈 Hide this Note</button>' +
            '<button type="button" class="w-full text-left px-3 py-1.5 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800 flex items-center gap-2" onclick="muteAuthor(\'' + escapeAttr(pubkey) + '\', \'' + escapeAttr(authorName || displayNpub) + '\')">🔇 Mute @' + escapeHtml((authorHandle || authorName || displayNpub).slice(0, 16)) + '</button>' +
            '<button type="button" class="w-full text-left px-3 py-1.5 text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/50 flex items-center gap-2" onclick="blockAuthor(\'' + escapeAttr(pubkey) + '\', \'' + escapeAttr(authorName || displayNpub) + '\')">🚫 Block @' + escapeHtml((authorHandle || authorName || displayNpub).slice(0, 16)) + '</button>' +
            '<div class="border-t border-slate-100 dark:border-slate-800 my-1"></div>' +
            '<button type="button" class="w-full text-left px-3 py-1.5 text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/50 flex items-center gap-2" onclick="openReportModal(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr(pubkey) + '\')">🚩 Report / Flag Note</button>' +
            '</div></div></div></div>' +
            replyingToHtml +
            contentAndMediaHtml +
            blockedDrawerHtml +
            translatedBoxHtml +
            '<div class="flex items-center justify-between gap-1 sm:gap-4 mt-3 pt-2.5 border-t border-slate-100 dark:border-slate-800/80 text-xs font-mono text-slate-500 dark:text-slate-400 select-none">' +
            '<button type="button" class="action-btn-reply flex items-center gap-1.5 hover:text-violet-600 dark:hover:text-violet-400 transition-colors px-2 py-1 rounded hover:bg-slate-100 dark:hover:bg-slate-800/50" onclick="showReplyEditor(\'' + escapeAttr(noteId) + '\')"><span class="action-svg w-3.5 h-3.5 shrink-0">' + ICON_REPLY + '</span><span class="action-count reply-count-label">' + repliesCount + '</span></button>' +
            '<button type="button" class="action-btn-repost group/repost flex items-center gap-1.5 hover:text-emerald-600 dark:hover:text-emerald-400 transition-colors px-2 py-1 rounded hover:bg-slate-100 dark:hover:bg-slate-800/50" onclick="repostNote(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr(pubkey) + '\')"><span class="action-svg w-3.5 h-3.5 shrink-0">' + ICON_REPOST + '</span><span class="action-count repost-count-label">' + repostCount + '</span></button>' +
            '<button type="button" class="action-btn-like flex items-center gap-1.5 hover:text-rose-600 dark:hover:text-rose-400 transition-colors px-2 py-1 rounded hover:bg-slate-100 dark:hover:bg-slate-800/50" onclick="likeNote(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr(pubkey) + '\')"><span class="heart-icon action-svg w-3.5 h-3.5 shrink-0">' + ICON_HEART + '</span><span class="action-count like-count-label">' + reactionLikeCount + '</span></button>' +
            ((note.kind === 30023 || note.is_proposal || note.lud16) ? '<button type="button" class="action-btn-contextual flex items-center gap-1.5 text-amber-600 dark:text-amber-400 hover:bg-amber-50 dark:hover:bg-amber-950/40 px-2 py-1 rounded transition-colors font-semibold" onclick="handleContextualAction(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr(note.kind) + '\', \'' + escapeAttr(note.lud16 || '') + '\')"><span class="action-svg w-3.5 h-3.5 shrink-0">' + ((note.kind === 30023 || note.is_proposal) ? ICON_VOTE : ICON_ZAP) + '</span><span>' + ((note.kind === 30023 || note.is_proposal) ? 'Vote' : 'Tip') + '</span></button>' : '') +
            '<button type="button" class="action-btn-share flex items-center gap-1.5 hover:text-sky-600 dark:hover:text-sky-400 transition-colors px-2 py-1 rounded hover:bg-slate-100 dark:hover:bg-slate-800/50" onclick="shareNote(\'' + escapeAttr(noteId) + '\', \'' + escapeAttr((displayContent || noteContent || "").slice(0, 120)) + '\', event)"><span class="action-svg w-3.5 h-3.5 shrink-0">' + ICON_SHARE + '</span><span class="hidden sm:inline">Share</span></button>' +
            '</div>' +
            replyDrawerHtml +
            '</div></div>';
    }

    // ---------- NIP-36 Content Warning Reveal ----------

    function revealContentWarning(btn) {
        var shield = btn && btn.closest ? btn.closest(".content-warning-shield") : null;
        if (!shield) return;
        shield.classList.add("user-revealed");
        var blurEl = shield.querySelector(".blur-me");
        if (blurEl) {
            blurEl.classList.remove("backdrop-blur-md", "blur-sm", "select-none", "pointer-events-none");
        }
        btn.classList.add("hidden");
    }

    // ---------- "Read More" Post Clamping ----------

    function checkAndApplyClamping(scope) {
        var rootEl = scope || document;
        var wrappers = rootEl.querySelectorAll ? rootEl.querySelectorAll('.note-body-content') : [];
        wrappers.forEach(function (body) {
            var wrapper = body.closest ? body.closest('.note-content-wrapper') : null;
            if (!wrapper) return;
            var btn = wrapper.querySelector('.expand-note-btn');
            if (!btn) return;
            if (wrapper.getAttribute('data-clamped') !== 'true' && body.scrollHeight > body.clientHeight + 20) {
                btn.classList.remove('hidden');
                wrapper.setAttribute('data-clamped', 'true');
            }
        });
    }

    function toggleNoteClamp(btn) {
        if (!btn) return;
        var wrapper = btn.closest('.note-content-wrapper');
        if (!wrapper) return;
        var body = wrapper.querySelector('.note-body-content');
        if (!body) return;
        var isClamped = wrapper.getAttribute('data-clamped') === 'true';
        if (isClamped) {
            body.classList.remove('max-h-60');
            btn.textContent = 'Show less ▴';
            wrapper.setAttribute('data-clamped', 'false');
        } else {
            body.classList.add('max-h-60');
            btn.textContent = 'Show more ▾';
            wrapper.setAttribute('data-clamped', 'true');
        }
    }

    // ---------- Chronological Sorted Insertion ----------

    function insertCardSortedByTimestamp(container, cardElement) {
        if (!container || !cardElement) return;
        var newTs = parseInt(cardElement.getAttribute("data-created-at"), 10) || 0;
        var existingCards = container.querySelectorAll(".feed-note-card");
        for (var i = 0; i < existingCards.length; i++) {
            var existingCard = existingCards[i];
            if (existingCard.parentElement !== container) continue;
            var cardTs = parseInt(existingCard.getAttribute("data-created-at"), 10) || 0;
            if (newTs > cardTs) {
                container.insertBefore(cardElement, existingCard);
                return;
            }
        }
        var emptyState = container.querySelector("#circle-empty-state, #feed-empty-state");
        if (emptyState && emptyState.parentElement === container) {
            container.insertBefore(cardElement, emptyState);
        } else {
            container.appendChild(cardElement);
        }
    }

    function toggleBlockedJsonDrawer(noteId) {
        var drawer = document.getElementById("blocked-raw-json-" + noteId);
        var label = document.getElementById("btn-toggle-raw-" + noteId);
        if (!drawer) return;
        if (drawer.classList.contains("hidden")) {
            drawer.classList.remove("hidden");
            if (label) label.textContent = "Hide Raw Event Payload ▴";
        } else {
            drawer.classList.add("hidden");
            if (label) label.textContent = "Inspect Raw Event Payload ▾";
        }
    }

    // ---------- Optimistic Feed Insert ----------

    function addNoteToFeed(event) {
        var container = document.getElementById("feed-container") || document.getElementById("feedContainer") || document.getElementById("tab-posts");
        if (!container || !event) return false;

        // Strict circle isolation: an external WAN event has no business
        // entering [ ⚡ iyou ] just because the relay pool happened to see it.
        if (activeFeedCircle() === 'iyou' && !isEcosystemEnvelope(event) && !isKnownIyouAuthor(event)) return false;

        if (event.id) {
            var existing = document.querySelector('[data-note-card-id="' + event.id + '"]') || document.querySelector('.feed-note-card[data-note-id="' + event.id + '"]');
            if (existing) return false;
        }

        // Attribute the card to the ACTUAL incoming event author, never the
        // logged-in viewer, unless the event author matches the current user.
        // Metadata may be attached by the server bridge, or hydrated from
        // the active user session/profile, or fall back to a short pubkey label.
        var eventPubkey = (event.pubkey_hex || event.pubkey || "").toLowerCase();
        var activePk = (window.activeProfile ? (window.activeProfile.nostr_pubkey_hex || window.activeProfile.pubkey_hex || window.activeProfile.pubkey) : (window.userPubkey || localStorage.getItem("nostr_pubkey_hex") || "")) || "";
        activePk = String(activePk).toLowerCase();
        var isCurrentUser = !!(eventPubkey && activePk && eventPubkey === activePk);

        var eventNpub = /^npub1[0-9a-z]+$/i.test(event.npub || "")
            ? event.npub
            : (/^npub1[0-9a-z]+$/i.test(event.author_npub || "")
                ? event.author_npub
                : (isCurrentUser && window.userNpub ? window.userNpub : hexToNpub(eventPubkey)));
        var eventNpubLabel = event.npub || (eventPubkey ? eventPubkey.substring(0, 12) + "..." : "");

        var activeProf = window.activeProfile || {};
        var fallbackName = isCurrentUser ? (activeProf.display_name || activeProf.profile_name || activeProf.name || activeProf.label || window.userDisplayName || "") : "";
        var eventAuthorName = event.author_display_name || event.display_name || event.author_name || event.profile_name || fallbackName || eventNpubLabel || "";

        var fallbackHandle = isCurrentUser ? (activeProf.handle || window.userHandle || "") : "";
        var eventAuthorHandle = event.author_handle || event.handle || fallbackHandle || "";

        var fallbackAvatar = isCurrentUser ? (activeProf.avatar || activeProf.avatar_url || window.userAvatarUrl || "") : "";
        var eventAuthorAvatar = event.author_avatar || fallbackAvatar || "";

        // Author clicks always open the unified Profile + Wall. Handles are
        // secondary labels only, never routing anchors.
        var routeTarget = eventNpub || eventPubkey || "";
        var fallbackUrl = routeTarget ? "/profile/" + encodeURIComponent(routeTarget) + "/" : "";
        var eventAuthorUrl = event.author_url || fallbackUrl || "";
        if (eventAuthorUrl.indexOf("/@") === 0) eventAuthorUrl = fallbackUrl;

        // Membership is earned from the event envelope (iyou tag or first-party
        // relay origin) or a known author — never blanket-true from metadata.
        var isIyou = !!(
            isEcosystemEnvelope(event) ||
            isKnownIyouAuthor(event) ||
            event.is_iyou_native ||
            isCurrentUser
        );

        var isBlocked = event._filter_status && event._filter_status.status === 'BLOCKED';
        var borderClasses = isBlocked
            ? "border-2 border-dashed border-rose-400/80 dark:border-rose-500/60 bg-rose-50/10"
            : "border-slate-200 dark:border-slate-800";
        var wrapper = document.createElement("div");
        wrapper.className = "feed-note-card bg-white dark:bg-slate-900 rounded-xl p-4 border " + borderClasses;
        wrapper.setAttribute("data-note-card-id", event.id);
        wrapper.setAttribute("data-kind", event.kind);
        wrapper.setAttribute("data-note-id", event.id);
        wrapper.setAttribute("data-pubkey", eventPubkey);
        wrapper.setAttribute("data-author-pubkey", eventPubkey);
        wrapper.setAttribute("data-author-did", event.author_did || "");
        wrapper.setAttribute("data-note-tags", JSON.stringify(event.tags || []));
        if (event.has_content_warning || (event.tags && event.tags.some(function (t) { return t[0] === "content-warning"; }))) {
            wrapper.setAttribute("data-has-content-warning", "true");
        }
        if (event.lang) {
            wrapper.setAttribute("data-lang", event.lang);
        }
        wrapper.setAttribute("data-created-at", Math.floor(event.created_at || (Date.now() / 1000)));
        wrapper.setAttribute("data-is-iyou", isIyou ? "true" : "false");
        if (isBlocked) {
            wrapper.setAttribute("data-is-blocked", "true");
        }
        if (window.circleFeedFilter && typeof window.circleFeedFilter.indexCardTags === "function") {
            window.circleFeedFilter.indexCardTags(wrapper, event.tags);
        }

        var mediaUrl = (event.tags && event.tags.find(function (t) { return t[0] === "url"; })) ? event.tags.find(function (t) { return t[0] === "url"; })[1] : "";
        var mimeType = (event.tags && event.tags.find(function (t) { return t[0] === "m"; })) ? event.tags.find(function (t) { return t[0] === "m"; })[1] : "";

        var mediaAttachments = event.media_attachments || [];
        if (!mediaAttachments.length && mediaUrl) {
            var mType = "file";
            if (mimeType.indexOf("image") !== -1) mType = "image";
            else if (mimeType.indexOf("video") !== -1) mType = "video";
            else if (mimeType.indexOf("audio") !== -1) mType = "audio";
            mediaAttachments.push({ type: mType, url: mediaUrl });
        }

        var noteObj = {
            id: event.id,
            kind: event.kind,
            pubkey: eventPubkey,
            pubkey_hex: eventPubkey,
            author_did: event.author_did || (isCurrentUser ? (window.userDid || window.CURRENT_SESSION_DID || "") : ""),
            author_handle: eventAuthorHandle,
            author_url: eventAuthorUrl,
            npub: eventNpub,
            author_npub: eventNpub,
            author_name: eventAuthorName,
            author_display_name: eventAuthorName,
            author_avatar: eventAuthorAvatar,
            content: event.content,
            display_content: event.display_content,
            created_at: event.created_at,
            tags: event.tags || [],
            media_attachments: mediaAttachments,
            media_url: mediaUrl,
            mime_type: mimeType,
            is_sovereign: isIyou,
            is_iyou_native: !!(event.is_iyou_native || isIyou),
            reactions: [],
            reply_count: 0
        };

        wrapper.innerHTML = buildCardHtml(noteObj);

        insertCardSortedByTimestamp(container, wrapper);
        hydrateLocalTimestamps(wrapper);

        if (window.trustLens && typeof window.trustLens.scan === "function") {
            window.trustLens.scan(container);
        }

        checkAndApplyClamping(wrapper);

        var postContent = document.getElementById("postContent");
        if (postContent) postContent.value = "";
        var uploadStatus = document.getElementById("uploadStatus");
        if (uploadStatus) uploadStatus.classList.add("hidden");

        if (container.id === "tab-posts") {
            incrementProfilePostCount();
        }
        return true;
    }

    function highlightFreshNoteCard(eventId) {
        var card = document.querySelector('[data-note-card-id="' + eventId + '"]') ||
                   document.querySelector('.feed-note-card[data-note-id="' + eventId + '"]');
        if (!card) return;
        card.style.transition = "background-color 1.6s ease, box-shadow 1.6s ease";
        card.style.backgroundColor = "rgba(16, 185, 129, 0.12)";
        card.style.boxShadow = "0 0 0 1px rgba(16, 185, 129, 0.35)";
        setTimeout(function () {
            card.style.backgroundColor = "";
            card.style.boxShadow = "";
            setTimeout(function () {
                card.style.transition = "";
            }, 300);
        }, 1600);
    }

    function incrementProfilePostCount() {
        var postsTab = document.querySelector('.profile-tab[data-target="tab-posts"]');
        if (!postsTab) return;
        var match = postsTab.textContent.match(/\((\d+)\)/);
        var count = match ? parseInt(match[1], 10) : 0;
        postsTab.textContent = postsTab.textContent.replace(/\(\d+\)/, "(" + (count + 1) + ")");
    }


    // ---------- Append Note from JSON API ----------

    function appendNoteToFeed(note, container, repliesMap, placement, placementAnchor) {
        if (!container || !note) return;

        const activeCircle = activeFeedCircle();

        const isDevMode = new URLSearchParams(window.location.search).get("dev") === "1" || window.DEV_DIAGNOSTIC_MODE;
        const hasIyouTag = Array.isArray(note.tags) && note.tags.some(t => t[0] === "t" && (t[1] || "").toLowerCase() === "iyou");
        const isIyouClient = Array.isArray(note.tags) && note.tags.some(t => t[0] === "client" && (t[1] || "").toLowerCase() === "iyou");
        const isEcosystem = note.is_ecosystem_member || note.is_iyou_native || note.is_sovereign || note.author_did || note.is_iyou_circle ||
            isEcosystemEnvelope(note) || isKnownIyouAuthor(note) ||
            (window.IYOU_ECOSYSTEM_KEYS && window.IYOU_ECOSYSTEM_KEYS.includes(note.pubkey_hex));

        const matchesIyou = hasIyouTag || isIyouClient || isEcosystem;

        // Profile pages hydrate a single author through /api/profile/<pk>/notes/.
        // Check the full normalized data-author-candidates list (plus data-identifier)
        // so notes from the profile owner's Secp256k1 key are never dropped by the
        // active circle filter on their own profile page.
        const isProfileView = /^\/(profile\/|u\/|@)/.test(window.location.pathname);
        const profileTarget = isProfileView
            ? String((container.getAttribute && container.getAttribute('data-identifier')) || '').toLowerCase()
            : '';
        let authorCandidates = [];
        if (isProfileView && container.getAttribute) {
            const rawCandidates = container.getAttribute('data-author-candidates');
            if (rawCandidates) {
                try {
                    const parsed = JSON.parse(rawCandidates);
                    if (Array.isArray(parsed)) {
                        authorCandidates = parsed
                            .map(function (c) { return String(c || '').trim().toLowerCase(); })
                            .filter(Boolean);
                    }
                } catch (e) { /* ignore malformed candidate JSON */ }
            }
            if (profileTarget && !authorCandidates.includes(profileTarget)) {
                authorCandidates.push(profileTarget);
            }
        }
        const noteAuthorKey = String(note.pubkey_hex || note.pubkey || '').toLowerCase();
        const noteAuthorDid = String(note.author_did || '').toLowerCase();
        const isProfileAuthor = isProfileView && (
            (noteAuthorKey && authorCandidates.includes(noteAuthorKey)) ||
            (!!profileTarget && (noteAuthorKey === profileTarget || noteAuthorDid === profileTarget))
        );
        const isCivicProposal = note.kind === 30023 || note.kind === "30023";

        if (!isDevMode && activeCircle === 'iyou' && !matchesIyou && !isProfileAuthor && !isCivicProposal) {
            return; // Drop non-iyou notes only in standard mode
        }

        try {
            if (note.id) {
                var existing = document.querySelector('[data-note-card-id="' + note.id + '"]') || document.querySelector('.feed-note-card[data-note-id="' + note.id + '"]');
                if (existing) return;
            }

            var isBlocked = note._filter_status && note._filter_status.status === 'BLOCKED';
            var borderClasses = isBlocked
                ? "border-2 border-dashed border-rose-400/80 dark:border-rose-500/60 bg-rose-50/10"
                : "border-slate-200 dark:border-slate-800";
            var wrapper = document.createElement("div");
            wrapper.className = "feed-note-card bg-white dark:bg-slate-900 rounded-xl p-4 border " + borderClasses;
            wrapper.setAttribute("data-note-card-id", note.id || "");
            wrapper.setAttribute("data-kind", note.kind || 1);
            wrapper.setAttribute("data-note-id", note.id || "");
            wrapper.setAttribute("data-pubkey", note.pubkey_hex || note.pubkey || "");
            wrapper.setAttribute("data-author-pubkey", note.pubkey_hex || note.pubkey || "");
            wrapper.setAttribute("data-author-did", note.author_did || "");
            wrapper.setAttribute("data-note-tags", JSON.stringify(note.tags || []));
            if (note.has_content_warning || (note.tags && note.tags.some(function (t) { return t[0] === "content-warning"; }))) {
                wrapper.setAttribute("data-has-content-warning", "true");
            }
            if (note.lang) {
                wrapper.setAttribute("data-lang", note.lang);
            }
            wrapper.setAttribute("data-created-at", Math.floor(note.created_at_epoch || note.created_at || (Date.now() / 1000)));
            wrapper.setAttribute("data-is-iyou", matchesIyou ? "true" : "false");
            if (isBlocked) {
                wrapper.setAttribute("data-is-blocked", "true");
            }
            if (window.circleFeedFilter && typeof window.circleFeedFilter.indexCardTags === "function") {
                window.circleFeedFilter.indexCardTags(wrapper, note.tags);
            }

            wrapper.innerHTML = buildCardHtml(note);

            var noteReplies = (repliesMap && repliesMap[note.id]) || note.replies || [];
            if (noteReplies.length > 0) {
                var repliesDiv = document.createElement("div");
                repliesDiv.className = "mt-3 pl-4 border-l-2 border-slate-200 dark:border-slate-800 space-y-3";
                repliesDiv.id = "replies-" + (note.id || "");
                repliesDiv.setAttribute("data-parent-id", note.id || "");
                noteReplies.forEach(function (reply) {
                    try {
                        var replyWrapper = document.createElement("div");
                        replyWrapper.className = "bg-slate-50/80 dark:bg-slate-950/60 rounded-xl p-3.5 border border-slate-200/80 dark:border-slate-800/80";
                        replyWrapper.innerHTML = buildCardHtml(reply);
                        if (reply && reply.reply_count && reply.reply_count > 0) {
                            var drilldownDiv = document.createElement("div");
                            drilldownDiv.className = "mt-2.5 pt-2 border-t border-slate-100 dark:border-slate-800 flex justify-end";
                            drilldownDiv.innerHTML = '<a href="/feed?thread=' + encodeURIComponent(reply.id) + '" class="inline-flex items-center gap-1 text-[11px] font-mono text-violet-600 dark:text-violet-400 hover:underline"><span>View ' + reply.reply_count + ' more repl' + (reply.reply_count === 1 ? 'y' : 'ies') + ' →</span></a>';
                            replyWrapper.appendChild(drilldownDiv);
                        }
                        repliesDiv.appendChild(replyWrapper);
                    } catch (replyErr) {
                        console.warn("Failed to render reply note:", reply, replyErr);
                    }
                });
                wrapper.appendChild(repliesDiv);
            }

            if (placement === 'bottom') {
                // Older history is appended strictly below the reader's viewport
                // anchor: a Time Map page never reshuffles what is already shown.
                container.appendChild(wrapper);
            } else if (placement === 'top') {
                var anchor = (placementAnchor && placementAnchor.parentElement === container)
                    ? placementAnchor
                    : container.querySelector('.feed-note-card');
                container.insertBefore(wrapper, anchor || null);
            } else {
                insertCardSortedByTimestamp(container, wrapper);
            }
            checkAndApplyClamping(wrapper);
            hydrateLocalTimestamps(wrapper);
            if (window.iyouStoryRings && typeof window.iyouStoryRings.decorateAvatars === "function") {
                window.iyouStoryRings.decorateAvatars(wrapper);
            }
            try {
                window.dispatchEvent(new CustomEvent("wun:feedRendered", { detail: { container: wrapper } }));
            } catch (_e) {}

            // Hide canonical empty state and remove legacy circle-empty-state
            var feedEmptyState = document.getElementById("feed-empty-state");
            var circleEmptyState = document.getElementById("circle-empty-state");
            if (feedEmptyState) {
                feedEmptyState.classList.add("hidden");
                feedEmptyState.style.display = "none";
            }
            if (circleEmptyState) {
                try { circleEmptyState.remove(); } catch (e) {
                    circleEmptyState.classList.add("hidden");
                    circleEmptyState.style.display = "none";
                }
            }

            if (note.kind === 30023) {
                var newForm = wrapper.querySelector(".poll-vote-form");
                if (newForm) {
                    newForm.addEventListener("submit", function (ev) {
                        ev.preventDefault();
                        var pid = this.getAttribute("data-poll-id");
                        var sel = this.querySelector("input[name='selection']:checked");
                        if (!sel) return;
                        var allInputs = this.querySelectorAll("input[name='selection']");
                        var idx = Array.prototype.indexOf.call(allInputs, sel);
                        castPollVote(pid, idx);
                    });
                }
            }
        } catch (err) {
            console.warn("Failed to append note to feed:", note, err);
        }
    }


    // ---------- Cursor-Based Infinite Scroll & Load More ----------

    var _isLoadingFeedNotes = false;
    var _hasMoreFeedNotes = true;
    var _feedAbortController = null;

    // ---------- Phase 34: Progressive Stream Hydration ----------
    // When the server renders the instant HTML shell (empty #feed-container
    // flagged with data-hydrate), this async path pulls the first batch from
    // /api/feed/ (the dedicated asynchronous batch payload supplier), removes
    // the skeleton, and hydrates real cards — then rescans TrustLens and
    // re-hydrates local timestamps.

    var _hydratingInitialFeed = false;

    function fetchInitialFeedStream() {
        if (_hydratingInitialFeed) return;
        var container = document.getElementById("feed-container");
        if (!container || container.getAttribute("data-hydrate") !== "true") return;
        _hydratingInitialFeed = true;

        var urlParams = new URLSearchParams(window.location.search);
        // Resolve the circle through the client filter so a cold boot (no
        // ?circle=, no persisted toggle) joins the Global Mesh, not the
        // server-rendered iyou default tab.
        var circle = (window.circleFeedFilter && typeof window.circleFeedFilter.getActiveCircle === "function")
            ? window.circleFeedFilter.getActiveCircle()
            : (urlParams.get("circle") || "global");
        var mode = urlParams.get("mode") || (circle === "global" ? "global" : "network");
        var tag = urlParams.get("tag") || "";

        var queryUrl = "/api/feed?limit=25&circle=" + encodeURIComponent(circle) + "&mode=" + encodeURIComponent(mode);
        if (tag) queryUrl += "&tag=" + encodeURIComponent(tag);
        
        // Add active relays from client storage to sync with server
        var activeRelays = getActiveRelays();
        if (activeRelays && activeRelays.length > 0) {
            queryUrl += "&relays=" + encodeURIComponent(JSON.stringify(activeRelays));
        }

        fetch(queryUrl)
            .then(function (r) { return r.json(); })
            .then(function (data) {
                var skeleton = document.getElementById("feed-skeleton-container");
                if (skeleton) skeleton.remove();

                var notes = data.notes || [];
                var repliesMap = data.replies || {};
                notes.forEach(function (note) {
                    appendNoteToFeed(note, container, repliesMap);
                });

                if (data.oldest_timestamp) {
                    var sentinel = document.getElementById("feed-pagination-sentinel");
                    if (sentinel && sentinel.dataset) {
                        sentinel.dataset.oldestTimestamp = data.oldest_timestamp;
                    }
                }

                var emptyState = document.getElementById("feed-empty-state");
                var circleEmpty = document.getElementById("circle-empty-state");
                if (circleEmpty) {
                    try { circleEmpty.remove(); } catch (e) {
                        circleEmpty.classList.add("hidden");
                        circleEmpty.style.display = "none";
                    }
                }

                if (notes.length > 0) {
                    if (emptyState) {
                        emptyState.classList.add("hidden");
                        emptyState.style.display = "none";
                    }
                } else {
                    var existingCards = container.querySelectorAll(".feed-note-card");
                    if (existingCards.length > 0) {
                        // Keep already-rendered circle content visible instead of
                        // overlaying the empty slate on top of live cards.
                        var toastFn0 = (typeof window.showToast === "function")
                            ? window.showToast
                            : (typeof global.showToast === "function" ? global.showToast : null);
                        if (toastFn0) toastFn0("No new notes found in this circle", "info");
                        if (emptyState) {
                            emptyState.classList.add("hidden");
                            emptyState.style.display = "none";
                        }
                    } else {
                        if (!emptyState) {
                            emptyState = document.createElement("div");
                            emptyState.id = "feed-empty-state";
                            emptyState.className = "text-center py-12 text-slate-400 font-mono text-xs";
                            container.appendChild(emptyState);
                        }
                        if (window.circleFeedFilter && typeof window.circleFeedFilter.updateEmptyStateContent === "function") {
                            window.circleFeedFilter.updateEmptyStateContent(emptyState, circle);
                        } else {
                            emptyState.textContent = "No notes found in this circle.";
                        }
                        emptyState.classList.remove("hidden");
                        emptyState.style.display = "";
                    }
                    // The batch has settled with zero cards: release the
                    // hydration guard so the relay-pool fallback may fill the shell.
                    _hydratingInitialFeed = false;
                    hydrateFromRelayPool();
                }

                // The batch has settled: freeze the one sorted snapshot before
                // any background monitor starts staging newer events.
                lockTimeMapSnapshot(container, circle);
                container.removeAttribute("data-hydrate");

                if (window.TrustLens && typeof window.TrustLens.scanDOM === "function") {
                    window.TrustLens.scanDOM();
                } else if (window.trustLens && typeof window.trustLens.scan === "function") {
                    window.trustLens.scan(container);
                }
                hydrateLocalTimestamps(document);
                checkAndApplyClamping(document);
                initFeedPaginationObserver();
            })
            .catch(function (err) {
                console.error("Failed to hydrate initial feed stream:", err);
                var skeleton = document.getElementById("feed-skeleton-container");
                if (skeleton) skeleton.remove();
                container.removeAttribute("data-hydrate");
                lockTimeMapSnapshot(container, circle);
                // Batch failed: release the hydration guard so the relay-pool
                // fallback is allowed to try recovering the shell.
                _hydratingInitialFeed = false;
                hydrateFromRelayPool();
            })
            .finally(function () {
                _hydratingInitialFeed = false;
            });
    }

    // ---------- Phase 16.6: Client-Side Relay Hydration Fallback ----------
    // When the server shell (or the instant-shell /api/feed batch) resolves
    // with zero cards, re-query the browser relay pool directly and mount
    // notes through the client card renderer instead of hanging on the
    // "querying mesh" / empty-state fork.

    var _relayHydrating = false;

    function hydrateFromRelayPool() {
        if (_relayHydrating) return;
        // If a server batch fetch is actively in flight (initial hydration,
        // pagination, or a circle-switch reset), do NOT fire pool subscriptions
        // into #feed-container — let the /api/feed batch be the single owner of
        // the visible scroll view. Re-check once the batch settles.
        if (_isLoadingFeedNotes || _hydratingInitialFeed || _feedAbortController) return;
        var container = document.getElementById("feed-container");
        if (!container) return;
        if (container.querySelectorAll(".feed-note-card").length > 0) return;
        var syncing = document.getElementById("bookmarks-syncing-state");
        var empty = document.getElementById("feed-empty-state");
        if (!syncing && !empty) return;
        if (!window.relayPool || typeof window.relayPool.requestEvents !== "function") return;

        var activeCircle = activeFeedCircle();
        var isBookmarks = !!syncing;
        var filter;
        if (isBookmarks) {
            var ids = (Array.isArray(window.BOOKMARK_IDS) && window.BOOKMARK_IDS.length > 0)
                ? window.BOOKMARK_IDS.filter(function (id) { return !!id; })
                : [];
            if (!ids.length) return;
            filter = { "ids": ids };
        } else {
            filter = { "kinds": [1, 1063, 30023], "limit": 25 };
        }

        // iyou is pinned to first-party relays. If none is available we leave
        // the honest empty state alone rather than widening into the WAN pool.
        var relays = null;
        if (activeCircle === 'iyou') {
            relays = availableRelaysForCircle('iyou');
            if (!relays.length) return;
        }

        // Buffer the whole fan-out: the snapshot is rendered exactly once, on
        // EOSE (or the timeout ceiling), sorted newest-first with no mid-flight
        // DOM shuffling and no unfiltered injections.
        var buffer = {};
        var flushed = false;
        function renderSnapshot() {
            if (flushed) return;
            flushed = true;
            var events = Object.keys(buffer).map(function (id) { return buffer[id]; });
            events.sort(function (a, b) { return getEventTs(b) - getEventTs(a); });
            var rendered = 0;
            events.forEach(function (event) {
                if (!isRootFeedEvent(event)) return;
                if (activeCircle === 'iyou' && !isEcosystemEnvelope(event) && !isKnownIyouAuthor(event)) return;
                try {
                    if (addNoteToFeed(event)) rendered++;
                } catch (err) {
                    console.warn("Relay-pool hydration render failed for " + event.id + ":", err);
                }
            });
            if (rendered > 0) {
                var syncingEl = document.getElementById("bookmarks-syncing-state");
                if (syncingEl && syncingEl.parentNode) {
                    syncingEl.parentNode.removeChild(syncingEl);
                }
                var emptyEl = document.getElementById("feed-empty-state");
                if (emptyEl) {
                    emptyEl.classList.add("hidden");
                    emptyEl.style.display = "none";
                }
                var containerEl = document.getElementById("feed-container");
                if (containerEl) containerEl.removeAttribute("data-hydrate");
                if (window.TrustLens && typeof window.TrustLens.scanDOM === "function") {
                    window.TrustLens.scanDOM();
                } else if (window.trustLens && typeof window.trustLens.scan === "function") {
                    window.trustLens.scan(containerEl);
                }
                hydrateLocalTimestamps(document);
                checkAndApplyClamping(document);
            }
            // Lock the snapshot even when nothing arrived, so the background
            // monitor starts watching from a deterministic boundary.
            lockTimeMapSnapshot(container, activeCircle);
        }

        _relayHydrating = true;
        window.relayPool.requestEvents(filter, function (event, relayUrl) {
            if (!event || !event.id) return;
            var kind = Number(event.kind);
            if (kind !== 1 && kind !== 1063 && kind !== 30023) return;
            if (document.querySelector('[data-note-card-id="' + event.id + '"]')) return;
            if (activeCircle === 'iyou' && !isEcosystemEnvelope(event) && !isKnownIyouAuthor(event)) return;
            if (relayUrl && !event._relay_url) event._relay_url = relayUrl;
            if (!buffer[event.id]) buffer[event.id] = event;
        }, relays, 2500, { onEose: renderSnapshot });

        // EOSE flushes the batch; this is the hard ceiling for relays that
        // never signal end-of-stored-events.
        setTimeout(function () {
            renderSnapshot();
            _relayHydrating = false;
        }, 2800);
    }

    var _feedFetchSequence = 0;

    function renderTimelineEndMarker(container) {
        if (!container) return;
        if (container.querySelector("#feed-timeline-end-marker")) return;
        // Only mark the end when the container actually holds notes; an empty
        // slate (zero cards) is handled by #feed-empty-state instead.
        if (container.querySelectorAll(".feed-note-card").length === 0) return;
        var marker = document.createElement("div");
        marker.id = "feed-timeline-end-marker";
        marker.className = "py-8 text-center text-slate-400 font-mono text-[11px] select-none";
        marker.textContent = "✓ Reached beginning of mesh timeline";
        container.appendChild(marker);
    }

    function retryOlderNotes() {
        // User-initiated manual retry: reset the stall triple-strike counter,
        // re-arm the throttling flag, and resume observing the sentinel.
        _stallTriggerCount = 0;
        _lastObservedCardCount = -1;
        _isObserverThrottled = false;
        var retryBtn = document.getElementById("feed-stall-retry-btn");
        if (retryBtn) retryBtn.classList.add("hidden");
        var container = document.getElementById("feed-container") || document.getElementById("feedContainer");
        var sentinel = document.getElementById("feed-pagination-sentinel");
        if (container) {
            _lastObservedCardCount = container.querySelectorAll(".feed-note-card").length;
        }
        if (sentinel && window.feedObserver) {
            window.feedObserver.observe(sentinel);
        }
        loadMoreNotes();
    }

    function renderStallRetryButton(sentinelEl) {
        var host = sentinelEl || document.getElementById("feed-pagination-sentinel");
        if (!host) return;
        var spinner = document.getElementById("feed-loading-spinner") || document.getElementById("loadMoreSpinner");
        if (spinner) spinner.classList.add("hidden");
        var existingBtn = document.getElementById("load-more-btn") || document.getElementById("loadMoreBtn");
        if (existingBtn) existingBtn.classList.add("hidden");
        _isLoadingFeedNotes = false;

        var existing = document.getElementById("feed-stall-retry-btn");
        if (existing) {
            existing.classList.remove("hidden");
            return;
        }
        var btn = document.createElement("button");
        btn.type = "button";
        btn.id = "feed-stall-retry-btn";
        btn.setAttribute("onclick", "retryOlderNotes()");
        btn.className = "px-5 py-2 bg-slate-100 dark:bg-slate-800 hover:bg-violet-600 hover:text-white dark:hover:bg-violet-600 rounded-lg text-xs font-mono text-slate-600 dark:text-slate-300 transition";
        btn.textContent = "Load More Notes";
        host.appendChild(btn);
    }

    function loadMoreNotes(isReset = false) {
        if (_isLoadingFeedNotes && !isReset) return;
        if (!_hasMoreFeedNotes && !isReset) return;

        // A reset (circle switch / reconnect reload) supersedes any in-flight
        // /api/feed request. Abort it first so two batches never race, then
        // dispatch the fresh reset request below.
        if (isReset && _isLoadingFeedNotes && _feedAbortController) {
            try { _feedAbortController.abort(); } catch (e) { /* ignore */ }
            _feedAbortController = null;
        }

        var sentinel = document.getElementById("feed-pagination-sentinel");
        var container = document.getElementById("feed-container") || document.getElementById("feedContainer");
        if (!container) return;

        if (isReset) _hasMoreFeedNotes = true;

        var oldestTimestamp = sentinel && sentinel.dataset ? sentinel.dataset.oldestTimestamp : null;
        if (!isReset && (!oldestTimestamp || isNaN(parseInt(oldestTimestamp, 10)))) {
            var cards = container.querySelectorAll(".feed-note-card");
            if (cards.length > 0) {
                var lastCard = cards[cards.length - 1];
                oldestTimestamp = lastCard.dataset.createdAt || lastCard.getAttribute("data-created-at");
            }
        }

        if (!isReset && (!oldestTimestamp || isNaN(parseInt(oldestTimestamp, 10)))) {
            return;
        }

        _isLoadingFeedNotes = true;
        var thisRequestId = ++_feedFetchSequence;

        var spinner = document.getElementById("feed-loading-spinner") || document.getElementById("loadMoreSpinner");
        var btn = document.getElementById("load-more-btn") || document.getElementById("loadMoreBtn");
        var endMsg = document.getElementById("feed-end-notice") || document.getElementById("loadMoreEnd");

        if (btn) btn.classList.add("hidden");
        if (spinner) spinner.classList.remove("hidden");
        if (endMsg) endMsg.classList.add("hidden");

        const circle = activeFeedCircle();
        if (isReset) resetTimeMapForCircle(circle);

        var urlParams = new URLSearchParams(window.location.search);
        var mode = urlParams.get("mode") || (circle === "global" ? "global" : "network");
        var tag = urlParams.get("tag") || "";

        var queryUrl = "/api/feed?limit=25&circle=" + encodeURIComponent(circle) + "&mode=" + encodeURIComponent(mode);
        if (!isReset && oldestTimestamp) {
            // Send the raw oldest timestamp; the server decrements it by one
            // second to form a strict, strictly-monotonic cursor.
            queryUrl += "&until=" + parseInt(oldestTimestamp, 10);
        }
        if (tag) {
            queryUrl += "&tag=" + encodeURIComponent(tag);
        }
        
        // Add active relays from client storage to sync with server
        var activeRelays = getActiveRelays();
        if (activeRelays && activeRelays.length > 0) {
            queryUrl += "&relays=" + encodeURIComponent(JSON.stringify(activeRelays));
        }

        _feedAbortController = new AbortController();
        const currentSignal = _feedAbortController.signal;

        fetch(queryUrl, { signal: currentSignal })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (thisRequestId !== _feedFetchSequence) {
                    return; // Stale fetch response from previous circle or pagination trigger
                }

                var notes = data.notes || [];
                var repliesMap = data.replies || {};

                if (notes.length > 0) {
                    if (isReset) {
                        // Swap only when the new batch actually arrived: clear the
                        // previous circle's cards and render the fresh notes.
                        container.querySelectorAll('.feed-note-card').forEach(function (el) { el.remove(); });
                    }
                    var emptyState = document.getElementById("feed-empty-state");
                    var circleEmpty = document.getElementById("circle-empty-state");
                    if (emptyState) {
                        emptyState.classList.add("hidden");
                        emptyState.style.display = "none";
                    }
                    if (circleEmpty) {
                        try { circleEmpty.remove(); } catch (e) {
                            circleEmpty.classList.add("hidden");
                            circleEmpty.style.display = "none";
                        }
                    }

                    notes.forEach(function (note) {
                        // Older pages append below the anchor only; the Time Map
                        // never re-sorts the slice the reader is looking at.
                        appendNoteToFeed(note, container, repliesMap, isReset ? null : 'bottom');
                    });

                    if (data.oldest_timestamp && sentinel) {
                        sentinel.dataset.oldestTimestamp = data.oldest_timestamp;
                    }

                    if (window.feedObserver && sentinel) {
                        window.feedObserver.observe(sentinel);
                    }

                    if (data.has_more === false) {
                        // Reached the beginning of the timeline: pin hasMoreOff,
                        // stop observing the sentinel, and drop the spinner.
                        _hasMoreFeedNotes = false;
                        if (window.feedObserver && sentinel) {
                            window.feedObserver.unobserve(sentinel);
                        }
                        if (btn) btn.classList.add("hidden");
                        if (spinner) spinner.classList.add("hidden");
                        if (endMsg) endMsg.classList.add("hidden");
                        renderTimelineEndMarker(container);
                    } else {
                        if (btn) btn.classList.remove("hidden");
                    }

                    // Trigger TrustLens & CircleFilter re-scans on newly appended items
                    if (window.TrustLens && typeof window.TrustLens.scanDOM === "function") {
                        window.TrustLens.scanDOM();
                    } else if (window.trustLens && typeof window.trustLens.scan === "function") {
                        window.trustLens.scan(container);
                    }

                    if (window.circleFeedFilter && typeof window.circleFeedFilter.applyFilters === "function") {
                        window.circleFeedFilter.applyFilters();
                    } else if (window.CircleFilter && typeof window.CircleFilter.applyFilters === "function") {
                        window.CircleFilter.applyFilters();
                    }
                    // Only a circle reset freezes a new snapshot; older pages
                    // must not clear posts staged behind the new-posts pill.
                    if (isReset) lockTimeMapSnapshot(container, circle);
                } else {
                    _hasMoreFeedNotes = false;
                    if (window.feedObserver && sentinel) {
                        window.feedObserver.unobserve(sentinel);
                    }
                    if (btn) btn.classList.add("hidden");
                    if (spinner) spinner.classList.add("hidden");

                    if (isReset) {
                        var toastFn = (typeof window.showToast === "function")
                            ? window.showToast
                            : (typeof global.showToast === "function" ? global.showToast : null);
                        if (toastFn) toastFn("No new notes found in this circle", "info");
                    }

                    var visibleCards = container.querySelectorAll(".feed-note-card:not(.hidden)");
                    if (visibleCards.length === 0) {
                        if (endMsg) endMsg.classList.add("hidden");
                        var emptyStateEl = document.getElementById("feed-empty-state");
                        if (!emptyStateEl) {
                            emptyStateEl = document.createElement("div");
                            emptyStateEl.id = "feed-empty-state";
                            emptyStateEl.className = "text-center py-12 text-slate-400 font-mono text-xs";
                            container.appendChild(emptyStateEl);
                        }
                        if (window.circleFeedFilter && typeof window.circleFeedFilter.updateEmptyStateContent === "function") {
                            window.circleFeedFilter.updateEmptyStateContent(emptyStateEl, circle);
                        } else {
                            emptyStateEl.textContent = "No notes found in this circle.";
                        }
                        emptyStateEl.classList.remove("hidden");
                        emptyStateEl.style.display = "";
                        var circleEmpty = document.getElementById("circle-empty-state");
                        if (circleEmpty) {
                            try { circleEmpty.remove(); } catch (e) {
                                circleEmpty.classList.add("hidden");
                                circleEmpty.style.display = "none";
                            }
                        }
                    } else {
                        if (endMsg) endMsg.classList.add("hidden");
                        renderTimelineEndMarker(container);
                    }
                    if (isReset) lockTimeMapSnapshot(container, circle);
                }
            })
            .catch(function (err) {
                if (thisRequestId !== _feedFetchSequence) return;
                if (err && (err.name === "AbortError" || (currentSignal && currentSignal.aborted))) {
                    return; // Superseded by a reset reload or deliberate abort
                }
                console.error("Failed to load more feed notes:", err);
                if (btn) btn.classList.remove("hidden");
            })
            .finally(function () {
                if (thisRequestId === _feedFetchSequence) {
                    _isLoadingFeedNotes = false;
                    if (spinner) spinner.classList.add("hidden");
                    if (_feedAbortController) {
                        _feedAbortController = null;
                    }
                }
            });
    }

    function reloadFeedForCircle(circleMode) {
        var container = document.getElementById('feed-container');
        var sentinel = document.getElementById('feed-pagination-sentinel');
        if (!container) return;

        // Circle switch starts a brand-new Time Map: staged posts from the
        // previous scope are discarded immediately.
        resetTimeMapForCircle(circleMode);
        _hasMoreFeedNotes = true;
        _stallTriggerCount = 0;
        _lastObservedCardCount = -1;
        _isObserverThrottled = false;
        var retryBtn = document.getElementById('feed-stall-retry-btn');
        if (retryBtn) retryBtn.classList.add('hidden');
        var timelineEnd = document.getElementById('feed-timeline-end-marker');
        if (timelineEnd) {
            try { timelineEnd.remove(); } catch (e) { timelineEnd.classList.add('hidden'); }
        }

        // Keep existing cards rendered under the loading indicator while the
        // new circle's feed batch resolves; the swap happens on arrival.
        if (sentinel) {
            sentinel.dataset.oldestTimestamp = '';
        }
        var emptyState = document.getElementById('feed-empty-state');
        if (emptyState) {
            emptyState.classList.add('hidden');
            emptyState.style.display = 'none';
        }
        var circleEmpty = document.getElementById('circle-empty-state');
        if (circleEmpty) {
            try { circleEmpty.remove(); } catch (e) {
                circleEmpty.classList.add('hidden');
                circleEmpty.style.display = 'none';
            }
        }

        var spinner = document.getElementById('feed-loading-spinner');
        if (spinner) spinner.classList.remove('hidden');

        // Trigger clean fetch for the new circle
        loadMoreNotes(true);
    }


    // ---------- Sentinel Observer for Infinite Scroll ----------

    var _isObserverThrottled = false;
    var _stallTriggerCount = 0;
    var _lastObservedCardCount = -1;

    function initFeedPaginationObserver() {
        var sentinel = document.getElementById("feed-pagination-sentinel");
        if (!sentinel || typeof IntersectionObserver === "undefined") return;

        if (window.feedObserver) {
            try { window.feedObserver.disconnect(); } catch (e) {}
        }

        _stallTriggerCount = 0;
        _lastObservedCardCount = -1;

        window.feedObserver = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) {
                if (entry.isIntersecting) {
                    if (_isObserverThrottled) return;

                    var emptyState = document.getElementById("feed-empty-state");
                    var container = document.getElementById("feed-container") || document.getElementById("feedContainer");
                    var cards = container ? container.querySelectorAll(".feed-note-card:not(.hidden)") : [];

                    // If #feed-empty-state is visible or no cards are rendered, do not trigger loadMoreNotes()
                    if ((emptyState && !emptyState.classList.contains("hidden") && emptyState.style.display !== "none") || cards.length === 0) {
                        return;
                    }

                    // Triple-strike stall breaker: if the sentinel stays
                    // intersecting for 3 consecutive pagination triggers while
                    // #feed-container's note count does not increase, pause the
                    // observer permanently and swap the spinner for a manual
                    // "Load More Notes" button so the fetch storm cannot loop.
                    var currentCardCount = container ? container.querySelectorAll(".feed-note-card").length : 0;
                    if (currentCardCount > _lastObservedCardCount) {
                        _stallTriggerCount = 0;
                    } else if (_lastObservedCardCount !== -1) {
                        _stallTriggerCount += 1;
                    }
                    _lastObservedCardCount = currentCardCount;

                    if (_stallTriggerCount >= 3) {
                        if (window.feedObserver && entry.target) {
                            window.feedObserver.unobserve(entry.target);
                        }
                        renderStallRetryButton(entry.target);
                        return;
                    }

                    _isObserverThrottled = true;
                    setTimeout(function () {
                        _isObserverThrottled = false;
                    }, 1500);

                    loadMoreNotes();
                }
            });
        }, {
            root: null,
            rootMargin: "300px",
            threshold: 0.1
        });

        window.feedObserver.observe(sentinel);
    }


    // ---------- Blossom Base URL & Media Upload (Kind 1063) ----------

    function getBlossomBaseUrl() {
        // 1. Check if configured via script data attribute or window global
        if (window.BLOSSOM_SERVER_URL && window.BLOSSOM_SERVER_URL.trim()) {
            return window.BLOSSOM_SERVER_URL.trim().replace(/\/+$/, "");
        }
        var feedScript = document.querySelector("script[data-blossom-url]");
        if (feedScript && feedScript.dataset && feedScript.dataset.blossomUrl && feedScript.dataset.blossomUrl.trim()) {
            return feedScript.dataset.blossomUrl.trim().replace(/\/+$/, "");
        }

        // 2. HTTPS Production Context -> Use CDN / TLS Gateway
        if (window.location.protocol === "https:") {
            return "https://cdn.iyou.me";
        }

        // 3. HTTP Local Dev Context -> Use local Blossom server
        return "http://127.0.0.1:9002";
    }

    function getCsrfToken() {
        var cookieMatch = document.cookie.match(/(?:^|;\s*)(?:wun_csrftoken|csrftoken)=([^;]+)/);
        if (cookieMatch) return decodeURIComponent(cookieMatch[1]);
        var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        return input ? input.value : "";
    }

    async function uploadViaServerProxy(file, hash) {
        // Phase 33 — resilient media proxy: try the dedicated /api/blossom/proxy/
        // route first, then fall back to the original /api/media/upload/ alias so
        // uploads keep working if one route is ever removed or mis-routed.
        var routes = ["/api/blossom/proxy/", "/api/media/upload/"];
        var lastErr = null;
        for (var i = 0; i < routes.length; i++) {
            try {
                var formData = new FormData();
                formData.append("file", file);
                if (hash) formData.append("sha256", hash);
                var headers = {};
                var csrf = getCsrfToken();
                if (csrf) {
                    headers["X-CSRFToken"] = csrf;
                }
                var res = await fetch(routes[i], {
                    method: "POST",
                    headers: headers,
                    body: formData,
                });
                if (!res.ok) {
                    throw new Error("Server proxy upload failed with status " + res.status);
                }
                return await res.json();
            } catch (err) {
                lastErr = err;
                // Route failed — try the next proxy route before giving up.
            }
        }
        throw lastErr || new Error("All server proxy routes failed.");
    }

    async function sha256Hex(data) {
        var hashBuffer = await crypto.subtle.digest("SHA-256", data);
        var hashArray = Array.from(new Uint8Array(hashBuffer));
        return hashArray.map(function (b) { return b.toString(16).padStart(2, "0"); }).join("");
    }

    function setUploadStatus(text) {
        var el = document.getElementById("uploadStatus");
        if (!el) return;
        el.textContent = text;
        el.classList.remove("hidden");
    }

    function clearMediaAttachment() {
        attachedMedia = null;
        var dock = document.getElementById("composer-media-preview-dock");
        if (dock) dock.classList.add("hidden");
        var previewImg = document.getElementById("composer-media-preview-img");
        if (previewImg) { previewImg.src = ""; previewImg.classList.add("hidden"); }
        var previewVid = document.getElementById("composer-media-preview-video");
        if (previewVid) { previewVid.src = ""; previewVid.classList.add("hidden"); }
        var previewIcon = document.getElementById("composer-media-preview-icon");
        if (previewIcon) previewIcon.classList.add("hidden");
        var fileInput = document.getElementById("composer-file-input");
        if (fileInput) fileInput.value = "";
        var mediaInput = document.getElementById("mediaInput");
        if (mediaInput) mediaInput.value = "";
        var status = document.getElementById("uploadStatus");
        if (status) status.classList.add("hidden");
    }
    window.clearMediaAttachment = clearMediaAttachment;

    async function ensureBlossomUpload(baseUrl, file, arrayBuffer, hash, statusFn) {
        // Resilient Blossom cascade shared by the legacy single-attachment
        // handler and the multi-attachment staged deck: content-addressed HEAD
        // probe, direct PUT (with 404/405 content-hash fallback), then server
        // proxy fallback. Resolves to the canonical blob URL.
        if (statusFn) statusFn("Checking Blossom...");
        try {
            var headRes = await fetch(baseUrl + "/" + hash, {
                method: "HEAD",
            });
            if (headRes.ok) {
                return baseUrl + "/" + hash;
            }
        } catch (e) {
            // Direct HEAD failed (PNA / CORS / network), continue to upload attempts
        }

        if (statusFn) statusFn("Uploading to Blossom...");
        var directUploaded = false;
        var uploadedUrl = null;
        try {
            var mimeType = file.type || "application/octet-stream";
            var putRes = await fetch(baseUrl + "/upload", {
                method: "PUT",
                headers: {
                    "Content-Type": mimeType,
                    "X-SHA-256": hash,
                },
                body: arrayBuffer,
            });
            if (putRes.status === 200 || putRes.status === 201) {
                directUploaded = true;
                try {
                    var putData = await putRes.json();
                    if (putData && putData.url) {
                        uploadedUrl = putData.url;
                    }
                } catch (err) {
                    /* ignore JSON parse */
                }
                if (!uploadedUrl) {
                    uploadedUrl = baseUrl + "/" + hash;
                }
            } else if (putRes.status === 404 || putRes.status === 405) {
                var putHashRes = await fetch(baseUrl + "/" + hash, {
                    method: "PUT",
                    headers: {
                        "Content-Type": mimeType,
                        "X-SHA-256": hash,
                    },
                    body: arrayBuffer,
                });
                if (putHashRes.status === 200 || putHashRes.status === 201) {
                    directUploaded = true;
                    uploadedUrl = baseUrl + "/" + hash;
                }
            }
        } catch (directErr) {
            console.warn("Direct Blossom upload failed, trying server proxy:", directErr);
        }

        if (!directUploaded) {
            if (statusFn) statusFn("Proxying upload via server...");
            try {
                var proxyData = await uploadViaServerProxy(file, hash);
                uploadedUrl = (proxyData && proxyData.url) ? proxyData.url : (baseUrl + "/" + hash);
            } catch (proxyErr) {
                console.warn("Server proxy upload also failed:", proxyErr);
                uploadedUrl = baseUrl + "/" + hash;
            }
        }
        return uploadedUrl;
    }

    async function handleMediaSelected(file) {
        if (!file) return;
        setUploadStatus("Hashing file...");
        try {
            var arrayBuffer = await file.arrayBuffer();
            var hash = await sha256Hex(arrayBuffer);
            var baseUrl = getBlossomBaseUrl();
            var uploadedUrl = await ensureBlossomUpload(baseUrl, file, arrayBuffer, hash, setUploadStatus);

            var ext = file.name ? file.name.split('.').pop().toLowerCase() : '';
            var canonicalUrl = "https://cdn.iyou.me/" + hash + (ext ? "." + ext : "");
            var finalUrl = uploadedUrl || canonicalUrl;
            var mime = file.type || "application/octet-stream";

            attachedMedia = {
                url: finalUrl,
                hash: hash,
                mimeType: mime,
                size: file.size,
                name: file.name
            };

            // Preview attachment in composer dock
            var dock = document.getElementById("composer-media-preview-dock");
            var previewImg = document.getElementById("composer-media-preview-img");
            var previewVid = document.getElementById("composer-media-preview-video");
            var previewIcon = document.getElementById("composer-media-preview-icon");
            var nameEl = document.getElementById("composer-media-filename");
            var hashEl = document.getElementById("composer-media-hash");
            var urlEl = document.getElementById("composer-media-url");

            if (nameEl) nameEl.textContent = file.name || "Media File";
            if (hashEl) hashEl.textContent = "SHA-256: " + hash.slice(0, 16) + "...";
            if (urlEl) urlEl.textContent = finalUrl;

            var objectUrl = URL.createObjectURL(file);
            if (mime.indexOf("image") !== -1 && previewImg) {
                previewImg.src = objectUrl;
                previewImg.classList.remove("hidden");
                if (previewVid) previewVid.classList.add("hidden");
                if (previewIcon) previewIcon.classList.add("hidden");
            } else if (mime.indexOf("video") !== -1 && previewVid) {
                previewVid.src = objectUrl;
                previewVid.classList.remove("hidden");
                if (previewImg) previewImg.classList.add("hidden");
                if (previewIcon) previewIcon.classList.add("hidden");
            } else if (previewIcon) {
                previewIcon.textContent = mime.indexOf("audio") !== -1 ? "🎵" : "📄";
                previewIcon.classList.remove("hidden");
                if (previewImg) previewImg.classList.add("hidden");
                if (previewVid) previewVid.classList.add("hidden");
            }
            if (dock) dock.classList.remove("hidden");

            setUploadStatus("Media attached ready to post.");
            setTimeout(function () {
                var el = document.getElementById("uploadStatus");
                if (el) el.classList.add("hidden");
            }, 2500);

        } catch (err) {
            setUploadStatus("Error: " + err.message);
            setTimeout(function () {
                var el = document.getElementById("uploadStatus");
                if (el) el.classList.add("hidden");
            }, 3000);
        }
    }

    // ---------- Composer Multi-Media Staged Deck (Blossom BUD-01) ----------

    function composerUploadStatus(text, clear) {
        var el = document.getElementById("composer-upload-status");
        if (!el) return;
        if (clear) {
            el.textContent = "";
            el.classList.add("hidden");
            return;
        }
        el.textContent = text;
        el.classList.remove("hidden");
    }

    function renderStagedMedia() {
        var deck = document.getElementById("composer-staged-media");
        var list = document.getElementById("composer-staged-list");
        var countEl = document.getElementById("composer-staged-count");
        if (!deck || !list) return;
        if (countEl) countEl.textContent = String(stagedMedia.length);
        if (stagedMedia.length === 0) {
            deck.classList.add("hidden");
            return;
        }
        deck.classList.remove("hidden");
        list.innerHTML = "";
        stagedMedia.forEach(function (item, i) {
            var row = document.createElement("div");
            row.className = "flex items-center gap-2 p-2 rounded-lg bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800";

            var thumb = document.createElement("span");
            thumb.className = "w-10 h-10 rounded-md overflow-hidden bg-slate-100 dark:bg-slate-800 shrink-0 flex items-center justify-center border border-slate-200 dark:border-slate-800";
            var mime = item.mimeType || "";
            if (mime.indexOf("image") !== -1) {
                thumb.innerHTML = '<img src="' + (item.localPreview || "") + '" alt="" class="w-full h-full object-cover" />';
            } else if (mime.indexOf("video") !== -1) {
                thumb.innerHTML = '<video src="' + (item.localPreview || "") + '" muted playsinline class="w-full h-full object-cover"></video>';
            } else {
                thumb.textContent = mime.indexOf("audio") !== -1 ? "🎵" : "📄";
            }

            var info = document.createElement("span");
            info.className = "flex-1 min-w-0";
            info.innerHTML = '<span class="block text-xs font-mono font-semibold text-slate-800 dark:text-slate-200 truncate">' +
                escapeHtml(item.name || "Media File") + '</span>' +
                '<span class="block text-[9px] font-mono text-slate-400 truncate">SHA-256: ' + item.hash.slice(0, 16) + "..." + '</span>' +
                '<span class="block text-[9px] font-mono text-violet-500 truncate">' + escapeHtml(item.url) + '</span>';

            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 text-xs p-1.5 rounded hover:bg-slate-200 dark:hover:bg-slate-800 transition shrink-0";
            btn.textContent = "✕";
            btn.title = "Remove attachment";
            btn.onclick = (function (idx) {
                return function () { removeStagedMedia(idx); };
            })(i);

            row.appendChild(thumb);
            row.appendChild(info);
            row.appendChild(btn);
            list.appendChild(row);
        });
    }

    function removeStagedMedia(index) {
        if (index < 0 || index >= stagedMedia.length) return;
        var removed = stagedMedia.splice(index, 1)[0];
        if (removed && removed.localPreview) {
            try { URL.revokeObjectURL(removed.localPreview); } catch (e) { /* ignore */ }
        }
        renderStagedMedia();
    }

    function clearComposerStagedMedia() {
        stagedMedia.forEach(function (item) {
            if (item.localPreview) {
                try { URL.revokeObjectURL(item.localPreview); } catch (e) { /* ignore */ }
            }
        });
        stagedMedia = [];
        var list = document.getElementById("composer-staged-list");
        if (list) list.innerHTML = "";
        var deck = document.getElementById("composer-staged-media");
        if (deck) deck.classList.add("hidden");
        var input = document.getElementById("composer-media-input");
        if (input) input.value = "";
        composerUploadStatus("", true);
    }

    async function handleComposerMediaSelected(event) {
        var input = event && event.target ? event.target : null;
        var files = (input && input.files) ? Array.prototype.slice.call(input.files) : [];
        if (!files.length) return;
        composerUploadStatus("Preparing " + files.length + " attachment(s)...");
        var baseUrl = getBlossomBaseUrl();
        var failed = false;
        for (var i = 0; i < files.length; i++) {
            var file = files[i];
            try {
                composerUploadStatus("Hashing " + (i + 1) + "/" + files.length + "...");
                var arrayBuffer = await file.arrayBuffer();
                var hash = await sha256Hex(arrayBuffer);
                var uploadedUrl = await ensureBlossomUpload(baseUrl, file, arrayBuffer, hash, composerUploadStatus);
                var ext = file.name ? file.name.split('.').pop().toLowerCase() : '';
                var finalUrl = uploadedUrl || ("https://cdn.iyou.me/" + hash + (ext ? "." + ext : ""));
                stagedMedia.push({
                    url: finalUrl,
                    hash: hash,
                    mimeType: file.type || "application/octet-stream",
                    size: file.size,
                    name: file.name,
                    localPreview: URL.createObjectURL(file)
                });
                renderStagedMedia();
            } catch (err) {
                failed = true;
                composerUploadStatus("Upload failed for " + (file.name || "file") + ": " + err.message);
                break;
            }
        }
        if (input) input.value = "";
        if (!failed) {
            composerUploadStatus("Media attached ready to post.");
            setTimeout(function () { composerUploadStatus("", true); }, 2500);
        }
    }


    // ---------- Poll Governance ----------

    function toggleGear(event) {
        event.stopPropagation();
        var btn = event.currentTarget;
        var dropdown = btn.parentElement.querySelector(".gear-dropdown");
        if (!dropdown) return;
        var isHidden = dropdown.classList.contains("hidden");
        document.querySelectorAll(".gear-dropdown").forEach(function (d) { d.classList.add("hidden"); });
        if (isHidden) dropdown.classList.remove("hidden");
    }

    async function castPollVote(pollId, selectOptionOrIndex) {
        var card = document.querySelector('[data-poll-id="' + pollId + '"]');
        if (!card) return;
        var form = card.querySelector(".poll-vote-form") || (card.classList.contains("poll-vote-form") ? card : null);
        var selectedValue = "";
        if (typeof selectOptionOrIndex === "string") {
            selectedValue = selectOptionOrIndex;
        } else {
            var options = card.querySelectorAll("input[name='selection']");
            if (options && selectOptionOrIndex >= 0 && selectOptionOrIndex < options.length) {
                var selectedInput = options[selectOptionOrIndex];
                if (selectedInput) selectedValue = selectedInput.value;
            }
        }
        if (!selectedValue) {
            var checkedInput = card.querySelector("input[name='selection']:checked");
            if (checkedInput) selectedValue = checkedInput.value;
        }
        if (!selectedValue) return;

        var isManagedVote = isManagedCustodialAccount();
        var pk = isManagedVote ? String(window.userPubkey || '') : '';
        if (!isManagedVote) {
            try { pk = await bridgeClient.getEffectivePubkey(); }
            catch (e) { showToast(e.message, true); return; }
        }

        var pubkey = card.getAttribute("data-poll-pubkey") || (form && form.getAttribute("data-poll-pubkey")) || "";
        var dtag = card.getAttribute("data-poll-dtag") || (form && form.getAttribute("data-poll-dtag")) || "";
        var btn = form ? form.querySelector("button[type='submit']") : null;
        if (btn) { btn.disabled = true; btn.textContent = "Signing..."; }

        // 1. Retrieve the poll card's data-poll-fidelity and data-poll-scope
        var fidelityAttr = (form && form.getAttribute("data-poll-fidelity")) || card.getAttribute("data-poll-fidelity") || "1";
        var fidelityMin = parseInt(fidelityAttr, 10) || 1;
        var scopeAttr = (form && form.getAttribute("data-poll-scope")) || card.getAttribute("data-poll-scope") || (typeof window !== "undefined" ? window.GEOGRAPHIC_SCOPE : "") || "";

        // 2. Check active persona level (window.activeProfile.level)
        var activeProfile = (typeof window !== "undefined" && window.activeProfile) ? window.activeProfile : null;
        var activeLevel = activeProfile ? (activeProfile.level || activeProfile.derivation_index || 1) : 1;
        var targetProfileId = activeProfile ? (activeProfile.profile_id || activeProfile.id || null) : null;

        if (activeLevel === 1 && (fidelityMin >= 2 || scopeAttr)) {
            var personas = (typeof window !== "undefined" && Array.isArray(window.enclavePersonas)) ? window.enclavePersonas : [];
            var l2Persona = personas.find(function (p) {
                return p && (p.level === 2 || p.derivation_index === 2);
            });
            if (l2Persona && typeof window.confirm === "function") {
                var shouldSwitch = window.confirm(
                    "You are voting with your Primary L1 persona. Would you like to switch to L2 Civic Burner persona (" +
                    (l2Persona.name || l2Persona.label || "Civic Burner") + ") to preserve identity isolation?"
                );
                if (shouldSwitch) {
                    targetProfileId = l2Persona.profile_id || l2Persona.id;
                    if (typeof window.switchPersona === "function") {
                        window.switchPersona(targetProfileId);
                        showToast("Switching to L2 persona: " + (l2Persona.name || "Civic Burner"));
                        await new Promise(function (res) { setTimeout(res, 350); });
                    }
                }
            }
        }

        var timestamp = Math.floor(Date.now() / 1000);

        // 3. Request inner signature via bridgeClient.omniSignRequest
        // Managed accounts have no enclave: the custodial Schnorr signature on
        // the outer Kind 1112 event is their authoritative proof.
        var innerResult = null;
        if (!isManagedVote) {
            try {
                if (typeof bridgeClient.omniSignRequest === "function") {
                    innerResult = await bridgeClient.omniSignRequest({
                        protocol: "POLY_V2",
                        poll_id: pollId,
                        option_id: selectedValue,
                        timestamp: timestamp,
                        profile_id: targetProfileId
                    });
                }
            } catch (signErr) {
                console.warn("[Poll] OmniSign request failed, falling back to local DID:", signErr);
            }
        }

        var activeDid = (typeof window !== "undefined" && window.activeProfile && window.activeProfile.did) || (typeof window !== "undefined" ? window.CURRENT_SESSION_DID : "") || "";
        var innerDid = isManagedVote
            ? (window.USER_DID || activeDid)
            : ((innerResult && innerResult.voter_did) ? innerResult.voter_did : activeDid);
        var innerSig = isManagedVote
            ? ""
            : ((innerResult && innerResult.signature) ? innerResult.signature : "");

        // 4. If fidelity >= 2, call bridgeClient.polyCredentialRequest to obtain credential_proof
        var credentialProof = null;
        if (!isManagedVote && fidelityMin >= 2 && typeof bridgeClient.polyCredentialRequest === "function") {
            try {
                credentialProof = await bridgeClient.polyCredentialRequest({
                    scope: scopeAttr,
                    credential_type: "CivicResidency",
                    challenge: "poly_challenge_" + timestamp + "_" + pollId
                });
            } catch (credErr) {
                console.warn("[Poll] Tier >= 2 credential presentation request failed:", credErr);
            }
        }

        // 5. Package inner payload
        var innerPayload = {
            poll_id: pollId,
            option_id: selectedValue,
            selections: [selectedValue],
            timestamp: timestamp,
            voter_did: innerDid,
            signature: innerSig,
            fidelity_tier: fidelityMin >= 2 ? fidelityMin : 1,
            weight: 1.0,
            credential_proof: credentialProof || null
        };

        // 6. Construct outer Kind 1112 event
        var tags = [];
        if (pubkey && dtag) {
            tags.push(["a", "30023:" + pubkey + ":" + dtag]);
        }
        tags.push(["e", pollId]);
        tags.push(["vote", selectedValue]);
        if (window.GEOGRAPHIC_SCOPE) {
            tags.push(["geo", window.GEOGRAPHIC_SCOPE]);
        }

        var event = {
            kind: 1112,
            content: JSON.stringify(innerPayload),
            pubkey: pk,
            created_at: timestamp,
            tags: tags
        };

        // 7. Sign outer event via bridgeClient.signEvent(event) (BIP-340 Schnorr)
        if (isManagedVote) {
            if (btn) { btn.disabled = true; btn.textContent = "Voting..."; }
            await custodialInteract(1112, JSON.stringify(innerPayload), tags, async function (signedEvent) {
                try {
                    var voteResponse = await fetch('/api/vote/', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken() },
                        body: JSON.stringify({
                            voter_did: innerDid,
                            signature: signedEvent.sig,
                            vote_envelope: innerPayload
                        })
                    });
                    var voteData = await voteResponse.json().catch(function () { return {}; });
                    if (!voteResponse.ok || voteData.valid === false) {
                        throw new Error(voteData.error || 'Vote submission failed');
                    }
                    if (btn) {
                        btn.textContent = "Vote Cast";
                        btn.classList.remove("bg-amber-600", "hover:bg-amber-700");
                        btn.classList.add("bg-green-500", "cursor-default");
                    }
                    if (form) form.querySelectorAll("input").forEach(function (input) { input.disabled = true; });
                    window.showToast('Governance vote broadcast to iyou network');
                } catch (err) {
                    window.showToast(err.message || 'Vote submission failed', 'error');
                }
            }, function () {
                if (btn && btn.textContent === "Voting...") btn.textContent = "Vote";
            });
            return;
        }

        pendingVote = { pollId: pollId, selection: selectedValue, timestamp: timestamp, form: form, btn: btn };
        bridgeClient.signEvent(event);
    }

    // ---------- Poll Creation ----------

    function openPollModal() {
        document.getElementById("pollModal").classList.remove("hidden");
    }

    function closePollModal() {
        var modal = document.getElementById("pollModal");
        var form = document.getElementById("pollForm");
        if (modal) modal.classList.add("hidden");
        if (form) form.reset();
    }

    function addPollOption() {
        var container = document.getElementById("pollOptionsContainer");
        if (!container) return;
        var count = container.querySelectorAll(".option-row").length;
        var div = document.createElement("div");
        div.className = "option-row flex items-center gap-2";
        div.innerHTML =
            '<input type="text" class="poll-option flex-1 border border-gray-300 rounded-lg px-4 py-2 text-gray-700 focus:outline-none focus:ring-2 focus:ring-amber-500 focus:border-transparent" placeholder="Option ' +
            (count + 1) + '" required />' +
            '<button type="button" onclick="removeOption(this)" class="text-red-400 hover:text-red-600 transition-colors p-1" title="Remove option">' +
            '<svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"></path></svg>' +
            '</button>';
        container.appendChild(div);
    }

    function removeOption(btn) {
        var row = btn.closest(".option-row");
        if (row && document.querySelectorAll(".option-row").length > 2) {
            row.remove();
        }
    }

    async function createPoll() {
        var isManaged = isManagedCustodialAccount();
        var pk = isManaged ? String(window.userPubkey || '') : '';
        if (!isManaged) {
            try { pk = await bridgeClient.getEffectivePubkey(); }
            catch (e) { showToast(e.message, true); return; }
        }
        var title = document.getElementById("pollTitle").value.trim();
        var description = document.getElementById("pollDescription").value.trim();
        var scope = document.getElementById("pollScope").value;
        var fidelity = parseInt(document.getElementById("pollFidelity").value, 10);
        var optionInputs = document.querySelectorAll(".poll-option");
        var options = [];
        optionInputs.forEach(function (inp) {
            var val = inp.value.trim();
            if (val) options.push(val);
        });
        if (!title) { showToast("Please enter a poll title.", true); return; }
        if (options.length < 2) { showToast("Please provide at least 2 options.", true); return; }

        var tags = [
            ["d", uuidv4()],
            ["title", title],
            ["fidelity_min", String(fidelity)]
        ];
        options.forEach(function (opt) { tags.push(["option", opt]); });
        if (window.GEOGRAPHIC_SCOPE) {
            tags.push(["geo", window.GEOGRAPHIC_SCOPE]);
        }
        if (scope === "regional") {
            tags.push(["geohash", "global"]);
        } else if (scope === "family") {
            tags.push(["org", "iyou"]);
        }
        var expires = Math.floor(Date.now() / 1000) + 30 * 24 * 60 * 60;
        tags.push(["expires", String(expires)]);

        var event = {
            kind: 30023,
            content: description || title,
            pubkey: pk,
            created_at: Math.floor(Date.now() / 1000),
            tags: tags
        };

        if (isManaged) {
            var pollBtn = document.getElementById("publishPollBtn");
            var pollBtnLabel = pollBtn ? pollBtn.textContent : "";
            if (pollBtn) { pollBtn.disabled = true; pollBtn.textContent = "Publishing..."; }
            var dTag = tags.some(function (t) { return t[0] === "d"; })
                ? (tags.find(function (t) { return t[0] === "d"; })[1] || "") : "";
            event.poll_options = options.slice();
            event.poll_d_tag = dTag;
            event.title = title;
            await publishManagedNote({
                content: event.content,
                kind: 30023,
                tags: tags,
                geo_scope: window.GEOGRAPHIC_SCOPE || ''
            }, function (signedEvent) {
                // The signed event from the API has no client-only poll fields.
                signedEvent.poll_options = options.slice();
                signedEvent.poll_d_tag = dTag;
                signedEvent.title = title;
                renderManagedOwnNote(signedEvent, true);
                closePollModal();
                ["pollTitle", "pollDescription", "pollFidelity"].forEach(function (id) {
                    var input = document.getElementById(id);
                    if (input) input.value = id === "pollFidelity" ? "1" : "";
                });
                document.querySelectorAll(".poll-option").forEach(function (input) { input.value = ""; });
                window.showToast('Poll published to iyou network');
            }, function () {
                if (pollBtn) { pollBtn.disabled = false; pollBtn.textContent = pollBtnLabel; }
            });
            return;
        }

        bridgeClient.isProcessing = true;
        pendingPoll = true;
        document.getElementById("publishPollBtn").disabled = true;
        document.getElementById("publishPollBtn").textContent = "Signing...";
        bridgeClient.signEvent(event);
    }

    // ---------- Reactions, Reposts & Kebab Actions ----------

    function applyLikeVisual(noteId) {
        var btn = document.querySelector('[data-note-card-id="' + noteId + '"] .action-btn-like, [data-note-id="' + noteId + '"] .action-btn-like');
        var countLabel = btn ? btn.querySelector(".like-count-label") : null;
        if (btn) {
            btn.classList.add("text-rose-600", "dark:text-rose-400", "font-bold", "liked");
            var heartSvg = btn.querySelector(".heart-icon svg");
            if (heartSvg) {
                heartSvg.setAttribute("fill", "#e11d48");
                heartSvg.setAttribute("stroke", "#e11d48");
            }
        }
        if (countLabel) {
            var curr = parseInt(countLabel.textContent, 10);
            countLabel.textContent = isNaN(curr) ? "1" : String(curr + 1);
        }
    }

    async function likeNote(noteId, authorPubkey) {
        if (!noteId) return;
        var tags = [["e", noteId, "wss://relay.iyou.me"]];
        if (authorPubkey && /^[0-9a-fA-F]{64}$/.test(authorPubkey)) {
            tags.push(["p", authorPubkey.toLowerCase(), "wss://relay.iyou.me"]);
        }
        if (isManagedCustodialAccount()) {
            await custodialInteract(7, "+", tags, function () {
                applyLikeVisual(noteId);
                window.showToast('Reaction published to iyou network');
            });
            return;
        }
        var pk;
        try { pk = await bridgeClient.getEffectivePubkey(); }
        catch (e) { showToast(e.message || "Sign in with a sovereign key to like notes.", "error"); return; }

        applyLikeVisual(noteId);

        var event = {
            kind: 7,
            content: "+",
            pubkey: pk,
            created_at: Math.floor(Date.now() / 1000),
            tags: tags
        };

        pendingReaction = { noteId: noteId };
        bridgeClient.isProcessing = true;
        bridgeClient.signEvent(event);
    }

    function applyRepostVisual(noteId) {
        var btn = document.querySelector('[data-note-card-id="' + noteId + '"] .action-btn-repost, [data-note-id="' + noteId + '"] .action-btn-repost');
        if (!btn) return;
        btn.classList.add("text-emerald-600", "dark:text-emerald-400", "font-bold");
        var countLabel = btn.querySelector(".repost-count-label");
        if (countLabel) {
            var current = parseInt(countLabel.textContent, 10);
            countLabel.textContent = isNaN(current) ? "1" : String(current + 1);
        }
    }

    async function repostNote(noteId, authorPubkey) {
        if (!noteId) return;
        var tags = [["e", noteId, "wss://relay.iyou.me"]];
        if (authorPubkey && /^[0-9a-fA-F]{64}$/.test(authorPubkey)) {
            tags.push(["p", authorPubkey.toLowerCase(), "wss://relay.iyou.me"]);
        }
        if (isManagedCustodialAccount()) {
            await custodialInteract(6, "", tags, function () {
                applyRepostVisual(noteId);
                window.showToast('Note reposted to iyou network');
            });
            return;
        }
        var pk;
        try { pk = await bridgeClient.getEffectivePubkey(); }
        catch (e) { showToast(e.message || "Sign in with a sovereign key to repost notes.", "error"); return; }

        applyRepostVisual(noteId);

        var event = {
            kind: 6,
            content: "",
            pubkey: pk,
            created_at: Math.floor(Date.now() / 1000),
            tags: tags
        };

        pendingRepost = { noteId: noteId };
        bridgeClient.isProcessing = true;
        bridgeClient.signEvent(event);
    }

    function toggleReplyBox(noteId, event) {
        if (event && typeof event.stopPropagation === "function") {
            event.stopPropagation();
        }
        showReplyEditor(noteId);
    }

    function toggleLike(noteId, event) {
        if (event && typeof event.stopPropagation === "function") {
            event.stopPropagation();
        }
        var pubkey = "";
        var card = document.querySelector('[data-note-card-id="' + noteId + '"]');
        if (card && card.getAttribute("data-author-pubkey")) {
            pubkey = card.getAttribute("data-author-pubkey");
        }
        likeNote(noteId, pubkey);
    }

    function toggleRepostDropdown(noteId) {
        var menu = document.getElementById("repost-menu-" + noteId);
        if (!menu) return;
        var isHidden = menu.classList.contains("hidden");
        document.querySelectorAll(".repost-menu-container [id^='repost-menu-']").forEach(function (m) {
            m.classList.add("hidden");
        });
        if (isHidden) menu.classList.remove("hidden");
    }

    function openQuoteComposer(noteId, pubkey, authorName, snippet, mediaUrl) {
        quotedTarget = { id: noteId, pubkey: pubkey || "" };
        var dock = document.getElementById("quote-preview-dock");
        if (!dock) return;
        dock.classList.remove("hidden");
        var authorEl = document.getElementById("quote-preview-author");
        if (authorEl) authorEl.textContent = "@" + (authorName || (pubkey ? pubkey.slice(0, 12) + "…" : "user"));
        var snippetEl = document.getElementById("quote-preview-snippet");
        if (snippetEl) snippetEl.textContent = snippet || "";
        var mediaWrap = document.getElementById("quote-preview-media");
        var mediaImg = document.getElementById("quote-preview-media-img");
        if (mediaUrl && mediaImg) {
            mediaImg.src = mediaUrl;
            if (mediaWrap) mediaWrap.classList.remove("hidden");
        } else if (mediaWrap) {
            mediaWrap.classList.add("hidden");
        }
        window.scrollTo({ top: 0, behavior: "smooth" });
        var editor = document.getElementById("postContent");
        if (editor) { editor.focus(); editor.scrollIntoView({ behavior: "smooth", block: "center" }); }
    }

    function clearQuoteAttachment() {
        quotedTarget = null;
        var dock = document.getElementById("quote-preview-dock");
        if (dock) dock.classList.add("hidden");
        var mediaWrap = document.getElementById("quote-preview-media");
        if (mediaWrap) mediaWrap.classList.add("hidden");
    }

    document.addEventListener("click", function (e) {
        var isInside = false;
        var el = e.target;
        while (el) {
            if (el.classList && (el.classList.contains("repost-menu-container") || el.id && el.id.indexOf("repost-menu-") === 0)) {
                isInside = true;
                break;
            }
            el = el.parentNode;
        }
        if (!isInside) {
            document.querySelectorAll(".repost-menu-container [id^='repost-menu-']").forEach(function (m) {
                m.classList.add("hidden");
            });
        }
    });

    function suggestToDev(noteId, authorPubkey, snippet) {
        var url = "https://dev.iyou.me/suggest?event_id=" + encodeURIComponent(noteId || "") +
            "&author=" + encodeURIComponent(authorPubkey || "") +
            "&snippet=" + encodeURIComponent(snippet || "") +
            "&ref=iyou_wun";
        window.open(url, "_blank");
    }

    function closeReportModal() {
        var modal = document.getElementById("reportModal");
        if (modal) {
            modal.classList.add("hidden");
            modal.classList.remove("flex");
        }
    }
    window.closeReportModal = closeReportModal;

    function openReportModal(noteId, pubkey) {
        var modal = document.getElementById("reportModal");
        if (!modal) {
            var reasons = [
                { val: "SPAM", label: "Spam / Flooding" },
                { val: "NUDITY_NSFW", label: "Unmarked Adult Content" },
                { val: "HARASSMENT", label: "Abuse / Targeted Harassment" },
                { val: "ILLEGAL", label: "Illegal / Contraband" },
                { val: "MALWARE", label: "Malicious Links / Exploits" },
                { val: "MISINFO", label: "Deceptive Content" },
                { val: "OTHER", label: "Other Violation" }
            ];
            var options = reasons.map(function (r, idx) {
                return '<label class="flex items-center gap-2 p-2 rounded-lg border border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-800 cursor-pointer transition-colors text-xs">' +
                    '<input type="radio" name="report-reason" value="' + r.val + '" ' + (idx === 0 ? 'checked ' : '') + 'class="accent-rose-600">' +
                    '<span class="text-slate-700 dark:text-slate-200">' + r.label + '</span>' +
                    '</label>';
            }).join("");

            modal = document.createElement("div");
            modal.id = "reportModal";
            modal.className = "fixed inset-0 z-50 hidden items-center justify-center bg-black/60 p-4 font-mono text-xs";
            modal.innerHTML =
                '<div class="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl shadow-2xl w-full max-w-md overflow-hidden animate-fade-in">' +
                '<div class="p-4 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between bg-slate-50/50 dark:bg-slate-900/50">' +
                '<h3 class="font-semibold text-slate-900 dark:text-slate-100 text-sm">Report / Flag Note (NIP-56 Kind 1984)</h3>' +
                '<button type="button" onclick="closeReportModal()" class="text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 text-base leading-none">&times;</button>' +
                '</div>' +
                '<div class="p-4 space-y-2">' +
                '<p class="text-slate-500 dark:text-slate-400 mb-1">Select a reason for progressive friction:</p>' +
                options +
                '</div>' +
                '<div class="p-4 border-t border-slate-200 dark:border-slate-800 flex items-center justify-end gap-2 bg-slate-50/50 dark:bg-slate-900/50">' +
                '<button type="button" onclick="closeReportModal()" class="px-3 py-1.5 bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 rounded transition">Cancel</button>' +
                '<button type="button" id="report-submit-btn" class="px-3.5 py-1.5 bg-rose-600 hover:bg-rose-500 text-white rounded transition shadow-sm font-medium">Submit Report</button>' +
                '</div>' +
                '</div>';
            document.body.appendChild(modal);
        }

        modal.classList.remove("hidden");
        modal.classList.add("flex");

        var submitBtn = modal.querySelector("#report-submit-btn");
        if (submitBtn) {
            var newSubmitBtn = submitBtn.cloneNode(true);
            submitBtn.parentNode.replaceChild(newSubmitBtn, submitBtn);

            newSubmitBtn.addEventListener("click", function () {
                var selected = modal.querySelector("input[name='report-reason']:checked");
                var reason = selected ? selected.value : "SPAM";
                submitReport(noteId, pubkey, reason);
            });
        }
    }

    async function submitReport(noteId, pubkey, reason) {
        if (!noteId) return;
        var isManaged = isManagedCustodialAccount();
        var pk = isManaged ? String(window.userPubkey || '') : '';
        if (!isManaged) {
            try { pk = await bridgeClient.getEffectivePubkey(); }
            catch (e) { showToast(e.message || "Sign in with a sovereign key to report notes.", true); return; }
        }

        closeReportModal();

        function removeFlaggedCard() {
            var card = document.querySelector('[data-note-card-id="' + noteId + '"], [data-note-id="' + noteId + '"]');
            var wrapper = card ? (card.closest(".feed-note-card") || card) : null;
            if (wrapper) wrapper.remove();
        }
        if (!isManaged) removeFlaggedCard();

        // 1. Post to local progressive friction API
        fetch("/api/moderation/flag/", {
            method: "POST",
            headers: {
                "X-CSRFToken": getCsrfToken(),
                "Content-Type": "application/json"
            },
            body: JSON.stringify({
                event_id: noteId,
                target_pubkey: pubkey || "",
                reason: reason
            })
        }).catch(function (err) {
            console.error("Failed to record flag locally:", err);
        });

        // 2. Broadcast Kind 1984 event to mesh
        var reportTags = [["e", noteId, "wss://relay.iyou.me", reason]];
        if (pubkey && /^[0-9a-fA-F]{64}$/.test(pubkey)) {
            reportTags.push(["p", pubkey.toLowerCase(), "wss://relay.iyou.me"]);
        }
        if (isManaged) {
            await custodialInteract(1984, "Report: " + reason, reportTags, function () {
                removeFlaggedCard();
                window.showToast('Report recorded locally and broadcast to mesh', 'success');
            });
            return;
        }
        var event = {
            kind: 1984,
            content: "Report: " + reason,
            pubkey: pk,
            created_at: Math.floor(Date.now() / 1000),
            tags: reportTags
        };

        pendingReport = { noteId: noteId, pubkey: pubkey, reason: reason };
        bridgeClient.isProcessing = true;
        bridgeClient.signEvent(event);
        showToast("Report recorded locally and broadcast to mesh", "success");
    }

    async function nominatePostOfTheDay(noteId, authorPubkey) {
        if (!noteId) return;
        var pk;
        try { pk = await bridgeClient.getEffectivePubkey(); }
        catch (e) { showToast("Sign in with a sovereign key to nominate notes.", true); return; }

        var today = new Date().toISOString().slice(0, 10);
        var event = {
            kind: 1112,
            content: "Post of the Day nomination",
            pubkey: pk,
            created_at: Math.floor(Date.now() / 1000),
            tags: [
                ["e", noteId, "", "nomination"],
                ["p", authorPubkey || "", ""],
                ["d", "potd-" + today],
                ["vote", "nominate"],
                ["app", "iyou_wun"]
            ]
        };

        pendingNomination = { noteId: noteId };
        bridgeClient.isProcessing = true;
        bridgeClient.signEvent(event);
    }

    function setEnclavePetname(authorPubkey, defaultName) {
        if (!authorPubkey) return;
        var name = prompt("Enter a local petname for this contact in the Enclave:", defaultName || "");
        if (name && name.trim()) {
            var bridge = window.tauriBridge || window.bridgeClient;
            if (bridge && typeof bridge.setPeerAlias === "function") {
                bridge.setPeerAlias(authorPubkey, name.trim(), "Level0")
                    .then(function () {
                        showToast("Petname saved in Enclave.");
                        if (window.trustLens && typeof window.trustLens.scan === "function") {
                            window.trustLens.scan();
                        }
                    })
                    .catch(function () {
                        showToast("Saved petname locally.");
                    });
            } else {
                showToast("Petname assigned: " + name.trim());
            }
        }
    }

    function viewRawEventJson(noteId) {
        var card = document.querySelector('[data-note-card-id="' + noteId + '"], [data-note-id="' + noteId + '"]');
        var tagsRaw = card ? card.getAttribute("data-note-tags") : "";
        var pubkey = card ? (card.getAttribute("data-author-pubkey") || card.getAttribute("data-pubkey")) : "";
        var kind = card ? card.getAttribute("data-kind") : "1";
        var contentEl = card ? card.querySelector(".note-text-content") : null;
        var content = contentEl ? contentEl.textContent.trim() : "";

        var tags = [];
        try { tags = tagsRaw ? JSON.parse(tagsRaw) : []; } catch (e) { tags = []; }

        var mockEvent = {
            id: noteId,
            pubkey: pubkey,
            kind: parseInt(kind, 10) || 1,
            created_at: Math.floor(Date.now() / 1000),
            tags: tags,
            content: content
        };

        var existingModal = document.getElementById("rawEventJsonModal");
        if (existingModal) existingModal.remove();

        var modal = document.createElement("div");
        modal.id = "rawEventJsonModal";
        modal.className = "fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs";
        modal.innerHTML = '<div class="bg-slate-900 border border-slate-700 rounded-xl shadow-2xl w-full max-w-2xl max-h-[85vh] flex flex-col font-mono text-xs">' +
            '<div class="p-4 border-b border-slate-800 flex items-center justify-between">' +
            '<h3 class="font-bold text-slate-200 text-sm">Raw Nostr Event JSON</h3>' +
            '<button type="button" onclick="document.getElementById(\'rawEventJsonModal\').remove()" class="text-slate-400 hover:text-white p-1 text-base">&times;</button>' +
            '</div>' +
            '<div class="p-4 overflow-y-auto flex-1">' +
            '<pre class="bg-slate-950 p-4 rounded-lg text-violet-300 overflow-x-auto text-[11px] leading-relaxed border border-slate-800 select-all">' + escapeHtml(JSON.stringify(mockEvent, null, 2)) + '</pre>' +
            '</div>' +
            '<div class="p-4 border-t border-slate-800 flex justify-end gap-2">' +
            '<button type="button" id="copyJsonBtn" class="px-3 py-1.5 bg-violet-600 hover:bg-violet-700 text-white rounded font-medium transition">Copy JSON</button>' +
            '<button type="button" onclick="document.getElementById(\'rawEventJsonModal\').remove()" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded transition">Close</button>' +
            '</div>' +
            '</div>';

        document.body.appendChild(modal);

        modal.querySelector("#copyJsonBtn").addEventListener("click", function () {
            navigator.clipboard.writeText(JSON.stringify(mockEvent, null, 2)).then(function () {
                showToast("JSON copied to clipboard.");
            });
        });
    }

    function copyNotePermalink(noteId) {
        var permalink = window.location.origin + "/feed?thread=" + encodeURIComponent(noteId);
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(permalink).then(function () {
                showToast("Permalink copied to clipboard", "copy");
            });
        } else {
            prompt("Copy permalink:", permalink);
        }
    }

    function shareNote(noteId, textExcerpt, event) {
        if (event && typeof event.stopPropagation === "function") {
            event.stopPropagation();
        }
        var shareUrl = window.location.origin + "/feed?thread=" + encodeURIComponent(noteId);
        var canNativeShare = typeof navigator.share === "function" && typeof navigator.canShare === "function";
        if (canNativeShare) {
            navigator.share({
                title: "iyou_wun Note",
                text: textExcerpt || "Check out this note on iyou_wun",
                url: shareUrl
            }).catch(function (err) {
                if (err && err.name === "AbortError") {
                    return;
                }
                window.copyNotePermalink(noteId);
            });
        } else {
            window.copyNotePermalink(noteId);
        }
    }

    function handleContextualAction(noteId, kind, lud16) {
        if (kind === "30023" || kind === 30023) {
            var form = document.querySelector('[data-poll-id="' + noteId + '"]');
            if (form) {
                form.scrollIntoView({ behavior: "smooth", block: "center" });
            } else {
                openPollModal();
            }
        } else if (lud16) {
            window.location.href = "lightning:" + encodeURIComponent(lud16);
        } else {
            showToast("Contextual action triggered.");
        }
    }

    // ---------- Sovereign Bookmarks (Phase 27) ----------

    function getBookmarkIdSet() {
        if (!window.__bookmarkIds) window.__bookmarkIds = new Set();
        return window.__bookmarkIds;
    }

    function syncBookmarkButton(btn, isBookmarked) {
        if (!btn) return;
        btn.setAttribute("data-bookmarked", isBookmarked ? "true" : "false");
        var icon = btn.querySelector(".bookmark-icon");
        if (icon) {
            icon.classList.toggle("fill-current", !!isBookmarked);
            icon.classList.toggle("fill-none", !isBookmarked);
        }
        var label = btn.querySelector(".bookmark-label");
        if (label) label.textContent = isBookmarked ? "Remove Bookmark" : "Bookmark Note";
    }

    function initBookmarkIdsMirror() {
        if (!window.__bookmarkIdsLoaded && window.userPubkey) {
            window.__bookmarkIdsLoaded = true;
            fetch("/api/bookmarks/ids/", { credentials: "same-origin" })
                .then(function (res) { return res.ok ? res.json() : { ids: [] }; })
                .then(function (data) {
                    var idSet = getBookmarkIdSet();
                    (data.ids || []).forEach(function (id) { idSet.add(id); });
                    document.querySelectorAll(".bookmark-toggle-btn").forEach(function (btn) {
                        var card = btn.closest("[data-note-card-id]");
                        var noteId = card ? card.getAttribute("data-note-card-id") : "";
                        if (noteId && idSet.has(noteId)) {
                            syncBookmarkButton(btn, true);
                        }
                    });
                })
                .catch(function () {});
        }
    }

    // ---------- NIP-51 Bookmark List Mesh Sync (Kind 10004) ----------
    // Outbound: publish the user's full bookmark list as a signed Kind 10004
    // event so other clients can reconcile it from the relay mesh. Fully
    // graceful: any signing failure, bridge outage, or user cancel just skips
    // the broadcast — the local DB bookmark stays saved and the UI is untouched.

    function syncBookmarksToMesh(eventIds) {
        if (!window.CURRENT_SESSION_DID || window.CURRENT_SESSION_DID === "None") return;
        if (!bridgeClient || typeof bridgeClient.signEvent !== "function") return;
        if (!window.relayPool || typeof window.relayPool.broadcast !== "function") return;
        if (bridgeClient.isProcessing) return; // a user-triggered sign flow owns the enclave right now
        var ids = Array.isArray(eventIds) ? eventIds.filter(function (id) { return !!id; }) : [];
        if (!ids.length) return;
        var tags = ids.map(function (id) { return ["e", id]; });
        var unsignedEvent = {
            kind: 10004,
            created_at: Math.floor(Date.now() / 1000),
            tags: tags,
            content: ""
        };
        bridgeClient.signEvent(unsignedEvent)
            .then(function (signedEvent) {
                if (signedEvent && signedEvent.sig) {
                    window.relayPool.broadcast(signedEvent);
                    console.log("[Bookmarks] Synced Kind 10004 to mesh relays with", ids.length, "entries");
                }
            })
            .catch(function (err) {
                console.warn("[Bookmarks] Mesh broadcast skipped or bridge offline:", err);
            });
    }

    function toggleBookmark(noteId, el, event) {
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        if (!noteId) return;
        var btn = (el && typeof el.closest === "function") ? el.closest(".bookmark-toggle-btn") : null;
        if (!btn) {
            var cardEl = document.querySelector('.feed-note-card[data-note-card-id="' + noteId + '"]');
            btn = cardEl ? cardEl.querySelector(".bookmark-toggle-btn") : null;
        }
        var csrf = getCsrfToken();
        var headers = { "Content-Type": "application/json" };
        if (csrf) headers["X-CSRFToken"] = csrf;
        fetch("/api/bookmarks/toggle/", {
            method: "POST",
            headers: headers,
            body: JSON.stringify({ event_id: noteId }),
            credentials: "same-origin",
        })
            .then(function (res) {
                if (!res.ok) throw new Error("Bookmark toggle failed with status " + res.status);
                return res.json();
            })
            .then(function (data) {
                var idSet = getBookmarkIdSet();
                if (data.bookmarked) idSet.add(noteId); else idSet.delete(noteId);
                syncBookmarkButton(btn, !!data.bookmarked);
                showToast(data.bookmarked ? "Note saved to Bookmarks" : "Bookmark removed", "info", 2200);
                if (data.event_ids && window.bridgeClient && window.relayPool) {
                    syncBookmarksToMesh(data.event_ids);
                }
                if (!data.bookmarked) {
                    var card = document.querySelector('.feed-note-card[data-note-card-id="' + noteId + '"]');
                    if (card) {
                        card.style.transition = "opacity 0.25s ease, transform 0.25s ease";
                        card.style.opacity = "0";
                        card.style.transform = "scale(0.98)";
                        setTimeout(function () {
                            if (card.parentNode) card.parentNode.removeChild(card);
                            var remaining = document.querySelectorAll(".feed-note-card").length;
                            var emptyState = document.getElementById("bookmarks-empty-state");
                            var countLabel = document.getElementById("bookmarks-count-label");
                            if (countLabel) countLabel.textContent = remaining + " saved post" + (remaining === 1 ? "" : "s");
                            if (emptyState && remaining === 0) {
                                emptyState.classList.remove("hidden");
                            }
                        }, 280);
                    }
                }
            })
            .catch(function (err) {
                showToast(err && err.message ? err.message : "Could not update bookmark", "error", 2600);
            });
    }

    function toggleKebabMenu(event) {
        event.stopPropagation();
        var btn = event.currentTarget;
        var wrap = btn.closest(".kebab-menu-wrap");
        if (!wrap) return;
        var dropdown = wrap.querySelector(".kebab-dropdown");
        if (!dropdown) return;
        var isHidden = dropdown.classList.contains("hidden");
        document.querySelectorAll(".kebab-dropdown, .gear-dropdown").forEach(function (d) {
            d.classList.add("hidden");
        });
        if (isHidden) dropdown.classList.remove("hidden");
    }

    // ---------- Global Click (close dropdowns) ----------

    document.addEventListener("click", function () {
        document.querySelectorAll(".gear-dropdown, .kebab-dropdown").forEach(function (d) { d.classList.add("hidden"); });
    });

    // ---------- Poll Form Init ----------

    document.addEventListener("DOMContentLoaded", function () {
        document.querySelectorAll(".poll-vote-form").forEach(function (form) {
            form.addEventListener("submit", function (e) {
                e.preventDefault();
                var pollId = form.getAttribute("data-poll-id");
                var selected = form.querySelector("input[name='selection']:checked");
                if (!selected) return;
                var allInputs = form.querySelectorAll("input[name='selection']");
                var index = Array.prototype.indexOf.call(allInputs, selected);
                castPollVote(pollId, index);
            });
        });

        initFeedPaginationObserver();
    });

    if (document.readyState === "complete" || document.readyState === "interactive") {
        initFeedPaginationObserver();
    }

    // ---------- Inline Note Translation Engine ----------

    function translateNote(btn, noteId, sourceLang) {
        var targetLang = "en";
        
        // Locate the note body element
        var card = btn.closest('[data-note-card-id]') || btn.closest('.feed-note-card');
        var bodyContent = card.querySelector('.note-body-content');
        if (!bodyContent) return;

        // Toggle state
        // If currently showing translation: restore cached original text and set label back to Translate
        var translateLabel = card.querySelector('.translate-label');
        if (btn.getAttribute('data-showing-translation') === 'true') {
            var originalText = btn.getAttribute('data-original-content');
            if (originalText) {
                bodyContent.innerHTML = originalText;
            }
            btn.removeAttribute('data-showing-translation');
            btn.removeAttribute('data-original-content');
            if (translateLabel) translateLabel.textContent = 'Translate';
            return;
        }

        // If showing original: display loading indicator, call API, cache original, replace body, update label
        var originalText = bodyContent.innerHTML || bodyContent.textContent || "";
        if (!originalText.trim()) return;

        // Store original content
        btn.setAttribute('data-original-content', originalText);
        
        // Show loading state
        if (translateLabel) translateLabel.textContent = 'Translating...';
        btn.disabled = true;

        fetch('/api/translate/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({
                text: originalText.trim(),
                source_lang: sourceLang,
                target_lang: targetLang
            })
        })
        .then(function (res) {
            if (!res.ok) {
                throw new Error('Translation failed with HTTP ' + res.status);
            }
            return res.json();
        })
        .then(function (data) {
            if (data && data.success && data.translated_text) {
                bodyContent.innerHTML = data.translated_text;
                btn.setAttribute('data-showing-translation', 'true');
                if (translateLabel) translateLabel.textContent = 'View Original';
            } else {
                throw new Error((data && data.error) || 'Translation error');
            }
        })
        .catch(function (err) {
            if (typeof showToast === 'function') {
                showToast('Translation unavailable: ' + err.message, 'warning');
            }
        })
        .finally(function () {
            btn.disabled = false;
        });
    }

    function toggleOriginalNote(noteId) {
        var card = document.querySelector('[data-note-card-id="' + noteId + '"]') || document.querySelector('.feed-note-card[data-note-id="' + noteId + '"]');
        if (!card) return;

        var btn = card.querySelector('.translate-btn[data-note-id="' + noteId + '"]') || card.querySelector('.translate-btn');
        var transBox = document.getElementById('translated-box-' + noteId);
        var bodyContent = card.querySelector('.note-body-content');
        if (!transBox || !bodyContent) return;

        if (bodyContent.classList.contains('hidden')) {
            bodyContent.classList.remove('hidden');
            transBox.classList.add('hidden');
            if (btn) btn.innerHTML = '<span>🌐 View Translation</span>';
        } else {
            bodyContent.classList.add('hidden');
            transBox.classList.remove('hidden');
            if (btn) btn.innerHTML = '<span>🌐 View Original</span>';
        }
    }

    // ---------- Public API ----------

    window.setComposerButtonLoading = setButtonLoading;
    window.cancelSignatureWait = cancelSignatureWait;
    window.postToNostr = postToNostr;
    window.publishPost = postToNostr;
    window.showReplyEditor = showReplyEditor;
    window.cancelReply = cancelReply;
    window.submitReply = submitReply;
    window.toggleReplies = toggleReplies;
    window.broadcastReplyToRelays = broadcastReplyToRelays;

    window.appendReplyToThread = appendReplyToThread;
    window.addNoteToFeed = addNoteToFeed;
    window.insertCardSortedByTimestamp = insertCardSortedByTimestamp;
    window.toggleBlockedJsonDrawer = toggleBlockedJsonDrawer;
    window.revealContentWarning = revealContentWarning;
    window.checkAndApplyClamping = checkAndApplyClamping;
    window.toggleNoteClamp = toggleNoteClamp;
    window.appendNoteToFeed = appendNoteToFeed;
    window.loadMoreNotes = loadMoreNotes;
    window.reloadFeedForCircle = reloadFeedForCircle;
    window.retryOlderNotes = retryOlderNotes;
    window.getBlossomBaseUrl = getBlossomBaseUrl;
    window.handleMediaSelected = handleMediaSelected;
    window.handleComposerMediaSelected = handleComposerMediaSelected;
    window.removeStagedMedia = removeStagedMedia;
    window.clearComposerStagedMedia = clearComposerStagedMedia;
    window.toggleGear = toggleGear;
    window.toggleKebabMenu = toggleKebabMenu;
    window.likeNote = likeNote;
    window.toggleLike = toggleLike;
    window.toggleReplyBox = toggleReplyBox;
    window.repostNote = repostNote;
    window.toggleRepostDropdown = toggleRepostDropdown;
    window.openQuoteComposer = openQuoteComposer;
    window.clearQuoteAttachment = clearQuoteAttachment;
    window.suggestToDev = suggestToDev;
    window.nominatePostOfTheDay = nominatePostOfTheDay;
    window.setEnclavePetname = setEnclavePetname;
    window.viewRawEventJson = viewRawEventJson;
    window.copyNotePermalink = copyNotePermalink;
    window.shareNote = shareNote;
    window.toggleBookmark = toggleBookmark;
    window.handleContextualAction = handleContextualAction;
    window.openReportModal = openReportModal;
    window.submitReport = submitReport;
    window.castPollVote = castPollVote;
    window.openPollModal = openPollModal;
    window.openPollCreateModal = openPollModal;
    window.closePollModal = closePollModal;
    window.addPollOption = addPollOption;
    window.removeOption = removeOption;
    window.formatLocalTimestamp = formatLocalTimestamp;
    window.hydrateLocalTimestamps = hydrateLocalTimestamps;
    // ---------- Self-Moderation Actions (Hide, Mute, Block) ----------

    function getStorageArray(key) {
        try {
            var raw = localStorage.getItem(key);
            return raw ? JSON.parse(raw) : [];
        } catch (e) {
            return [];
        }
    }

    function setStorageArray(key, arr) {
        try {
            localStorage.setItem(key, JSON.stringify(arr));
        } catch (e) {
            console.error("Failed to save to localStorage:", e);
        }
    }

    function hideNote(noteId) {
        if (!noteId) return;
        var hiddenNotes = getStorageArray("wun_hidden_notes");
        if (!hiddenNotes.includes(noteId)) {
            hiddenNotes.push(noteId);
            setStorageArray("wun_hidden_notes", hiddenNotes);
        }
        var cards = document.querySelectorAll('.feed-note-card[data-note-card-id="' + CSS.escape(noteId) + '"], [data-note-id="' + CSS.escape(noteId) + '"]');
        cards.forEach(function(card) {
            card.remove();
        });
        if (typeof showToast === "function") {
            showToast("Note hidden from feed", "info");
        }
    }

    function muteAuthor(pubkey, authorName) {
        if (!pubkey) return;
        var muted = getStorageArray("wun_muted_pubkeys");
        if (!muted.includes(pubkey)) {
            muted.push(pubkey);
            setStorageArray("wun_muted_pubkeys", muted);
        }
        var cards = document.querySelectorAll('.feed-note-card[data-pubkey="' + CSS.escape(pubkey) + '"], .feed-note-card[data-author-pubkey="' + CSS.escape(pubkey) + '"]');
        cards.forEach(function(card) {
            card.remove();
        });
        var label = authorName ? "@" + authorName : "Author";
        if (typeof showToast === "function") {
            showToast("Muted " + label, "info");
        }
    }

    function blockAuthor(pubkey, authorName) {
        if (!pubkey) return;
        var blocked = getStorageArray("wun_blocked_pubkeys");
        if (!blocked.includes(pubkey)) {
            blocked.push(pubkey);
            setStorageArray("wun_blocked_pubkeys", blocked);
        }
        var cards = document.querySelectorAll('.feed-note-card[data-pubkey="' + CSS.escape(pubkey) + '"], .feed-note-card[data-author-pubkey="' + CSS.escape(pubkey) + '"]');
        cards.forEach(function(card) {
            card.remove();
        });
        if (typeof closeDockedChat === "function") {
            closeDockedChat(pubkey);
        }
        var label = authorName ? "@" + authorName : "Author";
        if (typeof showToast === "function") {
            showToast("Blocked " + label, "warning");
        }
    }

    window.hideNote = hideNote;
    window.muteAuthor = muteAuthor;
    window.blockAuthor = blockAuthor;
    window.createPoll = createPoll;

    // Mobile dock "+" compose action: route to the feed with ?compose=1 when
    // off-feed, otherwise focus the composer in place.
    function focusComposer() {
        var editor = document.getElementById("note-content") || document.getElementById("postContent");
        if (!editor) return false;
        try { editor.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (e) {}
        try { editor.focus({ preventScroll: true }); } catch (e) { editor.focus(); }
        return true;
    }
    window.focusComposer = focusComposer;
    window.handleMobileCompose = function () {
        var path = String(window.location.pathname || "").replace(/\/+$/, "");
        if (path !== "" && path !== "/feed") {
            window.location.assign("/feed?compose=1");
            return;
        }
        focusComposer();
    };

    window.translateNote = translateNote;
    window.toggleOriginalNote = toggleOriginalNote;

    // ---------- Phase 23: Global Directory Search (NIP-50) ----------

    const BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
    const GLOBAL_DIRECTORY_RELAYS = ["wss://purplepag.es", "wss://relay.nostr.band"];

    function decodeBech32(str) {
        // Minimal bech32 decoder -> { hrp, data(bytes[]) } | null
        if (!str || typeof str !== "string") return null;
        const clean = str.toLowerCase().replace(/\s*/g, "");
        const pos = clean.lastIndexOf("1");
        if (pos < 1 || pos + 1 > clean.length - 1) return null;
        const hrp = clean.slice(0, pos);
        const dataStr = clean.slice(pos + 1);
        let acc = 0, bits = 0;
        const values = [];
        for (let i = 0; i < dataStr.length; i++) {
            const c = dataStr.charCodeAt(i);
            const d = BECH32_CHARSET.indexOf(dataStr[i]);
            if (d === -1) return null;
            acc = (acc << 5) | d;
            bits += 5;
            if (bits >= 8) {
                bits -= 8;
                values.push((acc >> bits) & 0xff);
            }
        }
        return { hrp: hrp, bytes: values };
    }

    function decodeEventId(noteLike) {
        // Decode note1.../nevent1... to a 64-char hex event id, or null.
        const dec = decodeBech32(noteLike);
        if (!dec || (dec.hrp !== "note" && dec.hrp !== "nevent")) return null;
        let bytes = dec.bytes;
        if (dec.hrp === "nevent") {
            // NIP-19 nevent: [0,32] = event id hex bytes
            if (bytes.length < 32) return null;
            bytes = bytes.slice(0, 32);
        }
        let hex = "";
        for (let i = 0; i < bytes.length; i++) {
            hex += ("0" + bytes[i].toString(16)).slice(-2);
        }
        return hex.length === 64 ? hex : null;
    }

    function isIdentifierLike(q) {
        return /^npub1[0-9a-z]{10,}$/i.test(q) ||
            /^(note|nevent)1[0-9a-z]{10,}$/i.test(q) ||
            /^[0-9a-fA-F]{64}$/.test(q) ||
            /^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$/.test(q);
    }

    function routeGlobalQuery(query) {
        const q = (query || "").trim();
        if (!q) return;
        if (/^npub1[0-9a-z]{10,}$/i.test(q) || /^[0-9a-fA-F]{64}$/.test(q)) {
            window.location.href = "/profile/" + encodeURIComponent(q);
            return;
        }
        if (/^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$/.test(q)) {
            window.location.href = "/profile/" + encodeURIComponent(q);
            return;
        }
        if (/^(note|nevent)1[0-9a-z]{10,}$/i.test(q)) {
            const hex = decodeEventId(q);
            window.location.href = "/feed?thread=" + (hex || encodeURIComponent(q));
            return;
        }
    }

    function showGlobalPopover() {
        const p = document.getElementById("search-results-popover");
        const legacy = document.getElementById("search-results-dropdown");
        if (p) p.classList.remove("hidden");
        if (legacy) legacy.classList.add("hidden");
    }

    function hideGlobalPopover() {
        const p = document.getElementById("search-results-popover");
        if (p) p.classList.add("hidden");
    }

    function renderGlobalResults(results) {
        const list = document.getElementById("search-results-list");
        if (!list) return;
        list.innerHTML = "";
        const items = results || [];
        if (items.length === 0) {
            list.innerHTML = '<div class="px-3 py-3 text-center text-slate-400">No global directory matches for this query.</div>';
            showGlobalPopover();
            return;
        }
        items.forEach(function (p) {
            const pk = p.pubkey;
            const prof = (typeof p.content === "string") ? (function () { try { return JSON.parse(p.content); } catch (e) { return {}; } })() : {};
            const name = prof.name || prof.display_name || pk.slice(0, 8);
            const display = prof.display_name || prof.name || "";
            const handle = prof.nip05 || "";
            const avatar = prof.picture || "";
            const initialChar = (name[0] || "N").toUpperCase();
            const avatarHtml = avatar
                ? '<img src="' + escapeAttr(avatar) + '" alt="" onerror="this.onerror=null;this.src=\'/static/img/mesh_avatar_default.svg\';" class="w-7 h-7 rounded-full object-cover border border-slate-200 dark:border-slate-700 shrink-0">'
                : '<div class="w-7 h-7 rounded-full bg-violet-100 dark:bg-violet-950 text-violet-600 dark:text-violet-400 font-bold flex items-center justify-center text-[10px] shrink-0">' + initialChar + '</div>';

            const item = document.createElement("div");
            item.className = "flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-50 dark:hover:bg-slate-800/70 transition-colors";
            // Only emit a profile link when the key is actually routable. A
            // truncated or malformed pk would otherwise render a dead
            // /profile/... link, and it was interpolated unescaped.
            const pkRoute = /^[0-9a-fA-F]{64}$/.test(pk) ? pk : "";
            const viewProfileHtml = pkRoute
                ? '<a href="/profile/' + escapeAttr(pkRoute.toLowerCase()) + '" class="px-2 py-1 bg-violet-600 hover:bg-violet-500 text-white rounded text-[10px] font-semibold shrink-0">[ View Profile ]</a>'
                : '<span class="px-2 py-1 text-slate-300 dark:text-slate-600 rounded text-[10px] font-semibold shrink-0">[ View Profile ]</span>';
            item.innerHTML =
                avatarHtml +
                '<div class="flex-1 min-w-0">' +
                '<div class="font-semibold text-slate-800 dark:text-slate-200 text-xs truncate">' + name + '</div>' +
                '<div class="text-[10px] text-slate-400 truncate">' + (handle || pk.slice(0, 12)) + '</div>' +
                '</div>' +
                viewProfileHtml;

            list.appendChild(item);
        });
        showGlobalPopover();
    }

    function queryGlobalDirectory(query) {
        // NIP-50 SEARCH against indexing directory relays
        const q = (query || "").trim();
        if (q.length < 2) {
            hideGlobalPopover();
            return;
        }
        const subId = "gsearch_" + Math.random().toString(36).substring(2, 10);
        const filter = { kinds: [0], search: q, limit: 6 };
        const collected = {};
        let remaining = GLOBAL_DIRECTORY_RELAYS.length;

        function finish() {
            const results = Object.keys(collected).map(function (k) { return collected[k]; });
            renderGlobalResults(results);
        }

        GLOBAL_DIRECTORY_RELAYS.forEach(function (relayUrl) {
            let ws;
            try {
                ws = new WebSocket(relayUrl);
            } catch (e) {
                remaining--;
                return;
            }
            const timer = setTimeout(function () {
                try { ws.close(); } catch (e) {}
                remaining--;
                if (remaining <= 0) finish();
            }, 3000);

            ws.onopen = function () {
                try { ws.send(JSON.stringify(["REQ", subId, filter])); } catch (e) {}
            };
            ws.onmessage = function (ev) {
                try {
                    const msg = JSON.parse(ev.data);
                    if (msg[0] === "EVENT" && msg[1] === subId && msg[2]) {
                        const eid = msg[2].id || "";
                        if (eid && !collected[eid]) collected[eid] = msg[2];
                    } else if (msg[0] === "EOSE" && msg[1] === subId) {
                        clearTimeout(timer);
                        try { ws.close(); } catch (e) {}
                        remaining--;
                        if (remaining <= 0) finish();
                    }
                } catch (e) {}
            };
            ws.onerror = function () {
                clearTimeout(timer);
                try { ws.close(); } catch (e) {}
                remaining--;
                if (remaining <= 0) finish();
            };
            ws.onclose = function () {
                remaining--;
                if (remaining <= 0) finish();
            };
        });
    }

    function initGlobalDirectorySearch() {
        const input = document.getElementById("feed-search-input");
        if (!input) return;

        let debounceTimer = null;

        input.addEventListener("keydown", function (e) {
            if (e.key === "Enter") {
                const val = input.value.trim();
                if (isIdentifierLike(val)) {
                    // Intercept identifier routing before feed-search handler
                    e.preventDefault();
                    if (e.stopImmediatePropagation) e.stopImmediatePropagation();
                    routeGlobalQuery(val);
                } else {
                    hideGlobalPopover();
                }
            } else if (e.key === "Escape") {
                hideGlobalPopover();
            }
        }, true); // capture phase so identifier routing takes precedence

        input.addEventListener("input", function () {
            const val = input.value.trim();
            if (debounceTimer) clearTimeout(debounceTimer);
            debounceTimer = setTimeout(function () {
                if (val.length >= 2) {
                    queryGlobalDirectory(val);
                } else {
                    hideGlobalPopover();
                }
            }, 350);
        });

        document.addEventListener("click", function (e) {
            const popover = document.getElementById("search-results-popover");
            const listEl = document.getElementById("search-results-list");
            if (popover && e.target !== input && (!listEl || !popover.contains(e.target))) {
                hideGlobalPopover();
            }
        });
    }

    // Persona Switcher & Composer Active Badge Listener
    window.addEventListener('persona:changed', function (e) {
        var profile = e.detail;
        if (!profile) return;
        var composerBadge = document.getElementById('composer-active-persona-badge');
        if (composerBadge) {
            var level = profile.level !== undefined ? profile.level : profile.derivation_index;
            var levelStr = (level === 1) ? 'L1' : (level ? 'L' + level : 'L2');
            var nameStr = profile.display_name || profile.profile_name || profile.name || (profile.handle ? '@' + profile.handle : 'Primary');
            composerBadge.textContent = 'Posting as: ' + nameStr + ' (' + levelStr + ')';
        }
    });

    // Jump to Top button visibility & initialization listener
    document.addEventListener('DOMContentLoaded', function() {
        // Phase 34 — Instant Shell progressive hydration: if the server rendered
        // an empty shell (marked data-hydrate), kick off the background stream
        // fetch immediately on DOMContentLoaded for fast perceived load.
        fetchInitialFeedStream();

        if (new URLSearchParams(window.location.search).get("compose") === "1") {
            setTimeout(focusComposer, 150);
        }

        initBookmarkIdsMirror();

        // Phase 16.6 — client-side relay hydration fallback: if the shell
        // rendered zero cards (server relay latency/outage), ask the browser
        // relay pool to recover the feed/bookmarks directly from the mesh.
        hydrateFromRelayPool();

        // SSR-rendered timelines (no progressive hydration pending) are locked
        // here; the async shell locks itself once its /api/feed batch settles.
        var initialFeed = document.getElementById("feed-container");
        if (initialFeed && initialFeed.getAttribute("data-hydrate") !== "true") {
            lockTimeMapSnapshot(initialFeed, activeFeedCircle());
        }
        // Bind the staging pill and the quiet 25s / visibility / reconnect
        // monitor. No timer here ever mutates the rendered timeline.
        startNewPostMonitor();

        // Apply "Read More" clamping to server-rendered note bodies
        checkAndApplyClamping(document);

        // Hydrate local timestamps on server-rendered cards
        hydrateLocalTimestamps(document);

        initGlobalDirectorySearch();

        var topBtn = document.getElementById('jump-to-top-btn');
        if (topBtn) {
            window.addEventListener('scroll', function() {
                if (window.scrollY > 400) {
                    topBtn.classList.remove('opacity-0', 'translate-y-4', 'pointer-events-none');
                    topBtn.classList.add('opacity-100', 'translate-y-0', 'pointer-events-auto');
                } else {
                    topBtn.classList.add('opacity-0', 'translate-y-4', 'pointer-events-none');
                    topBtn.classList.remove('opacity-100', 'translate-y-0', 'pointer-events-auto');
                }
            }, { passive: true });
        }
    });

    if (document.readyState === "complete" || document.readyState === "interactive") {
        hydrateLocalTimestamps(document);
    }
})();

