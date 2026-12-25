/**
 * story_rings.js — iyou_snap Story Ring Tray, Feed/Profile Avatar Rings & Gallery Shorts Deck.
 *
 * Strictly fail-open: if iyou_snap is unreachable, times out, or returns zero
 * active items, the Story Ring tray stays hidden with zero layout jump and zero
 * broken UI.
 */
(function (global) {
    "use strict";

    var PROD_SNAP_DEFAULT = "https://snap.iyou.me";
    var LOCAL_SNAP_DEV = "http://127.0.0.1:8034";
    var FETCH_TIMEOUT_MS = 3500;
    var FEED_RING_CLASSES = [
        "ring-2",
        "ring-yellow-400",
        "ring-offset-2",
        "ring-offset-white",
        "dark:ring-offset-slate-900"
    ];
    var PROFILE_RING_CLASSES = [
        "ring-4",
        "ring-yellow-400",
        "ring-offset-2",
        "ring-offset-white",
        "dark:ring-offset-slate-900"
    ];

    var rawRings = [];
    var visibleRings = [];
    var didToRingIndex = new Map();
    var pubkeyToRingIndex = new Map();
    var hasFetchedRings = false;
    var hasFetchedShorts = false;

    function normalizeKey(raw) {
        if (!raw) return "";
        return String(raw).trim().toLowerCase();
    }

    function escapeHtml(str) {
        if (!str) return "";
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    function resolveSnapBase() {
        var tray = typeof document !== "undefined" ? document.getElementById("story-ring-tray") : null;
        var shortsDeck = typeof document !== "undefined" ? document.getElementById("gallery-shorts-deck") : null;
        var viewer = typeof document !== "undefined" ? document.getElementById("wun-story-viewer") : null;

        var configured = String(
            global.IYOU_SNAP_BASE_URL ||
            (tray && tray.getAttribute("data-snap-base")) ||
            (shortsDeck && shortsDeck.getAttribute("data-snap-base")) ||
            (viewer && (viewer.getAttribute("api-base") || viewer.getAttribute("data-api-base"))) ||
            PROD_SNAP_DEFAULT
        ).trim().replace(/\/+$/, "");

        if (!configured) configured = PROD_SNAP_DEFAULT;

        var isLoopbackHttp =
            typeof window !== "undefined" &&
            window.location &&
            window.location.protocol === "http:" &&
            (window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost");

        if (isLoopbackHttp && configured === PROD_SNAP_DEFAULT) {
            return LOCAL_SNAP_DEV;
        }
        return configured;
    }

    function resolveChatOrigin() {
        var viewer = typeof document !== "undefined" ? document.getElementById("wun-story-viewer") : null;
        var origin = String(
            (viewer && (viewer.getAttribute("chat-url") || viewer.getAttribute("data-chat-url"))) ||
            "https://chat.iyou.me"
        ).trim().replace(/\/+$/, "");
        return origin || "https://chat.iyou.me";
    }

    function getDependentContext() {
        if (global.DEPENDENT_CONTEXT && typeof global.DEPENDENT_CONTEXT === "object") {
            return global.DEPENDENT_CONTEXT;
        }
        if (global.wotGate && typeof global.wotGate.getContext === "function") {
            return global.wotGate.getContext();
        }
        return {
            is_dependent: false,
            bracket: "ADULT",
            wot_distance_limit: Infinity,
            parent_did: "",
            approved_contacts: []
        };
    }

    function getEffectiveBracket() {
        var dep = getDependentContext();
        var raw = String((dep && dep.bracket) || "ADULT").trim().toUpperCase();
        if (raw === "U14" || raw === "U14-U18" || raw === "U14_U18" || raw === "U18" || raw === "ADULT") {
            return raw;
        }
        return "ADULT";
    }

    function fetchJsonWithTimeout(url, timeoutMs) {
        var controller = typeof AbortController !== "undefined" ? new AbortController() : null;
        var timer = null;
        if (controller) {
            timer = setTimeout(function () {
                try { controller.abort(); } catch (_e) {}
            }, timeoutMs || FETCH_TIMEOUT_MS);
        }
        return fetch(url, {
            method: "GET",
            credentials: "omit",
            headers: { Accept: "application/json" },
            signal: controller ? controller.signal : undefined
        })
            .then(function (resp) {
                if (!resp || !resp.ok) return null;
                return resp.json();
            })
            .catch(function () {
                return null;
            })
            .finally(function () {
                if (timer) clearTimeout(timer);
            });
    }

    function normalizeRing(ring) {
        if (!ring || typeof ring !== "object") return null;
        var rawItems = Array.isArray(ring.items) && ring.items.length > 0
            ? ring.items
            : (Array.isArray(ring.stories) ? ring.stories : []);
        if (rawItems.length === 0) return null;

        var authorDid = String(ring.author_did || rawItems[0].author_did || "").trim();
        var pubkey = normalizeKey(
            ring.author_pubkey ||
            ring.nostr_pubkey_hex ||
            rawItems[0].nostr_pubkey_hex ||
            rawItems[0].author_pubkey ||
            ""
        );

        var items = rawItems.map(function (it) {
            var copy = Object.assign({}, it);
            if (!copy.author_did && authorDid) copy.author_did = authorDid;
            if (!copy.nostr_pubkey_hex && pubkey) copy.nostr_pubkey_hex = pubkey;
            return copy;
        });

        return Object.assign({}, ring, {
            author_did: authorDid,
            author_pubkey: pubkey,
            nostr_pubkey_hex: pubkey,
            items: items,
            stories: items
        });
    }

    function shortAuthorLabel(ring) {
        if (!ring) return "peer";
        if (ring.handle) return "@" + String(ring.handle).replace(/^@/, "");
        if (ring.display_name) return String(ring.display_name);
        var did = String(ring.author_did || "").trim();
        if (did.indexOf("did:web:") === 0) {
            return did.slice("did:web:".length);
        }
        if (did.indexOf("did:key:") === 0) {
            var tail = did.slice("did:key:".length);
            return tail.length > 10 ? (tail.slice(0, 6) + "…" + tail.slice(-3)) : tail;
        }
        if (did) {
            return did.length > 12 ? (did.slice(0, 8) + "…" + did.slice(-3)) : did;
        }
        var pk = String(ring.author_pubkey || "");
        return pk ? (pk.slice(0, 8) + "…") : "peer";
    }

    function avatarInitials(label) {
        var clean = String(label || "").replace(/^@/, "").replace(/^did:(key|web):/, "").trim();
        return (clean.slice(0, 2) || "S").toUpperCase();
    }

    function ringPreviewUrl(ring) {
        if (!ring) return "";
        if (ring.avatar_url) return String(ring.avatar_url);
        var items = Array.isArray(ring.items) ? ring.items : [];
        for (var i = 0; i < items.length; i += 1) {
            var item = items[i];
            if (!item) continue;
            if (item.thumbnail_url) return String(item.thumbnail_url);
            var mime = String(item.mime_type || "").toLowerCase();
            if (item.blossom_url && mime.indexOf("image/") === 0) {
                return String(item.blossom_url);
            }
        }
        return "";
    }

    function isSelfRing(ring) {
        var myPubkey = normalizeKey(global.userPubkey || (global.activeProfile && global.activeProfile.nostr_pubkey_hex) || "");
        var myDid = normalizeKey(global.CURRENT_SESSION_DID || global.userDid || global.USER_DID || "");
        var ringPk = normalizeKey(ring.author_pubkey || ring.nostr_pubkey_hex);
        var ringDid = normalizeKey(ring.author_did);
        return Boolean((myPubkey && ringPk && myPubkey === ringPk) || (myDid && ringDid && myDid === ringDid));
    }

    function getActiveCircle() {
        if (global.circleFeedFilter && typeof global.circleFeedFilter.getActiveCircle === "function") {
            return global.circleFeedFilter.getActiveCircle();
        }
        try {
            var stored = localStorage.getItem("wun_circle_filter");
            if (stored) return stored;
        } catch (_e) {}
        return "global";
    }

    function passesDependentFilter(ring) {
        var dep = getDependentContext();
        if (!dep || !dep.is_dependent) return true;

        if (isSelfRing(ring)) return true;

        var bracket = String(dep.bracket || "ADULT").toUpperCase();
        var limit = typeof dep.wot_distance_limit === "number"
            ? dep.wot_distance_limit
            : (bracket === "U14" ? 1 : (bracket === "U14-U18" || bracket === "U14_U18" ? 2 : (bracket === "U18" ? 3 : Infinity)));

        var ringPk = normalizeKey(ring.author_pubkey || ring.nostr_pubkey_hex);
        var ringDid = normalizeKey(ring.author_did);
        var parentDid = normalizeKey(dep.parent_did);

        if (parentDid && (ringDid === parentDid || ringPk === parentDid)) {
            return true;
        }

        var approved = Array.isArray(dep.approved_contacts) ? dep.approved_contacts.map(normalizeKey) : [];
        if ((ringDid && approved.indexOf(ringDid) !== -1) || (ringPk && approved.indexOf(ringPk) !== -1)) {
            return 1 <= limit;
        }

        var gate = global.wotGate || global.WoTGate;
        if (gate && typeof gate.getSenderWoTDistance === "function") {
            var dPk = ringPk ? gate.getSenderWoTDistance(ringPk) : Infinity;
            var dDid = ringDid ? gate.getSenderWoTDistance(ringDid) : Infinity;
            var dist = Math.min(dPk, dDid);
            return dist <= limit;
        }

        return false;
    }

    function passesCircleFilter(ring) {
        if (isSelfRing(ring)) return true;

        var dep = getDependentContext();
        var circle = getActiveCircle();

        if (dep && dep.is_dependent && String(dep.bracket || "").toUpperCase() === "U14" && circle === "global") {
            return false;
        }

        if (circle === "global") {
            return true;
        }

        var ringPk = normalizeKey(ring.author_pubkey || ring.nostr_pubkey_hex);
        var ringDid = normalizeKey(ring.author_did);
        var cm = global.ContactManager || global.contactManager;

        if (circle === "following") {
            if (cm && typeof cm.isFollowing === "function" && ringPk && cm.isFollowing(ringPk)) {
                return true;
            }
            var approved = Array.isArray(dep && dep.approved_contacts) ? dep.approved_contacts.map(normalizeKey) : [];
            return Boolean(ringDid && approved.indexOf(ringDid) !== -1);
        }

        if (circle === "mutual") {
            return Boolean(cm && typeof cm.isMutualFriend === "function" && ringPk && cm.isMutualFriend(ringPk));
        }

        if (circle === "inner") {
            var tl = global.TrustLens || global.trustLens;
            if (!tl || typeof tl.getTrustTier !== "function") return false;
            var tier = (ringDid && tl.getTrustTier(ringDid)) || (ringPk && tl.getTrustTier(ringPk)) || null;
            return tier === "Level0" || tier === "Level0_5";
        }

        if (circle === "iyou") {
            var ecoKeys = Array.isArray(global.IYOU_ECOSYSTEM_KEYS)
                ? global.IYOU_ECOSYSTEM_KEYS.map(normalizeKey)
                : [];
            if (ringPk && ecoKeys.indexOf(ringPk) !== -1) return true;
            if (ringDid && (ringDid.indexOf("did:key:") === 0 || ringDid.indexOf("did:web:") === 0 || ringDid.indexOf("did:iyou:") === 0)) {
                return true;
            }
            return false;
        }

        return true;
    }

    function rebuildVisibleRings() {
        visibleRings = rawRings.filter(function (ring) {
            return passesDependentFilter(ring) && passesCircleFilter(ring);
        });
        didToRingIndex = new Map();
        pubkeyToRingIndex = new Map();
        visibleRings.forEach(function (ring, idx) {
            var d = normalizeKey(ring.author_did);
            var pk = normalizeKey(ring.author_pubkey || ring.nostr_pubkey_hex);
            if (d && !didToRingIndex.has(d)) didToRingIndex.set(d, idx);
            if (pk && !pubkeyToRingIndex.has(pk)) pubkeyToRingIndex.set(pk, idx);
        });
    }

    function openViewer(ringsToOpen, startIndex) {
        var viewer = document.getElementById("wun-story-viewer");
        if (!viewer || typeof viewer.open !== "function") return;
        if (!Array.isArray(ringsToOpen) || ringsToOpen.length === 0) return;

        // Mutually exclusive with open drawers
        if (window.IyouChatDock && typeof window.IyouChatDock.close === "function") {
            try { window.IyouChatDock.close(); } catch (_e) {}
        }
        if (window.IyouNotificationBell && typeof window.IyouNotificationBell.close === "function") {
            try { window.IyouNotificationBell.close(); } catch (_e) {}
        }

        var idx = Math.max(0, Math.min(ringsToOpen.length - 1, Number(startIndex || 0)));
        viewer.open(ringsToOpen, idx, {
            apiBase: resolveSnapBase(),
            chatUrl: resolveChatOrigin()
        });
    }

    function renderTray() {
        var tray = document.getElementById("story-ring-tray");
        var list = document.getElementById("story-ring-list");
        if (!tray || !list) return;

        var newSnapLink = document.getElementById("story-ring-new-snap-link");
        if (newSnapLink) {
            newSnapLink.setAttribute("href", resolveSnapBase() + "/");
        }

        if (visibleRings.length === 0) {
            tray.classList.add("hidden");
            list.innerHTML = "";
            return;
        }

        var countEl = document.getElementById("story-ring-count");
        if (countEl) {
            countEl.textContent = "(" + visibleRings.length + ")";
        }

        list.innerHTML = "";
        visibleRings.forEach(function (ring, idx) {
            var label = shortAuthorLabel(ring);
            var preview = ringPreviewUrl(ring);
            var statusPill = ring.status_pill && ring.status_pill.content ? ring.status_pill : null;
            var statusText = statusPill
                ? (((statusPill.status_type || statusPill.d_tag) === "music" ? "🎵 " : "💬 ") + String(statusPill.content))
                : "";

            var btn = document.createElement("button");
            btn.type = "button";
            btn.setAttribute("role", "listitem");
            btn.setAttribute("data-story-ring-did", ring.author_did || "");
            btn.setAttribute("data-story-ring-pubkey", ring.author_pubkey || "");
            btn.setAttribute("aria-label", "View story from " + label + (statusText ? " — " + statusText : ""));
            if (statusText) {
                btn.setAttribute("title", statusText);
            } else {
                btn.setAttribute("title", "View story from " + label);
            }
            btn.className = "group flex flex-col items-center gap-1.5 shrink-0 w-[72px] focus:outline-none";

            var avatarWrap = document.createElement("span");
            avatarWrap.className = "relative inline-flex items-center justify-center w-14 h-14 rounded-full p-0.5 ring-2 ring-yellow-400 ring-offset-2 ring-offset-white dark:ring-offset-slate-900 group-hover:scale-105 transition-transform";

            if (preview) {
                var img = document.createElement("img");
                img.src = preview;
                img.alt = label;
                img.loading = "lazy";
                img.className = "w-full h-full rounded-full object-cover bg-slate-800";
                img.onerror = function () {
                    this.onerror = null;
                    this.src = "/static/img/mesh_avatar_default.svg";
                };
                avatarWrap.appendChild(img);
            } else {
                var mono = document.createElement("span");
                mono.className = "w-full h-full rounded-full bg-slate-900 dark:bg-slate-800 text-yellow-300 font-mono font-bold text-xs flex items-center justify-center";
                mono.textContent = avatarInitials(label);
                avatarWrap.appendChild(mono);
            }

            if (statusPill) {
                var dot = document.createElement("span");
                dot.className = "absolute -bottom-0.5 -right-0.5 w-3.5 h-3.5 rounded-full bg-yellow-400 border-2 border-white dark:border-slate-900 shadow-sm";
                dot.setAttribute("title", statusText);
                dot.setAttribute("aria-hidden", "true");
                avatarWrap.appendChild(dot);
            }

            var nameSpan = document.createElement("span");
            nameSpan.className = "w-full text-center text-[10px] font-mono text-slate-600 dark:text-slate-300 truncate group-hover:text-yellow-600 dark:group-hover:text-yellow-400 transition-colors";
            nameSpan.textContent = label;

            btn.appendChild(avatarWrap);
            btn.appendChild(nameSpan);
            btn.addEventListener("click", function () {
                openViewer(visibleRings, idx);
            });
            list.appendChild(btn);
        });

        tray.classList.remove("hidden");
    }

    function findRingIndexForNode(el) {
        if (!el) return -1;
        var pk = normalizeKey(el.getAttribute("data-story-author-pubkey"));
        if (pk && pubkeyToRingIndex.has(pk)) {
            return pubkeyToRingIndex.get(pk);
        }
        var did = normalizeKey(el.getAttribute("data-story-author-did"));
        if (did && didToRingIndex.has(did)) {
            return didToRingIndex.get(did);
        }
        return -1;
    }

    function decorateAvatars(root) {
        var scope = root && typeof root.querySelectorAll === "function" ? root : document;
        if (!scope) return;

        var nodes = scope.querySelectorAll("[data-story-author-pubkey], [data-story-author-did]");
        nodes.forEach(function (wrap) {
            var isProfile = wrap.getAttribute("data-story-avatar-surface") === "profile";
            var ringIdx = findRingIndexForNode(wrap);
            var img = wrap.querySelector("img");

            if (isProfile) {
                var existingBadge = wrap.querySelector('[data-story-badge="profile"]');
                if (ringIdx >= 0) {
                    if (img) {
                        PROFILE_RING_CLASSES.forEach(function (cls) { img.classList.add(cls); });
                    }
                    wrap.setAttribute("data-has-active-story", "true");
                    if (!existingBadge) {
                        var badge = document.createElement("button");
                        badge.type = "button";
                        badge.setAttribute("data-story-badge", "profile");
                        badge.className = "absolute -bottom-2 left-1/2 -translate-x-1/2 px-2.5 py-0.5 rounded-full bg-yellow-400 hover:bg-yellow-300 text-slate-950 font-mono font-bold text-[10px] shadow-md border border-white dark:border-slate-900 whitespace-nowrap transition cursor-pointer z-30";
                        badge.textContent = "▶ Story";
                        badge.setAttribute("aria-label", "Watch active story");
                        badge.addEventListener("click", function (ev) {
                            ev.preventDefault();
                            ev.stopPropagation();
                            var latestIdx = findRingIndexForNode(wrap);
                            if (latestIdx >= 0) {
                                openViewer(visibleRings, latestIdx);
                            }
                        });
                        wrap.appendChild(badge);
                    }
                } else {
                    if (img) {
                        PROFILE_RING_CLASSES.forEach(function (cls) { img.classList.remove(cls); });
                    }
                    wrap.removeAttribute("data-has-active-story");
                    if (existingBadge) existingBadge.remove();
                }
                return;
            }

            // Feed / note card avatar surface
            if (ringIdx >= 0) {
                if (img) {
                    FEED_RING_CLASSES.forEach(function (cls) { img.classList.add(cls); });
                }
                wrap.setAttribute("data-has-active-story", "true");
                var link = wrap.querySelector("a") || wrap;
                if (!link.dataset.storyRingBound) {
                    link.dataset.storyRingBound = "1";
                    link.addEventListener("click", function (ev) {
                        if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button !== 0) return;
                        var latestIdx = findRingIndexForNode(wrap);
                        if (latestIdx < 0) return;
                        ev.preventDefault();
                        ev.stopPropagation();
                        openViewer(visibleRings, latestIdx);
                    });
                }
            } else {
                if (img) {
                    FEED_RING_CLASSES.forEach(function (cls) { img.classList.remove(cls); });
                }
                wrap.removeAttribute("data-has-active-story");
            }
        });
    }

    function applyAndRender() {
        rebuildVisibleRings();
        renderTray();
        decorateAvatars(document);
    }

    function hydrateRings(forceRefresh) {
        if (hasFetchedRings && !forceRefresh) {
            applyAndRender();
            return Promise.resolve(visibleRings);
        }
        var needsRings = Boolean(
            document.getElementById("story-ring-tray") ||
            document.querySelector("[data-story-author-pubkey], [data-story-author-did]")
        );
        if (!needsRings) return Promise.resolve([]);

        hasFetchedRings = true;
        var snapBase = resolveSnapBase();
        var bracket = getEffectiveBracket();
        var url = snapBase + "/api/v1/rings/?bracket=" + encodeURIComponent(bracket);

        return fetchJsonWithTimeout(url, FETCH_TIMEOUT_MS).then(function (data) {
            var incoming = (data && Array.isArray(data.rings)) ? data.rings : [];
            rawRings = incoming.map(normalizeRing).filter(Boolean);
            applyAndRender();
            return visibleRings;
        });
    }

    function formatShortDuration(sec) {
        var total = Math.max(0, Math.round(Number(sec) || 0));
        if (!total) return "";
        var mins = Math.floor(total / 60);
        var rem = total % 60;
        return mins + ":" + (rem < 10 ? "0" : "") + rem;
    }

    function hydrateShortsDeck(forceRefresh) {
        var deck = document.getElementById("gallery-shorts-deck");
        var grid = document.getElementById("gallery-shorts-grid");
        var loadingEl = document.getElementById("gallery-shorts-loading");
        var emptyEl = document.getElementById("gallery-shorts-empty");
        if (!deck || !grid) return Promise.resolve([]);
        if (hasFetchedShorts && !forceRefresh) return Promise.resolve([]);

        hasFetchedShorts = true;
        var snapBase = resolveSnapBase();
        var createLink = document.getElementById("gallery-shorts-create-link");
        if (createLink) createLink.setAttribute("href", snapBase + "/");
        var emptyCreateLink = document.getElementById("gallery-shorts-empty-create-link");
        if (emptyCreateLink) emptyCreateLink.setAttribute("href", snapBase + "/");

        var bracket = getEffectiveBracket();
        var url = snapBase + "/api/v1/snaps/?mode=short&bracket=" + encodeURIComponent(bracket);

        return fetchJsonWithTimeout(url, FETCH_TIMEOUT_MS).then(function (data) {
            if (loadingEl) loadingEl.classList.add("hidden");

            var snaps = (data && Array.isArray(data.snaps)) ? data.snaps : [];
            var shortRings = snaps
                .map(function (snap) {
                    if (!snap || !snap.blossom_url) return null;
                    var pk = normalizeKey(snap.nostr_pubkey_hex || snap.author_pubkey || "");
                    var did = String(snap.author_did || "").trim();
                    var itemCopy = Object.assign({}, snap, {
                        author_did: did,
                        nostr_pubkey_hex: pk
                    });
                    return {
                        author_did: did,
                        author_pubkey: pk,
                        nostr_pubkey_hex: pk,
                        status_pill: null,
                        items: [itemCopy],
                        stories: [itemCopy]
                    };
                })
                .filter(Boolean)
                .filter(passesDependentFilter);

            grid.innerHTML = "";
            if (shortRings.length === 0) {
                if (emptyEl) emptyEl.classList.remove("hidden");
                return [];
            }

            if (emptyEl) emptyEl.classList.add("hidden");
            shortRings.forEach(function (ring, idx) {
                var item = ring.items[0];
                var isVideo = String(item.mime_type || "").toLowerCase().indexOf("video/") === 0;
                var label = shortAuthorLabel(ring);
                var durationText = formatShortDuration(item.duration_seconds);

                var card = document.createElement("button");
                card.type = "button";
                card.className = "group relative text-left rounded-2xl overflow-hidden bg-slate-950 border border-slate-200 dark:border-slate-800 hover:border-yellow-400/70 shadow-sm transition focus:outline-none focus:ring-2 focus:ring-yellow-400 aspect-portrait w-full";
                card.setAttribute("data-short-id", String(item.id || ""));

                var mediaHtml = isVideo
                    ? '<video src="' + escapeHtml(item.blossom_url) + '" muted playsinline preload="metadata" class="w-full h-full object-cover group-hover:scale-[1.03] transition-transform duration-300"></video>'
                    : '<img src="' + escapeHtml(item.blossom_url) + '" alt="' + escapeHtml(item.caption || "Vertical short") + '" loading="lazy" class="w-full h-full object-cover group-hover:scale-[1.03] transition-transform duration-300" />';

                var durBadge = durationText
                    ? '<span class="absolute top-2 right-2 px-1.5 py-0.5 rounded bg-black/70 text-yellow-300 font-mono text-[10px] font-bold">' + escapeHtml(durationText) + "</span>"
                    : "";

                card.innerHTML =
                    mediaHtml +
                    '<div class="absolute inset-0 bg-gradient-to-t from-black/85 via-black/15 to-transparent pointer-events-none"></div>' +
                    '<span class="absolute top-2 left-2 px-1.5 py-0.5 rounded bg-yellow-400/90 text-slate-950 font-mono text-[9px] font-extrabold uppercase tracking-wider">Short</span>' +
                    durBadge +
                    '<div class="absolute inset-x-0 bottom-0 p-2.5 space-y-1">' +
                        (item.caption ? '<p class="text-[11px] text-white font-sans font-medium line-clamp-2 leading-snug">' + escapeHtml(item.caption) + "</p>" : "") +
                        '<p class="text-[10px] font-mono text-yellow-300 truncate">' + escapeHtml(label) + "</p>" +
                    "</div>";

                card.addEventListener("click", function () {
                    openViewer(shortRings, idx);
                });
                grid.appendChild(card);
            });

            return shortRings;
        });
    }

    function init() {
        hydrateRings(false);
        hydrateShortsDeck(false);
    }

    global.addEventListener("contactsUpdated", function () {
        if (rawRings.length > 0) applyAndRender();
    });
    global.addEventListener("circleChanged", function () {
        if (rawRings.length > 0) applyAndRender();
    });
    global.addEventListener("trustLensUpdated", function () {
        if (rawRings.length > 0) applyAndRender();
    });
    global.addEventListener("wun:feedRendered", function (ev) {
        var target = (ev && ev.detail && ev.detail.container) || document;
        decorateAvatars(target);
    });

    if (typeof document !== "undefined") {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", init);
        } else {
            init();
        }
    }

    var api = {
        resolveSnapBase: resolveSnapBase,
        hydrateRings: hydrateRings,
        hydrateShortsDeck: hydrateShortsDeck,
        decorateAvatars: decorateAvatars,
        openViewer: openViewer,
        getVisibleRings: function () { return visibleRings.slice(); }
    };

    global.iyouStoryRings = api;
    if (typeof module !== "undefined" && module.exports) {
        module.exports = api;
    }
})(typeof window !== "undefined" ? window : globalThis);
