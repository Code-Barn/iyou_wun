/**
 * trust_lens.js — RFC-007 Unified Trust Lens Controller (In-Memory Only)
 *
 * Resolves note author pubkeys & DIDs against the local iyou_home Contact Enclave
 * bridge (`RESOLVE_PEER_ALIASES`) and renders local-only Trust Circle badges.
 * Purely client-memory: ZERO localStorage / sessionStorage usage, never mutates
 * relay events.
 *
 * Preserves full WUN compatibility:
 *  - Exposes `window.trustLens` and `window.TrustLens` with
 *    `{ scan, scanDOM, reset, renderBadge, getTrustTier, BADGE_CONFIG }`
 *  - `getTrustTier(identifier)` returns normalized tier string (`"Level0"`,
 *    `"Level0_5"`, `"Level1"`) from `bridge._aliasCache` for `circle_feed_filter.js`
 *    and `wot_gate.js`.
 *  - Supports universal (`[data-trust-did]`, `[data-trust-pubkey]`,
 *    `.trust-lens-target`) AND legacy WUN slots (`.author-badge-slot`,
 *    `[data-author-slot]`, `[data-author-pubkey]`, `[data-pubkey]`).
 *  - Handles `is_blocked === true` (`data-trust-blocked="1"` + `trustLensBlocked`).
 *  - Dispatches `trustLensUpdated` and observes dynamic DOM / `htmx:afterSwap`.
 */
(function () {
    "use strict";

    var OBSERVER_DEBOUNCE_MS = 120;

    var BADGE_CONFIG = Object.freeze({
        Level0: Object.freeze({
            trustCircle: "0",
            label: "Inner Circle \u00b7 0",
            icon: "\uD83D\uDEE1\uFE0F",
            prefix: "\uD83D\uDEE1\uFE0F Inner Circle \u00b7 0",
            classes: "border-violet-500 dark:border-violet-400 bg-violet-50 dark:bg-violet-950/40 text-violet-800 dark:text-violet-200"
        }),
        Level0_5: Object.freeze({
            trustCircle: "0.5",
            label: "Trusted Alliance \u00b7 0.5",
            icon: "\uD83D\uDEE1\uFE0F",
            prefix: "\uD83D\uDEE1\uFE0F Trusted Alliance \u00b7 0.5",
            classes: "border-emerald-500 dark:border-emerald-400 bg-emerald-50 dark:bg-emerald-950/40 text-emerald-800 dark:text-emerald-200"
        }),
        Level1: Object.freeze({
            trustCircle: "1",
            label: "Peer \u00b7 1",
            icon: "",
            prefix: "Peer \u00b7 1",
            classes: "border-slate-400 dark:border-slate-500 bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300"
        })
    });

    function normalizeKey(raw) {
        var key = String(raw == null ? "" : raw).trim();
        if (!key) return "";
        if (/^[0-9a-fA-F]{64}$/.test(key)) return key.toLowerCase();
        return key;
    }

    function normalizeTrustLevel(raw) {
        var s = String(raw || "").trim();
        if (s === "Level0" || s === "0" || s === "L0" || s === "InnerCircle") return "Level0";
        if (s === "Level0_5" || s === "0.5" || s === "L0.5" || s === "TrustedAlliance") return "Level0_5";
        if (s === "Level1" || s === "1" || s === "L1" || s === "Peer") return "Level1";
        return s || null;
    }

    function getBridge() {
        if (typeof window === "undefined") return null;
        if (window.tauriBridge && typeof window.tauriBridge.resolvePeerAliases === "function") {
            return window.tauriBridge;
        }
        if (window.bridgeClient && typeof window.bridgeClient.resolvePeerAliases === "function") {
            return window.bridgeClient;
        }
        return null;
    }

    function extractSlotKey(el) {
        if (!el || typeof el.getAttribute !== "function") return "";
        var direct =
            el.getAttribute("data-author-slot") ||
            el.getAttribute("data-trust-did") ||
            el.getAttribute("data-trust-pubkey") ||
            el.getAttribute("data-author-pubkey") ||
            el.getAttribute("data-pubkey") ||
            "";
        if (direct) return normalizeKey(direct);

        if (typeof el.closest === "function") {
            var card = el.closest("[data-trust-did], [data-trust-pubkey], [data-author-pubkey], [data-pubkey]");
            if (card) {
                var inherited =
                    card.getAttribute("data-trust-did") ||
                    card.getAttribute("data-trust-pubkey") ||
                    card.getAttribute("data-author-pubkey") ||
                    card.getAttribute("data-pubkey") ||
                    "";
                if (inherited) return normalizeKey(inherited);
            }
        }
        return "";
    }

    function collectBadgeSlots(rootElement) {
        var root = rootElement && typeof rootElement.querySelectorAll === "function" ? rootElement : document;
        var slotsByKey = {};
        if (!root || typeof root.querySelectorAll !== "function") return slotsByKey;

        var selector = [
            ".author-badge-slot",
            "[data-author-slot]",
            ".trust-lens-target",
            "[data-trust-did]",
            "[data-trust-pubkey]"
        ].join(", ");

        var slots = root.querySelectorAll(selector);
        var seen = new Set();

        slots.forEach(function (slot) {
            if (seen.has(slot)) return;
            if (slot.getAttribute("data-trust-applied")) return;
            // Avoid double-rendering if a container carrying [data-trust-did]/[data-trust-pubkey]
            // already contains a dedicated child slot.
            if (
                !slot.classList.contains("author-badge-slot") &&
                !slot.hasAttribute("data-author-slot") &&
                !slot.classList.contains("trust-lens-target") &&
                slot.querySelector(".author-badge-slot, [data-author-slot], .trust-lens-target")
            ) {
                return;
            }
            var key = extractSlotKey(slot);
            if (!key) return;
            seen.add(slot);
            if (!slotsByKey[key]) slotsByKey[key] = [];
            slotsByKey[key].push(slot);
        });

        return slotsByKey;
    }

    function createBadgeElement(match) {
        if (!match || typeof match !== "object") return null;
        var tierKey = normalizeTrustLevel(match.trust_level);
        var config = BADGE_CONFIG[tierKey];
        if (!config) return null;
        var nickname = String(match.nickname || "").trim();

        var badge = document.createElement("span");
        badge.className = "trust-badge trust-lens-badge inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full border " + config.classes;
        badge.setAttribute("data-trust-level", tierKey);
        badge.setAttribute("data-trust-circle", config.trustCircle);
        badge.setAttribute("title", "Known locally as " + (nickname || config.label) + " (" + config.label + ")");
        badge.textContent = nickname ? (config.prefix + ": " + nickname) : config.prefix;
        return badge;
    }

    function renderBadge(slotOrMatch, maybeMatch) {
        // Supports both WUN's renderBadge(slot, match) and canonical renderBadge(match).
        if (maybeMatch === undefined && slotOrMatch && typeof slotOrMatch === "object" && !slotOrMatch.nodeType) {
            return createBadgeElement(slotOrMatch);
        }
        var slot = slotOrMatch;
        var match = maybeMatch;
        if (!slot || !match) return null;

        var badge = createBadgeElement(match);
        if (!badge) return null;

        var existing = typeof slot.querySelector === "function" ? slot.querySelector(":scope > .trust-lens-badge") : null;
        if (slot.classList && (slot.classList.contains("author-badge-slot") || slot.classList.contains("trust-lens-target"))) {
            slot.textContent = "";
            slot.appendChild(badge);
        } else if (existing && existing.replaceWith) {
            existing.replaceWith(badge);
        } else {
            slot.appendChild(badge);
        }
        slot.setAttribute("data-trust-applied", "1");
        return badge;
    }

    function applyBlockedState(slot, key, match) {
        if (!slot || !match || match.is_blocked !== true) return;
        slot.setAttribute("data-trust-blocked", "1");
        if (typeof slot.closest === "function") {
            var host = slot.closest("[data-trust-did], [data-trust-pubkey], [data-author-pubkey], [data-pubkey]");
            if (host && host !== slot) {
                host.setAttribute("data-trust-blocked", "1");
            }
        }
        try {
            window.dispatchEvent(new CustomEvent("trustLensBlocked", {
                detail: { key: key, element: slot, alias: match }
            }));
        } catch (e) { /* ignore */ }
    }

    function resetAppliedBadges(rootElement) {
        var root = rootElement && typeof rootElement.querySelectorAll === "function" ? rootElement : document;
        if (!root || typeof root.querySelectorAll !== "function") return;
        root.querySelectorAll("[data-trust-applied]").forEach(function (slot) {
            slot.removeAttribute("data-trust-applied");
            if (slot.classList && (slot.classList.contains("author-badge-slot") || slot.classList.contains("trust-lens-target"))) {
                slot.textContent = "";
            } else {
                slot.querySelectorAll(":scope > .trust-lens-badge").forEach(function (b) {
                    if (b.parentNode) b.parentNode.removeChild(b);
                });
            }
        });
        root.querySelectorAll('[data-trust-blocked="1"]').forEach(function (el) {
            el.removeAttribute("data-trust-blocked");
        });
    }

    function scanFeedForTrustBadges(rootElement) {
        var bridge = getBridge();
        if (!bridge) return;

        var slotsByKey = collectBadgeSlots(rootElement);
        var keys = Object.keys(slotsByKey);
        if (keys.length === 0) return;

        bridge.resolvePeerAliases(keys).then(function (matches) {
            if (!matches) return;
            keys.forEach(function (key) {
                var match = matches[key];
                if (!match) return;
                slotsByKey[key].forEach(function (slot) {
                    if (match.is_blocked === true) {
                        applyBlockedState(slot, key, match);
                    }
                    if (match.nickname || match.trust_level) {
                        renderBadge(slot, match);
                    }
                });
            });
            try {
                window.dispatchEvent(new CustomEvent("trustLensUpdated", { detail: { matches: matches } }));
            } catch (e) { /* ignore */ }
        }).catch(function () {
            /* Trust Lens is best-effort local enrichment; stay silent. */
        });
    }

    function getTrustTier(identifier) {
        if (!identifier) return null;
        var key = normalizeKey(identifier);
        var bridge = getBridge();
        if (bridge && bridge._aliasCache && typeof bridge._aliasCache.has === "function" && bridge._aliasCache.has(key)) {
            var match = bridge._aliasCache.get(key);
            if (match && match.trust_level) {
                return normalizeTrustLevel(match.trust_level);
            }
        }
        return null;
    }

    var _observer = null;
    var _debounceTimer = null;

    function scheduleScan() {
        if (_debounceTimer) clearTimeout(_debounceTimer);
        _debounceTimer = setTimeout(function () {
            _debounceTimer = null;
            scanFeedForTrustBadges(document);
        }, OBSERVER_DEBOUNCE_MS);
    }

    function startObserver() {
        if (_observer || typeof MutationObserver === "undefined" || typeof document === "undefined" || !document.body) {
            return;
        }
        _observer = new MutationObserver(function (mutations) {
            var shouldScan = false;
            for (var i = 0; i < mutations.length; i++) {
                var added = mutations[i].addedNodes;
                for (var j = 0; j < added.length; j++) {
                    var node = added[j];
                    if (node.nodeType !== 1) continue;
                    if (node.classList && (node.classList.contains("trust-lens-badge") || node.classList.contains("trust-badge"))) continue;
                    shouldScan = true;
                    break;
                }
                if (shouldScan) break;
            }
            if (shouldScan) scheduleScan();
        });
        _observer.observe(document.body, { childList: true, subtree: true });
    }

    var api = {
        scan: scanFeedForTrustBadges,
        scanDOM: scanFeedForTrustBadges,
        reset: resetAppliedBadges,
        renderBadge: renderBadge,
        getTrustTier: getTrustTier,
        BADGE_CONFIG: BADGE_CONFIG
    };

    window.trustLens = api;
    window.TrustLens = api;

    function boot() {
        startObserver();
        scanFeedForTrustBadges();
    }

    if (typeof document !== "undefined") {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", boot);
        } else {
            boot();
        }
        document.addEventListener("htmx:afterSwap", function (e) {
            var target = (e && e.detail && e.detail.target) ? e.detail.target : document;
            scanFeedForTrustBadges(target);
        });
    }
})();
